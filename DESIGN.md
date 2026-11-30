# Design

1. [The problem and its load](#1-the-problem-and-its-load)
2. [Current design](#2-current-design)
3. [Limits and assumptions](#3-limits-and-assumptions)
4. [Scaling](#4-scaling)

## 1. The problem and its load

Two providers describe the same match. Their messages can be late, repeated, out of order, or corrected. Clients need one score and one commentary list that never go backwards.

**Load type: very read-heavy, on a few hot keys.** Writes grow with matches. Reads grow with users.

| | Today | Higher scale |
|---|---|---|
| Live matches | 1 | 300 |
| Users at once | 2,000 | 10 million |
| Reads per second | 600 | **3 million** |
| Writes per second | Under 5 | **300** |
| Reads per write | Over 120 | **10,000** |

- **Reads:** each user asks for the score every 5s and commentary every 10s, which is 0.3 requests per second.
- **Writes:** at higher scale, every match changes once a second. Real cricket is slower, so this is the worst case.
- **Writes need correctness:** they are few, but the ordering and duplicate rules must always hold.
- **Reads need volume:** everyone asks for the same few URLs, and data a few seconds old is fine.

## 2. Current design

```
Provider A ──POST──▶ validate ─┐
                               ├─▶ ProviderUpdate ─▶ DatabaseStore.apply_provider_update ─▶ Postgres ─▶ read API
Provider B ◀──GET─── poller ───┘                  (one transaction)
```

### Database choice

We need to record a delivery, replace the snapshot if newer, and replace the ball if newer, all or nothing.

- **Postgres:** has multi-table transactions and conditional upserts (`ON CONFLICT ... WHERE`).
- **SQLite:** correct at this scale, but allows one writer at a time and does not suit several instances.
- **MySQL:** works, but its upsert has no `WHERE`, so each column needs its own condition.
- **Cassandra / ScyllaDB:** scale writes further, but have no equivalent transaction, and conditional writes go through Paxos.

⭐ **Decision: Postgres.** Correct writes matter more here than write volume.

### Data model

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

### Concurrency and idempotency

There are no application locks. The rules are conditions inside SQL statements:

```sql
ON CONFLICT (match_id, provider) DO UPDATE SET ...
WHERE (excluded.sequence, excluded.revision) > (snapshots.sequence, snapshots.revision)
```

- **Concurrent writers:** the second writer waits for the first, then checks its condition against the committed row. This holds with several instances too.
- **No deadlocks:** every writer locks in the same order: delivery, snapshot, then balls sorted by id.
- **Idempotency:** the `deliveryId` is saved in the same transaction as its data, so a retry changes nothing. Polls have no id, and the condition above already ignores repeated data.

### Provider A: push

- **Sending:** a fixed script sends one event at a time, 0.5s apart by default, and then exits. It is not an endless loop.
- **Receiving:** one webhook call is one transaction. We reply only after the commit.

| Our reply | Meaning | What A does |
|---|---|---|
| `200` | Saved, now or earlier | Sends the next event |
| `4xx` | Invalid event or unknown match | Does not retry, sends the next event |
| `5xx`, timeout, dropped connection | Not known to be saved | Retries with the same `deliveryId`: up to 6 attempts, waiting 0.5s, then doubling |

### Provider B: poll

- **Schedule:** a background task polls score and commentary together, for every match. It waits 2s after a round ends, so rounds never overlap.
- **State:** the poller keeps none. Postgres decides what is newer, so a restart simply polls again.
- **Failure:** score and commentary can fail independently. The next round is the retry.
- **Bad data:** an invalid ball is skipped and the rest are saved. A response for the wrong match is a failure.
- **Missing ball:** kept, because a stale list looks the same as a deletion.

⭐ **Main difference:** a message A gives up on is lost until A sends it again. A missed poll is recovered by the next one.

### Which provider clients see

**One primary provider serves both score and commentary.** The default is A, because push is fresher.

- **Never merged:** sequences cannot be compared across providers, and ball ids may not match.
- **Both always stored:** the primary is chosen when reading, so changing it needs no migration.
- **No automatic failover:** if the primary has sent nothing, clients see `scheduled`. When built, failover should switch the whole match at once.

### Failure recovery

| Failure | Result |
|---|---|
| Crash before commit | Nothing is stored. A retries |
| Crash after commit, before the reply | The retry gets `200 duplicate` |
| Restart | Data is read from Postgres. Polling resumes |
| Provider B error, timeout or bad body | The last good data is served |
| Database down | Webhook and reads return 503. A retries, and polling tries again |

### Config-driven

| Setting | Where |
|---|---|
| Matches and their provider ids | `matches.json` |
| Primary provider | `.env` |
| Poll interval, Provider B URL | `.env` |

Config is read at startup. Provider B's request timeout (2s) and the database timeout (5s) are still constants in code. They would move to config, along with the cache TTLs below.

### Caching and extra endpoints

- **No cache:** reads are small indexed queries, and a new score shows as soon as it is committed.
- **`/debug/matches/{id}`:** shows both providers' data side by side, since clients see only one.
- **`/healthz`:** used by the container health check.

## 3. Limits and assumptions

**Limits**

- Webhooks are not authenticated. In production they would be signed.
- One slow poll delays the next round for every match.
- Reads and webhooks share 10 database connections, so heavy reads can delay writes.
- A match's provider id cannot be moved to another match once it has data.
- Score and commentary are separate calls, so they may differ by one update.

**Assumptions**

- A correction replaces the whole ball, not just its text.
- A repeated `deliveryId` is ignored, even if its content is different.
- On an equal sequence and revision, the first one stays.
- Balls with the same `sequence` are ordered by `ball_id`.
- Status comes from the newest snapshot. Transitions are not checked.

## 4. Scaling

None of this section is built. The target is **10 million users, 300 live matches, 3 million reads/s and 300 writes/s**.

### 4.1 Bottlenecks: what breaks first

> ⭐ **The first bottleneck is `/commentary`**, then database reads. Writes are not a bottleneck: one Postgres can handle 300 per second.

One process serves about 2,000 `/score` or 1,000 `/commentary` requests per second (measured on a laptop). Other numbers are estimates.

| | Bottleneck | At the target | Immediate fix |
|---|---|---|---|
| 1 | `/commentary` returns the full list, about 45 KB | 1M/s × 45 KB = 360 Gbit/s | Send only new balls |
| 2 | Every read queries Postgres | About 4M queries/s | Cache |
| 3 | One API process | About 4,000 processes at half load | CDN |
| 4 | Unchanged polls still lock every ball row | 300 × 240 balls ÷ 2s = up to 36,000 row locks/s | Skip a response identical to the last one saved |
| 5 | Reads and writes share connections | A read spike blocks webhooks | Separate pools |

⭐ **First fix:** a 1-second cache in the process, and `/commentary?since=<version>`.

- **`version`** is a counter on the match row. It goes up in the same transaction as every visible change, including a primary switch.
- Each ball stores the version that last changed it, so `since` returns late balls and corrections. `sequence` would miss them.
- The row lock is held until commit, so versions are committed in order.

### 4.2 Caching layer

```
      write path                                        read path
           │                                                │
   webhook or poller                                10M clients, 3M/s
           │                                                │
           ▼                                                ▼
    Postgres commit                                    CDN, 1s TTL
           │                                                │ ~3,300/s
           │                                                ▼
           ├── version + body ─▶ Redis ◀──────── API + 1s process cache
           │                       ▲                        │
           └── repair worker ──────┘                        │ on a miss
               every 5s                                     ▼
                                                        Postgres
```

**Why caching works when data changes every second**

- A key with a 1s TTL misses about once a second, whatever the traffic. At 1,000 reads/s the hit rate is 99.9%.
- What matters is reads per change, not how often the data changes.

#### How Redis gets filled

> ⭐ **We use all three patterns together.** Update on write is the main path, the repair worker is the safety net, and cache-aside covers everything else.

| Pattern | Role | How we use it | Why not alone |
|---|---|---|---|
| **Update on write** | Main path | The writer updates Redis right after the commit | A crash in between leaves an old value |
| **Repair worker** | Safety net | Every 5s: live matches and anything changed in the last 10 minutes | Adds up to 5s of delay |
| **Cache-aside** | Everything else | On a miss, the API reads Postgres and fills Redis: old matches, or after Redis restarts | Every expiry can cause a stampede |

- **Never go backwards:** all three write through one Lua script, which replaces a value only if its `version` is not older.
- **On a miss:** read the main database. A replica may be behind.

**Hot keys**

- **Live keys:** `score:{match}`, `commentary:{match}` and `matches:list`. About 600 keys and 14 MB.
- **One big match** can take half of all reads. Its key is on one Redis node, so more shards do not help. The CDN and process cache absorb it.

**Expiry**

- **Fresh:** how long the CDN reuses a response.
- **Fallback:** how long Redis keeps a value that nobody updates.

| Data | Fresh | Fallback |
|---|---|---|
| Live score | 1s | 60s |
| Live commentary | 1s | 60s |
| Match list | 5s | 60s |
| Innings break | 5s | 60s |
| Scheduled match | 30s | 5 min |
| Completed match | 1h | 24h |
| Unknown match (404) | 5s | Not stored in Redis |

- **Process cache:** 1s for everything, since we cannot purge it from outside.
- **Jitter:** fallback TTLs vary by ±20%, so keys do not expire together.
- **Purge:** a status change, or a correction to a completed match, updates Redis and then purges the CDN. It purges again 5s later, in case a process served its old copy in between.
- **Unknown ids:** never stored in Redis, so random ids cannot fill it.

**TTLs add up across layers**

| Layer | Worst delay | If something fails |
|---|---|---|
| Provider B poll (none for A) | 2s | Until B recovers |
| Redis | About 0, updated on write | 5s, until the repair worker runs |
| Process cache | 1s | 3s, if a refresh is slow |
| CDN | 1s | 60s, if our servers are down |
| Client poll | 5s | |
| **Total** | **About 9s for B, 7s for A** | |

⭐ **A 1s TTL on every layer is not a 1s delay.** This is why Redis is updated on write instead of waiting for expiry.

**What happens when a key expires**

⭐ **The risk is a stampede.** At 1.5M reads/s on one match, a 5 ms query means 7,500 identical queries at once. If the database slows to 500 ms, it is 750,000.

| Step | What we do |
|---|---|
| 1. **Avoid expiry** | The writer and the repair worker keep live keys fresh |
| 2. **One load per key** | The CDN merges identical requests, and each process runs one load per key while the others wait (single-flight) |
| 3. **Serve stale** | A value 1–3s old is returned while it refreshes, so nobody waits. If the load fails, up to 60s old |
| 4. **Protect the database** | Limit concurrent loads. If there is no slot within 200 ms and nothing to serve, return 503 |

⭐ **No distributed lock.** With single-flight, 10 processes make at most 10 queries per expiry, so a Redis lock is not worth its failure cases.

**Eviction**

- **TTL controls freshness. Eviction controls memory.**
- **Redis:** `allkeys-lfu`. With LRU, a crawler reading old matches could push out hot keys.
- **Process:** LRU with 1,000 keys, at most about 45 MB.
- **Live data is only 14 MB,** so eviction should only affect old matches. If live keys are evicted, Redis is too small.

⭐ **If Redis is down:** the process cache and single-flight stay in front of Postgres, and the concurrency limit protects it.

### 4.3 CDN layer

- **Caching:** the same API responses are also cached at the CDN, so most requests never reach our API servers.
- **Expiry:** the Fresh times from 4.2, such as 1s for live score and commentary, 5s for the match list and 1h for completed matches. If our servers are down, the CDN serves live data up to 60s old.
- **Very large matches:** stop polling and push over SSE. Fan-out servers (about 50,000 connections each, so 200 for 10M users) receive one message per match. A reconnecting client sends its last version.

### 4.4 API layer

- **Load balancer and stateless processes:** about 10 serve the 3,300 requests/s left after the CDN (300 matches × 1 score and about 10 `since` values, once a second) at half load. Any process can serve any request.
- **Separate services:** ingest, pollers and the read API scale and fail independently. Reads can never starve writes.
- **Pollers:** one loop per match with its own backoff, and a short lease so only one process polls a match.

**Queues**

- **Reads:** a short in-memory queue. If it is full for 200 ms, return 503 at once (load shedding). A long queue only serves users who have already given up.
- **Writes:** a durable queue such as Kafka, partitioned by match, between the webhook and Postgres. We reply once the queue has saved the event, so we accept events even when Postgres is down. Our rules already handle replays and reordering. 300 writes/s do not need this. Outage safety, or many other consumers, would.

⭐ **Spikes** (a star player comes in to bat)

- Ten times more users ask for the same URLs, so requests to our API barely change.
- Scale before the match. New servers take minutes and spikes take seconds.
- Clients retry with backoff and jitter. Under overload, drop commentary before score.

### 4.5 Database layer

**Take these steps in order,** and only when the previous one is not enough:

1. **Synchronous standby:** an acknowledged event survives the loss of a server.
2. **PgBouncer and separate pools:** 10 processes × 10 connections already reaches the Postgres default limit of 100.
3. **Read replicas:** for old matches and lists, where a small delay is fine. Never for live cache misses.
4. **Cleanup and partitioning:** delete old delivery ids after A's retry window, and partition commentary by match.
5. **Distributed database:** for far more writes, or several regions.

| Option | Good for | Cost |
|---|---|---|
| **Citus** (sharded Postgres) | More writes, same SQL | Cross-shard queries are slower |
| **CockroachDB / YugabyteDB** | Automatic failover, several regions | Each write waits for consensus |
| **Cassandra / ScyllaDB** | Very large commentary history | No equivalent transaction, so our rules must be redesigned |

⭐ **First choice: Citus, sharded by `match_id`.** Each update touches one match, so its transaction stays on one node. The main schema change: `processed_deliveries` must include `match_id` in its key, because a unique key must contain the shard column. Deliveries would then be unique per match.

### ⭐ 4.6 What we watch (monitoring and alerting)

> ⭐ **We alert on what users notice first: old scores, slow reads and failed webhooks.**

| Signal | Alert when |
|---|---|
| Age of the last provider update, live match | Over 2 minutes |
| Event to commit delay | Over 5s |
| Redis version behind Postgres | Over 10s |
| CDN hit rate | Below 99% |
| Live keys evicted | Any |
| Read p99 at our API | Over 200 ms |
| Webhook 5xx | Over 1% |
| Database connections | Over 80% used |
