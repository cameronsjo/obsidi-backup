"""Timed retry of git pushes that failed during a backup run."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from vault_backup.backup import (
    UnpushedCommits,
    backup_restic_and_record,
    clear_unpushed,
    get_head,
    get_remote_head,
    get_unpushed_commits,
    git_fetch,
    git_push,
    is_git_operation_in_progress,
    is_snapshot_owed,
    mark_snapshot_owed,
)

if TYPE_CHECKING:
    from vault_backup.config import Config
    from vault_backup.notify import Notifier

log = logging.getLogger(__name__)

PUSH_RETRY_SECONDS = 900
_BACKUP_LOCK_WAIT_SECONDS = 600
# Remind once a day while the oldest unpushed commit is older than a day
_REMINDER_SECONDS = 86400
# Shorter than the 10 seconds Docker allows between SIGTERM and SIGKILL
_STOP_WAIT_SECONDS = 5


@contextmanager
def backup_turn(lock: threading.Lock, wait: float = _BACKUP_LOCK_WAIT_SECONDS) -> Iterator[None]:
    """Hold *lock* for a backup run, but never let it block the backup for good.

    A push retry on a dead connection holds the lock until git times out. After *wait* seconds the backup goes ahead without it.
    """
    acquired = lock.acquire(timeout=wait)
    if not acquired:
        log.warning("Git lock still held, running backup without it", extra={"waited": wait})
    try:
        yield
    finally:
        if acquired:
            lock.release()


class PushRetrier:
    """Pushes leftover commits on a timer, independent of vault changes."""

    def __init__(
        self,
        config: Config,
        state_dir: Path,
        lock: threading.Lock,
        notifier: Notifier,
        interval: float = PUSH_RETRY_SECONDS,
    ) -> None:
        self.config = config
        self.vault_path = Path(config.vault_path)
        self.state_dir = state_dir
        self.interval = interval
        self._lock = lock
        self._stop = threading.Event()
        self._notifier = notifier
        self._thread: threading.Thread | None = None
        # (local HEAD, remote HEAD) of the last rebase that conflicted
        self._conflict: tuple[str | None, str | None] | None = None
        self._last_reminder: float | None = None
        self._last_snapshot_alert: float | None = None

    def start(self) -> None:
        """Start the retry thread. Does nothing when pushing is disabled."""
        if not self.config.git_remote_url or self.config.dry_run:
            return
        self._thread = threading.Thread(target=self._loop, name="push-retry", daemon=True)
        self._thread.start()
        log.info("Push retry started", extra={"interval_seconds": self.interval})

    def stop(self) -> None:
        """Stop retrying, giving a running rebase a moment to finish."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=_STOP_WAIT_SECONDS)

    def _loop(self) -> None:
        # The first attempt is immediate: it picks up commits left by an earlier run
        while not self._stop.is_set():
            try:
                self.retry_once()
            except Exception:
                log.exception("Push retry failed unexpectedly")
            self._stop.wait(self.interval)

    def retry_once(self) -> None:
        """Push commits missing from the remote, then run restic if it is owed."""
        if not self._lock.acquire(blocking=False):
            log.info("Backup in progress, skipping push retry")
            return
        try:
            stuck = self._push_leftovers()
            snapshot_failed = is_snapshot_owed(self.state_dir) and not backup_restic_and_record(
                self.config, self.vault_path, self.state_dir
            )
        finally:
            self._lock.release()
        if stuck is not None:
            self._remind(stuck)
        if snapshot_failed:
            self._alert_snapshot_failed()
        else:
            self._last_snapshot_alert = None

    def _push_leftovers(self) -> UnpushedCommits | None:
        """Push unpushed commits. Returns them if the push failed."""
        unpushed = get_unpushed_commits(self.vault_path)
        if unpushed is None:
            return None
        # Checked first: partway through a rebase, the count can be 0 too early
        if is_git_operation_in_progress(self.vault_path):
            log.warning("A rebase or merge is in progress in the vault, skipping push retry")
            return unpushed
        if unpushed.count == 0:
            # Someone may have pushed by hand, which leaves the push clock running
            clear_unpushed(self.state_dir)
            return None
        log.info("Retrying push", extra={"unpushed_commits": unpushed.count})
        head = get_head(self.vault_path)

        def note_pulled_changes() -> None:
            # The rebase brought in remote changes. The watcher's own run will
            # find nothing to commit and skip restic, so a snapshot is owed.
            # Recorded before the next push, which could hang until a restart.
            if get_head(self.vault_path) != head:
                log.info("Remote changes pulled in, restic backup needed")
                mark_snapshot_owed(self.state_dir)

        pushed = git_push(
            self.config,
            self.vault_path,
            self.state_dir,
            rebase=self._may_rebase(),
            on_conflict=self._remember_conflict,
            on_pulled=note_pulled_changes,
        )
        return None if pushed else unpushed

    def _alert_snapshot_failed(self) -> None:
        """Send an error for a failed owed snapshot, at most once a day."""
        now = time.time()
        if (
            self._last_snapshot_alert is not None
            and now - self._last_snapshot_alert < _REMINDER_SECONDS
        ):
            return
        self._last_snapshot_alert = now
        self._notifier.error(
            "Vault Backup Failed",
            "**Restic backup failed**\n"
            "Changes pulled from the git remote are not in restic yet. "
            f"Retrying every {PUSH_RETRY_SECONDS // 60} minutes.\n"
            "Check container logs for details.",
        )

    def _may_rebase(self) -> bool:
        """Return False if rebasing would only repeat the last conflict.

        A conflicting rebase rewrites vault files and then restores them. Doing
        that every interval would churn a live vault, so after a conflict wait
        until either side has a new commit.
        """
        if self._conflict is None:
            return True
        git_fetch(self.vault_path)
        return self._heads() != self._conflict

    def _remember_conflict(self) -> None:
        self._conflict = self._heads()

    def _heads(self) -> tuple[str | None, str | None]:
        return get_head(self.vault_path), get_remote_head(self.vault_path)

    def _remind(self, unpushed: UnpushedCommits) -> None:
        """Send a daily warning for commits that have been unpushed for a day.

        The warning sent with the backup can be lost, because an outage that
        breaks the push usually breaks the webhook too.
        """
        now = time.time()
        if unpushed.oldest_timestamp is None or now - unpushed.oldest_timestamp < _REMINDER_SECONDS:
            return
        if self._last_reminder is not None and now - self._last_reminder < _REMINDER_SECONDS:
            return
        self._last_reminder = now
        hours = int((now - unpushed.oldest_timestamp) // 3600)
        self._notifier.warning(
            "Vault Commits Still Not Pushed",
            f"{unpushed.count} commit(s) are missing from the git remote, "
            f"the oldest for {hours} hours. Check container logs for details.",
        )
