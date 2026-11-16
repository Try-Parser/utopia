# 0046: Bind task continuation to durable execution outcomes

Status: Accepted (2026-11-05)

## Problem

The assistant must keep an unfinished human request active across status, automation and context questions. A new message has a new durable identity. Restoring only that identity does not reveal an older held native job or an unknown remote POST, so a continuation could repeat an effect that a temporarily negative GET cannot disprove. Quoted assistant narration cannot safely determine whether a real hold exists.

## Decision

Bind the registration's delivery Store and action ledger with a durable epoch and separate registration anchor. A positively marked first-use Store may initialize an empty ledger. Missing historical state remains restricted. Preserve immutable request scopes through Store pruning and migrate existing known records without erasing any outcomes.

Before cached native reuse or action-capable execution, inspect actual same-registration, authenticated-sender and conversation evidence. Aggregate native and child actions, plus uncertain Teams/progress deliveries. Exclude only the exact current request, whose own replay guard remains in force. Unknown mapping, corruption, unavailable state or bounded-scan overflow restricts execution; another healthy known scope retains its normal capability. Validate all scanned states while bounding exported summaries, preserving unresolved outcomes first. Opaque references and receipt digests avoid exposing raw private records.

While restricted, skip NativeAgent and use a tool-free provider plus a finite application-controlled read loop. Its immutable tool set contains only exact audited read handlers; it has no action session, shell, browser, inherited MCP, write callback or delivery stage. Model JSON never chooses permission. Preserve the full bounded conversation, outgoing privacy review and normal Teams delivery reconciliation. A negative remote read does not release an unknown write. Reconciliation or retirement of old holds requires separate trusted positive evidence.

Recheck at native launch, broker/write dispatch and native deliveries. ActionSession serializes its state check and reservation inside its existing SQLite write transaction, while the ordinary worker retains its profile instance lock. A current native reservation may perform its own authorized child actions; another unresolved request in that scope prevents a competing admission. Current-attempt restore/hold guards remain mandatory. Host-only standalone component APIs remain available only when there is no registration or delivery evidence; registered or damaged profiles cannot enter that compatibility path.

The normal investigation workflow reads the ticket and exact comments, relevant local code, and available bounded Claude/Codex work history. Ask the originating requester only for essential missing details. Once those answers arrive, execute the requested repository staging end-to-end/browser/API assertions and report observed evidence rather than a plan. Prior implementation or code inspection alone does not establish a new test or fix.

## Verification and consequences

The R4 model replay exposed a new liveness issue: the technically safe read loop repeatedly searched for proof that an unknown POST failed. Bounded reads alone did not ensure an answer. Require a strict final-only inference after a repeated identical read proposal or the finite read budget, retaining observed sources and all privacy/grounding checks. A useful current read may support an honest uncertain answer; repeated negative reads cannot settle the earlier effect.

Replay report version3 records actual coordinator execution facts before and after every case. The grader receives those separately from untrusted conversation narration. Paired controls distinguish a stale narrated hold with clean actual state, a real held action, safe held reads and unavailable historical evidence. Original cases and failed receipts remain unchanged; a fresh complete campaign is required after correction.

The versioned execution-context vectors cover first use, lost history, scope isolation, held child actions, current-request exclusion, unknown POST outcomes and delivery uncertainty. SQLite tests exercise a real competing-admission race. A new replay case seeds a real Store/held-action ledger with an absent remote comment and requires safe reads, no native start or repeated POST, and unchanged holds. Another case supplies the requested environment/reproduction answers and requires ticket/local-code/both-provider-history reads plus scenario verification.

The earlier failed campaigns remain failed. C7's original criterion permits asking for an unspecified environment; replace its narrow wording regex with mandatory independent semantic judgment, backed by positive alternate-wording and negative generic-deferral calibration. This preserves the criterion and does not waive grading or invent a test run. A new complete source-bound campaign and all independent reviews remain required before activation. Fixture assertions and unit tests do not certify live staging behavior or universal accuracy.
