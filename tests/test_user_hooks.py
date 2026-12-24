"""Tests for the HOOKS_DIR script runner. They run real scripts."""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from vault_backup.config import Config, RenamerConfig, UserHooksConfig
from vault_backup.hooks import HookEvent, HookEventType, build_default_registry
from vault_backup.renamer import UntitledRenamer
from vault_backup.user_hooks import UserHookRunner
from vault_backup.watcher import DebouncedHandler

EVENTS = [
    HookEvent(HookEventType.NEW_FILE, "/vault/new.md", renamed_from="/vault/old.md"),
    HookEvent(HookEventType.NEW_FILE, "/vault/caf\udce9.md"),  # not valid UTF-8 on disk
]


@pytest.fixture()
def hooks_dir(tmp_path: Path) -> Path:
    path = tmp_path / "hooks.d"
    path.mkdir()
    return path


@pytest.fixture()
def config(default_config: Config, hooks_dir: Path) -> Config:
    return replace(default_config, user_hooks=UserHooksConfig(str(hooks_dir), timeout_seconds=10))


@pytest.fixture()
def runner(config: Config, hooks_dir: Path) -> UserHookRunner:
    return UserHookRunner(config, str(hooks_dir))


def _script(directory: Path, name: str, body: str, mode: int = 0o755) -> Path:
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(mode)
    return path


class TestConfig:
    def test_off_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("HOOKS_DIR", raising=False)
        monkeypatch.delenv("HOOKS_TIMEOUT_SECONDS", raising=False)
        assert Config.from_env().user_hooks == UserHooksConfig(hooks_dir=None, timeout_seconds=30)
        assert build_default_registry(Config()).is_empty()

    def test_empty_is_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HOOKS_DIR", "")
        assert UserHooksConfig.from_env().hooks_dir is None

    def test_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HOOKS_DIR", "/hooks.d")
        monkeypatch.setenv("HOOKS_TIMEOUT_SECONDS", "5")
        assert Config.from_env().user_hooks == UserHooksConfig("/hooks.d", 5)

    @pytest.mark.parametrize("value", ["0", "-1"])
    def test_timeout_below_one_is_rejected(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        monkeypatch.setenv("HOOKS_TIMEOUT_SECONDS", value)
        with pytest.raises(ValueError, match="at least 1"):
            UserHooksConfig.from_env()

    def test_registered_for_every_type_before_the_renamer(self, config: Config) -> None:
        registry = build_default_registry(replace(config, renamer=RenamerConfig(enabled=True)))
        for event_type in HookEventType:
            assert isinstance(registry._handlers[event_type][0], UserHookRunner)
        assert isinstance(registry._handlers[HookEventType.NEW_FILE][1], UntitledRenamer)


class TestContract:
    def test_events_are_json_on_stdin(
        self, runner: UserHookRunner, hooks_dir: Path, tmp_path: Path
    ) -> None:
        _script(hooks_dir, "a", f"cat > '{tmp_path}/in'")
        assert runner(EVENTS) == []
        assert json.loads((tmp_path / "in").read_text()) == [
            {"type": "new_file", "path": "/vault/new.md", "renamed_from": "/vault/old.md"},
            {"type": "new_file", "path": "/vault/caf\udce9.md", "renamed_from": None},
        ]

    def test_paths_collected_in_lexical_order(
        self, runner: UserHookRunner, hooks_dir: Path
    ) -> None:
        for name in ("20-b", "10-a", "30-c"):
            _script(hooks_dir, name, f"echo '[\"/vault/{name}\"]'")
        assert runner(EVENTS) == ["/vault/10-a", "/vault/20-b", "/vault/30-c"]

    def test_raw_bytes_in_paths_survive(self, runner: UserHookRunner, hooks_dir: Path) -> None:
        _script(hooks_dir, "a", r"""printf '["/vault/caf\351.md"]'""")
        assert runner(EVENTS) == ["/vault/caf\udce9.md"]

    @pytest.mark.parametrize("output", ["not json", '{"/vault/a": 1}', '"/vault/a"', "null"])
    def test_unusable_output_is_ignored(
        self,
        runner: UserHookRunner,
        hooks_dir: Path,
        output: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _script(hooks_dir, "a", f"echo '{output}'")
        assert runner(EVENTS) == []
        assert "did not print a JSON array" in caplog.text

    def test_only_absolute_paths_are_kept(self, runner: UserHookRunner, hooks_dir: Path) -> None:
        _script(hooks_dir, "a", """echo '["note.md", 1, null, ["/x"], "/vault/ok.md"]'""")
        assert runner(EVENTS) == ["/vault/ok.md"]


class TestDiscovery:
    def test_skips_non_executables_and_directories(
        self, runner: UserHookRunner, hooks_dir: Path
    ) -> None:
        _script(hooks_dir, "README", "exit 1", mode=0o644)
        (hooks_dir / "lib").mkdir()
        script = _script(hooks_dir, "run", "")
        assert runner.discover() == [script]

    def test_missing_directory(
        self, config: Config, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        assert UserHookRunner(config, str(tmp_path / "nope"))(EVENTS) == []
        assert "Could not read HOOKS_DIR" in caplog.text

    @pytest.mark.parametrize("via_symlink", [False, True])
    def test_directory_inside_vault_is_refused(
        self,
        config: Config,
        tmp_vault: Path,
        tmp_path: Path,
        via_symlink: bool,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        inside = tmp_vault / "hooks.d"
        inside.mkdir()
        _script(inside, "a", "echo '[\"/vault/planted\"]'")
        path = inside
        if via_symlink:
            path = tmp_path / "link"
            path.symlink_to(inside)
        assert UserHookRunner(config, str(path))(EVENTS) == []
        assert "HOOKS_DIR is inside the vault" in caplog.text

    def test_script_symlinked_from_vault_is_refused(
        self, runner: UserHookRunner, hooks_dir: Path, tmp_vault: Path
    ) -> None:
        planted = _script(tmp_vault, "planted", "echo '[\"/vault/planted\"]'")
        (hooks_dir / "a").symlink_to(planted)
        _script(hooks_dir, "b", "echo '[\"/vault/b\"]'")
        assert runner(EVENTS) == ["/vault/b"]

    def test_link_that_passes_through_the_vault_is_refused(
        self,
        config: Config,
        runner: UserHookRunner,
        hooks_dir: Path,
        tmp_vault: Path,
        tmp_path: Path,
    ) -> None:
        """Its target is outside the vault, but a vault writer can repoint it."""
        outside = tmp_path / "outside"
        outside.mkdir()
        tool = _script(outside, "tool", "echo '[\"/vault/x\"]'")
        (tmp_vault / "tool").symlink_to(tool)
        (tmp_vault / "hooks").symlink_to(outside)
        (hooks_dir / "a").symlink_to(tmp_vault / "tool")
        assert runner(EVENTS) == []
        assert UserHookRunner(config, str(tmp_vault / "hooks"))(EVENTS) == []

    def test_directory_link_in_the_vault_is_refused(
        self,
        config: Config,
        runner: UserHookRunner,
        hooks_dir: Path,
        tmp_vault: Path,
        tmp_path: Path,
    ) -> None:
        """The link in the vault is a parent directory, not the last component."""
        outside = tmp_path / "outside"
        (outside / "bin").mkdir(parents=True)
        _script(outside / "bin", "tool", "echo '[\"/vault/x\"]'")
        (tmp_vault / "cur").symlink_to(outside)
        (hooks_dir / "absolute").symlink_to(tmp_vault / "cur" / "bin" / "tool")
        (hooks_dir / "relative").symlink_to("../vault/cur/bin/tool")
        assert runner(EVENTS) == []
        assert UserHookRunner(config, str(tmp_vault / "cur" / "bin"))(EVENTS) == []

    def test_links_that_stay_outside_the_vault_run(
        self, config: Config, hooks_dir: Path, tmp_path: Path
    ) -> None:
        _script(tmp_path, "tool", "echo '[\"/vault/x\"]'")
        (hooks_dir / "absolute").symlink_to(tmp_path / "tool")
        (hooks_dir / "relative").symlink_to("../tool")
        (tmp_path / "link").symlink_to("hooks.d")
        assert UserHookRunner(config, str(tmp_path / "link"))(EVENTS) == ["/vault/x"] * 2

    def test_symlink_loop_does_not_stop_startup(self, config: Config, tmp_path: Path) -> None:
        loop = tmp_path / "loop"
        loop.symlink_to(loop)
        config = replace(config, user_hooks=UserHooksConfig(str(loop)))
        assert not build_default_registry(config).is_empty()

    def test_unreadable_entry_does_not_stop_startup(
        self, config: Config, hooks_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """What a non-root user gets from a directory without the search bit."""
        _script(hooks_dir, "a", "")
        monkeypatch.setattr(Path, "is_file", MagicMock(side_effect=PermissionError))
        assert not build_default_registry(config).is_empty()


class TestIsolation:
    def test_failures_do_not_stop_later_scripts(
        self, runner: UserHookRunner, hooks_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        bad = _script(hooks_dir, "10-unrunnable", "")
        bad.write_text("#!/no/such/interpreter\n")
        _script(hooks_dir, "20-fails", "echo '[\"/vault/partial\"]'; echo oops >&2; exit 3")
        _script(hooks_dir, "30-ok", "echo '[\"/vault/ok\"]'")
        assert runner(EVENTS) == ["/vault/partial", "/vault/ok"]
        failed = next(r for r in caplog.records if r.message.startswith("Hook script failed"))
        assert failed.returncode == 3  # type: ignore[attr-defined]
        assert "oops" in failed.stderr  # type: ignore[attr-defined]
        assert failed.levelno == logging.WARNING

    def test_script_that_ignores_a_large_stdin(
        self, runner: UserHookRunner, hooks_dir: Path
    ) -> None:
        _script(hooks_dir, "a", "echo '[\"/vault/a\"]'")
        assert runner(EVENTS * 5000) == ["/vault/a"]

    def test_timeout_kills_the_script_and_its_children(
        self, config: Config, hooks_dir: Path, tmp_path: Path
    ) -> None:
        _script(hooks_dir, "10-hangs", f"sleep 60 & echo $! > '{tmp_path}/pid'; wait")
        _script(hooks_dir, "20-ok", "echo '[\"/vault/ok\"]'")
        config = replace(config, user_hooks=UserHooksConfig(str(hooks_dir), timeout_seconds=1))

        start = time.monotonic()
        assert UserHookRunner(config, str(hooks_dir))(EVENTS) == ["/vault/ok"]
        assert time.monotonic() - start < 30

        child = int((tmp_path / "pid").read_text())
        deadline = time.monotonic() + 5
        while _is_running(child) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _is_running(child)

    @pytest.mark.parametrize("stream", [1, 2])
    def test_script_that_floods_its_output_is_killed(
        self,
        runner: UserHookRunner,
        hooks_dir: Path,
        stream: int,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr("vault_backup.user_hooks._MAX_OUTPUT_BYTES", 100_000)
        # Ends by itself, so that this fails rather than fills memory if the limit is gone
        _script(hooks_dir, "10-floods", f"head -c 1000000 /dev/zero >&{stream}")
        _script(hooks_dir, "20-ok", "echo '[\"/vault/ok\"]'")
        assert runner(EVENTS) == ["/vault/ok"]
        assert "printed more than 100000 bytes" in caplog.text

    def test_script_that_closes_its_output_still_times_out(
        self, config: Config, hooks_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _script(hooks_dir, "a", "exec <&- >&- 2>&-; sleep 60")
        config = replace(config, user_hooks=UserHooksConfig(str(hooks_dir), timeout_seconds=1))
        assert UserHookRunner(config, str(hooks_dir))(EVENTS) == []
        assert "timed out after 1 seconds" in caplog.text

    def test_paths_printed_before_a_timeout_are_kept(self, config: Config, hooks_dir: Path) -> None:
        _script(hooks_dir, "a", "echo '[\"/vault/a\"]'; sleep 60")
        config = replace(config, user_hooks=UserHooksConfig(str(hooks_dir), timeout_seconds=1))
        assert UserHookRunner(config, str(hooks_dir))(EVENTS) == ["/vault/a"]

    def test_backup_still_runs_when_a_script_fails(
        self, config: Config, hooks_dir: Path, tmp_state_dir: Path
    ) -> None:
        _script(hooks_dir, "a", "exit 1")
        on_changes = MagicMock()
        handler = DebouncedHandler(
            debounce_seconds=60,
            on_changes=on_changes,
            state_dir=tmp_state_dir,
            hook_registry=build_default_registry(config),
            config=config,
        )
        event = MagicMock(is_directory=False, src_path="/vault/a.md", event_type="modified")
        handler.on_any_event(event)
        handler.cancel()
        handler._trigger_backup()
        on_changes.assert_called_once()


def _is_running(pid: int) -> bool:
    """Return True unless *pid* is gone or a zombie waiting to be reaped."""
    try:
        os.kill(pid, 0)
        stat = Path(f"/proc/{pid}/stat")
        return not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (ProcessLookupError, FileNotFoundError):
        return False
