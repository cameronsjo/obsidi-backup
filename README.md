# obsidi-backup

[![Build and Push](https://github.com/cameronsjo/obsidi-backup/actions/workflows/build.yml/badge.svg)](https://github.com/cameronsjo/obsidi-backup/actions/workflows/build.yml)
[![License: PolyForm Noncommercial](https://img.shields.io/badge/License-PolyForm%20NC%201.0-blue.svg)](https://polyformproject.org/licenses/noncommercial/1.0.0)
[![Container Registry](https://img.shields.io/badge/ghcr.io-obsidi--backup-blue)](https://ghcr.io/cameronsjo/obsidi-backup)

A lightweight sidecar container that automatically backs up your Obsidian vault with git versioning and cloud storage via restic.

## Why?

Obsidian Sync is great, but it's not a backup. This container provides:

- **Git history** - Every change tracked, browse history, diff versions
- **Cloud backup** - Encrypted, deduplicated backups to Azure, S3, B2, or any restic backend
- **AI commit messages** - Optional Claude-powered summaries of what changed
- **Notifications** - Know when backups succeed or fail

## Features

- **File watching** - Real-time monitoring with configurable debounce
- **Git versioning** - Auto-commits with AI-generated or timestamp messages
- **Cloud backup** - Restic to Azure, S3, B2, SFTP, or local storage
- **Health endpoint** - HTTP `/health/deep` answers 503 when backups stop working
- **Configurable retention** - Customize daily, weekly, monthly snapshots
- **Notifications** - Discord, Slack, or generic webhooks
- **Dry run mode** - Test configuration without making changes
- **Multi-arch** - Runs on amd64 and arm64 (Raspberry Pi, Apple Silicon)

## Quick Start

```yaml
services:
  vault-backup:
    image: ghcr.io/cameronsjo/obsidi-backup:latest
    environment:
      TZ: America/Chicago
      # Storage backend (Azure example)
      AZURE_ACCOUNT_NAME: mystorageaccount
      AZURE_ACCOUNT_KEY: ${AZURE_ACCOUNT_KEY}
      RESTIC_REPOSITORY: azure:obsidian-backup:/vault
      RESTIC_PASSWORD: ${RESTIC_PASSWORD}
      # Optional: AI commit messages
      ANTHROPIC_API_KEY: ${ANTHROPIC_API_KEY}
      # Optional: Notifications
      DISCORD_WEBHOOK_URL: ${DISCORD_WEBHOOK_URL}
    volumes:
      - /path/to/your/vault:/vault
      - vault-backup-state:/app/state
    ports:
      - "8080:8080"

volumes:
  vault-backup-state:
```

After starting, initialize the restic repository:

```bash
docker exec vault-backup restic init
```

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                    Obsidian Vault Backup                    │
├─────────────────────────────────────────────────────────────┤
│                                                             │
│  ┌─────────┐    ┌──────────┐    ┌────────┐    ┌─────────┐  │
│  │ Watchdog│───▶│ Debounce │───▶│  Git   │───▶│ Restic  │  │
│  │ Monitor │    │ (5 min)  │    │ Commit │    │ Backup  │  │
│  └─────────┘    └──────────┘    └────────┘    └─────────┘  │
│       │                              │             │        │
│       │                              ▼             │        │
│       │                        ┌──────────┐       │        │
│       │                        │   LLM    │       │        │
│       │                        │ (Haiku)  │       │        │
│       │                        └──────────┘       │        │
│       │                                           ▼        │
│       │         ┌──────────┐              ┌───────────┐    │
│       └────────▶│  Health  │              │  Notify   │    │
│                 │  Server  │              │ (Discord) │    │
│                 └──────────┘              └───────────┘    │
│                      │                                      │
└──────────────────────┼──────────────────────────────────────┘
                       ▼
                  :8080/health/deep
```

**Flow:**

1. **Watchdog** monitors the vault for file changes
2. **Debounce** waits for 5 minutes of inactivity (configurable)
3. **Git commit** stages all changes, generates commit message (AI or timestamp)
4. **Restic backup** encrypts and uploads to cloud storage
5. **Prune** removes old snapshots per retention policy
6. **Notify** sends success/failure alerts

## Configuration

### Storage Backends

Restic supports many backends. Set `RESTIC_REPOSITORY` accordingly:

| Backend | Repository Format | Additional Env Vars |
|---------|-------------------|---------------------|
| Azure Blob | `azure:container:/path` | `AZURE_ACCOUNT_NAME`, `AZURE_ACCOUNT_KEY` |
| AWS S3 | `s3:s3.amazonaws.com/bucket` | `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` |
| Backblaze B2 | `b2:bucket:/path` | `B2_ACCOUNT_ID`, `B2_ACCOUNT_KEY` |
| SFTP | `sftp:user@host:/path` | SSH key or `RESTIC_PASSWORD` |
| Local | `/path/to/backup` | - |
| REST Server | `rest:http://host:8000/` | - |

See [restic documentation](https://restic.readthedocs.io/en/latest/030_preparing_a_new_repo.html) for all options.

### Environment Variables

#### Required

| Variable | Description |
|----------|-------------|
| `RESTIC_REPOSITORY` | Restic repository URL |
| `RESTIC_PASSWORD` | Restic encryption password |

Plus backend-specific variables (see table above).

#### Paths & Timing

| Variable | Default | Description |
|----------|---------|-------------|
| `VAULT_PATH` | `/vault` | Path to Obsidian vault |
| `STATE_DIR` | `/app/state` | Where backup state is kept between restarts. Mount a volume here |
| `DEBOUNCE_SECONDS` | `300` | Wait time after last change (5 min) |
| `HEALTH_PORT` | `8080` | Health endpoint port |

#### Git

| Variable | Default | Description |
|----------|---------|-------------|
| `GIT_USER_NAME` | `Obsidian Backup` | Commit author name |
| `GIT_USER_EMAIL` | `backup@local` | Commit author email |
| `GIT_REMOTE_URL` | - | Git remote to push commits to. Pushing is disabled when unset |
| `EXCLUDED_PATHS` | `.claude` | Comma-separated paths, relative to the vault, that are never committed to git. Set it to an empty value to exclude nothing. Restic still backs these paths up |

When `GIT_REMOTE_URL` is set, each backup pushes its commit to `origin`. A failed push doesn't stop the restic backup. It sends a warning notification, and the push is retried at startup and every 15 minutes until the remote has every commit. If commits stay unpushed for a day, a warning repeats daily.

The sidecar never aborts a rebase or merge that is already in progress in the vault, including a rebase left behind if the container was killed partway. Pushes stay off until it is finished, but backups keep committing whatever is in the vault, conflict markers included. To finish a rebase, in the vault:

1. Fix any conflict markers in your notes.
2. Run `git add` on each note you fixed or changed. Don't use `git add -A`, which would also commit your `EXCLUDED_PATHS` (`.claude` by default).
3. Run `git rebase --continue`, and repeat from step 1 if it stops again.

If git still says "You must edit all merge conflicts", a tracked file in an excluded path has probably changed. Set it aside with `git stash push -- .claude` and continue. Once the rebase has finished, run `git status -- .claude`. If it lists a modified or deleted file, that file has changed since the stash: keep a copy of the current version, because the next command replaces it. Then bring back only that path:

```bash
git restore --source='stash@{0}' -- .claude && git stash drop
```

Don't use `git stash pop`: the stash also holds the notes you had added, and can put conflict markers back into them.

> **Warning:** Don't run `git rebase --abort` here. It removes every note and edit committed since the rebase stopped from the vault. If you have to abort, save those commits first with `git branch rebase-backup`.

When `GIT_REMOTE_URL` is unset, the sidecar logs a warning at startup and `/status` reports `"push": "disabled"`.

#### AI Commit Messages

Uses Claude Haiku 4.5 to generate meaningful commit messages from changed filenames.

| Variable | Default | Description |
|----------|---------|-------------|
| `ANTHROPIC_API_KEY` | - | Anthropic API key |
| `ANTHROPIC_MODEL` | `claude-haiku-4-5-20251001` | Model to use |
| `ANTHROPIC_API_URL` | `https://api.anthropic.com/v1/messages` | Messages API endpoint. Change it to go through a proxy or gateway |

Or use any OpenAI-compatible API, which takes precedence when `LLM_API_URL` is set:

| Variable | Default | Description |
|----------|---------|-------------|
| `LLM_API_URL` | - | API endpoint URL |
| `LLM_API_KEY` | - | API key |
| `LLM_MODEL` | `anthropic/claude-haiku-4.5` | Model identifier |

#### Untitled Note Renamer

Renames notes that still have Obsidian's default `Untitled` name, using a title the LLM generates from the note's text. It is off by default, and needs one of the AI providers above. The start of the note's text is sent to that provider. `DRY_RUN` does not stop it: notes are still renamed.

| Variable | Default | Description |
|----------|---------|-------------|
| `RENAMER_ENABLED` | `false` | Turn the renamer on |
| `RENAMER_PATTERN` | `^Untitled(?: \d+)?\.md$` | Regular expression for the filenames to rename |
| `RENAMER_MIN_BODY_CHARS` | `200` | Leave a note alone until its text, without frontmatter, is this long |
| `RENAMER_EXCERPT_CHARS` | `1500` | Maximum characters of the note sent to the LLM |
| `RENAMER_MAX_TITLE_CHARS` | `120` | Maximum length of the new title |
| `RENAMER_MAX_PER_BATCH` | `10` | Maximum renames before each backup, counted separately for new and for edited notes |
| `RENAMER_SUPPRESS_TTL_SECONDS` | `30` | Seconds the renamer ignores further changes to a note it has just renamed |

#### Retention Policy

| Variable | Default | Description |
|----------|---------|-------------|
| `RETENTION_DAILY` | `7` | Daily snapshots to keep |
| `RETENTION_WEEKLY` | `4` | Weekly snapshots to keep |
| `RETENTION_MONTHLY` | `12` | Monthly snapshots to keep |

#### Notifications

| Variable | Default | Description |
|----------|---------|-------------|
| `NOTIFY_LEVEL` | `all` | `all`, `errors` (includes warnings), `success`, or `none` |
| `DISCORD_WEBHOOK_URL` | - | Discord webhook |
| `DISCORD_WEBHOOK_USERNAME` | - | Name to post under, instead of the webhook's own |
| `DISCORD_WEBHOOK_AVATAR_URL` | - | Avatar image URL, instead of the webhook's own |
| `SLACK_WEBHOOK_URL` | - | Slack incoming webhook |
| `WEBHOOK_URL` | - | Generic webhook (JSON POST) |

#### Hook Scripts

Runs your own executables on the notes that changed, just before each backup. Off until you set `HOOKS_DIR`.

| Variable | Default | Description |
|----------|---------|-------------|
| `HOOKS_DIR` | - | Directory of scripts to run. It must be outside the vault |
| `HOOKS_TIMEOUT_SECONDS` | `30` | Seconds each script may run before it is killed |

See [Hook Scripts](#hook-scripts-1) for how to write one.

#### Error Tracking

| Variable | Default | Description |
|----------|---------|-------------|
| `SENTRY_DSN` | - | Sentry DSN. Error tracking is off when unset |
| `SENTRY_ENVIRONMENT` | `production` | Environment name attached to Sentry events |

#### Feature Flags

| Variable | Default | Description |
|----------|---------|-------------|
| `DRY_RUN` | `false` | Test mode - no commits or backups |
| `PIPELINE_STALE_THRESHOLD_SECONDS` | `7200` | Seconds of watcher silence before `sync_pipeline_status` goes stale |

## Health Endpoints

### `/health` — liveness probe

```bash
curl http://localhost:8080/health
```

```json
{
  "status": "healthy",
  "uptime_seconds": 3600
}
```

Always answers `200` while the process is serving, **even when `status` is not `healthy`**. Use it as a Kubernetes liveness probe, where a failure restarts the process. Don't use it to find out whether backups work: use `/health/deep`.

### `/health/deep` — are backups working?

```bash
curl -i http://localhost:8080/health/deep
```

```json
{
  "status": "healthy",
  "checks": {
    "backup": "healthy",
    "push": "disabled"
  },
  "uptime_seconds": 3600
}
```

Answers `200` when every check is `healthy` or `disabled`, and `503` otherwise, so monitors that read only the status code see a failure. The container's built-in `HEALTHCHECK` uses it.

- `backup` — `unhealthy` when a change has waited more than 24 hours for a commit and restic snapshot. `unknown` when no backup is on record and the service has been up longer than `DEBOUNCE_SECONDS`. Files that git ignores aren't covered: changing one doesn't start a restic run, so it reaches a snapshot only with the next tracked change. A commit made in the vault by another writer counts as waiting until the next tracked change is backed up, even if restic already has its files, so this check can answer `503` with nothing missing.
- `push` — `unhealthy` when a commit has waited more than 24 hours to reach `GIT_REMOTE_URL`. `disabled` when no remote is set. A manual `git push` doesn't clear it; the next pushed commit does.

A new install reports `unknown` (`503`) from one debounce period after startup until its first backup completes. Keep `STATE_DIR` on a volume, or a recreated container does the same until the next vault change is backed up. In `DRY_RUN` mode, simulated backups count as backups.

It only knows about changes the watcher saw. A stopped sync client, edits made while the container was down, or a mount that sends no inotify events (such as NFS) leave it `healthy`. Watch `sync_pipeline_status` as well.

If something restarts unhealthy containers for you (Docker Swarm, autoheal), override the container's `HEALTHCHECK` to probe `/health`. A restart discards the pending debounce timer and can interrupt a long first backup, so repeated restarts can stop backups from ever running. Do the same if a proxy such as Traefik routes to `/ui` by container health, or the restore UI disappears when backups fail.

### `/status` — full pipeline signal

```bash
curl http://localhost:8080/status
```

```json
{
  "status": "healthy",
  "sync_pipeline_status": "healthy",
  "last_watcher_event_at": "2024-01-15T10:30:00Z",
  "last_change_detected_at": "2024-01-14T09:12:44Z",
  "last_commit_at": "2024-01-14T09:17:44Z",
  "last_push_at": "2024-01-14T09:17:46Z",
  "push": "ok",
  "unpushed_commits": 0,
  "oldest_unpushed_commit_at": null,
  "seconds_since_oldest_unpushed_commit": null,
  "last_restic_snapshot_at": "2024-01-14T09:17:51Z",
  "pipeline_stale_threshold_seconds": 7200,
  "seconds_since_watcher_event": 412,
  "pending_changes": false,
  "uptime_seconds": 3600,
  "upstream_heartbeat": null
}
```

`sync_pipeline_status` detects when the upstream sync process (e.g. obsidi-headless) has gone silent, even if no commit-worthy changes have arrived:

- `healthy` — something wrote to the vault within the threshold window. Reads and git's own files under `.git/` don't count.
- `stale` — no writes for longer than `PIPELINE_STALE_THRESHOLD_SECONDS` (default 2h). The upstream writer has likely stopped.
- `unknown` — no writes recorded yet

The key insight: even when the vault is content-quiet, `obsidi-headless`'s `ob sync --continuous` writes ephemeral metadata files (`.obsidian/workspace.json`, lockfiles) at sub-hour cadence. If watcher events stop arriving, the sync process has almost certainly crashed — not just "nothing to sync."

`push` reports whether local commits have reached the git remote:

- `ok` — the remote has every local commit, as of the last push or fetch
- `pending` — `unpushed_commits` commits are waiting; `oldest_unpushed_commit_at` and `seconds_since_oldest_unpushed_commit` give the age of the oldest
- `disabled` — `GIT_REMOTE_URL` is not set, so nothing is pushed
- `unknown` — git could not tell, for example before the first commit or while a rebase or merge is unfinished

`push` does not affect `status`. `pending` is normal for a moment after each commit, so alert on it only when it lasts.

### Gatus monitoring condition

```yaml
- name: obsidi-backup-pipeline
  url: http://obsidi-backup:8080/status
  interval: 5m
  conditions:
    - "[STATUS] == 200"
    - "[BODY].sync_pipeline_status == healthy"
    - "[BODY].push == ok"  # only if you set GIT_REMOTE_URL

- name: obsidi-backup-health
  url: http://obsidi-backup:8080/health/deep
  interval: 5m
  conditions:
    - "[STATUS] == 200"
```

**`status` values** in `/health` and `/status`, the same as the `backup` check above:

- `healthy` - Everything working normally
- `unhealthy` - A change has waited 24+ hours for a backup
- `unknown` - No backup on record after the first debounce period

## Notifications

### Discord

Create a webhook in Discord (Server Settings → Integrations → Webhooks):

```yaml
DISCORD_WEBHOOK_URL: https://discord.com/api/webhooks/123456/abcdef
```

### Slack

Create an Incoming Webhook in Slack:

```yaml
SLACK_WEBHOOK_URL: https://hooks.slack.com/services/T.../B.../...
```

### Generic Webhook

For Ntfy, Gotify, Home Assistant, n8n, or any HTTP endpoint:

```yaml
WEBHOOK_URL: https://your-service.com/webhook
```

Payload format:

```json
{
  "title": "Vault Backup Complete",
  "message": "Committed and backed up: 3 files changed",
  "status": "success",
  "timestamp": "2024-01-15T10:30:00Z"
}
```

`status` is `success`, `warning` (backed up, but the git push failed), or `error`.

## Hook Scripts

Mount a directory of scripts read-only and point `HOOKS_DIR` at it:

```yaml
environment:
  HOOKS_DIR: /hooks.d
volumes:
  - ./hooks.d:/hooks.d:ro
```

> **Warning:** Hook scripts run as the container's user, which is root by default. They can read every environment variable, including `RESTIC_PASSWORD` and your API keys, and change anything in the vault. Only let people you trust write to this directory. Scripts inside the vault, or symlinked from it, are refused, because any device that syncs the vault could plant one. A bind mount gets around that check, so don't mount a folder of your vault as `HOOKS_DIR`.

Every executable file directly in the directory runs, in order of file name. Files without the executable bit are skipped. Each script gets a JSON array of events on stdin:

```json
[{"type": "new_file", "path": "/vault/New.md", "renamed_from": "/vault/Old.md"}]
```

- `type` is `new_file`, `file_modified` or `file_deleted`. Scripts run once for each type that occurred, so up to three times per backup.
- `renamed_from` is the old path if the file was moved, otherwise `null`. A move also sends `file_deleted` for the old path.
- A file may have changed again or gone by the time your script runs.

If a script changes files, it must print their absolute paths to stdout as a JSON array. Otherwise it is run again for its own changes, after every backup. For a rename, print both the old and the new path. Print paths exactly as you received them, and keep `VAULT_PATH` absolute. Send any other output to stderr.

An edit you make to a file while a script is changing it is still backed up, but scripts don't see that file again until its next change. The same goes for a new file you create under a name that a script, or the Untitled-note renamer, has just moved away: a second `Untitled.md` made during a rename keeps its name until you edit it again.

This script adds a trailing newline to notes that lack one:

```python
#!/usr/bin/env python3
import json, pathlib, sys

changed = []
for event in json.load(sys.stdin):
    note = pathlib.Path(event["path"])
    if event["type"] == "file_deleted" or note.suffix != ".md" or not note.is_file():
        continue
    if not note.read_bytes().endswith(b"\n"):
        with note.open("ab") as f:
            f.write(b"\n")
        changed.append(event["path"])
print(json.dumps(changed))
```

A background process that keeps the script's stdout open counts as the script still running. A script that prints more than 10 MiB to stdout or stderr is killed. A script that fails, times out or is killed is logged as a warning, and the other scripts and the backup still go ahead. `DRY_RUN` does not stop scripts from running.

## Restore

List available snapshots:

```bash
docker exec vault-backup restic snapshots
```

Restore the latest snapshot:

```bash
docker exec vault-backup restic restore latest --target /restore
```

Restore a specific snapshot:

```bash
docker exec vault-backup restic restore abc123 --target /restore
```

Mount snapshots as a filesystem (for browsing):

```bash
docker exec -it vault-backup restic mount /mnt
```

## Troubleshooting

### "Restic repository not initialized"

Restic reported that the repository does not exist (exit code 10). Check `RESTIC_REPOSITORY` for typos first, because `restic init` creates a new, empty repository at whatever location it names. If this is the first start, run:

```bash
docker exec vault-backup restic init
```

### "Restic unreachable or failed"

The repository could not be read for some other reason, such as a network outage, a wrong password, or a lock. Don't run `restic init`. The log entry's `exit_code` and `stderr` fields show what restic reported.

### "Vault directory is not writable"

The container needs write access to create git commits. Remove `:ro` from your volume mount:

```yaml
volumes:
  - /path/to/vault:/vault  # Not /path/to/vault:/vault:ro
```

### No backups happening

1. Check if debounce period elapsed (default 5 minutes)
2. Check backup health: `curl http://localhost:8080/health/deep`
3. Check container logs: `docker logs vault-backup`

### AI commit messages not working

1. Verify `ANTHROPIC_API_KEY` is set correctly
2. Check logs for API errors
3. Fallback timestamp messages will be used if AI fails

### Notifications not sending

1. Verify webhook URL is correct
2. Check `NOTIFY_LEVEL` setting
3. Test webhook manually with curl

## Development

```bash
# Install dependencies
pip install -e ".[dev]"

# Run locally
VAULT_PATH=/path/to/vault python -m vault_backup

# Run tests
pytest

# Lint
ruff check src/
```

## License

[PolyForm Noncommercial 1.0.0](LICENSE). Commercial use requires a separate license — [get in touch](https://github.com/cameronsjo)
