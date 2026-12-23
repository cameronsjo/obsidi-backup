"""Tests for how a backup run keeps the ``*_since`` clocks that /health/deep reads."""

from __future__ import annotations

import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from vault_backup.__main__ import initialize_state_dir
from vault_backup.backup import _TIMED_OUT, git_commit, run_backup
from vault_backup.config import Config

MODULE = "vault_backup.backup"
LONG_AGO = "1000"


def _run(config: Config, state: Path, *, changes: bool, commit: bool = True, restic: bool = True):
    with (
        patch(f"{MODULE}.has_changes", return_value=changes),
        patch(f"{MODULE}.git_commit", return_value=(commit, "1 file", "msg", ["a.md"], None)),
        patch(f"{MODULE}.restic_backup", return_value=restic),
        patch(f"{MODULE}.restic_prune"),
    ):
        return run_backup(config, state)


class TestUnbackedSince:
    @pytest.fixture(autouse=True)
    def _waiting_change(self, tmp_state_dir: Path) -> None:
        (tmp_state_dir / "unbacked_since").write_text(LONG_AGO)
        (tmp_state_dir / "last_change").write_text(LONG_AGO)

    def test_cleared_by_full_backup(self, default_config: Config, tmp_state_dir: Path) -> None:
        _run(default_config, tmp_state_dir, changes=True)
        assert (tmp_state_dir / "unbacked_since").read_text() == "0"

    @pytest.mark.parametrize(("commit", "restic"), [(False, True), (True, False)])
    def test_kept_when_a_leg_fails(
        self, default_config: Config, tmp_state_dir: Path, commit: bool, restic: bool
    ) -> None:
        _run(default_config, tmp_state_dir, changes=True, commit=commit, restic=restic)
        assert (tmp_state_dir / "unbacked_since").read_text() == LONG_AGO

    def test_cleared_when_nothing_to_back_up(
        self, default_config: Config, tmp_state_dir: Path
    ) -> None:
        """A run that finds a clean tree, e.g. after a gitignored file was touched."""
        _run(default_config, tmp_state_dir, changes=False)
        assert (tmp_state_dir / "unbacked_since").read_text() == "0"

    def test_broken_git_is_not_a_clean_tree(
        self, default_config: Config, tmp_state_dir: Path
    ) -> None:
        """The vault here is not a git repository, so the real `git status` fails."""
        with pytest.raises(subprocess.CalledProcessError):
            run_backup(default_config, tmp_state_dir)
        assert (tmp_state_dir / "unbacked_since").read_text() == LONG_AGO

    def test_clean_tree_after_restic_failure_is_still_unbacked(
        self, default_config: Config, tmp_state_dir: Path
    ) -> None:
        _run(default_config, tmp_state_dir, changes=True, restic=False)
        _run(default_config, tmp_state_dir, changes=False)
        assert (tmp_state_dir / "unbacked_since").read_text() == LONG_AGO

    def test_change_during_run_keeps_waiting(
        self, default_config: Config, tmp_state_dir: Path
    ) -> None:
        during = str(int(time.time()) + 5)
        (tmp_state_dir / "last_change").write_text(during)
        _run(default_config, tmp_state_dir, changes=True)
        assert (tmp_state_dir / "unbacked_since").read_text() == during


class TestLateWriteInBatch:
    def test_failed_run_restarts_a_cleared_clock(
        self, default_config: Config, tmp_state_dir: Path
    ) -> None:
        """An earlier run cleared the clock before a later write in the same batch."""
        (tmp_state_dir / "unbacked_since").write_text("0")
        (tmp_state_dir / "last_change").write_text(LONG_AGO)
        _run(default_config, tmp_state_dir, changes=True, commit=False)
        assert float((tmp_state_dir / "unbacked_since").read_text()) > time.time() - 60


class TestOverlappingRuns:
    def test_change_handled_by_second_run_does_not_stay_waiting(
        self, default_config: Config, tmp_state_dir: Path
    ) -> None:
        """A gitignored file touched during a long restic run must not leave the clock on."""
        mark = tmp_state_dir / "unbacked_since"
        restic_running, finish_restic = threading.Event(), threading.Event()
        dirty = iter([True, False])

        def slow_restic(*_: object) -> bool:
            restic_running.set()
            return finish_restic.wait(5)

        with (
            patch(f"{MODULE}.has_changes", side_effect=lambda _: next(dirty)),
            patch(f"{MODULE}.git_commit", return_value=(True, "1 file", "msg", ["a.md"], None)),
            patch(f"{MODULE}.restic_backup", side_effect=slow_restic),
            patch(f"{MODULE}.restic_prune"),
        ):
            args = (default_config, tmp_state_dir)
            first = threading.Thread(target=run_backup, args=args)
            first.start()
            assert restic_running.wait(5)

            (tmp_state_dir / "last_change").write_text(str(int(time.time())))
            time.sleep(1.1)  # stands in for the debounce; timestamps are whole seconds
            second = threading.Thread(target=run_backup, args=args)
            second.start()
            second.join(0.3)  # without the lock it finishes here, before the first run
            finish_restic.set()
            first.join(5)
            second.join(5)

        assert mark.read_text() == "0"


class TestOutsideCommit:
    """Real git: a commit made by another writer leaves a clean tree restic never saw."""

    @pytest.fixture()
    def config(self, default_config: Config) -> Config:
        self._git(default_config, "init")
        self._git(default_config, "config", "user.name", "t")
        self._git(default_config, "config", "user.email", "t@local")
        return default_config

    @staticmethod
    def _git(config: Config, *args: str) -> None:
        subprocess.run(["git", *args], cwd=config.vault_path, check=True, capture_output=True)

    @staticmethod
    def _run(config: Config, state: Path) -> None:
        with (
            patch(f"{MODULE}.restic_backup", return_value=True),
            patch(f"{MODULE}.restic_prune"),
        ):
            run_backup(config, state)

    @pytest.mark.parametrize("outside_commit", [True, False])
    def test_clock_clears_only_when_head_is_backed_up(
        self, config: Config, tmp_state_dir: Path, outside_commit: bool
    ) -> None:
        note = Path(config.vault_path) / "note.md"
        mark = tmp_state_dir / "unbacked_since"
        note.write_text("one")
        self._run(config, tmp_state_dir)
        assert mark.read_text() == "0"

        mark.write_text(LONG_AGO)
        if outside_commit:
            note.write_text("two")
            self._git(config, "commit", "-am", "from another writer")
        self._run(config, tmp_state_dir)
        assert mark.read_text() == (LONG_AGO if outside_commit else "0")

        # The next change is snapshotted together with the outside commit
        note.write_text("three")
        self._run(config, tmp_state_dir)
        assert mark.read_text() == "0"


class TestUnpushedSince:
    @pytest.mark.parametrize(
        ("before", "push_ok", "cleared"),
        [("0", False, False), (LONG_AGO, False, False), (LONG_AGO, True, True)],
    )
    def test_tracks_push_result(
        self,
        default_config: Config,
        tmp_state_dir: Path,
        before: str,
        push_ok: bool,
        cleared: bool,
    ) -> None:
        mark = tmp_state_dir / "unpushed_since"
        mark.write_text(before)
        config = replace(default_config, git_remote_url="git@example.com:v.git")
        with (
            patch(f"{MODULE}.run_cmd") as run_cmd,
            patch(f"{MODULE}.get_changed_files", return_value=["a.md"]),
            patch(f"{MODULE}.get_changes_summary", return_value="1 file"),
            # A timeout fails the push without a rebase attempt
            patch(
                f"{MODULE}._run_git_network",
                return_value=subprocess.CompletedProcess([], 0 if push_ok else _TIMED_OUT, "", ""),
            ),
        ):
            run_cmd.return_value.returncode = 0
            git_commit(config, Path(config.vault_path), state_dir=tmp_state_dir)
        assert (mark.read_text() == "0") is cleared
        assert (tmp_state_dir / "last_commit").exists()
        if before == LONG_AGO and not push_ok:
            assert mark.read_text() == LONG_AGO  # a repeat failure keeps the first time


class TestInitializeStateDir:
    @pytest.mark.parametrize(("last_backup", "expected"), [("500", LONG_AGO), ("2000", "0")])
    def test_upgrade_carries_over_waiting_change(
        self, tmp_state_dir: Path, last_backup: str, expected: str
    ) -> None:
        (tmp_state_dir / "last_change").write_text(LONG_AGO)
        (tmp_state_dir / "last_backup").write_text(last_backup)
        initialize_state_dir(tmp_state_dir)
        assert (tmp_state_dir / "unbacked_since").read_text() == expected

    @pytest.mark.parametrize(
        ("has_remote", "last_push", "expected"),
        [
            (True, "0", "5000"),
            (True, "4000", "5000"),
            (True, "4970", "5000"),
            (True, "4999", "0"),
            (True, "5001", "0"),
            (False, "0", "0"),
        ],
    )
    def test_upgrade_carries_over_unpushed_commit(
        self, tmp_state_dir: Path, has_remote: bool, last_push: str, expected: str
    ) -> None:
        (tmp_state_dir / "last_commit").write_text("5000")
        (tmp_state_dir / "last_push").write_text(last_push)
        initialize_state_dir(tmp_state_dir, has_remote=has_remote)
        assert (tmp_state_dir / "unpushed_since").read_text() == expected

    def test_restart_keeps_existing_clock(self, tmp_state_dir: Path) -> None:
        (tmp_state_dir / "unbacked_since").write_text(LONG_AGO)
        initialize_state_dir(tmp_state_dir)
        assert (tmp_state_dir / "unbacked_since").read_text() == LONG_AGO
