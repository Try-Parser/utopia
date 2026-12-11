# 0053: Read files a coworker attaches as input for one reply

Status: Accepted (2026-12-11)

## Problem

Coworkers attach logs, notes and Word documents to chat messages and expect the
reply to use them. A chat attachment is only a link (`contentUrl`) chosen by the
sender, so following it with the owner's sign-in could read any file the owner
can open, not the sender's own.

## Decision

- **Owner switch, off by default.** "Read text and Word files attached in
  approved conversations" sits under the image switch in Reply behavior. Only
  `attachments[]` items of type `reference` on the re-fetched exact chat message
  are read, in 1:1 and group chats; links in the body never are.
- **Ownership binding.** A link is not ownership. The percent-encoded
  `contentUrl` must be on the owner's own file host. The resolved driveItem's
  drive owner, creator and last editor must all be the message sender (user ids
  compared as canonical GUIDs). The file name and type come from that driveItem,
  never the sender's label. The bytes are downloaded from that exact item
  (`/drives/{drive}/items/{id}/content`), through one redirect to the same host,
  without the bearer token.
- **Separate consent.** `Files.Read.All` is never requested by the chat sign-in.
  File reading uses its own vault (`file-tokens.dpapi`) and its own approval
  child, bound to the chat sign-in's account. A coworker message never starts a
  sign-in; without approval the reply asks the coworker to paste the text.
- **Transient text.** The text rides one answer as `attached_file_text`. It is
  never stored, logged or cached, and a retry reads the file again. No URL, file
  name or error detail reaches status, history or logs. A possible credential in
  the name or text (including text just past the character cut) drops the whole
  file; nothing is redacted.
- **Formats and limits.** UTF-8 or BOM-marked UTF-16 `.txt`, `.md`, `.csv`,
  `.json`, `.log`, and `.docx` read as `w:t` text only. At most two files and
  2 MB each per message, 20,000 characters in total, one 30-second deadline for
  every request. Word entries must be stored or deflated (zipfile bounds only
  those), the document XML at most 4 MB, no DTD or entity declarations, no
  encryption.

## Residuals

- Once the owner approves, Microsoft Entra may also list `Files.Read.All` in
  tokens the chat sign-in receives (consent is per app and user). The separate
  vault is a boundary in this code: only the file reader asks Graph for files.
- A credential-bearing construct longer than the screening overlap that
  straddles a window edge is not seen.
- A sender who owns a file can still share text the owner would not choose to
  read; the reply treats it as coworker-supplied input.
- A literal `%` in a file name (`100% done.txt`) is kept as an existing
  escape, so Graph gets an invalid escape: the file is refused, or resolves to
  another file of the same owner, which the owner checks still cover.

## Verification

Offline Graph and file-host fixtures in the Docker suite: documented
chatMessage shapes (raw spaces, GUID ids, a personal OneDrive site), refused
links to other people's files and hosts, label-versus-driveItem type, bzip2 and
LZMA bombs refused before expansion, the character-cut secret, and mutants for
each guard.
