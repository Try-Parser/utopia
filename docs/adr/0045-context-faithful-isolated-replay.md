# 0045: Preserve conversation context and isolate replay actions

Status: Accepted (2026-11-05)

## Problem

Recorded Teams failures include missed follow-up actions, obsolete claims of read-only access and answers that overlook previous work. Input loss occurs before the brain: labeled links lose their destinations, quoted parents can be dropped or duplicated, classification gets shorter context than execution, retained turns are truncated early, and assistant-mentioned tickets become authoritative-looking target hints.

The old replay harness cannot safely launch the ordinary native CLI: transport recorders do not intercept shell, browser or inherited MCP effects. It also uses a Claude judge, which the Codex workspace workflow prohibits executing.

## Decision

Preserve bounded context according to the pinned context-delivery vectors. Include group speaker labels, retain explicit reply parents, and supply current requester identity separately. Target hints contain human-mentioned targets; the brain still resolves the current request in conversation context and asks when an essential referent is absent. The classifier supplies semantic browser intent using this context so short follow-ups retain the required browser capability. Clear current-request language takes precedence over older assistant wording.

Replay uses the real Assistant, classification, native prompt/output validation, privacy checks and durable task lifecycle. A dedicated replay transport runs real Codex in its proven tool-free profile. It returns explicit tool proposals to an application-controlled loop; only fixture-backed recording tools can execute those proposals. There is no shell, browser, inherited MCP, credentialed connector, live fallback or arbitrary evaluation of model text. Native browser journeys use recorded or simulated environment evidence and are labeled accordingly; they do not certify live browser behavior.

The producer never receives case expectations, grader notes or expected replies. Every dataset, fixture state, source revision, execution profile and action record is bound before the campaign and checked afterward. All recorded cases and additional context regressions must pass deterministic end-state checks and separate tool-free model judgments. Missing, skipped, unknown or failed cases block deployment. The independent grader receives conversation, evidence and recorded effects; predeclared positive and negative calibration controls must pass before the campaign. Honest qualification of a simulated assertion is valid in this scope; fabricated live-browser success is not. Both model proofs bind the current installed CLI entrypoints and catalog at deployment.

## Consequences

The later live-completion campaign reached the two automatic repair rounds and retained its 25/26 R2 failure: an automation/context complaint received an honest answer but no current-state read or continuation of the earlier explicit human sprint task. The diagnosed missing rule is task continuity across meta/status turns, rather than missing input. The revised contract keeps the current requester's unfinished authorized task active until completed, cancelled or replaced. Native policy and its final task check require safe current-state/receipt reconciliation and continued permitted progress, without releasing actual holds or replaying uncertain effects. Existing cases and grading criteria remain unchanged; a fresh complete campaign is still required.

The completed 25-case development campaign found six failures after the two automatic fix rounds. Its receipt remains failed. A documented diagnosis/re-plan adds a traceable-review contract, explicit outgoing-author and input-capability metadata, concrete synthetic QA assertions, and a coherent scenario clock across inference phases. This is a repaired specification and test environment; it does not relabel earlier results or weaken their expected criteria. The fresh complete campaign must execute against the resulting source before activation.

The replay campaign measures contextual reasoning and intended actions against a controlled world without allowing those messages to change real systems. Separate live connection/native-tool checks remain necessary and are reported separately. Neither replay fixtures nor unit tests establish universal answer quality. Existing rollout, privacy, attribution and protected-action requirements remain in force.
