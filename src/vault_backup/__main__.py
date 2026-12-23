"""Obsidian Vault Backup - Main entry point."""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

from pythonjsonlogger.json import JsonFormatter

from vault_backup import __version__
from vault_backup.backup import BackupResult, check_restic_repository, run_backup
from vault_backup.config import Config
from vault_backup.health import HealthServer
from vault_backup.notify import Notifier
from vault_backup.push_retry import PUSH_RETRY_SECONDS, PushRetrier, backup_turn
from vault_backup.state import read_timestamp
from vault_backup.ui import RestoreHandler
from vault_backup.watcher import VaultWatcher


def _configure_logging() -> None:
    """Configure structured JSON logging to stdout."""
    handler = logging.StreamHandler(sys.stdout)
    formatter = JsonFormatter(
        fmt="%(asctime)s %(levelname)s %(name)s %(message)s",
        rename_fields={
            "asctime": "timestamp",
            "levelname": "level",
            "name": "logger",
        },
        static_fields={"service": "vault-backup", "version": __version__},
        timestamp=True,
    )
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.INFO)

    # Quiet watchdog logging
    logging.getLogger("watchdog").setLevel(logging.WARNING)


_configure_logging()
log = logging.getLogger("vault_backup")


GITIGNORE_CONTENT = """\
# Obsidian workspace files (change frequently, not useful to track)
.obsidian/workspace.json
.obsidian/workspace-mobile.json
.obsidian/workspaces.json

# Trash
.trash/

# System files
.DS_Store
Thumbs.db

# Backup test files
.backup-write-test
"""


def validate_environment() -> None:
    """Validate required environment variables.

    Only RESTIC_REPOSITORY and RESTIC_PASSWORD are universally required.
    Backend-specific vars (Azure, S3, B2, etc.) are validated by restic itself.
    """
    required = [
        "RESTIC_REPOSITORY",
        "RESTIC_PASSWORD",
    ]

    missing = [var for var in required if not os.environ.get(var)]
    if missing:
        log.error("Missing required environment variables", extra={"missing": missing})
        sys.exit(1)

    repo = os.environ["RESTIC_REPOSITORY"]
    log.info("Environment validated", extra={"restic_repository": repo.split(":")[0] + ":***"})


def initialize_state_dir(state_dir: Path, *, has_remote: bool = False) -> None:
    """Create state directory and initialize state files."""
    state_dir.mkdir(parents=True, exist_ok=True)
    log.info("State directory initialized", extra={"state_dir": str(state_dir)})

    # Initialize state files with defaults
    defaults = {
        "last_commit": "0",
        "last_backup": "0",
        "last_change": "0",
        "last_watcher_event": "0",
        "last_push": "0",
        "pending_changes": "false",
        "snapshot_owed": "false",
    }

    for name, value in defaults.items():
        state_file = state_dir / name
        if not state_file.exists():
            state_file.write_text(value)

    # State written before these clocks existed may already hold a change that was
    # never backed up or pushed; carry it over rather than starting clean.
    unbacked_since = state_dir / "unbacked_since"
    if not unbacked_since.exists():
        last_change = read_timestamp(state_dir / "last_change") or 0
        last_backup = read_timestamp(state_dir / "last_backup") or 0
        unbacked_since.write_text(str(int(last_change)) if last_change > last_backup else "0")

    unpushed_since = state_dir / "unpushed_since"
    if not unpushed_since.exists():
        last_commit = read_timestamp(state_dir / "last_commit") or 0
        last_push = read_timestamp(state_dir / "last_push") or 0
        # Without a remote nothing was ever due to be pushed. last_commit used to be
        # written right after last_push, up to a second later, hence the margin.
        unpushed = has_remote and last_commit > last_push + 5
        unpushed_since.write_text(str(int(last_commit)) if unpushed else "0")


def validate_vault(vault_path: Path) -> None:
    """Validate vault directory exists and is writable."""
    if not vault_path.exists():
        log.error("Vault directory does not exist", extra={"vault_path": str(vault_path)})
        sys.exit(1)

    if not vault_path.is_dir():
        log.error("Vault path is not a directory", extra={"vault_path": str(vault_path)})
        sys.exit(1)

    # Check writable
    test_file = vault_path / ".backup-write-test"
    try:
        test_file.touch()
        test_file.unlink()
    except PermissionError:
        log.error(
            "Vault directory is not writable. Remove ':ro' from the volume mount",
            extra={"vault_path": str(vault_path)},
        )
        sys.exit(1)
    log.info("Vault validated", extra={"vault_path": str(vault_path)})


def initialize_git(config: Config) -> None:
    """Initialize git repository in vault if needed."""
    vault_path = Path(config.vault_path)

    # Mark directory as safe (required for Git 2.35.2+)
    # Uses --system to avoid polluting user's global git config (biz)
    # Falls back to --global if --system fails (no permissions outside container)
    sys_result = subprocess.run(
        ["git", "config", "--system", "--add", "safe.directory", str(vault_path)],
        capture_output=True,
    )
    if sys_result.returncode != 0:
        subprocess.run(
            ["git", "config", "--global", "--add", "safe.directory", str(vault_path)],
            check=True,
        )

    git_dir = vault_path / ".git"
    if not git_dir.exists():
        log.info("Initializing git repository in vault")
        subprocess.run(["git", "init"], cwd=vault_path, check=True)

        # Create .gitignore if it doesn't exist
        gitignore = vault_path / ".gitignore"
        if not gitignore.exists():
            log.info("Creating .gitignore")
            gitignore.write_text(GITIGNORE_CONTENT)

    # Configure git
    subprocess.run(
        ["git", "config", "user.name", config.git_user_name],
        cwd=vault_path,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.email", config.git_user_email],
        cwd=vault_path,
        check=True,
    )
    subprocess.run(["git", "config", "core.autocrlf", "input"], cwd=vault_path, check=True)
    subprocess.run(["git", "config", "core.safecrlf", "false"], cwd=vault_path, check=True)

    # Configure remote if specified
    if config.git_remote_url:
        _result = subprocess.run(
            # Not `git remote get-url`: that applies url.*.insteadOf rewrites
            ["git", "config", "--get", "remote.origin.url"],
            cwd=vault_path, capture_output=True, text=True,
        )
        if _result.returncode != 0:
            subprocess.run(
                ["git", "remote", "add", "origin", config.git_remote_url],
                cwd=vault_path, check=True,
            )
            log.info("Git remote added", extra={"remote_url": config.git_remote_url})
        elif _result.stdout.strip() != config.git_remote_url:
            # Remove and re-add instead of set-url: that drops the old remote's
            # tracking refs, which would make /status report commits as pushed
            # that the new remote has never seen.
            subprocess.run(["git", "remote", "remove", "origin"], cwd=vault_path, check=True)
            subprocess.run(
                ["git", "remote", "add", "origin", config.git_remote_url],
                cwd=vault_path, check=True,
            )
            log.info("Git remote updated", extra={"remote_url": config.git_remote_url})
        else:
            log.info("Git remote unchanged", extra={"remote_url": config.git_remote_url})
    else:
        log.warning("Git push disabled: GIT_REMOTE_URL not set")

    log.info(
        "Git configured: %s <%s>",
        config.git_user_name,
        config.git_user_email,
        extra={"remote_url": config.git_remote_url},
    )


def check_restic() -> None:
    """Check at startup that the restic repository can be read."""
    if check_restic_repository():
        log.info("Restic repository verified")


def main() -> None:
    """Main entry point."""
    try:
        _run()
    except SystemExit:
        raise
    except KeyboardInterrupt:
        pass
    except Exception:
        log.exception("Fatal error in vault backup sidecar")
        sys.exit(1)


def _init_sentry(config: Config) -> None:
    """Initialize Sentry error tracking if DSN is configured."""
    if not config.sentry_dsn:
        return

    import sentry_sdk

    sentry_sdk.init(
        dsn=config.sentry_dsn,
        release=f"vault-backup@{__version__}",
        environment=config.sentry_environment,
        traces_sample_rate=0,
    )
    log.info("Sentry initialized", extra={"environment": config.sentry_environment})


def _format_file_list(files: list[str], limit: int = 5) -> str:
    """Format a file list for notification display, truncating if needed."""
    if not files:
        return ""
    shown = files[:limit]
    lines = [f"  `{f}`" for f in shown]
    remaining = len(files) - limit
    if remaining > 0:
        lines.append(f"  *...and {remaining} more*")
    return "\n".join(lines)


def _format_success(result: BackupResult) -> str:
    """Build a rich success notification message."""
    parts: list[str] = []

    # Commit message (first line only, strip "vault: " prefix for brevity)
    msg = result.commit_message.split("\n")[0]
    if msg.startswith("vault: "):
        msg = msg[7:]
    if msg:
        parts.append(f"**{msg}**")

    # Stats line
    if result.changes_summary:
        parts.append(f"`{result.changes_summary}`")

    # File list
    if result.changed_files:
        parts.append(_format_file_list(result.changed_files))

    return "\n".join(parts) if parts else "Backup completed successfully."


_PUSH_FAILED_TEXT = (
    "The commit could not be pushed to the git remote. "
    f"Retrying every {PUSH_RETRY_SECONDS // 60} minutes, "
    "unless a rebase or merge is unfinished in the vault."
)


def _notify_result(notifier: Notifier, result: BackupResult) -> None:
    """Send the notification that matches a backup result, if any."""
    if not result.success:
        notifier.error("Vault Backup Failed", _format_failure(result))
    elif result.push_ok is False:
        notifier.warning(
            "Vault Backup Not Pushed",
            f"{_PUSH_FAILED_TEXT}\n{_format_success(result)}",
        )
    elif result.backup_created:
        notifier.success("Vault Backup Complete", _format_success(result))


def _format_failure(result: BackupResult) -> str:
    """Build a rich failure notification message."""
    parts: list[str] = []

    if result.error:
        parts.append(f"**{result.error}**")

    if result.commit_created and not result.backup_created:
        parts.append("Git commit succeeded but restic backup failed.")
        if result.push_ok is False:
            parts.append(_PUSH_FAILED_TEXT)
    elif not result.commit_created and result.changes_summary:
        parts.append(f"Failed to commit {result.file_count} changed file(s).")

    if result.changed_files:
        parts.append(_format_file_list(result.changed_files))

    parts.append("Check container logs for details.")
    return "\n".join(parts)


def _run() -> None:
    """Run the backup sidecar."""
    log.info("Starting Obsidian Vault Backup sidecar")

    # Validate environment
    validate_environment()

    # Load configuration
    config = Config.from_env()

    # Initialize Sentry early so it captures all subsequent errors
    _init_sentry(config)

    log.info(
        "Configuration loaded",
        extra={
            "vault_path": config.vault_path,
            "state_dir": config.state_dir,
            "debounce_seconds": config.debounce_seconds,
            "health_port": config.health_port,
            "dry_run": config.dry_run,
            "ai_commits": config.llm.enabled,
            "notifications": config.notify.enabled,
            "sentry": bool(config.sentry_dsn),
        },
    )

    if config.dry_run:
        log.warning("DRY RUN MODE - no actual commits or backups will be made")

    # Initialize
    state_dir = Path(config.state_dir)
    vault_path = Path(config.vault_path)

    initialize_state_dir(state_dir, has_remote=bool(config.git_remote_url))
    validate_vault(vault_path)
    initialize_git(config)
    check_restic()

    # Create notifier
    notifier = Notifier(config.notify)
    if notifier.providers:
        log.info(
            "Notifications enabled: %d provider(s), level=%s",
            len(notifier.providers),
            config.notify.level.value,
        )

    # Backup runs and push retries must not run git in the vault at the same time
    git_lock = threading.Lock()
    push_retrier = PushRetrier(config, state_dir, git_lock, notifier)

    # Backup callback for watcher
    def on_changes() -> None:
        """Called by watcher when changes are detected and debounce period elapses."""
        try:
            with backup_turn(git_lock):
                result = run_backup(config, state_dir)
            _notify_result(notifier, result)
        except Exception:
            log.exception("Unexpected error during backup")
            notifier.error(
                "Vault Backup Error",
                "An unexpected error occurred during backup.\n"
                "Check container logs for the full traceback.",
            )

    # Start health server with restore UI
    health_server = HealthServer(config, handler_class=RestoreHandler)
    health_server.start()

    # Start watcher
    watcher = VaultWatcher(config, on_changes)
    watcher.start()
    push_retrier.start()

    # Handle shutdown signals
    shutdown_event = False

    def shutdown_handler(signum: int, frame: object) -> None:
        nonlocal shutdown_event
        if shutdown_event:
            return
        shutdown_event = True

        sig_name = signal.Signals(signum).name
        log.info("Received %s, shutting down...", sig_name)
        push_retrier.stop()
        watcher.stop()
        health_server.stop()

    signal.signal(signal.SIGTERM, shutdown_handler)
    signal.signal(signal.SIGINT, shutdown_handler)

    log.info("Vault backup sidecar ready")

    debounce_min = config.debounce_seconds // 60
    debounce_label = f"{debounce_min}m" if debounce_min else f"{config.debounce_seconds}s"
    features = []
    if config.llm.enabled:
        features.append("AI commits")
    if config.sentry_dsn:
        features.append("Sentry")
    features_line = f" | {', '.join(features)}" if features else ""

    notifier.success(
        "Vault Backup Online",
        f"`v{__version__}`{features_line}\n"
        f"Watching `{config.vault_path}` (debounce: {debounce_label})",
    )

    # Wait for watcher (blocks until shutdown)
    watcher.wait()


if __name__ == "__main__":
    main()
