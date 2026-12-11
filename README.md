# Sippy ocm-fvt daily report

Pull today's **UTC** Sippy runs for Rosa stage `ocm-fvt` Prow jobs, write a markdown
table locally, and publish a **secret GitHub gist**. Slack posting is optional and
off by default.

## Sample gist (this PR)

Fresh run on **2026-12-11 UTC** with no `--ocp-version` (all `ocm-fvt` jobs, exclude
`never-stable`): **32 runs** → secret gist:

**https://gist.github.com/l-urbini/1605a3eeea1f7ba9be0622190fb21205**

Each scheduled/manual run creates a **new** gist; the URL is printed to stdout and
`/tmp/sippy-ocm-fvt-report.log`.

## What it queries

| Field | Value |
|---|---|
| Sippy release | `rosa-stage` |
| Job name | contains `ocm-fvt` |
| Optional pin | `--ocp-version` / `-v` also requires job name contains `ocp423`, `ocp51`, or `ocp5` |
| Excluded variant | `never-stable` |
| Window | current UTC calendar day (`00:00Z` → run time) |

Per run: job name, overall result, FVT pass/fail counts, failed case names (from
junit when available), infra/known-failure flags, Prow log URL. Timestamps are UTC
with seconds + milliseconds (ms from the Prow build id so concurrent jobs stay unique).

## Prerequisites

- Python 3.11+ (stdlib only — no pip deps)
- [`gh`](https://cli.github.com/) authenticated for gist create: `gh auth status`
- Network access to `https://sippy.dptools.openshift.org`
- Optional later: `SLACK_WEBHOOK_URL` when enabling `--slack`

```bash
git clone https://github.com/l-urbini/sippy-ocm-fvt-report.git
cd sippy-ocm-fvt-report
gh auth status   # must succeed before gist publish
```

## CLI

```bash
# Preview only (writes latest-report.md, prints markdown, no gist)
python3 report.py --dry-run

# All ocm-fvt jobs today → latest-report.md + secret gist
python3 report.py

# Version matrix pin (job name must also contain the token)
python3 report.py -v ocp423          # → latest-report-ocp423.md + gist
python3 report.py --ocp-version 5.1  # alias → ocp51
python3 report.py -v ocp5 --dry-run

# Local file only (skip gist)
python3 report.py --no-gist

# Custom output path
python3 report.py --output /tmp/today.md --dry-run

# Slack later (webhook approved)
# set -a; source "$HOME/.vault_secrets.sh"; set +a
# python3 report.py --slack
```

Useful flags:

| Flag | Meaning |
|---|---|
| `--ocp-version` / `-v` | `ocp423`, `ocp51`, `ocp5` (aliases `4.23`, `5.1`, `5.0`). Omit = all `ocm-fvt` |
| `--dry-run` | Write local markdown + print it; skip gist and Slack |
| `--no-gist` | Skip gist create |
| `--output PATH` | Override local report path |
| `--slack` | Post compact mrkdwn via webhook |
| `--webhook-url URL` | Override `$SLACK_WEBHOOK_URL` |

## Cron schedule (15:00 UTC daily)

This host uses a **systemd user timer** (no `cronie`). Units ship in the repo root.

1. Clone/checkout the repo to a stable path (default in the unit: `%h/Documents/sippy-ocm-fvt-report`).
2. Ensure `gh` works non-interactively for that user (`gh auth status`).
3. Install and enable:

```bash
mkdir -p ~/.config/systemd/user
cp sippy-ocm-fvt-report.service sippy-ocm-fvt-report.timer ~/.config/systemd/user/
# If the checkout is not ~/Documents/sippy-ocm-fvt-report, edit WorkingDirectory
# and ExecStart in the .service (they use %h = home).
systemctl --user daemon-reload
systemctl --user enable --now sippy-ocm-fvt-report.timer
systemctl --user list-timers | grep sippy-ocm-fvt
```

4. Run once immediately (optional):

```bash
systemctl --user start sippy-ocm-fvt-report.service
tail -n 50 /tmp/sippy-ocm-fvt-report.log
```

Timer: `OnCalendar=*-*-* 15:00:00 UTC` (`Persistent=true` catches up after downtime).  
Logs append to `/tmp/sippy-ocm-fvt-report.log`. Local report: `latest-report.md` (or
`latest-report-<version>.md` when `-v` is added to `ExecStart`).

### Plain cron alternative

If you prefer crontab instead of systemd:

```cron
0 15 * * * cd $HOME/Documents/sippy-ocm-fvt-report && /usr/bin/python3 report.py >> /tmp/sippy-ocm-fvt-report.log 2>&1
```

Use UTC (`CRON_TZ=UTC` where supported) so “15:00” matches the Sippy day window.

## Repo layout

| Path | Role |
|---|---|
| `report.py` | CLI reporter |
| `sippy-ocm-fvt-report.service` | oneshot systemd unit |
| `sippy-ocm-fvt-report.timer` | daily 15:00 UTC trigger |
| `latest-report*.md` | local output (gitignored) |
