# Redis Stage Buffer Report

Date: 2026-12-18

## Conclusion

The stage buffer does not reduce database writes for the supported relational reveal path.
Every reveal is written immediately to the participant row by `record_reveal`, then the repository
updates its local cache and clears any staged state. A 30-reveal run therefore produced exactly
30 database `UPDATE` statements through the direct store, in-memory repository, and Redis-backed
repository.

The buffer adds response-time overhead. In a live local PostgreSQL benchmark, the in-memory
repository took 3.7 times as long per 10-request burst as direct targeted calls. The Redis-backed
repository used an in-memory Redis double, so its extra Redis work had no network cost; it was still
12% slower than the in-memory repository. A real Redis deployment would add network latency.

Recommendation: remove Redis whole-draw staging for relational targeted writes in a separate
approved stage. Keep the repository boundary, manifest integrity verification, compare-and-swap
checks, targeted store operations, and fallback compatibility until the old envelope path is
removed. Do not remove the in-memory repository abstraction as part of the Redis cleanup; evaluate
its serialization and cache responsibilities separately.

This report does not change production or test code.

## Method

The benchmark used the current `PostgresDriver`, `InMemoryStagedRepository`, and
`RedisStagedRepository` implementations against a disposable live PostgreSQL schema. The schema was
created and dropped by the existing live-test sandbox fixture. SQLAlchemy engine events counted
executed SQL statements after initialization.

Each scenario ran three bursts of 10 concurrent reveals across five participants, for 30 reveals per
scenario. No request was delayed after submission. The benchmark checked that the committed reveal
counts totaled 30 before reporting a scenario.

Scenarios:

1. `direct-targeted`: call `PostgresCommittedStore.record_reveal` concurrently.
2. `in-memory-buffer`: call `InMemoryStagedRepository.record_reveal` concurrently. This is the
   production path when `REDIS_URL` is unset.
3. `redis-buffer`: call `RedisStagedRepository.record_reveal` concurrently with
   `InMemoryAsyncRedisClient`. This measures repository and Redis-state overhead without a network,
   so it is an optimistic lower bound for a real Redis deployment.

An initial 50-request by five-round run did not complete within the five-minute command budget and
was stopped. The completed comparison uses a smaller bounded 10-request burst, which is suitable
for comparing the current paths but is not a production capacity test.

## Results

| Path | Reveals | SQL `SELECT` | SQL `UPDATE` | Median 10-request burst | Median operation | P95 operation |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Direct targeted | 30 | 30 | 30 | 2,084.96 ms | 1,847.68 ms | 4,386.46 ms |
| In-memory buffer | 30 | 30 | 30 | 7,773.92 ms | 4,246.68 ms | 8,078.89 ms |
| Redis buffer, in-memory Redis double | 30 | 30 | 30 | 8,694.31 ms | 4,839.64 ms | 8,692.93 ms |

## Interpretation

### Database writes

The buffer gave no write reduction:

- Direct targeted: 30 reveals, 30 updates.
- In-memory buffer: 30 reveals, 30 updates.
- Redis buffer: 30 reveals, 30 updates.

The targeted path calls the store immediately. The whole-draw batch flush is not used when targeted
writes are available. If the relational row is unavailable, the repository still stages and can later
flush a whole-manifest envelope for backward compatibility.

### Response time

The buffered repository serializes mutations through its repository lock. Direct targeted calls can
enter the database concurrently, where PostgreSQL applies its own row locking and atomic increments.
That produced lower burst and operation latency for the direct path in this benchmark.

Redis staging is not on the targeted happy path, but `_complete_targeted_write_unlocked` still clears
the Redis manifest and transaction queue after every successful targeted write. The fake Redis made
those calls local, yet median burst time was 920.39 ms higher than the in-memory repository. A real
Redis round trip, encryption cost, reconnect, or failure handling would only increase that overhead.

### Failure and recovery behavior

Redis still has a benefit for the legacy whole-manifest staging path: encrypted staged state can
survive a process restart. Targeted relational writes are already durable at the database row and do
not need this replay aid. Redis errors are currently logged and the operation falls back to in-memory
state, which means correctness does not depend on Redis for relational reveals.

Removing Redis staging is therefore a configuration and lifecycle change, not a storage correctness
change, after the fallback envelope path is no longer required. Until then, keep the compatibility
path available behind targeted-write availability checks.

## Proposed Follow-up

A separate stage should decide and implement Redis removal only if all deployments have completed the
relational migration. The change should:

1. Keep the `ManifestRepository` interface used by services and routes.
2. Remove Redis snapshot and transaction-queue maintenance from targeted operations.
3. Decide separately whether the repository's application lock should remain for in-process cache and
   integrity operations.
4. Retain or replace legacy staging only for the explicitly supported fallback window.
5. Repeat this benchmark with the same burst shape and rerun the concurrency, restart, cache,
   integrity, Postgres, and MongoDB test suites.

No rollback is proposed in this stage because no code or configuration changed.
