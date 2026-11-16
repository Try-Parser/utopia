# 0039: One process-scoped Windows ABI catalog

Status: Accepted

## Context

ctypes retains pointer types globally. Defining a Structure inside an operation
can therefore retain a new class per call even when every OS handle closes. Native
Windows measurements reproduced this during token decryption and monitor queries.
Earlier component checks covered jobs, logs and SQLite but did not execute the
whole real authentication/status/geometry path.

## Decision

`win32_types.py` owns the 14 custom layouts and fixed window-procedure prototype.
Native clients import immutable definitions. The versioned ABI contract preserves
existing Windows64 sizes, alignments and offsets. A package-wide AST regression
rejects per-call native definitions, outside field mutation and cache-clearing
workarounds. Importing the catalog performs no native operation or credential read.

Operation data remains local: encrypted/decrypted bytes, blobs, settings, monitor
results, tray records, callback instances and all native handles. Preserve DPAPI
and native resource ownership, including callback lifetime through tray teardown.
Use actual synthetic Windows crypto/status/geometry/GDI/job checks in addition to
portable Docker tests, then sample the one running application.

## Consequences

Native type cardinality is bounded by the catalog rather than invocation count.
Binary layout changes require updating the versioned reference and native proof.
Schema reuse does not retain credentials or resource handles. Short handle-only
checks are not described as proof of complete long-term heap stability.
