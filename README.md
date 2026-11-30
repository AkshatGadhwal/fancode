# Live match aggregator

Ingests one cricket match from a push provider (webhooks) and a poll provider (HTTP), and serves one score and one commentary list.

More to read:

- [ASSIGNMENT.md](ASSIGNMENT.md): the problem statement
- [DESIGN.md](DESIGN.md): design choices and the reasons behind them

## What you need

- Docker, with Compose v2

Python and Postgres run inside Docker, so there is nothing else to install to run the project.

## What is inside

| Service | What it does | Address |
|---|---|---|
| `aggregator` | Collects the data and serves the APIs | http://localhost:8090 |
| `provider-a` (mock) | Pushes match events to the aggregator | None. It runs once and exits |
| `provider-b` (mock) | Serves match data for the aggregator to poll | http://localhost:8091 |
| `db` | Postgres database | Only inside Docker |

Built with Python, FastAPI and Postgres.

## Run it

Run all commands from the project folder.

**1. Start the aggregator** (this also starts the database)

```bash
docker compose up -d --build --wait aggregator
```

**2. Start Provider B**

```bash
docker compose up -d --build --wait provider-b
```

- The aggregator polls Provider B every 2 seconds.
- Provider B plays a short scripted match, which changes every 5 seconds.
- After the last change, it keeps returning the final result.

⭐ To run it interactively, start it with automatic changes turned off, then move one step at a time:

```bash
MOCK_B_AUTO_ADVANCE_SECONDS=0 docker compose up -d --build --wait provider-b
curl -s -X POST localhost:8091/control/advance
```

More details: [Provider B](#provider-b-poll)

**3. Run Provider A**

```bash
docker compose run --rm provider-a
```

- It sends a full scripted match to the aggregator.
- It takes about 15 seconds and prints the response to each event.

⭐ To run it interactively, add `--step`. Press Enter to send each event, or `q` to quit:

```bash
docker compose run --rm provider-a --step
```

More details: [Provider A](#provider-a-push)

**Shortcut:** start the database, aggregator and Provider B together

```bash
docker compose up -d --build --wait
```

## Stop it

Stop everything and keep the data:

```bash
docker compose down
```

Stop everything and delete the data:

```bash
docker compose down -v
```

## Settings

Settings are in the `.env` file. It is committed because it only holds local values.

| Variable | Default | Meaning |
|---|---|---|
| `PRIMARY_PROVIDER` | `provider-a` | Whose data the API shows |
| `POLL_INTERVAL_SECONDS` | `2` | How often we poll Provider B |
| `MOCK_B_AUTO_ADVANCE_SECONDS` | `5` | How often Provider B's match changes. `0` means only by hand |
| `AGGREGATOR_PORT` | `8090` | Port of the aggregator on your machine |
| `PROVIDER_B_PORT` | `8091` | Port of Provider B on your machine |
| `DATABASE_URL` | Docker database | Where the data is stored |
| `PROVIDER_B_URL` | Docker Provider B | Where we poll Provider B |

To change a setting, edit `.env` and apply it:

```bash
docker compose up -d --wait
```

### Change the primary provider

Both providers' data is always saved. The primary provider decides which one the API shows.

The default is Provider A:

```
PRIMARY_PROVIDER=provider-a
```

To show Provider B, change it in `.env`:

```
PRIMARY_PROVIDER=provider-b
```

Then apply it:

```bash
docker compose up -d --wait aggregator
```

Or switch without editing `.env`:

```bash
PRIMARY_PROVIDER=provider-b docker compose up -d --wait aggregator
```

Go back to the value in `.env`:

```bash
docker compose up -d --wait aggregator
```

## Try the APIs

List all matches:

```bash
curl -s localhost:8090/matches
```

Get one match:

```bash
curl -s localhost:8090/matches/match-1001
```

Get its score:

```bash
curl -s localhost:8090/matches/match-1001/score
```

Get its commentary, in ball order:

```bash
curl -s localhost:8090/matches/match-1001/commentary
```

See what each provider has sent, side by side:

```bash
curl -s localhost:8090/debug/matches/match-1001
```

Check that the service and its database are up:

```bash
curl -s localhost:8090/healthz
```

Ask for a match that does not exist (returns 404):

```bash
curl -i localhost:8090/matches/unknown
```

## Send an event by hand

This is the same kind of request that Provider A sends:

```bash
curl -s localhost:8090/webhooks/provider-a \
  -H 'Content-Type: application/json' \
  -d '{
    "provider": "provider-a",
    "deliveryId": "d-1042",
    "occurredAt": "2026-10-22T14:03:11.000Z",
    "providerMatchId": "a-match-1001",
    "snapshot": {
      "sequence": 1042,
      "revision": 1,
      "status": "live",
      "innings": 2,
      "runs": 98,
      "wickets": 2,
      "overs": "12.4"
    },
    "commentary": {
      "ballId": "inn2-12.4",
      "sequence": 1042,
      "revision": 1,
      "innings": 2,
      "over": 12,
      "ball": 4,
      "text": "Full and straight, driven to long-on for four."
    }
  }'
```

Run it twice. The second response says `duplicate`, and nothing changes.

What the response means:

| Response | Meaning | What the provider should do |
|---|---|---|
| `200` | The event is saved, now or earlier | Nothing more |
| `4xx` | The event is invalid, or the match is unknown | Fix it before sending again |
| `5xx`, timeout or dropped connection | We cannot be sure it was saved | Send it again with the same `deliveryId` |

## Tests

### Automated tests

Run all tests:

```bash
docker compose run --rm --build tests
```

Run one file:

```bash
docker compose run --rm --build tests tests/test_push.py -v
```

The tests use their own database, so your data is not touched.

What is covered:

| Case from the assignment | Test |
|---|---|
| Ordered ingestion | `test_ordered_ingestion` |
| Duplicate push delivery | `test_duplicate_delivery_leaves_state_unchanged` |
| Older snapshot arrives late | `test_older_snapshot_after_newer_still_stores_the_late_ball` |
| Commentary correction | `test_commentary_correction` |
| Repeated identical polls | `test_repeated_identical_polls_change_nothing` |
| Stale poll | `test_stale_poll_loses_despite_a_newer_timestamp` |
| Provider error | `test_provider_error_keeps_the_last_good_state` |
| Restart on the same database | `test_restart_keeps_score_status_commentary_and_rules` |

Also covered:

- Many updates at the same time
- Failure in the middle of an event
- Invalid input
- Choice of primary provider

### Verify script

Checks the whole system, with all services running:

```bash
./scripts/verify.sh
```

- Replays the worked example from the assignment, step by step
- Goes through every step of Provider B
- Kills the aggregator, restarts it and checks that no data is lost
- Stops the database and checks that a failed event can be sent again

It uses its own containers and ports (18000 and 18001) and removes them at the end. It needs `bash` and `curl`.

## About the mock providers

These stand in for real sports data companies. Both follow a fixed script, so every run gives the same result.

### Provider A (push)

It sends events to the aggregator and then exits. You can pick what it sends:

```bash
docker compose run --rm provider-a --scenario duplicate
```

| Scenario | What it sends |
|---|---|
| `default` | Everything below, as one match |
| `worked-example` | The example from the assignment |
| `ordered` | Events in the right order |
| `duplicate` | The same event three times |
| `out-of-order` | A later ball before an earlier one |
| `delayed-snapshot` | An older score after a newer one |
| `correction` | Corrections to a ball and to a score |
| `status` | Innings break, second innings and end of match |

To send the events one at a time, add `--step`:

```bash
docker compose run --rm provider-a --scenario worked-example --step
```

- It shows the next event and waits.
- Press Enter to send it, or `q` to quit.
- While it waits, check the score from another terminal.
- It works with every scenario.

Please note:

- If a scenario was already sent, all its events are treated as duplicates.
- To start fresh, run `docker compose down -v` and start again.

### Provider B (poll)

It is a small server at http://localhost:8091. The aggregator polls these two URLs:

```bash
curl -s localhost:8091/provider/matches/b-match-1001/score
curl -s localhost:8091/provider/matches/b-match-1001/commentary
```

- Its match has 12 steps.
- They include new scores, new balls, corrections, unchanged data and old data.
- Some steps return a 503 error on purpose. Try again after a few seconds.

See the current step:

```bash
curl -s localhost:8091/control
```

Move to the next step:

```bash
curl -s -X POST localhost:8091/control/advance
```

Go back to the first step. The aggregator ignores this older data:

```bash
curl -s -X POST localhost:8091/control/reset
```

To move only by hand, set `MOCK_B_AUTO_ADVANCE_SECONDS=0` in `.env` and apply it.

## Key decisions

- The ordering and duplicate rules are in the SQL, so concurrent updates are safe.
- Each message is saved in one transaction, before we reply to the provider.
- Score and commentary always come from the same provider.
- There is no automatic switch to the other provider.
- There is no cache, so a new score shows up right away.

## Assumptions

- A correction replaces the whole ball, not just its text.
- A repeated `deliveryId` is ignored, even if its content is different.
- If two updates have the same sequence and revision, the first one stays.
- A ball missing from a later poll is kept.
- An event must have a snapshot, a commentary, or both.

## Project layout

```
fancode/
├── aggregator/              The main service
│   ├── app.py               Webhook and client APIs
│   ├── config.py            Reads the settings
│   ├── dbstore.py           All database queries and rules
│   ├── domain.py            Common data model
│   ├── matches.json         Maps provider match ids to ours
│   ├── payloads.py          Checks and converts provider data
│   ├── poller.py            Polls Provider B
│   └── schema.sql           Database tables
├── mocks/
│   ├── provider_a.py        Mock push provider
│   └── provider_b.py        Mock poll provider
├── scripts/
│   ├── verify.py            End-to-end checks
│   └── verify.sh            Runs the end-to-end checks
├── tests/
│   ├── conftest.py          Shared test setup
│   ├── test_poll.py         Polling, primary provider, startup
│   ├── test_push.py         Webhook and client APIs
│   └── test_restart.py      Restart on the same database
├── .env                     Settings
├── docker-compose.yml       All services
├── Dockerfile               Image for all Python services
├── pytest.ini               Test settings
├── requirements.txt         Python packages
├── ASSIGNMENT.md            Problem statement
├── DESIGN.md                Design document
├── README.md                This file
└── brainstorm.txt           Early notes
```
