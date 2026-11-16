# 0044: Share the native work-tool session

Status: Accepted (2026-11-05)

## Problem

Constructing the native work-tool server reserved a controlled attempt before the native coordinator reserved the same request. The coordinator then treated every real Knowledge-backed request as an earlier uncertain attempt and never started the CLI. Test doubles without the real broker hid the conflict.

## Decision

Defer the broker reservation until native startup and inject the validated native ActionSession into the broker. Both use one request identity and ordered action ledger. Existing controlled attempts and uncertain writes remain held; never discard them to permit retries.

Give guarded Codex only the trusted loopback HTTP MCP server, with a bearer token supplied through a dedicated environment variable excluded from shell environments. Validate the server name, loopback URL and token configuration before starting. Keep other MCP servers disabled and sandbox self-checks required. Omit the parent-side file editing tool for Codex, whose writable workspace remains its scratch clone. Signed-in browser jobs still route to Claude.

## Verification and limits

Docker tests exercise the real coordinator, SQLite action ledger and authenticated loopback MCP with fake native CLIs and work services. They cover startup, shared attribution, retries, uncertain writes, session rejection and Codex configuration. They do not establish live CLI/model compatibility or deployed behavior.
