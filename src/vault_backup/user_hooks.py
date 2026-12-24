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
import signal
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from vault_backup.config import Config
    from vault_backup.hooks import HookEvent

log = logging.getLogger(__name__)

# Longest piece of a script's output copied into a log record
_LOG_CHARS = 2000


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
            encoding="utf-8",
            # File names need not be valid UTF-8; decode them as os.fsdecode does
            errors="surrogateescape",
            # Its own process group, so that a timeout can kill its children too
            start_new_session=True,
        ) as proc:
            try:
                stdout, stderr = proc.communicate(payload, timeout=self._timeout)
            except subprocess.TimeoutExpired as exc:
                log.warning(
                    "Hook script timed out after %d seconds, killed it",
                    self._timeout,
                    extra={"script": script.name},
                )
                # Bytes even in text mode, or None if nothing was printed
                partial = (exc.output or b"").decode("utf-8", "surrogateescape")
                return _parse_mutated(script.name, partial)
            finally:
                # Still running if communicate() raised, for whatever reason
                if proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)

        if proc.returncode != 0:
            log.warning(
                "Hook script failed",
                extra={
                    "script": script.name,
                    "returncode": proc.returncode,
                    "stderr": ascii(stderr[-_LOG_CHARS:]),
                },
            )
        # Read even after a failure: a script can change files before it fails
        return _parse_mutated(script.name, stdout)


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
