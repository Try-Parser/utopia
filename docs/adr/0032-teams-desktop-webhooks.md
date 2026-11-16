# 0032: Native Teams companion and webhook delivery

Status: Accepted direction

Follow-up: [0033](0033-teams-automatic-relay-profiles.md) adds user-requested automatic relay setup and registration settings; the original supplied-callback prerequisite below describes the earlier version.

## Context

The user wants a small chibi desktop assistant with notification dialogs, conversation history, and hide/show in the background. The previous worker used frequent change-detection polling, which conflicts with Microsoft's Teams polling requirements. The workstation has no configured public callback or Azure subscription.

## Decision

Extend [0031](0031-local-teams-project-assistant.md) with a standard-library Windows Tkinter companion and native tray icon. Reuse the private configuration, DPAPI authentication and durable SQLite delivery history. The UI is a control client; one worker owns Graph delivery and a loopback notification receiver. Do not create another web application server. Installed Python/Tk is required; a standalone executable is not part of this change.

Replace frequent polling with stable Graph per-chat message subscriptions and user-level chat-change discovery, plus explicitly configured channel mentions. An approved HTTPS relay is a prerequisite for activation. Empty callback configuration remains a useful desktop setup/history state and cannot start replies. No tunnel or Azure resource is provisioned implicitly. Daily discovery and event-triggered recovery supplement notification delivery; unknown subscription/send results stay durable and require reconciliation before retries.

For slow questions, persist an independent acknowledgement outcome before posting a short progress message. Keep SQLite and Graph access on the coordinator thread; background work performs bounded read-only retrieval and generation. Manual takeover and membership checks apply to progress and final posts. Unknown progress delivery holds the final response for manual review. Text/time matches cannot distinguish a manual owner acknowledgement or older acknowledgement from an uncertain automated send, so only the durable identity returned by a successful POST establishes progress delivery. The model remains honest if asked whether replies are automated.

## Alternatives and consequences

Frequent polling is rejected under [Microsoft's requirements](https://learn.microsoft.com/en-us/graph/api/resources/teams-api-overview?view=graph-rest-1.0#polling-requirements). Azure Event Hubs would avoid a local public receiver but requires Azure resources not currently configured. A browser dashboard would add an unnecessary persistent web application and would not provide the requested native tray companion.

The local app can display retained history while disconnected, but automatic replies need a reachable relay, valid Microsoft consent and an awake workstation. Desktop hiding preserves the worker; Quit stops only the process owned by that app. Native Windows interaction checks are separate from offline Docker coverage. See the [executable specification](../../apps/teams-assistant/SPEC.md) and [operations guide](../../apps/teams-assistant/README.md). No live subscription or delivery is established by this decision record.
