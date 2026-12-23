"""Git and restic backup operations."""

from __future__ import annotations

import json
import logging
import re
import subprocess
import threading
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from vault_backup import __version__
from vault_backup.state import mark_since, read_timestamp

if TYPE_CHECKING:
    from vault_backup.config import Config

log = logging.getLogger(__name__)

_USER_AGENT = f"ObsidianBackup/{__version__}"

# Each debounce fires on its own thread, so one can come due during a long run
_run_lock = threading.Lock()


@dataclass
class BackupResult:
    """Result of a backup operation."""

    success: bool
    commit_created: bool = False
    backup_created: bool = False
    changes_summary: str = ""
    commit_message: str = ""
    file_count: int = 0
    changed_files: list[str] | None = None
    error: str | None = None


def run_cmd(
    cmd: list[str], *, cwd: Path | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    """Run a command and return result."""
    log.debug("Running command", extra={"command": " ".join(cmd)})
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=check)


def has_changes(vault_path: Path) -> bool:
    """Check if there are uncommitted changes in the vault.

    Raises CalledProcessError if git fails: a broken repository is not a clean one.
    """
    result = run_cmd(["git", "status", "--porcelain"], cwd=vault_path)
    changed = bool(result.stdout.strip())
    log.debug("Checked for changes", extra={"has_changes": changed})
    return changed


def get_changed_files(vault_path: Path) -> list[str]:
    """Get list of changed files (staged for commit)."""
    result = run_cmd(["git", "diff", "--cached", "--name-only"], cwd=vault_path, check=False)
    files = [f for f in result.stdout.strip().split("\n") if f]
    log.debug("Staged files", extra={"file_count": len(files)})
    return files


def get_changes_summary(vault_path: Path) -> str:
    """Get human-readable summary of changes."""
    result = run_cmd(["git", "diff", "--cached", "--stat"], cwd=vault_path, check=False)
    lines = result.stdout.strip().split("\n")
    return lines[-1] if lines else "files changed"


def generate_ai_commit_message(config: Config, changed_files: list[str], stats: str) -> str | None:
    """Generate commit message using LLM."""
    if not config.llm.enabled:
        return None

    prompt = f"""Summarize these Obsidian vault changes in one concise commit message line (max 60 chars). Be specific about what changed based on filenames. Use lowercase, no period at end.

Changed files:
{chr(10).join(changed_files)}

Stats: {stats}"""

    try:
        if config.llm.llm_api_url:
            return _call_openai_compatible(config, prompt)
        return _call_anthropic(config, prompt)
    except Exception:
        log.warning(
            "AI commit message generation failed, falling back to timestamp",
            exc_info=True,
        )
        return None


def _call_anthropic(config: Config, prompt: str) -> str | None:
    """Call Anthropic native API."""
    log.info(
        "Requesting AI commit message",
        extra={"provider": "anthropic", "model": config.llm.anthropic_model},
    )

    payload = {
        "model": config.llm.anthropic_model,
        "max_tokens": 100,
        "messages": [{"role": "user", "content": prompt}],
    }

    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        config.llm.anthropic_api_url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "User-Agent": _USER_AGENT,
            "x-api-key": config.llm.anthropic_api_key,
            "anthropic-version": "2023-06-01",
        },
        method="POST",
    )

    with urllib.request.urlopen(req, timeout=10) as resp:
        result = json.loads(resp.read().decode())
        content = result.get("content", [])
        if not content:
            log.warning("Anthropic response had empty content list")
            return None
        message = content[0].get("text")
        log.info("AI commit message generated", extra={"provider": "anthropic", "commit_message": message})
        return message


def _call_openai_compatible(config: Config, prompt: str) -> str | None:
    """Call OpenAI-compatible API."""
    log.info(
        "Requesting AI commit message",
        extra={
            "provider": "openai-compatible",
            "api_url": config.llm.llm_api_url,
            "model": config.llm.llm_model,
        },
    )

    payload = {
        "model": config.llm.llm_model,
        "max_tokens": 100,
        "messages": [{"role": "user", "content": prompt}],
    }

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "User-Agent": _USER_AGENT,
    }
    if config.llm.llm_api_key:
        headers["Authorization"] = f"Bearer {config.llm.llm_api_key}"

    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        config.llm.llm_api_url,
        data=data,
        headers=headers,
        method="POST",
    )

    with urllib.request.urlopen(req, timeout=10) as resp:
        result = json.loads(resp.read().decode())
        choices = result.get("choices", [])
        if not choices:
            log.warning("OpenAI response had empty choices list")
            return None
        message = choices[0].get("message", {}).get("content")
        log.info(
            "AI commit message generated",
            extra={"provider": "openai-compatible", "commit_message": message},
        )
        return message


def generate_title(config: Config, body_excerpt: str) -> str | None:
    """Generate a note title from a body excerpt using the configured LLM.

    The excerpt should already be frontmatter-stripped and bounded by the
    caller.  Returns ``None`` when LLM is disabled or on any transport error.
    """
    if not config.llm.enabled:
        return None

    prompt = (
        "Generate a short, descriptive title for the following note content. "
        "Return only the title — no quotes, no explanation, no punctuation at end. "
        "Max 10 words. Be specific about the subject matter.\n\n"
        f"Note content:\n{body_excerpt}"
    )

    try:
        if config.llm.llm_api_url:
            return _call_openai_compatible(config, prompt)
        return _call_anthropic(config, prompt)
    except Exception:
        log.warning("Title generation failed", exc_info=True)
        return None


_MAX_PUSH_ATTEMPTS = 3


def _get_current_branch(vault_path: Path) -> str | None:
    """Get the current branch name."""
    result = run_cmd(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=vault_path, check=False
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _pull_rebase(vault_path: Path, branch: str) -> bool:
    """Pull and rebase local commits on top of remote.

    On conflict, aborts the rebase to restore the pre-rebase state.
    Returns True if rebase succeeded.
    """
    log.info("Pulling remote changes with rebase", extra={"branch": branch})
    result = run_cmd(
        ["git", "pull", "--rebase", "origin", branch], cwd=vault_path, check=False
    )
    if result.returncode == 0:
        log.info("Pull rebase completed")
        return True

    log.warning(
        "Pull rebase failed, aborting rebase",
        extra={"stderr": result.stderr.strip()},
    )
    run_cmd(["git", "rebase", "--abort"], cwd=vault_path, check=False)
    return False


def git_push(config: Config, vault_path: Path) -> bool:
    """Push commits to configured remote with pull-rebase retry.

    When the remote is ahead (e.g. other writers pushed), this will
    pull-rebase local commits on top before retrying the push.
    Failure is non-fatal — restic backup still captures vault state.
    """
    if config.dry_run:
        log.info("[DRY RUN] Would push to remote", extra={"remote_url": config.git_remote_url})
        return True

    for attempt in range(1, _MAX_PUSH_ATTEMPTS + 1):
        log.info(
            "Pushing to remote",
            extra={"remote_url": config.git_remote_url, "attempt": attempt},
        )
        result = run_cmd(["git", "push", "origin", "HEAD"], cwd=vault_path, check=False)

        if result.returncode == 0:
            log.info("Push completed")
            return True

        log.warning(
            "Git push failed",
            extra={"stderr": result.stderr.strip(), "attempt": attempt},
        )

        if attempt < _MAX_PUSH_ATTEMPTS:
            branch = _get_current_branch(vault_path)
            if not branch:
                log.warning("Could not determine current branch, skipping pull-rebase")
                return False
            if not _pull_rebase(vault_path, branch):
                return False

    log.warning("Git push failed after all retries", extra={"max_attempts": _MAX_PUSH_ATTEMPTS})
    return False


def git_commit(
    config: Config, vault_path: Path, state_dir: Path | None = None
) -> tuple[bool, str, str, list[str]]:
    """Stage and commit all changes.

    Returns (success, summary, commit_message, changed_files).

    If state_dir is provided, writes ``last_commit`` after the commit and
    ``last_push`` after a successful push.
    """
    # Stage all changes, then unstage the configured exclusions. We do NOT
    # use `git add -A -- ':!<path>'` exclude pathspecs: under git >= 2.x
    # (observed on 2.52.0) that command exits 1 when an excluded path is also
    # matched by .gitignore, raising CalledProcessError and aborting the whole
    # backup (restic included). `git add -A` alone only emits an advisory
    # warning for ignored paths, and `git reset` reliably keeps the exclusions
    # out of the commit. This is the symmetric counterpart to client-side hooks
    # that prevent vault writes — neither writer can stomp on the other's
    # territory. See https://github.com/cameronsjo/obsidi-backup/issues/5.
    log.info("Staging changes", extra={"excluded_paths": list(config.excluded_paths)})
    run_cmd(["git", "add", "-A"], cwd=vault_path)
    if config.excluded_paths:
        # check=False: `git reset` exits 0 for paths with nothing staged, but
        # guard against any edge case rather than aborting an otherwise-good run.
        run_cmd(
            ["git", "reset", "-q", "--", *config.excluded_paths],
            cwd=vault_path,
            check=False,
        )

    changed_files = get_changed_files(vault_path)
    if not changed_files:
        log.info("No changes to commit after staging")
        return False, "", "", []

    stats = get_changes_summary(vault_path)
    log.info("Changes staged", extra={"file_count": len(changed_files), "stats": stats})

    # Generate commit message
    ai_message = generate_ai_commit_message(config, changed_files, stats)
    if ai_message:
        commit_msg = f"vault: {ai_message}"
    else:
        timestamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        commit_msg = f"vault: auto-backup {timestamp}\n\n{stats}"

    if config.dry_run:
        log.info("[DRY RUN] Would commit", extra={"commit_message": commit_msg})
        run_cmd(["git", "reset", "HEAD"], cwd=vault_path, check=False)
        return True, stats, commit_msg, changed_files

    # Commit
    result = run_cmd(["git", "commit", "-m", commit_msg], cwd=vault_path, check=False)
    if result.returncode != 0:
        log.error("Git commit failed", extra={"stderr": result.stderr.strip()})
        return False, stats, "", changed_files

    log.info("Commit created", extra={"commit_message": commit_msg.split("\n")[0]})

    # Recorded before the push: a run killed mid-push must still show a commit
    # that restic has not snapshotted
    if state_dir is not None:
        _write_state(state_dir / "last_commit", str(int(datetime.now(UTC).timestamp())))

    # Push to remote if configured (non-fatal)
    if config.git_remote_url:
        # Marked before the attempt so a run killed mid-push still counts as unpushed
        if state_dir is not None:
            _mark_state_since(state_dir / "unpushed_since")
        push_ok = git_push(config, vault_path)
        if push_ok and state_dir is not None:
            _write_state(state_dir / "last_push", str(int(datetime.now(UTC).timestamp())))
            _write_state(state_dir / "unpushed_since", "0")

    return True, stats, commit_msg, changed_files


def restic_backup(config: Config, vault_path: Path) -> bool:
    """Backup vault to restic repository."""
    # Check if repo is initialized
    result = run_cmd(["restic", "snapshots", "--quiet"], check=False)
    if result.returncode != 0:
        log.warning("Restic repository not initialized, skipping backup")
        return False

    if config.dry_run:
        log.info("[DRY RUN] Would run restic backup")
        return True

    _restic_unlock_stale()
    log.info("Starting restic backup", extra={"vault_path": str(vault_path)})
    result = run_cmd(
        [
            "restic",
            "backup",
            "--tag",
            "obsidian",
            "--tag",
            "auto-backup",
            "--exclude",
            ".git",
            "--verbose",
            str(vault_path),
        ],
        check=False,
    )

    if result.returncode != 0:
        log.error("Restic backup failed", extra={"stderr": result.stderr.strip()})
        return False

    # Parse snapshot ID from restic output
    snapshot_id = _parse_snapshot_id(result.stdout)
    log.info("Restic backup completed", extra={"snapshot_id": snapshot_id})
    return True


def _parse_snapshot_id(restic_output: str) -> str | None:
    """Extract snapshot ID from restic backup output.

    Restic output format: "snapshot ab12cd34 saved"
    The ID is the word immediately after "snapshot".
    """
    for line in restic_output.strip().split("\n"):
        if "snapshot" in line and "saved" in line:
            parts = line.split()
            try:
                idx = parts.index("snapshot")
                return parts[idx + 1]
            except (ValueError, IndexError):
                continue
    return None


def _write_state(path: Path, value: str) -> None:
    """Write a state file, logging errors instead of crashing."""
    try:
        path.write_text(value)
    except OSError:
        log.warning("Failed to write state file", extra={"path": str(path)}, exc_info=True)


def _mark_state_since(path: Path, timestamp: int | None = None) -> None:
    """Start the clock in a ``*_since`` state file, logging on failure."""
    try:
        mark_since(path, timestamp or int(datetime.now(UTC).timestamp()))
    except OSError:
        log.exception("Failed to write state file", extra={"path": str(path)})


def _clear_unbacked(state_dir: Path, run_started: int) -> None:
    """Record that every change made before this run is accounted for.

    A change that landed while the run was in progress may have been missed, so
    it keeps the clock running. The clear comes before the read: the watcher
    writes last_change first, so either it or this function restores the mark.
    """
    _write_state(state_dir / "unbacked_since", "0")
    last_change = read_timestamp(state_dir / "last_change") or 0
    if last_change >= run_started:
        _write_state(state_dir / "unbacked_since", str(int(last_change)))


def _get_head(vault_path: Path) -> str | None:
    """Get the current commit hash. None if there is no commit yet."""
    result = run_cmd(["git", "rev-parse", "--verify", "HEAD"], cwd=vault_path, check=False)
    return result.stdout.strip() if result.returncode == 0 else None


def _head_is_backed_up(vault_path: Path, state_dir: Path) -> bool:
    """Check whether the last restic snapshot covers the current commit.

    A clean tree can still hold a commit restic never saw: one whose backup
    failed, or one made in the vault by another writer.
    """
    try:
        backed_up_head = (state_dir / "last_backup_head").read_text().strip()
    except OSError:
        backed_up_head = ""
    if backed_up_head:
        return _get_head(vault_path) == backed_up_head
    # No hash recorded yet (state from an older version): compare our own times
    last_commit = read_timestamp(state_dir / "last_commit") or 0
    last_backup = read_timestamp(state_dir / "last_backup") or 0
    return last_commit <= last_backup


def _restic_unlock_stale() -> None:
    """Remove stale restic locks before a repository operation.

    ``restic unlock`` without ``--remove-all`` removes only locks restic
    considers stale: same hostname and the PID is not alive locally, or any
    host and the lock was not refreshed for 30 minutes. Caveats: after a
    container restart the hostname changes (container id), so a killed run's
    lock clears only after the 30 minute rule; and two containers sharing a
    hostname would look dead to each other's PID check, so pin distinct
    hostnames on a shared repo. Failure is non-fatal: the operation that
    follows reports any remaining lock.
    """
    log.info("Removing stale restic locks")
    result = run_cmd(["restic", "unlock"], check=False)
    if result.returncode != 0:
        log.warning("Restic unlock failed", extra={"stderr": result.stderr.strip()})
        return
    log.info("Restic unlock completed", extra={"output": result.stdout.strip()})


def _is_lock_error(stderr: str) -> bool:
    """Return True if restic stderr reports a repository lock conflict."""
    lowered = stderr.lower()
    return "already locked" in lowered or "unable to create lock" in lowered


_LOCK_HOLDER_RE = re.compile(r"already locked (?:exclusively )?by (.+)")


def _parse_lock_holder(stderr: str) -> str | None:
    """Extract the lock holder (text after 'already locked [exclusively] by')."""
    match = _LOCK_HOLDER_RE.search(stderr)
    if match is None:
        return None
    holder = match.group(1).strip()
    return holder or None


def restic_prune(config: Config) -> bool:
    """Prune old backups according to retention policy."""
    if config.dry_run:
        log.info("[DRY RUN] Would prune backups", extra={"retention": str(config.retention)})
        return True

    log.info(
        "Pruning old backups",
        extra={
            "keep_daily": config.retention.daily,
            "keep_weekly": config.retention.weekly,
            "keep_monthly": config.retention.monthly,
        },
    )
    _restic_unlock_stale()
    result = run_cmd(
        [
            "restic",
            "forget",
            "--tag",
            "obsidian",
            f"--keep-daily={config.retention.daily}",
            f"--keep-weekly={config.retention.weekly}",
            f"--keep-monthly={config.retention.monthly}",
            "--prune",
            "--quiet",
        ],
        check=False,
    )

    if result.returncode != 0:
        stderr = result.stderr.strip()
        extra: dict[str, object] = {"stderr": stderr}
        if _is_lock_error(stderr):
            extra["lock_holder"] = _parse_lock_holder(stderr)
            log.warning("Restic prune failed: repository is locked", extra=extra)
        else:
            log.warning("Restic prune failed", extra=extra)
        return False

    log.info("Prune completed")
    return True


def run_backup(config: Config, state_dir: Path) -> BackupResult:
    """Run full backup: git commit + restic backup + prune.

    Runs one at a time. An overlapping call waits, so state files are always
    written by the newest run last.
    """
    with _run_lock:
        return _run_backup(config, state_dir)


def _run_backup(config: Config, state_dir: Path) -> BackupResult:
    """Run full backup. The caller holds ``_run_lock``."""
    vault_path = Path(config.vault_path)
    run_started = int(datetime.now(UTC).timestamp())
    log.info("Starting backup run", extra={"vault_path": str(vault_path)})

    # A run means a change is waiting. The watcher marks only the start of a
    # batch, so an earlier run may have cleared the clock before a later write in
    # the same batch. Mark it again here in case this run fails.
    _mark_state_since(state_dir / "unbacked_since", run_started)

    if not has_changes(vault_path):
        log.info("No changes to backup")
        if _head_is_backed_up(vault_path, state_dir):
            _clear_unbacked(state_dir, run_started)
        return BackupResult(success=True)

    # Git commit (state_dir passed so last_push is written on successful push)
    commit_success, changes_summary, commit_msg, changed_files = git_commit(
        config, vault_path, state_dir=state_dir
    )
    if not commit_success and changes_summary:
        return BackupResult(
            success=False,
            commit_created=False,
            changes_summary=changes_summary,
            file_count=len(changed_files),
            changed_files=changed_files,
            error="Git commit failed",
        )

    if commit_success:
        # Update state
        _write_state(state_dir / "last_commit", str(int(datetime.now(UTC).timestamp())))

    # Restic backup. HEAD is read first: a commit landing during the backup may
    # not be in the snapshot.
    head = _get_head(vault_path)
    if not restic_backup(config, vault_path):
        return BackupResult(
            success=False,
            commit_created=commit_success,
            backup_created=False,
            changes_summary=changes_summary,
            commit_message=commit_msg,
            file_count=len(changed_files),
            changed_files=changed_files,
            error="Restic backup failed",
        )

    # Update state
    _write_state(state_dir / "last_backup", str(int(datetime.now(UTC).timestamp())))
    _write_state(state_dir / "last_backup_head", head or "")
    _clear_unbacked(state_dir, run_started)

    # Prune (non-fatal if it fails)
    restic_prune(config)

    log.info(
        "Backup run completed",
        extra={
            "commit_created": commit_success,
            "changes_summary": changes_summary,
        },
    )
    return BackupResult(
        success=True,
        commit_created=commit_success,
        backup_created=True,
        changes_summary=changes_summary,
        commit_message=commit_msg,
        file_count=len(changed_files),
        changed_files=changed_files,
    )
