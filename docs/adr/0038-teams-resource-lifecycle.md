# 0038: Bound transient Teams assistant resources and retain delivery identity

Status: Accepted

## Context

The desktop and webhook worker run for long periods. Repeated history refreshes
left SQLite connections for garbage collection; completed sign-ins retained
parent log handles. Chat/channel churn retained expired cache entries. Pre-send
checks loaded lifetime reply IDs, and Git output was checked only after complete
capture. A provider child could exit while descendants kept pipes and reader
threads alive. These failures were reproduced using synthetic Docker fixtures.

## Decision

Use the versioned resource contract and standard-library resource ownership.
Close short-lived database connections explicitly. Give fixed child commands
owned process lifetimes and bounded stream capture; clean descendants and readers
on success and failure. Keep fixed child diagnostics in bounded rotating logs.
Expire and cap disposable caches; persist first-monitoring boundaries separately
so eviction cannot lose missed-message recovery. Query only candidate Graph IDs
when checking whether the owner already replied.

Run payload retention on a scheduled cadence, skipping empty payloads. Keep
compact delivery identities and unresolved work. Reclaim only safely expired or
disconnected retired webhook metadata without pending references. Use SQLite
freelist reuse and incremental reclamation where supported, without blocking the
reply loop with a full database rewrite.

## Consequences

Disposable memory, streams and routine diagnostics have explicit budgets. Durable
identity storage still grows with distinct messages; it is required to prevent
duplicate replies. Legacy database allocation can remain at its previous high
water mark while SQLite reuses freed pages. Neither finite stress tests nor short
native samples prove the absence of every possible long-term leak. Runtime
verification reports their workloads and limitations separately.
