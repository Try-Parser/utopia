# Architecture decision records

These records explain the AI department's important choices. Records 0001–0006 were recorded on 08 October 2026 from already adopted decisions and implementation; 0007 records the user's new plugin request. They do not claim a separate architecture-board approval. The earlier [decision history](../decisions.md) remains available.

| ADR | Decision | Status | Decision date |
| --- | --- | --- | --- |
| [0001](0001-portable-shared-resources.md) | One canonical toolkit for both assistants | Accepted | 2026-10-07 |
| [0002](0002-independent-review-and-delivery.md) | Frozen evidence and independent delivery reviews | Accepted | 2026-10-08 |
| [0003](0003-restricted-docker-tools.md) | Restrict routed tools with Docker | Accepted | 2026-10-08 |
| [0004](0004-measured-quality-target.md) | 99% measured target and 100% observed acceptance | Accepted | 2026-10-08 |
| [0005](0005-local-evidence-and-deferred-uploads.md) | Keep evidence local; defer background uploads | Accepted | 2026-10-08 |
| [0006](0006-focused-specialists-and-concise-output.md) | Route relevant specialists and report concisely | Accepted | 2026-10-08 |
| [0007](0007-plugin-distribution.md) | Generate a self-contained plugin for both coding tools | Accepted | 2026-10-08 |
| [0008](0008-local-agent-world.md) | Local game-style simulation and read-only observed checkpoints | Accepted | 2026-10-12 |
| [0009](0009-native-agent-world-tasks.md) | Optional native task queue and authoritative assigned-role activity | Accepted | 2026-10-12 |
| [0010](0010-provider-neutral-local-discovery.md) | Read-only cross-provider processes, metadata and adapter heartbeats | Accepted | 2026-10-12 |
| [0011](0011-autonomous-agent-office.md) | Automatic observed office with explicit roles and task handoff evidence | Accepted | 2026-10-12 |
| [0012](0012-workstation-code-and-app-preview.md) | Scoped native code diffs and user-connected local app screens | Accepted | 2026-10-12 |

| [0013](0013-local-session-tool-activity.md) | Bounded local tool events and explicit activity-derived departments | Accepted | 2026-10-13 |

| [0014](0014-live-office-stream.md) | Shared live push, cached activity and separate inventory refresh | Accepted | 2026-10-13 |

| [0015](0015-isometric-office-presentation.md) | Shared world-to-scene projection for a believable office game | Accepted for local implementation | 2026-10-13 |
| [0016](0016-webgl-office.md) | Local WebGL office with perspective camera and authoritative live agents | Accepted for local implementation | 2026-10-16 |
| [0017](0017-illustrated-office-employees.md) | Directional illustrated employees inside the authoritative 3D office | Accepted for local implementation | 2026-10-16 |
| [0018](0018-department-hallways.md) | Separate department rooms with hallway-only circulation | Accepted for local implementation | 2026-10-19 |
| [0019](0019-conference-inbox.md) | Private human-input questions and explicit adapter reply acknowledgements | Accepted for local implementation | 2026-10-19 |
| [0020](0020-switchable-office-graphics.md) | Graphics presets share one authoritative live office | Accepted for local implementation | 2026-10-19 |
| [0021](0021-reference-office-composition.md) | Reference composition controls the actual office geometry and visual acceptance | Accepted for local implementation | 2026-10-19 |
| [0022](0022-reference-depth-rendering.md) | Painted surfaces and bounded depth shading for the real3D office | Accepted for local implementation | 2026-10-19 |
| [0023](0023-reference-model-kits.md) | Reference-directed furniture, native chibi models and local room lighting | Accepted for local implementation | 2026-10-19 |

Read the [ADR workflow](../../skills/autonomous-development/references/architecture-decisions.md). For a new material choice, copy the [template](../../skills/autonomous-development/assets/adr-template.md), allocate the next unused number, draft alternatives and consequences, and follow the project's decision authority before changing status to Accepted. Minor fixes under an existing decision do not need another record.

ADRs describe rationale and intended design. Applicable project instructions and versioned contracts still govern execution; investigate disagreements rather than silently overriding them. Records are not proof of live AI quality or authorization to deploy. Preserve accepted rationale and use reciprocal links when a newer accepted record supersedes one.
| [0024](0024-faithful-reference-reconstruction.md) | Faithful reference reconstruction | Accepted direction |
| [0025](0025-resource-driven-office-art.md) | Resource-driven office art | Accepted direction |
| [0026](0026-provider-aware-missions.md) | Automatic local mission provider detection and selection | Accepted direction |
| [0027](0027-chat-attachments.md) | Bounded files in local chat messages | Accepted direction |
| [0028](0028-document-attachment-reader.md) | Bounded document text in local chat attachments | Accepted direction |
| [0029](0029-shared-project-workspace.md) | Office and chat with private shared project context | Accepted direction |
| [0030](0030-local-folder-access.md) | Local file reads and legacy conversation continuity | Accepted direction |
| [0031](0031-local-teams-project-assistant.md) | Local Teams project replies with scoped evidence and durable delivery | Accepted direction |
| [0032](0032-teams-desktop-webhooks.md) | Native Teams companion and webhook delivery | Accepted direction |
| [0033](0033-teams-automatic-relay-profiles.md) | Automatic Teams relay and registration profiles | Accepted direction |

| [0034](0034-teams-supervised-recovery.md) | Supervised Teams recovery and safe desktop diagnostics | Accepted direction |

| [0035](0035-teams-behavior-work-context.md) | Owner-taught replies and bounded local work context | Accepted direction |

- [0036: Teams local investigation](0036-teams-local-investigation.md)

- [0037: Teams meeting mentions and optional channel access](0037-teams-all-mention-sources.md)

- [0038: Teams resource lifecycle](0038-teams-resource-lifecycle.md)

- [0039: Teams native ABI ownership](0039-teams-native-abi.md)

- [0040: Teams research and owner-selected work permissions](0040-teams-research-capabilities.md)

- [0041: Teams native local AI execution and conversation learning](0041-teams-native-local-agent.md)

- [0042: Guarded native coworker execution](0042-guarded-native-coworker-execution.md)

- [0043: Contextual response privacy](0043-contextual-response-privacy.md)

- [0044: Share the native work-tool session](0044-native-work-tool-session.md)

- [0045: Preserve conversation context and isolate replay actions](0045-context-faithful-isolated-replay.md)

- [0046: Bind task continuation to durable execution outcomes](0046-execution-aware-task-continuation.md)

- [0047: Authenticate follow-ups to delivered bot messages](0047-authenticated-bot-reply-followups.md)

- [0048: Carry execution barriers through authenticated reply dependencies](0048-related-request-execution-barriers.md)

- [0049: Preserve procedure provenance across native runs](0049-saved-memory-provenance.md)

- [0050: Distinguish known absence from unavailable evidence](0050-explicit-evidence-continuity-states.md)

- [0051: Recover checked model proposals without repeating work](0051-checked-model-proposals.md)

- [0052: Recover historical runs and use an owned work browser](0052-owner-recovery-and-owned-work-browser.md)

- [0053: Read files a coworker attaches as input for one reply](0053-attached-files-as-reply-input.md)

- [0054: Claude Desktop pushes owner-reviewed notes through a local MCP extension](0054-claude-desktop-owner-reviewed-notes.md)

- [0055: Answer from work sources instead of a canned refusal; owner-only inbox summary](0055-work-sources-instead-of-a-canned-refusal.md)

- [0056: Learning loop, self-healing and reply gates ship with the department](0056-learning-loop-self-healing-and-reply-gates.md)
