# Deploying sieve

| File | What it is |
| --- | --- |
| `sieve.service` | The API and web app on 127.0.0.1:8111. The loop runs inside it, on the schedule in `/v1/schedules`. |
| `sieve-scorer.service`, `.timer` | Optional: files a weekly card for an agent to score the models no source covers. |
| `sieve-backup.py`, `sieve-backup.service`, `.timer` | Nightly at 03:45 Toronto: a checked copy of the store in `/srv/sieve/backups`, seven kept. |
| `Dockerfile`, `compose.yaml` | The same service in a container. |

There is no timer for the loop. The service runs it, and a timer as well would
run it twice.

## Install

```bash
sudo cp deploy/sieve.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now sieve
```

The unit expects the checkout at `/srv/sieve` with its virtualenv in
`/srv/sieve/.venv`. Somewhere else: `sudo systemctl edit sieve` and override
`WorkingDirectory`, `ExecStart` and `ReadWritePaths` there.

Before restarting on new code, run `./.deploy-check` from the checkout. It runs
the tests and starts the new code against a scratch store.

## Backups

The seats, their weights and settings, decisions, aliases, cost multipliers,
hand scores, connectors, people and keys (stored as hashes) cannot be pulled
again, so they are copied every night. Scores, prices and rankings are left
out, because the next pull brings them back; `--full` keeps them too.

```bash
sudo install -d -o sieve -g sieve -m 750 /srv/sieve/backups
sudo cp deploy/sieve-backup.service deploy/sieve-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start sieve-backup        # one copy now, to see it work
journalctl -u sieve-backup -n 5
sudo systemctl enable --now sieve-backup.timer
```

The script needs only Python's standard library, so it works on any version
of sieve and does not stop the service. A copy counts only once it opens,
passes `PRAGMA integrity_check` and holds the profiles table.

To test a restore without touching the live store:

```bash
mkdir -p /tmp/sieve-restore && cp /srv/sieve/backups/sieve-<newest>.db /tmp/sieve-restore/sieve.db
python3 deploy/sieve-backup.py --check /tmp/sieve-restore/sieve.db
```

To restore for real: stop `sieve`, copy a backup over `data/sieve.db` (keep
the old file aside), start `sieve`, then run the `full` step to pull the
scores back. The folder is on the same disk as the store, so add
`/srv/sieve/backups` to whatever copies the box's backups elsewhere.

## Helpers that are not in this repo yet

The server also runs three helper programs that live only on the server. They
are listed here so nobody is surprised by them:

| Helper | What it does | Plan |
| --- | --- | --- |
| feed | Hourly: sends the gateway's real calls to `POST /v1/telemetry`. | Should resume from its own mark, `telemetry_marks.<its token name>` in `/v1/status`, not from `telemetry_at`. To come into the repo. |
| probe | Every 15 minutes: sends a test call to each seat's models and re-ships the seats. | To be turned off: one update a day is enough. Not coming into the repo. |
| prune | Nightly: deletes old rows from outside the app. | Replaced: every `full` run now prunes to the limits in `[store]`. Once that is deployed, run `sieve prune --vacuum` once at a quiet time to give the space back, then remove the server script and its timer. |

## Retention

The end of every `full` run trims history to the limits in `[store]`
(`history_days` 90, `ranking_days` 7, `run_log_days` 30 by default). The latest
score, price, decision and ranking of each thing always stays. `sieve prune
--dry-run` shows what would go. Freed space is reused by SQLite; `sieve prune
--vacuum` gives it back to the disk and holds the store while it runs.

`/v1/status` carries `memory`: the process's size and peak in MiB and, under
systemd, the unit's own figure and its limit. Look there before changing
`MemoryMax`.
