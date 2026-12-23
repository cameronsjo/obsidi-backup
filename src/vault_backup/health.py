"""HTTP health server."""

from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any

from vault_backup.backup import get_unpushed_commits, is_git_operation_in_progress
from vault_backup.state import read_timestamp

if TYPE_CHECKING:
    from vault_backup.config import Config

log = logging.getLogger(__name__)

# A change or commit left waiting longer than this makes its check unhealthy
BACKUP_STALE_SECONDS = 86400

# Global reference to current health state (updated by main loop)
_health_state: HealthState | None = None
_health_state_lock = threading.Lock()


@dataclass
class HealthState:
    """Current health state of the backup service."""

    config: Config
    start_time: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        """Generate health status dictionary (legacy /health shape)."""
        state_dir = Path(self.config.state_dir)
        vault_path = Path(self.config.vault_path)
        now = time.time()

        # Read state files
        last_commit = self._read_timestamp(state_dir / "last_commit")
        last_backup = self._read_timestamp(state_dir / "last_backup")
        last_change = self._read_timestamp(state_dir / "last_change")
        pending_changes = self._read_bool(state_dir / "pending_changes")

        # Count commits since last backup
        commits_since_backup = 0
        if last_commit and last_backup and last_commit > last_backup:
            commits_since_backup = self._count_commits_since(vault_path, last_backup)

        # Check Obsidian sync state
        sync_state = self._read_sync_state(vault_path)

        return {
            "status": self._backup_status(now),
            "last_commit": self._timestamp_to_iso(last_commit),
            "last_backup": self._timestamp_to_iso(last_backup),
            "last_change": self._timestamp_to_iso(last_change),
            "pending_changes": pending_changes,
            "commits_since_backup": commits_since_backup,
            "sync_state": sync_state,
            "uptime_seconds": int(now - self.start_time),
        }

    def to_status_dict(self) -> dict[str, Any]:
        """Generate full pipeline status dictionary for /status endpoint."""
        state_dir = Path(self.config.state_dir)
        now = time.time()

        # Read all state files
        last_watcher_event = self._read_timestamp(state_dir / "last_watcher_event")
        last_change_detected = self._read_timestamp(state_dir / "last_change")
        last_commit = self._read_timestamp(state_dir / "last_commit")
        last_push = self._read_timestamp(state_dir / "last_push")
        last_restic_snapshot = self._read_timestamp(state_dir / "last_backup")
        pending_changes = self._read_bool(state_dir / "pending_changes")

        # Derive sync_pipeline_status
        threshold = self.config.pipeline_stale_threshold_seconds
        if last_watcher_event is None or last_watcher_event <= 0:
            sync_pipeline_status = "unknown"
            seconds_since_watcher_event = None
        else:
            seconds_since_watcher_event = int(now - last_watcher_event)
            if seconds_since_watcher_event >= threshold:
                sync_pipeline_status = "stale"
            else:
                sync_pipeline_status = "healthy"

        # Derive push state from git itself, so it survives restarts
        unpushed = None
        push = "disabled"
        if self.config.git_remote_url:
            push = "unknown"
            # Partway through a rebase, HEAD does not hold all local commits yet
            vault_path = Path(self.config.vault_path)
            if not is_git_operation_in_progress(vault_path):
                unpushed = get_unpushed_commits(vault_path)
            if unpushed is not None:
                push = "pending" if unpushed.count else "ok"
        oldest_unpushed = unpushed.oldest_timestamp if unpushed else None

        return {
            "status": self._backup_status(now),
            "sync_pipeline_status": sync_pipeline_status,
            "last_watcher_event_at": self._timestamp_to_iso(last_watcher_event),
            "last_change_detected_at": self._timestamp_to_iso(last_change_detected),
            "last_commit_at": self._timestamp_to_iso(last_commit),
            "last_push_at": self._timestamp_to_iso(last_push),
            "push": push,
            "unpushed_commits": unpushed.count if unpushed else None,
            "oldest_unpushed_commit_at": self._timestamp_to_iso(oldest_unpushed),
            "seconds_since_oldest_unpushed_commit": (
                int(now - oldest_unpushed) if oldest_unpushed is not None else None
            ),
            "last_restic_snapshot_at": self._timestamp_to_iso(last_restic_snapshot),
            "pipeline_stale_threshold_seconds": threshold,
            "seconds_since_watcher_event": seconds_since_watcher_event,
            "pending_changes": pending_changes,
            "uptime_seconds": int(now - self.start_time),
            "upstream_heartbeat": None,
        }

    def to_deep_dict(self) -> dict[str, Any]:
        """Generate the /health/deep payload: are backups actually working?

        ``status`` is ``healthy`` only when every check is healthy or disabled.
        """
        now = time.time()
        checks = {"backup": self._backup_status(now), "push": self._push_status(now)}
        failing = [value for value in checks.values() if value not in ("healthy", "disabled")]
        return {
            "status": "unhealthy" if "unhealthy" in failing else (failing or ["healthy"])[0],
            "checks": checks,
            "uptime_seconds": int(now - self.start_time),
        }

    def _backup_status(self, now: float) -> str:
        """Status of the commit and restic legs.

        A failed commit ends the run before restic, so one clock covers both.
        """
        state_dir = Path(self.config.state_dir)
        unbacked_since = self._read_timestamp(state_dir / "unbacked_since")
        if unbacked_since and now - unbacked_since > BACKUP_STALE_SECONDS:
            return "unhealthy"
        # No record of any backup: a fresh install, or a wiped or unmounted state
        # dir. Allow one debounce period, then stop claiming to be healthy.
        if (
            not self._read_timestamp(state_dir / "last_backup")
            and now - self.start_time > self.config.debounce_seconds
        ):
            return "unknown"
        return "healthy"

    def _push_status(self, now: float) -> str:
        """Status of the git push leg, ``disabled`` when no remote is configured."""
        if not self.config.git_remote_url:
            return "disabled"
        unpushed_since = self._read_timestamp(Path(self.config.state_dir) / "unpushed_since")
        if unpushed_since and now - unpushed_since > BACKUP_STALE_SECONDS:
            return "unhealthy"
        return "healthy"

    @staticmethod
    def _read_timestamp(path: Path) -> float | None:
        """Read timestamp from state file."""
        return read_timestamp(path)

    @staticmethod
    def _read_bool(path: Path) -> bool:
        """Read boolean from state file."""
        try:
            return path.read_text().strip().lower() in ("true", "1", "yes")
        except FileNotFoundError:
            return False

    @staticmethod
    def _timestamp_to_iso(ts: float | None) -> str | None:
        """Convert Unix timestamp to ISO format."""
        if ts is None or ts <= 0:
            return None
        return datetime.fromtimestamp(ts, tz=UTC).isoformat().replace("+00:00", "Z")

    @staticmethod
    def _count_commits_since(vault_path: Path, since_timestamp: float) -> int:
        """Count git commits since a timestamp."""
        try:
            result = subprocess.run(
                ["git", "rev-list", "--count", f"--since=@{int(since_timestamp)}", "HEAD"],
                cwd=vault_path,
                capture_output=True,
                text=True,
                check=True,
            )
            return int(result.stdout.strip())
        except (subprocess.CalledProcessError, ValueError):
            log.debug("Failed to count commits since timestamp", exc_info=True)
            return 0

    @staticmethod
    def _read_sync_state(vault_path: Path) -> dict | None:
        """Read Obsidian sync state if present."""
        sync_file = vault_path / ".obsidian" / "sync.json"
        try:
            return json.loads(sync_file.read_text())
        except FileNotFoundError:
            return None
        except json.JSONDecodeError:
            log.debug("Obsidian sync.json is malformed", extra={"path": str(sync_file)})
            return None


class HealthHandler(BaseHTTPRequestHandler):
    """HTTP request handler for health endpoint."""

    def log_message(self, format: str, *args: Any) -> None:
        """Override to use our logger."""
        log.debug("HTTP %s", format % args)

    def do_GET(self) -> None:
        """Handle GET requests."""
        if self.path in ("/health", "/health/"):
            self._send_health()
        elif self.path in ("/health/deep", "/health/deep/"):
            self._send_health_deep()
        elif self.path in ("/ready", "/ready/"):
            self._send_ready()
        elif self.path in ("/status", "/status/"):
            self._send_status()
        else:
            self._send_not_found()

    def _send_health(self) -> None:
        """Send liveness response: 200 while the process serves, whatever the body says."""
        with _health_state_lock:
            state = _health_state
        if state is None:
            self._send_error(500, "Health state not initialized")
            return

        data = state.to_dict()
        body = json.dumps(
            {
                "status": data["status"],
                "uptime_seconds": data["uptime_seconds"],
            },
            indent=2,
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_health_deep(self) -> None:
        """Send backup health: 200 only when backups are working, else 503."""
        with _health_state_lock:
            state = _health_state
        if state is None:
            self._send_error(503, "Health state not initialized")
            return

        data = state.to_deep_dict()
        body = json.dumps(data, indent=2).encode()
        self.send_response(200 if data["status"] == "healthy" else 503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_status(self) -> None:
        """Send full pipeline status response."""
        with _health_state_lock:
            state = _health_state
        if state is None:
            self._send_error(500, "Health state not initialized")
            return

        body = json.dumps(state.to_status_dict(), indent=2).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_ready(self) -> None:
        """Send readiness probe response. Ready once health state is initialized."""
        with _health_state_lock:
            state = _health_state
        if state is None:
            self._send_error(503, "Not ready")
            return

        body = json.dumps({"ready": True}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_not_found(self) -> None:
        """Send 404 response."""
        body = b'{"error": "Not Found"}'
        self.send_response(404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, code: int, message: str) -> None:
        """Send error response."""
        body = json.dumps({"error": message}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class HealthServer:
    """Health HTTP server running in a background thread."""

    def __init__(
        self,
        config: Config,
        handler_class: type[BaseHTTPRequestHandler] = HealthHandler,
    ) -> None:
        self.config = config
        self.handler_class = handler_class
        self.server: HTTPServer | None = None
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        """Start the health server in a background thread."""
        global _health_state
        with _health_state_lock:
            _health_state = HealthState(config=self.config)

        self.server = HTTPServer(("0.0.0.0", self.config.health_port), self.handler_class)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()
        log.info(
            "Health server started",
            extra={"bind": "0.0.0.0", "port": self.config.health_port},
        )

    def _serve(self) -> None:
        """Serve requests forever."""
        if self.server:
            self.server.serve_forever()

    def stop(self) -> None:
        """Stop the health server."""
        if self.server:
            self.server.shutdown()
            log.info("Health server stopped")
