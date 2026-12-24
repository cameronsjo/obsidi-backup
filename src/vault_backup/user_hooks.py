"""Drop-in hook runner: passes vault events to executables in ``HOOKS_DIR``.

Each executable gets the event batch as a JSON array on stdin and may print a
JSON array of the absolute paths it changed, the same contract as an in-process
``HandlerFn``. The scripts run with this process's full privileges, so scripts
inside the vault are refused: anything that can sync a note could plant one.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import selectors
import signal
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from vault_backup.config import Config
    from vault_backup.hooks import HookEvent

log = logging.getLogger(__name__)

# Longest piece of a script's output copied into a log record
_LOG_CHARS = 2000
# A script that prints more than this to stdout or stderr is killed
_MAX_OUTPUT_BYTES = 10 * 1024 * 1024


class UserHookRunner:
    """Hook handler that runs the executables in *hooks_dir* in lexical order.

    Acts as a ``HandlerFn``. A script that fails, hangs or prints something
    unusable is logged and the remaining scripts still run.
    """

    def __init__(self, config: Config, hooks_dir: str) -> None:
        self._hooks_dir = Path(hooks_dir)
        self._vault_path = Path(config.vault_path)
        self._timeout = config.user_hooks.timeout_seconds

    def __call__(self, events: list[HookEvent]) -> list[str]:
        """Run every script on *events*; return the absolute paths they report."""
        payload = json.dumps(
            [{"type": e.type.value, "path": e.path, "renamed_from": e.renamed_from} for e in events]
        )
        mutated: list[str] = []
        for script in self.discover():
            try:
                mutated.extend(self._run(script, payload))
            except Exception:
                log.exception("Hook script could not be run", extra={"script": script.name})
        return mutated

    def discover(self) -> list[Path]:
        """Return the scripts to run, in lexical order of file name."""
        # Checked on every run, since a symlink can be repointed at any time.
        # RuntimeError: Python 3.12 raises it for a symlink loop.
        try:
            if self._in_vault(self._hooks_dir):
                log.error(
                    "HOOKS_DIR is inside the vault, not running its scripts",
                    extra={"hooks_dir": str(self._hooks_dir)},
                )
                return []
            entries = sorted(self._hooks_dir.iterdir(), key=lambda p: p.name)
        except (OSError, RuntimeError):
            log.warning(
                "Could not read HOOKS_DIR", extra={"hooks_dir": str(self._hooks_dir)}, exc_info=True
            )
            return []

        scripts: list[Path] = []
        for entry in entries:
            try:
                if not entry.is_file() or not os.access(entry, os.X_OK):
                    continue
                if self._in_vault(entry):
                    log.error(
                        "Hook script links into the vault, not running it",
                        extra={"script": entry.name},
                    )
                    continue
            except (OSError, RuntimeError):
                log.warning(
                    "Could not check hook script, not running it",
                    extra={"script": entry.name},
                    exc_info=True,
                )
                continue
            scripts.append(entry)
        return scripts

    def _in_vault(self, path: Path) -> bool:
        """Return True if *path*, or any link it goes through, is in the vault."""
        vault = self._vault_path.resolve()
        # Raises on a symlink loop, which would never end below
        path.resolve(strict=True)
        # Follow links one component at a time. A link in the vault may point
        # outside it now, but whoever can write to the vault can repoint it.
        current = Path("/")
        todo = list(path.absolute().parts[:0:-1])
        while todo:
            part = todo.pop()
            if part == "..":
                current = current.parent
                continue
            current /= part
            if current.is_relative_to(vault):
                return True
            if current.is_symlink():
                target = current.readlink()
                if target.is_absolute():
                    current = Path("/")
                    todo.extend(target.parts[:0:-1])
                else:
                    current = current.parent
                    todo.extend(reversed(target.parts))
        return False

    def _run(self, script: Path, payload: str) -> list[str]:
        """Run one script, killing it and its children when the time limit passes."""
        with subprocess.Popen(
            [str(script.absolute())],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            # Its own process group, so that its children can be killed too
            start_new_session=True,
        ) as proc:
            try:
                stdout, stderr, stopped = _communicate(proc, payload.encode(), self._timeout)
            finally:
                # Still running if it was stopped early or _communicate() raised
                if proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)

        if stopped or proc.returncode != 0:
            log.warning(
                "Hook script failed: %s",
                stopped or f"exit status {proc.returncode}",
                extra={
                    "script": script.name,
                    "returncode": proc.returncode,
                    "stderr": ascii(_decode(stderr)[-_LOG_CHARS:]),
                },
            )
        # Read even after a failure: a script can change files before it fails
        return _parse_mutated(script.name, _decode(stdout))


def _decode(output: bytes) -> str:
    """Decode as os.fsdecode does, since file names need not be valid UTF-8."""
    return output.decode("utf-8", "surrogateescape")


def _communicate(
    proc: subprocess.Popen[bytes], payload: bytes, timeout: float
) -> tuple[bytes, bytes, str | None]:
    """Send *payload* and collect the output, like ``Popen.communicate``.

    Unlike it, stops once a stream exceeds ``_MAX_OUTPUT_BYTES``, so that a script
    can't use up this process's memory. Returns stdout, stderr and, if the script
    has to be killed, the reason.
    """
    assert proc.stdin and proc.stdout and proc.stderr
    deadline = time.monotonic() + timeout
    timed_out = f"timed out after {timeout} seconds"
    output = {proc.stdout: bytearray(), proc.stderr: bytearray()}
    stopped = None
    unsent = memoryview(payload)

    os.set_blocking(proc.stdin.fileno(), False)
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdin, selectors.EVENT_WRITE)
        for stream in output:
            selector.register(stream, selectors.EVENT_READ)

        while selector.get_map() and not stopped:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stopped = timed_out
                break
            for key, _ in selector.select(remaining):
                if key.fileobj is proc.stdin:
                    try:
                        unsent = unsent[os.write(key.fd, unsent) :]
                    except BrokenPipeError:  # the script doesn't read its input
                        unsent = unsent[:0]
                    if not unsent:
                        selector.unregister(proc.stdin)
                        proc.stdin.close()
                    continue
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                output[key.fileobj] += chunk
                if len(output[key.fileobj]) > _MAX_OUTPUT_BYTES:
                    stopped = f"printed more than {_MAX_OUTPUT_BYTES} bytes"

    if not stopped:
        try:
            proc.wait(max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            stopped = timed_out
    return bytes(output[proc.stdout]), bytes(output[proc.stderr]), stopped


def _parse_mutated(script_name: str, stdout: str) -> list[str]:
    """Parse a script's stdout into the absolute paths it reports changing."""
    if not stdout.strip():
        return []
    try:
        paths = json.loads(stdout)
    except ValueError:
        paths = None
    if not isinstance(paths, list):
        log.warning(
            "Hook script did not print a JSON array of paths, ignoring its output",
            extra={"script": script_name, "stdout": ascii(stdout[:_LOG_CHARS])},
        )
        return []

    valid = [p for p in paths if isinstance(p, str) and os.path.isabs(p)]
    if len(valid) != len(paths):
        log.warning(
            "Hook script reported entries that are not absolute paths, ignoring those",
            extra={"script": script_name},
        )
    return valid
