# 0055: Answer from work sources instead of a canned refusal; owner-only inbox summary

Status: Accepted (2026-12-12)

## Context

On 2026-12-12 the owner asked, in the 1:1 chat between his two accounts, whether
other people had messaged him and for a summary. The classifier marked the
question `sensitive=true` and the engine sent the fixed privacy refusal. The
owner's identity never reached the classifier, and the owner alias list in the
live configuration was empty. The owner then decided:

- remove the fixed refusal sentence for every sender;
- answer only from work sources (learned lessons, his Claude/Codex history and
  memory, Jira, repository scans, work context), and say plainly when they hold
  no answer;
- when he asks in his own 1:1, summarize messages sent to him: the last 24
  hours, at most 40 messages;
- a coworker message that carries a secret value gets no reply and is shown in
  History, with no fixed sentence.

## Decision

- The fixed refusal constant and every path that sent it are removed. The
  classifier's `sensitive` boolean is replaced by one enum, `private_ask`:
  `none`, `others_messages` or `secret_value`.
- Every reply prompt carries one rule: answer only from the supplied work
  sources; when they do not hold the answer, say so plainly; never write a
  secret value. One line is shared word for word by the answer prompt, the
  native prompt and the privacy review of every non-inbox reply: "what other
  people wrote to the owner in other conversations, the owner's personal files
  and secret values are not work sources".
- Stops that remain:
  - A question that holds a secret value is stored withheld at intake and is
    left unanswered (`ignored`, "Message held a credential value; not read or
    answered"). No model call is made and nothing is sent.
  - A secret value in an input or in a draft rejects the row with no reply
    (`rejected`, reply cleared). The rejection happens before every retry or
    re-run branch of a failed answer.
  - The final outgoing secret filter rejects the row instead of replacing the
    reply with a sentence. The privacy review veto still holds the draft for
    the owner. The native credential denies and integrity alarms are unchanged.
- `private_ask` is decided before general chat and engagement:
  - `others_messages` from the owner in his private chat is answered from his
    inbox (route `inbox`);
  - any other private ask (a coworker asking for the owner's messages, anyone
    asking for a secret value) gets the tool-free answer with no inbox data, and
    the model says plainly it has no such source;
  - neither ever starts a native (tool-bearing) run. With no tool-free answer
    available, the row is rejected.
- Owner private chat (`owner_private_chat`) is computed only from facts Graph
  gives the engine for this turn: chat type `oneOnOne`, fresh members that are
  all the owner's accounts, and a sender from `native_owner_user_ids` read from
  the fresh original message (never an application sender). It is False on
  every early return, in group chats and in channels. Before the summary is
  sent, it is recomputed with fresh chat type and members.
- The inbox is read from the delivery store the worker already keeps (no Graph
  read, no new table) by `owner_inbox.py`:
  - window: 24 hours before the asking message (stable across restarts);
  - excluded: the asking chat and the owner's own accounts;
  - the newest 40 messages, listed oldest first, 500 characters each, at most
    60 KB encoded;
  - withheld and secret-bearing messages are only counted;
  - no history or preceding context is sent with it.
- The summary row's route `inbox` is excluded from history, learned context,
  lessons and native learning. Its sent Teams message is dropped from the
  context and reply parent of later turns in that chat, so its text never
  reaches a later run.
- The inbox summary is not judged for grounding. Its privacy review is told it
  summarizes messages sent to the owner, for the owner; credential and secret
  values stay protected.

This replaces ADR 0031 ("return a clear fixed refusal for blocked private
requests"), the ADR 0041 line "Direct private-data requests remain blocked
before execution", and the SPEC and README lines that promised a refusal. The
ADR 0042 amendment's quick lane also carries every private ask and the inbox
summary, whether or not a native run is busy.

## Not built

- No Graph scope or Graph read for the summary.
- No new store or table.
- No UI for the owner account list.
- No redaction of secrets inside a question.
- No group or channel summaries.
- No window or size setting.
- No new privacy classifier.

## Residuals

- A request for a secret or personal fact now reaches the model. The stops are
  the native credential-file denies, the outbound secret filter (including the
  known-secret registry) and the privacy review hold.
- A disguised request (a private ask the classifier reads as `none`) can still
  drive a Claude native run to an owner script. The guard hook detects this but
  does not prevent it (ADR 0042).
- Messages sent to the owner's alias account are not in the store: only the
  signed-in account's chats are read. The same holds for untagged group
  traffic, chats from before monitoring and messages older than 24 hours.
- Facts in the owner's own Claude memory are a source by his decision, so a
  coworker answer may draw on them. The privacy review still holds a draft it
  judges private.
- Native runs may read `~/.claude/**`, including the owner's session
  transcripts, which hold other people's Teams text. The stops are the native
  rule line, the final self-check, and the privacy review with REVIEW_RULE.
- The owner account list (`native_owner_user_ids`) is not shown in the UI. If it
  is empty, the owner is treated as a coworker and gets no summary.
