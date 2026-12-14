# Deploying sieve

| File | What it is |
| --- | --- |
| `sieve.service` | The API and web app on 127.0.0.1:8111. The loop runs inside it, on the schedule in `/v1/schedules`. |
| `sieve-scorer.service`, `.timer` | Optional: files a weekly card for an agent to score the models no source covers. |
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

## Helpers that are not in this repo yet

The server also runs three helper programs that live only on the server. They
are listed here so nobody is surprised by them:

| Helper | What it does | Plan |
| --- | --- | --- |
| feed | Hourly: sends the gateway's real calls to `POST /v1/telemetry`. | Should resume from its own mark, `telemetry_marks.<its token name>` in `/v1/status`, not from `telemetry_at`. To come into the repo. |
| probe | Every 15 minutes: sends a test call to each seat's models and re-ships the seats. | To be turned off: one update a day is enough. Not coming into the repo. |
| prune | Nightly: deletes old rows from outside the app. | To be replaced by retention inside sieve. |
