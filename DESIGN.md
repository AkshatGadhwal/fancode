# Design

```
Provider A ──POST──▶ validate ─┐
                               ├─▶ ProviderUpdate ─▶ DatabaseStore.apply_provider_update ─▶ Postgres ─▶ read API
Provider B ◀──GET─── poller ───┘                  (one transaction)
```

Both paths are normalized into one internal model and written by one function. Everything after `payloads.py` is independent of provider formats.

## Database choice

**Postgres.** The core operation is "record this delivery, replace the snapshot if newer, replace the ball if newer, all or nothing". That needs a multi-table transaction and a conditional upsert, which Postgres has directly.

- **SQLite** would be correct at this scale. Postgres was chosen because concurrent writers and several instances then need no database migration.
- **MySQL** would work, but its upsert has no `WHERE`, so each column needs its own condition.
- **Cassandra/Scylla** scale writes further but have no equivalent transaction, and conditional writes go through Paxos. Write volume here grows with matches, not users, so that trade is not needed.

## Data model

| Table | Key | Purpose |
|---|---|---|
| `matches` | `match_id` | Client id and primary provider |
| `match_providers` | `(provider, provider_match_id)` | Provider id → client id |
| `processed_deliveries` | `(provider, delivery_id)` | Webhook messages already committed |
| `snapshots` | `(match_id, provider)` | Newest snapshot per provider |
| `commentary` | `(match_id, provider, ball_id)` | Newest revision of each ball, indexed by `sequence` |

- Every provider-data key includes the provider, because ball ids and sequences only mean something within one provider.
- Only the current state is kept, not history.
- Provider timestamps are stored and returned, but never compared.

## Concurrency

There are no application locks. The rules are conditions inside single SQL statements:

```sql
ON CONFLICT (match_id, provider) DO UPDATE SET ...
WHERE (excluded.sequence, excluded.revision) > (snapshots.sequence, snapshots.revision)
```

- **Same row:** the second writer waits for the first, then checks its condition against the committed row.
- **Same delivery, twice at once:** the second copy waits. If the first commits, it is a duplicate. If the first rolls back, it takes over.
- **No deadlocks:** every writer locks in the same order: delivery, snapshot, then balls sorted by id.
- **Single process:** it runs as one process, but correctness does not depend on that.
- **Two instances:** both would poll Provider B. That wastes requests but stores the same result.

## Idempotency

There are two layers:

1. **Tuple rules:** applying the same snapshot or ball again changes nothing. Polling needs only this.
2. **`processed_deliveries`:** used for push. A repeated `deliveryId` changes nothing, even if its content is different.

A rejected event is not recorded as processed, so it can be fixed and sent again.

⭐ **The delivery record and the data commit together, so a delivery is never recorded without its effects.**

## Push path and poll path

| | Push (A) | Poll (B) |
|---|---|---|
| Message identity | `deliveryId` | None |
| Duplicate handling | Delivery table and tuple rules | Tuple rules |
| Unit of work | One event: snapshot and/or one ball | One response: a snapshot, or the full ball list |
| Invalid data | Whole event rejected with 4xx | Invalid item skipped, the rest stored |
| Failure | Provider retries | Next poll |
| Lost message | Missing until A resends it | Recovered by the next poll |

How polling behaves:

- Score and commentary are polled side by side every 2 seconds. Either can fail alone.
- A new round starts only after the previous one ends, so a slow response delays the next round.
- A failed poll is tried again in the next round.
- A response for the wrong match counts as a failure.
- A ball missing from a later list is kept, because a stale list looks the same as a deletion.

## Provider precedence and conflicts

**Rule: one primary provider serves both score and commentary.**

- It is set in `.env` and applies to every match.
- The default is Provider A, because push is fresher.
- It is applied when reading. Both providers' data is always stored, so changing the primary needs no migration.

**Why the two are never merged**

- Their sequences cannot be compared.
- Their ball ids can collide, or differ for the same ball.
- A's score with B's commentary could contradict each other.

**Cost:** if the primary has sent nothing, clients see `scheduled`, even when the other provider has data.

**Extra endpoint:** `/debug/matches/{id}` shows both providers' data to operators and reviewers.

**Failover (not built)**

1. Mark the primary unhealthy when it goes silent while the secondary keeps moving.
2. Switch the whole match at once.
3. Switch back only after a sustained recovery.
4. Clients use the returned `provider` field to know that sequences restarted.

## Failure recovery

| Failure | Result |
|---|---|
| Crash before commit | Nothing stored, no ack, the retry is processed normally |
| Crash after commit, before ack | The retry returns `200 duplicate` |
| Crash or restart at any time | Reads come from the database. Polling resumes immediately |
| Database down | Webhook returns 503 and A retries. Reads return 503. Polls fail and are tried again |
| Provider B 5xx, timeout, bad body | Last good data stays readable, the error is logged |
| Invalid event | 4xx. Anything Postgres could never store is rejected here, because a 5xx would be retried forever |

Postgres uses its default `synchronous_commit=on`, so a 200 means the event reached disk.

**Limit:** if Provider A gives up retrying during a long outage, that ball is lost until A resends it.

## Caching

**There is no cache in the code.**

- Reads are small indexed lookups.
- A newer score shows as soon as it is committed.
- Nothing can become stale, and there is nothing to invalidate.

Caching for heavy traffic is described under [Scaling](#scaling-hundreds-of-live-matches-and-heavy-reads).

## First bottleneck

**First: `/commentary`.**

- Every request returns the full list to every client.
- A full T20 is roughly 60 KB (estimate: 240 balls × 250 bytes).
- Serialization and bandwidth run out long before writes matter.

**Next: polling.**

- An unchanged poll still locks every ball row it repeats.
- Fix: keep a hash of the last applied response and skip identical ones.

## Scaling: hundreds of live matches and heavy reads

None of this is built. Writes grow with matches, but reads grow with users, so most changes are on the read side.

| Load (estimates) | Per second |
|---|---|
| Writes: 300 matches, one update every 10s | 30 |
| Writes: 1,000 matches, two providers, every 5s | 400 |
| Reads: 1M users, each polling every 2s | 500,000 |

```
providers ─▶ ingest + pollers ─▶ Postgres ─▶ read API ─▶ Redis / CDN ─▶ clients
                    │
                    └─ notify after commit ─▶ fan-out servers ─ SSE ─▶ clients
```

### 1. Caching

- **CDN or Redis with a 1s TTL.** All users of a match request the same few URLs.
- **Effect:** 300 matches × 2 endpoints is about 600 database reads per second for each shared cache, however many users there are.
- **Stampede:** when a key expires, one request refreshes it and the others wait.
- **Stale writes:** update Redis after commit, and only if newer. Otherwise a slow writer could put an old score back.
- **Crash after commit:** the TTL removes the old value.
- **Cache misses:** read from the primary database, because a lagging replica could cache an old score.

### 2. Smaller responses

- **Send only changes:** `/commentary?since=<version>`.
- **Version:** a counter on the match row, increased in the same transaction as each visible change.
- **Why not `sequence`:** it would miss late balls and corrections.

### 3. Live updates to many subscribers

- **Separate fan-out servers** hold the SSE or WebSocket connections, so many users cannot slow down ingest.
- **One notification per match, not per user.** After commit, ingest publishes the match's new version. Each fan-out server fetches that change once and sends it to its own subscribers.
- **Lost notification:** fan-out servers also check the latest version every few seconds.
- **Reconnect:** the client sends its last version and gets only what it missed.
- **Slow client:** skip to the latest score, since each snapshot is complete.
- **Old score arriving late:** clients drop it using `provider`, `sequence` and `revision`.

### 4. Ingest and polling

- **Several stateless instances.** The SQL rules already make this safe.
- **Separate pollers,** with a lease per match so that only one polls it.
- **One polling loop per match, with backoff,** so a slow match does not delay the others.
- **Kafka, only if** events must be accepted while the database is down. Tuple rules already handle replays and reordering.

### 5. Database

- **Synchronous standby:** a failover cannot lose an acknowledged event.
- **Read replicas:** for match lists, where a small delay is fine.
- **Cleanup:** delete old delivery ids in batches, after A's retry window.
- **Partitioning:** split commentary by `match_id`, only when its size needs it.

### 6. Monitoring

- Delay from `occurredAt` to commit
- Age of the newest snapshot, per provider
- Duplicate and stale rates
- Poll failures
- Cache hit rate, and connected subscribers

## Limits and assumptions

**Limits**

- Webhooks are not authenticated. In production they would be signed.
- Matches come from `aggregator/matches.json`, read at startup.
- A match's provider id cannot be moved to another match once it has data.
- Score and commentary are separate calls, so they may differ by one update.

**Assumptions**

- A correction replaces the whole ball, so the result is the same in any arrival order.
- If two updates have the same sequence and revision, the first one stays. The same goes for a ball's revision.
- Balls with the same `sequence` are ordered by `ball_id`.
- Status comes from the newest snapshot. Transitions are not checked.
- A match without a snapshot is `scheduled`.
