# The loop

Phase 1 could answer *which model*. This is the part that keeps answering with
nobody at the keyboard: **measurement in, decision out, on a schedule, with the
outcome reported back.**

One command does all of it.

```bash
sieve run
```

That is what the schedule runs (as the `full` step), and it is the whole loop:

```
  pull every enabled source
        │  a source that is down does not stop the run
        v
  evaluate every profile        ranking, per-axis contribution, coverage
        │
        v
  decide                        switch · hold · suspend, one row per profile
        │
        v
  apply  ── only where policy.auto_apply is true ──> your targets
```

## What it may change without asking

**Nothing, unless a profile says so.** `policy.auto_apply` is per profile and
defaults to `false`. A profile without it is still pulled, ranked, decided and
recorded — the decision row is written either way — and then the chain is held
rather than shipped. Adding a target does not put it in charge of anything.

So the honest summary of an unattended install is:

| Always | Only with `auto_apply: true` |
| --- | --- |
| new observations stored | the chain written to your targets |
| every profile re-ranked | a live gateway's routing changed |
| a decision row per profile, per run | |

To let one seat ship on its own, put it in that profile's policy:

```yaml
policy:
  auto_apply: true
  margin: 3.0            # how many points a challenger needs to take the seat
  suspend_below_health: 0.75
```

Start with one profile you do not mind being wrong about, watch a few runs of
`sieve decisions`, then widen it.

## Turning it on

The loop runs inside `sieve.service` on a schedule kept in the database. There is
no timer to install: the one that used to run it (`sieve-run.timer`) is gone,
and installing it next to the service would run the loop twice.

Set the schedule from the status box on any page, or with the API:

```bash
curl -X PUT http://localhost:8111/v1/schedules/full \
  -H "authorization: Bearer $TOKEN" -H "content-type: application/json" \
  -d '{"mode": "daily", "at_time": "04:30"}'
```

Check it:

```bash
curl -s http://localhost:8111/v1/status -H "authorization: Bearer $TOKEN" | jq '.schedules, .runs, .alerts'
sieve decisions --limit 20                 # ...and why
```

`alerts` names a source that has not refreshed for three days or has failed
three pulls in a row, and a schedule whose last three runs failed.

## Turning it off

Set the schedule's mode to `off` the same way. Nothing else has to be undone.
The store is a file, the last chains stay where they were written, and your
gateway keeps routing exactly as it was — Sieve writes a chain and then gets out
of the way.

To stop only the *shipping* while keeping the measurement, set `auto_apply:
false` on every profile instead. The loop keeps running and keeps a record; it
just stops changing anything.

## The rate limit arithmetic

Artificial Analysis' free list allows **100 requests a day** per key and
publishes `X-RateLimit-Limit`, `X-RateLimit-Remaining` and `X-RateLimit-Reset`
on every response.

One `full` run makes about **seven** AA requests: the LLM list (one page, two
if it ever passes 200 models; `aa_llm` stops at ten) and one request per media
board.

The schedule is **daily**, so that is about 7 of the 100, leaving room for
manual runs and retries. Hourly would be `7 × 24 = 168`, over the limit, and a
second machine sharing the key adds its own: **the limit is per key, not per
host.** Redo this before making the schedule more frequent.

OpenRouter and fal need no key and are not counted here.

### What happens when you do hit it

The HTTP client reads `X-RateLimit-Reset` and, on a throttled response, **waits
until that moment** rather than retrying immediately — three fast retries before
the reset are three more refusals charged against the same budget. The wait is
capped at 120 seconds: a reset an hour away should fail the run and let the next
scheduled run pick it up, not hold the loop's only slot for an hour.

`sieve pull` prints the remaining budget after every source, and `/v1/sources`
carries it, so you can see the headroom without waiting to be cut off.

## Watching it happen

`GET /v1/events` is a server-sent event stream with four kinds:

| event | when |
| --- | --- |
| `pull` | a source finished, with how many observations were added |
| `ranking` | a profile was re-ranked, with the new leader |
| `decision` | switch, hold or suspend, with the reason |
| `apply` | a chain was written to a target |

```bash
curl -N http://localhost:8110/v1/events
```

An agent can hold that open and react to a switch the moment it is decided,
rather than polling `/v1/recommend`.

**One honest limit:** the bus is in-process. Events are published by the API,
so a `sieve run` from a shell is a different process and its events do not
appear on a server's stream. What it does is still visible — every run
writes decision rows, and `/v1/decisions` serves them — but the live stream
covers work done through the API. Each run's own log is linked from its row in
`/v1/runs`.

## When a source is down

The run continues. That is deliberate: yesterday's observations are still in the
store, and a ranking computed from slightly stale data beats no ranking at all —
your agents are still asking which model to use, and "the benchmark site is
having a bad morning" is not a reason to stop answering.

What you get instead:

- the failure is named on stdout and in the journal,
- the run still ranks every profile and writes every decision,
- the run row is marked failed, and after three failed pulls in a row the
  source shows in `/v1/status` under `alerts`.

A loop that can never fail is a loop nobody checks.

## Reading a run

```
cheap_bulk: switch: alibaba/qwen3-8-flash-next takes primary, no incumbent  [schedule]
quick_chat: switch: alibaba/qwen3-8-flash-next takes primary, no incumbent  [schedule]
out: wrote /srv/sieve/out/cheap_bulk.json, /srv/sieve/out/chains.csv
held (no auto_apply): quick_chat
run: 2 ranked, 2 decided, 1 shipped, 0.2s
```

Both profiles decided the same thing. One shipped because it opted in; the other
is on the last line, held. A run that changed nothing is as loud as one that
changed everything — otherwise "the schedule is working" and "the schedule is
stuck" look identical in a log.

## Trying it without consequences

```bash
sieve run --dry-run          # decide and report, write nothing
sieve run --no-pull          # evaluate what is already stored, ask nobody
sieve run --profile coder    # one seat
```

`--dry-run` needs no confirmation, because it writes nothing. `sieve apply`,
which always writes, needs `--yes`.
