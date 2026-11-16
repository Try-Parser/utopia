# 0033: Automatic Teams relay and registration profiles

Status: Accepted direction

## Context

The user requested animation and a real speech balloon, editable Microsoft application and tenant IDs, and automatic creation of a public relay. The previous [desktop decision](0032-teams-desktop-webhooks.md) required a supplied callback before activation. The new request authorizes automatic relay setup from Start replies.

## Decision

Keep the native Windows companion and one Teams worker. Use a rounded transparent speech balloon, bounded idle float and notification motion, and a reduced-motion setting. Animation stays cosmetic, pauses while hidden and never triggers network or model work.

Expose UUID-validated client and tenant IDs in Settings. Preserve the original private directory using a legacy registration hash; other registrations route to deterministic private profile directories. Tokens, history, status and notification state cannot cross registration boundaries. Require fresh Microsoft sign-in for a new registration. Global worker locking and locked configuration reload prevent configuration/startup races.

Default an empty callback configuration to automatic relay mode; an existing explicit callback remains manual. Automatic mode binds the worker's callback receiver before exposing it through a managed Cloudflare Quick Tunnel. Reuse a trusted installed cloudflared or verify an official private download against official release SHA-256 metadata. Bound downloads, outputs and process lifetime. Worker shutdown, including abrupt exit, must close its managed tunnel. Rotate callback subscriptions only after proving ownership and reconciling previous remote outcomes, preserving delivery tombstones and private state.

## Consequences and alternatives

No Azure subscription, Cloudflare account or manually pasted temporary URL is needed. [Quick Tunnels](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/) are temporary development connections without an uptime guarantee, so manual stable HTTPS callbacks remain available for ongoing deployments. Their hostname changes across starts; uncertainty can delay setup until an earlier operation is reconciled. Opening the GUI never starts a tunnel or automatic replies.

Azure Event Hubs requires Azure resources, while a named Cloudflare tunnel needs account/domain setup. Both can be adopted later without changing Teams reply safety. Frequent polling remains disabled. Offline Docker tests verify behavior; native Windows process ownership and any synthetic public callback checks are separate operational evidence, never proof of live Teams delivery.

See [SPEC version 5](../../apps/teams-assistant/SPEC.md) and the [operations guide](../../apps/teams-assistant/README.md).
