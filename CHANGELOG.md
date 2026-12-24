# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `EXCLUDED_PATHS` config (default `.claude`) — paths the backup must never
  stage or commit, applied as `git add` pathspec exclusions (`-- :!path`).
  Symmetric protection for two-writer vaults: if `.claude/` (or any other
  client-owned dotfolder) disappears from the server's working tree, the
  deletion is no longer recorded into the backup commit stream.
- `/status` reports git push state: `push` (`ok`, `pending`, `disabled` or
  `unknown`), `unpushed_commits`, `oldest_unpushed_commit_at` and
  `seconds_since_oldest_unpushed_commit`.
- Warning-level notifications. They pass `NOTIFY_LEVEL=errors` and are held
  back by `success`; the generic webhook sends them as `"status": "warning"`.
- `/health/deep` endpoint: answers 503 when a change has waited over 24 hours
  for a commit and restic snapshot, when a commit has waited over 24 hours to be
  pushed, or when no backup is on record after one debounce period.
- `HOOKS_DIR`: runs your own scripts on changed notes before each backup. Off by
  default. Scripts get the events as JSON on stdin and print the paths they
  changed. `HOOKS_TIMEOUT_SECONDS` (default 30) limits each script. Scripts
  inside the vault are refused.

### Changed

- The container `HEALTHCHECK` now probes `/health/deep`, so a container whose
  backups are failing is marked unhealthy. `/health` stays a liveness probe that
  always answers 200. A new install is marked unhealthy from one debounce period
  after startup until its first backup completes. So is a container recreated
  without a volume for `STATE_DIR`, including on this upgrade, until the next
  vault change is backed up: mount one at `/app/state`. If Docker Swarm or
  autoheal restarts your unhealthy containers, or a proxy such as Traefik stops
  routing to them, override `HEALTHCHECK` to probe `/health`.

### Fixed

- Changes a hook made to the vault could be handed back to the hooks before the
  next backup, if they were seen while the hooks were still running.
- A failed `git push` was reported as a successful backup and tried again only
  after the next vault change. It now sends a warning notification and is
  retried at startup and every 15 minutes until the remote has every commit,
  with a daily warning once a commit has been unpushed for a day. If
  a retry pulls in remote changes, restic runs too, and a failure there sends
  an error and is retried (#18).
- A git push or fetch on a dead connection could hang forever and stop restic
  from running. Both now time out after 30 minutes and count as failed.
- A failed push could abort a rebase that was already in progress in the vault
  and discard its uncommitted conflict resolution. It is now left alone.
  Pushes stay off until it is finished with `git rebase --continue` in the
  vault, also when a killed run left it behind. Don't use `--abort`: it
  removes notes that backups committed since the rebase stopped.
- Every restic failure was logged as "Restic repository not initialized". That
  message is now kept for restic's exit code 10 (repository does not exist).
  Other failures log "Restic unreachable or failed", and both include the exit
  code and the first line of stderr (#17).
- An unset `GIT_REMOTE_URL` disabled pushing silently. It now logs a warning at
  startup and shows as `"push": "disabled"` in `/status` (#19).
- `sync_pipeline_status` stayed `healthy` with the sync client stopped whenever
  anything read the vault. Only writes now refresh `last_watcher_event`, and
  git's own files under `.git/` no longer count.
- `status` in `/health` and `/status` was `healthy` with no backup on record. It
  is now `unknown` once the service has been up longer than one debounce period.
- `status` turned `unhealthy` on the first edit after a quiet day, before the
  backup had a chance to run, and after touching a file git ignores. It now
  measures how long a change has been waiting.
- A backup run in which `git status` failed was treated as "no changes" and
  reported success. It now fails and sends the error notification.
- Backup runs no longer overlap when a change arrives during a long backup. The
  later run waits for the earlier one.
- Untitled renamer could hide a note: a generated title starting with `.`
  became a dotfile name, which Obsidian does not show. Leading dots are now
  stripped from titles, a title with nothing left keeps the `Untitled` name,
  and notes inside dot-folders are no longer renamed.
- `restic prune` never succeeded after a killed run: stale repository locks
  were never cleared. `restic unlock` (never `--remove-all`) now runs before
  `restic backup` and before forget/prune, and the lock holder is logged if
  prune still fails on a lock. Restic treats a lock as stale when the hostname
  matches and the PID is dead, or when any host's lock has not been refreshed
  for 30 minutes. After a container restart the hostname changes, so a killed
  run's lock clears only after 30 minutes.
- Watcher re-triggered a backup every debounce period: watchdog >= 5 emits
  read-only `opened` / `closed_no_write` events, and the backup run's own
  `git status` / `git add` reads produced them. These events no longer
  schedule a backup. Raised the
  `watchdog` floor to 5.
- Reap orphaned git subprocesses with tini as the container's PID 1, avoiding
  zombie accumulation during long-running backups.
- Server-side rebase loop when `.claude/` working tree drifts from origin
  (closes the gap behind the 2026-05-10 stuck-push incident: when Obsidian
  Sync didn't materialize `.claude/` on the server, `git add -A` recorded
  every tracked `.claude/` file as deleted, which then conflicted against
  Mac-side `.claude/` commits during rebase).

## [1.0.0] - 2026-01-25

### Added

- Complete rewrite in Python (from Bash)
- Configurable retention policy via `RETENTION_DAILY`, `RETENTION_WEEKLY`, `RETENTION_MONTHLY`
- Notification level filtering via `NOTIFY_LEVEL` (all, errors, success, none)
- Slack webhook notifications via `SLACK_WEBHOOK_URL`
- Generic webhook notifications via `WEBHOOK_URL` (for Ntfy, Gotify, etc.)
- Dry run mode via `DRY_RUN=true`
- Architecture diagram in README
- Troubleshooting guide in README
- Storage backend documentation (Azure, S3, B2, SFTP, etc.)
- CONTRIBUTING.md with development guide

### Changed

- Default AI model updated to Claude Haiku 4.5 (`claude-haiku-4-5-20251001`)
- File watching now uses Python watchdog instead of inotify-tools
- Health server now uses Python stdlib instead of busybox httpd
- Simplified Dockerfile with multi-stage build

### Removed

- Bash scripts (entrypoint.sh, backup.sh, watcher.sh, health-server.sh)
- inotify-tools dependency
- jq dependency
- busybox-extras dependency

## [0.1.0] - 2026-01-25

### Added

- Initial release
- File watching with inotify and debounce
- Git auto-commits with optional AI messages (Claude 3.5 Haiku)
- Restic backup to Azure Blob Storage
- Health endpoint at `/health`
- Docker container with multi-arch support (amd64, arm64)
- GitHub Actions CI/CD with attestations
