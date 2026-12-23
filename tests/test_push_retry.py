"""Tests for push failure reporting, the timed push retry and push status.

These use real git repositories, with a bare repository as the remote.
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from vault_backup import __main__ as main_module
from vault_backup import backup
from vault_backup.backup import BackupResult, get_head, get_unpushed_commits, run_backup
from vault_backup.config import Config
from vault_backup.health import HealthState
from vault_backup.push_retry import PushRetrier


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(repo: Path, name: str, content: str) -> None:
    (repo / name).write_text(content)
    git(repo, "add", name)
    git(repo, "commit", "-m", f"add {name}")


@pytest.fixture(autouse=True)
def isolated_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the developer's git config out, and initialize_git's writes in."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(tmp_path / "gitconfig-system"))
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@localhost")


@pytest.fixture()
def remote(tmp_path: Path) -> Path:
    path = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(path))
    return path


@pytest.fixture()
def config(default_config: Config, tmp_vault: Path, remote: Path) -> Config:
    """Vault with one pushed commit."""
    git(tmp_vault, "init", "-b", "main")
    git(tmp_vault, "remote", "add", "origin", str(remote))
    commit(tmp_vault, "note.md", "one\n")
    git(tmp_vault, "push", "origin", "HEAD")
    return replace(default_config, git_remote_url=str(remote))


@pytest.fixture()
def other_writer(tmp_path: Path, config: Config, remote: Path) -> Path:
    path = tmp_path / "other"
    git(tmp_path, "clone", str(remote), str(path))
    return path


@pytest.fixture()
def retrier(config: Config, tmp_state_dir: Path) -> PushRetrier:
    return PushRetrier(config, tmp_state_dir, MagicMock())


def take_offline(remote: Path) -> Path:
    return remote.rename(remote.with_name("offline.git"))


class TestUnpushedCommits:
    def test_none_when_all_pushed(self, config: Config, tmp_vault: Path) -> None:
        assert get_unpushed_commits(tmp_vault).count == 0

    def test_counts_and_dates_oldest(
        self, config: Config, tmp_vault: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name, stamp in (("a.md", 1700000000), ("b.md", 1700005000)):
            monkeypatch.setenv("GIT_AUTHOR_DATE", f"{stamp} +0000")
            commit(tmp_vault, name, "x")
        unpushed = get_unpushed_commits(tmp_vault)
        assert unpushed.count == 2
        assert unpushed.oldest_timestamp == 1700000000

    def test_never_pushed_counts_everything(self, tmp_vault: Path) -> None:
        git(tmp_vault, "init")
        commit(tmp_vault, "a.md", "x")
        assert get_unpushed_commits(tmp_vault).count == 1

    def test_unknown_without_commits_or_vault(self, tmp_vault: Path) -> None:
        git(tmp_vault, "init")
        assert get_unpushed_commits(tmp_vault) is None
        assert get_unpushed_commits(tmp_vault / "missing") is None


class TestPushStatus:
    def test_disabled_without_remote_url(self, default_config: Config) -> None:
        status = HealthState(config=default_config).to_status_dict()
        assert status["push"] == "disabled"
        assert status["unpushed_commits"] is None

    def test_ok_when_pushed(self, config: Config) -> None:
        status = HealthState(config=config).to_status_dict()
        assert status["push"] == "ok"
        assert status["unpushed_commits"] == 0
        assert status["oldest_unpushed_commit_at"] is None
        assert status["seconds_since_oldest_unpushed_commit"] is None

    def test_pending_with_age(
        self, config: Config, tmp_vault: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GIT_AUTHOR_DATE", f"{int(time.time()) - 3600} +0000")
        commit(tmp_vault, "a.md", "x")
        status = HealthState(config=config).to_status_dict()
        assert status["push"] == "pending"
        assert status["unpushed_commits"] == 1
        assert status["oldest_unpushed_commit_at"].endswith("Z")
        assert 3600 <= status["seconds_since_oldest_unpushed_commit"] < 3660

    def test_unknown_without_commits(self, config_with_remote: Config, tmp_vault: Path) -> None:
        git(tmp_vault, "init")
        assert HealthState(config=config_with_remote).to_status_dict()["push"] == "unknown"

    def test_pending_after_remote_url_changes(
        self, config: Config, tmp_path: Path, tmp_vault: Path
    ) -> None:
        """Commits pushed to the old remote are not on the new one."""
        new_config = replace(config, git_remote_url=str(tmp_path / "new.git"))
        main_module.initialize_git(new_config)
        assert git(tmp_vault, "remote", "get-url", "origin") == new_config.git_remote_url
        assert HealthState(config=new_config).to_status_dict()["push"] == "pending"


class TestPushFailureReporting:
    @pytest.mark.parametrize("restic_ok", [True, False])
    def test_run_backup_reports_failed_push(
        self,
        config: Config,
        remote: Path,
        tmp_vault: Path,
        tmp_state_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        restic_ok: bool,
    ) -> None:
        monkeypatch.setattr(backup, "restic_backup", lambda *_: restic_ok)
        monkeypatch.setattr(backup, "restic_prune", lambda *_: True)
        take_offline(remote)
        (tmp_vault / "note.md").write_text("two\n")
        result = run_backup(config, tmp_state_dir)
        assert result.commit_created is True
        assert result.success is restic_ok
        assert result.push_ok is False

    def test_failed_push_sends_warning_not_success(self) -> None:
        notifier = MagicMock()
        main_module._notify_result(
            notifier,
            BackupResult(success=True, commit_created=True, backup_created=True, push_ok=False),
        )
        notifier.warning.assert_called_once()
        notifier.success.assert_not_called()

    def test_failed_restic_and_push_sends_one_error_naming_both(self) -> None:
        notifier = MagicMock()
        main_module._notify_result(
            notifier,
            BackupResult(success=False, commit_created=True, push_ok=False, error="Restic"),
        )
        notifier.warning.assert_not_called()
        message = notifier.error.call_args[0][1]
        assert "restic backup failed" in message
        assert "could not be pushed" in message

    @pytest.mark.parametrize("push_ok", [True, None])
    def test_success_otherwise(self, push_ok: bool | None) -> None:
        notifier = MagicMock()
        main_module._notify_result(
            notifier, BackupResult(success=True, backup_created=True, push_ok=push_ok)
        )
        notifier.success.assert_called_once()
        notifier.warning.assert_not_called()

    def test_no_notification_without_changes(self) -> None:
        notifier = MagicMock()
        main_module._notify_result(notifier, BackupResult(success=True))
        assert notifier.mock_calls == []


class TestStartupWarning:
    @pytest.mark.parametrize("url", [None, "", "/remote.git"])
    def test_warns_once_when_remote_unset(
        self, default_config: Config, caplog: pytest.LogCaptureFixture, url: str | None
    ) -> None:
        main_module.initialize_git(replace(default_config, git_remote_url=url))
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert warnings == ([] if url else ["Git push disabled: GIT_REMOTE_URL not set"])


class TestPushRetrier:
    def test_pushes_leftover_commit_without_vault_change(
        self, retrier: PushRetrier, remote: Path, tmp_vault: Path, tmp_state_dir: Path
    ) -> None:
        commit(tmp_vault, "a.md", "x")
        offline = take_offline(remote)
        retrier.retry_once()
        assert not (tmp_state_dir / "last_push").exists()

        offline.rename(remote)
        retrier.retry_once()
        assert git(remote, "rev-parse", "main") == get_head(tmp_vault)
        assert (tmp_state_dir / "last_push").exists()

    def test_rebases_after_outage_when_remote_moved(
        self,
        retrier: PushRetrier,
        remote: Path,
        tmp_vault: Path,
        tmp_state_dir: Path,
        other_writer: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An attempt that failed on the network does not count as a conflict."""
        monkeypatch.setattr(backup, "restic_backup", lambda *_: True)
        commit(tmp_vault, "a.md", "x")
        commit(other_writer, "b.md", "y")
        git(other_writer, "push", "origin", "HEAD")
        offline = take_offline(remote)
        retrier.retry_once()
        offline.rename(remote)
        retrier.retry_once()
        assert git(remote, "rev-parse", "main") == get_head(tmp_vault)
        assert (tmp_vault / "b.md").exists()
        # The pulled-in file was not in the last snapshot
        assert (tmp_state_dir / "last_backup").exists()

    def test_refused_pull_is_not_remembered_as_conflict(
        self,
        retrier: PushRetrier,
        tmp_vault: Path,
        other_writer: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """git refuses to rebase a dirty tree; retry once the edit is undone."""
        monkeypatch.setattr(backup, "restic_backup", lambda *_: True)
        commit(tmp_vault, "a.md", "x")
        commit(other_writer, "b.md", "y")
        git(other_writer, "push", "origin", "HEAD")
        git(tmp_vault, "fetch", "origin")
        (tmp_vault / "note.md").write_text("being edited\n")
        retrier.retry_once()
        assert get_unpushed_commits(tmp_vault).count == 1
        git(tmp_vault, "checkout", "note.md")
        retrier.retry_once()
        assert get_unpushed_commits(tmp_vault).count == 0

    def test_does_not_repeat_a_conflicting_rebase(
        self,
        retrier: PushRetrier,
        tmp_vault: Path,
        other_writer: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        commit(tmp_vault, "note.md", "ours\n")
        commit(other_writer, "note.md", "theirs\n")
        git(other_writer, "push", "origin", "HEAD")
        pulls = []
        real = backup._pull_rebase
        monkeypatch.setattr(backup, "_pull_rebase", lambda *args: pulls.append(args) or real(*args))

        retrier.retry_once()
        retrier.retry_once()
        assert len(pulls) == 1
        assert (tmp_vault / "note.md").read_text() == "ours\n"

        commit(tmp_vault, "new.md", "x")
        retrier.retry_once()
        assert len(pulls) == 2

        # Resolved on the remote: no local change needed
        git(other_writer, "reset", "--hard", "HEAD~1")
        commit(other_writer, "other.md", "y")
        git(other_writer, "push", "--force", "origin", "HEAD")
        monkeypatch.setattr(backup, "restic_backup", lambda *_: True)
        retrier.retry_once()
        assert len(pulls) == 3
        assert get_unpushed_commits(tmp_vault).count == 0

    @pytest.mark.parametrize(("age", "warnings"), [(3600, 0), (90000, 1)])
    def test_reminds_daily_once_commit_is_a_day_old(
        self,
        retrier: PushRetrier,
        remote: Path,
        tmp_vault: Path,
        monkeypatch: pytest.MonkeyPatch,
        age: int,
        warnings: int,
    ) -> None:
        monkeypatch.setenv("GIT_AUTHOR_DATE", f"{int(time.time()) - age} +0000")
        commit(tmp_vault, "a.md", "x")
        take_offline(remote)
        retrier.retry_once()
        retrier.retry_once()
        assert retrier._notifier.warning.call_count == warnings
        if warnings:
            retrier._last_reminder -= 86400
            retrier.retry_once()
            assert retrier._notifier.warning.call_count == 2

    def test_stop_waits_for_running_retry(
        self, retrier: PushRetrier, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        started, finished = threading.Event(), threading.Event()

        def slow() -> None:
            started.set()
            time.sleep(0.2)
            finished.set()

        monkeypatch.setattr(retrier, "retry_once", slow)
        retrier.start()
        assert started.wait(5)
        retrier.stop()
        assert finished.is_set()

    def test_does_nothing_when_all_pushed(self, retrier: PushRetrier, tmp_state_dir: Path) -> None:
        retrier.retry_once()
        assert not (tmp_state_dir / "last_push").exists()

    def test_push_by_hand_clears_the_push_clock(
        self, retrier: PushRetrier, config: Config, tmp_vault: Path, tmp_state_dir: Path
    ) -> None:
        """/health/deep must not stay unhealthy for commits that were pushed."""
        commit(tmp_vault, "a.md", "x")
        (tmp_state_dir / "unpushed_since").write_text("1700000000")
        state = HealthState(config=config)
        assert state.to_deep_dict()["checks"]["push"] == "unhealthy"
        git(tmp_vault, "push", "origin", "HEAD")
        retrier.retry_once()
        assert state.to_deep_dict()["checks"]["push"] == "healthy"

    def test_unfinished_rebase_does_not_clear_the_push_clock(
        self, retrier: PushRetrier, tmp_vault: Path, tmp_state_dir: Path, other_writer: Path
    ) -> None:
        """Stopped on its first pick, HEAD is the remote's and nothing looks unpushed."""
        commit(tmp_vault, "note.md", "ours\n")
        commit(other_writer, "note.md", "theirs\n")
        git(other_writer, "push", "origin", "HEAD")
        subprocess.run(
            ["git", "pull", "--rebase", "origin", "main"], cwd=tmp_vault, capture_output=True
        )
        assert get_unpushed_commits(tmp_vault).count == 0
        (tmp_state_dir / "unpushed_since").write_text("1700000000")
        retrier.retry_once()
        assert (tmp_state_dir / "unpushed_since").read_text() == "1700000000"

    def test_skips_while_backup_holds_the_lock(self, retrier: PushRetrier, tmp_vault: Path) -> None:
        commit(tmp_vault, "a.md", "x")
        with backup.run_lock:
            retrier.retry_once()
            assert get_unpushed_commits(tmp_vault).count == 1
        retrier.retry_once()
        assert get_unpushed_commits(tmp_vault).count == 0

    def test_timer_pushes_and_survives_errors(
        self, config: Config, tmp_state_dir: Path, tmp_vault: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        commit(tmp_vault, "a.md", "x")
        retrier = PushRetrier(config, tmp_state_dir, MagicMock(), interval=0.01)
        real, calls, done = retrier.retry_once, [], threading.Event()

        def flaky() -> None:
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")
            real()
            done.set()

        monkeypatch.setattr(retrier, "retry_once", flaky)
        retrier.start()
        assert done.wait(10)
        retrier.stop()
        assert get_unpushed_commits(tmp_vault).count == 0

    @pytest.mark.parametrize("change", [{"git_remote_url": None}, {"dry_run": True}])
    def test_not_started_when_push_disabled(
        self, config: Config, tmp_state_dir: Path, change: dict, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        thread = MagicMock()
        monkeypatch.setattr("vault_backup.push_retry.threading.Thread", thread)
        PushRetrier(replace(config, **change), tmp_state_dir, MagicMock()).start()
        thread.assert_not_called()


class TestOperationInProgress:
    @pytest.fixture()
    def stopped_rebase(self, tmp_vault: Path, other_writer: Path) -> str:
        """An operator's rebase, stopped after one pick, with the fix not yet committed."""
        commit(tmp_vault, "first.md", "x")
        commit(tmp_vault, "note.md", "ours\n")
        commit(other_writer, "note.md", "theirs\n")
        git(other_writer, "push", "origin", "HEAD")
        subprocess.run(
            ["git", "pull", "--rebase", "origin", "main"], cwd=tmp_vault, capture_output=True
        )
        assert (tmp_vault / ".git" / "rebase-merge").exists()
        (tmp_vault / "note.md").write_text("resolved by hand\n")
        return git(tmp_vault, "rev-parse", "HEAD")

    def test_retry_leaves_it_alone(
        self, retrier: PushRetrier, tmp_vault: Path, stopped_rebase: str
    ) -> None:
        retrier.retry_once()
        assert (tmp_vault / "note.md").read_text() == "resolved by hand\n"
        assert (tmp_vault / ".git" / "rebase-merge").exists()
        assert get_head(tmp_vault) == stopped_rebase

    @pytest.mark.usefixtures("stopped_rebase")
    def test_pull_rebase_does_not_abort_it(self, tmp_vault: Path) -> None:
        """The backup's own push takes this path."""
        assert backup._pull_rebase(tmp_vault, "main") is False
        assert (tmp_vault / "note.md").read_text() == "resolved by hand\n"
        assert (tmp_vault / ".git" / "rebase-merge").exists()

    def test_rebase_started_during_the_fetch_is_not_aborted(
        self,
        config: Config,
        tmp_vault: Path,
        other_writer: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        commit(tmp_vault, "note.md", "ours\n")
        commit(other_writer, "note.md", "theirs\n")
        git(other_writer, "push", "origin", "HEAD")

        def operator_pulls_meanwhile(vault: Path) -> bool:
            subprocess.run(
                ["git", "pull", "--rebase", "origin", "main"], cwd=vault, capture_output=True
            )
            (vault / "note.md").write_text("resolved by hand\n")
            return True

        monkeypatch.setattr(backup, "git_fetch", operator_pulls_meanwhile)
        assert backup._pull_rebase(tmp_vault, "main") is False
        assert (tmp_vault / "note.md").read_text() == "resolved by hand\n"

    @pytest.mark.usefixtures("stopped_rebase")
    def test_retry_does_not_push(
        self, retrier: PushRetrier, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        push = MagicMock()
        monkeypatch.setattr("vault_backup.push_retry.git_push", push)
        retrier.retry_once()
        push.assert_not_called()

    @pytest.mark.usefixtures("stopped_rebase")
    def test_status_is_unknown(self, config: Config) -> None:
        assert HealthState(config=config).to_status_dict()["push"] == "unknown"


class TestNetworkTimeout:
    def test_hung_remote_fails_the_push(
        self, config: Config, tmp_vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "gitconfig").write_text('[protocol "ext"]\n\tallow = always\n')
        git(tmp_vault, "remote", "set-url", "origin", "ext::sleep 5")
        monkeypatch.setattr(backup, "_GIT_NETWORK_TIMEOUT_SECONDS", 0.3)
        start = time.monotonic()
        assert backup.git_fetch(tmp_vault) is False
        # A push that timed out gives up at once instead of waiting on a fetch too
        fetch = MagicMock()
        monkeypatch.setattr(backup, "git_fetch", fetch)
        assert backup.git_push(config, tmp_vault) is False
        fetch.assert_not_called()
        assert time.monotonic() - start < 4


class TestRemoteUrlRewrite:
    def test_insteadof_does_not_reset_tracking_refs(
        self, config: Config, tmp_vault: Path, tmp_path: Path
    ) -> None:
        git(tmp_vault, "config", f"url.{tmp_path}/.insteadOf", "alias:")
        aliased = replace(config, git_remote_url="alias:remote.git")
        git(tmp_vault, "remote", "set-url", "origin", "alias:remote.git")
        main_module.initialize_git(aliased)
        assert HealthState(config=aliased).to_status_dict()["push"] == "ok"

    def test_extra_push_url_is_kept(self, config: Config, tmp_vault: Path) -> None:
        git(tmp_vault, "remote", "set-url", "--add", "origin", "/second.git")
        main_module.initialize_git(config)
        urls = git(tmp_vault, "config", "--get-all", "remote.origin.url").splitlines()
        assert urls == [config.git_remote_url, "/second.git"]


class TestOwedSnapshot:
    @pytest.fixture()
    def restic(self, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
        mock = MagicMock(return_value=False)
        monkeypatch.setattr(backup, "restic_backup", mock)
        return mock

    @pytest.fixture()
    def diverged(self, tmp_vault: Path, other_writer: Path) -> None:
        commit(tmp_vault, "a.md", "x")
        commit(other_writer, "b.md", "y")
        git(other_writer, "push", "origin", "HEAD")

    @pytest.mark.usefixtures("diverged")
    def test_failure_alerts_and_is_retried_with_nothing_unpushed(
        self, retrier: PushRetrier, tmp_vault: Path, tmp_state_dir: Path, restic: MagicMock
    ) -> None:
        retrier.retry_once()
        assert get_unpushed_commits(tmp_vault).count == 0
        assert not (tmp_state_dir / "last_backup").exists()
        retrier._notifier.error.assert_called_once()

        retrier.retry_once()
        assert restic.call_count == 2
        retrier._notifier.error.assert_called_once()  # no repeat within a day
        retrier._last_snapshot_alert -= 86400
        retrier.retry_once()
        assert retrier._notifier.error.call_count == 2

        restic.return_value = True
        retrier.retry_once()
        retrier.retry_once()
        assert restic.call_count == 4  # settled, so the last tick did not run it
        assert (tmp_state_dir / "last_backup").exists()

    @pytest.mark.usefixtures("diverged")
    def test_recorded_before_the_push_after_a_rebase(
        self,
        retrier: PushRetrier,
        tmp_state_dir: Path,
        restic: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """That push can hang until the container restarts."""
        real, pushes = backup.run_cmd, []

        def killed_in_second_push(cmd: list[str], **kwargs: object) -> object:
            if cmd[:2] == ["git", "push"]:
                pushes.append(cmd)
                if len(pushes) == 2:
                    raise KeyboardInterrupt
            return real(cmd, **kwargs)

        monkeypatch.setattr(backup, "run_cmd", killed_in_second_push)
        with pytest.raises(KeyboardInterrupt):
            retrier.retry_once()
        restic.assert_not_called()
        assert backup.is_snapshot_owed(tmp_state_dir)

    @pytest.mark.usefixtures("diverged")
    @pytest.mark.parametrize("excluded_dirty", [False, True])
    def test_late_snapshot_stops_the_backup_clock(
        self,
        retrier: PushRetrier,
        config: Config,
        tmp_vault: Path,
        tmp_state_dir: Path,
        restic: MagicMock,
        excluded_dirty: bool,
    ) -> None:
        """/health/deep must recover once restic has the pulled-in files."""
        if excluded_dirty:
            (tmp_vault / ".claude").mkdir()
            (tmp_vault / ".claude" / "settings.json").write_text("{}")
        clock = tmp_state_dir / "unbacked_since"
        retrier.retry_once()
        clock.write_text("1700000000")
        run_backup(config, tmp_state_dir)  # the watcher's run: nothing to commit
        assert clock.read_text() == "1700000000"
        restic.return_value = True
        retrier.retry_once()
        assert clock.read_text() == "0"

    @pytest.mark.usefixtures("diverged")
    def test_late_snapshot_keeps_the_clock_for_uncommitted_changes(
        self, retrier: PushRetrier, tmp_vault: Path, tmp_state_dir: Path, restic: MagicMock
    ) -> None:
        clock = tmp_state_dir / "unbacked_since"
        retrier.retry_once()
        clock.write_text("1700000000")
        (tmp_vault / "note.md").write_text("not committed yet\n")
        restic.return_value = True
        retrier.retry_once()
        assert clock.read_text() == "1700000000"

    @pytest.mark.usefixtures("diverged")
    def test_survives_restart(
        self, retrier: PushRetrier, config: Config, tmp_state_dir: Path, restic: MagicMock
    ) -> None:
        retrier.retry_once()
        PushRetrier(config, tmp_state_dir, MagicMock()).retry_once()
        assert restic.call_count == 2


class TestRunWiring:
    def test_starts_retrier_and_backs_up_on_changes(
        self, config: Config, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        retrier, watcher = MagicMock(), MagicMock()
        monkeypatch.setattr(main_module.Config, "from_env", lambda: config)
        monkeypatch.setattr(main_module, "PushRetrier", retrier)
        monkeypatch.setattr(main_module, "VaultWatcher", watcher)
        for name in ("validate_environment", "check_restic", "HealthServer", "signal"):
            monkeypatch.setattr(main_module, name, MagicMock())

        main_module._run()
        retrier.return_value.start.assert_called_once()

        run_backup = MagicMock(return_value=BackupResult(success=True))
        monkeypatch.setattr(main_module, "run_backup", run_backup)
        on_changes = watcher.call_args.args[1]
        on_changes()
        run_backup.assert_called_once()
