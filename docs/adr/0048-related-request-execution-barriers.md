# 0048: Carry execution barriers through authenticated reply dependencies

Status: Accepted (2026-11-05)

A different participant can reply to a sent progress message for a task whose action outcome remains unknown. Sender-based scope alone omits the original task's hold, even though receipt and parent authentication correctly identify the related task.

Persist an immutable source-to-parent binding from an exact confirmed final/progress receipt. Record known empty context for new ordinary authenticated intake; historical context without proof remains unknown. The common execution inspector follows at most 32 source keys, validates bound profile and conversation, and includes the current and ancestor scopes without changing the current requester's identity, attribution or quotas. Missing, cyclic, ambiguous or incomplete ancestry remains restrictive. Dependency evidence survives restart and content pruning.

Use the common inspector before cache/native/action admission and every action begin. A new hold before delivery invalidates a draft generated with clean execution state and queues read-only reconciliation, preserving its old effects and all original holds. Unrelated scopes retain existing capabilities. See the checksum-pinned reply-execution contract and real Store/action-ledger regressions, including persisted completions and late holds. Replay includes a cross-participant progress reply with actual seeded unknown actions; synthetic evidence does not certify live service writes.
