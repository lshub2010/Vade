---
rfc: RFC-0019
number: RFC-0019
title: Bounded quote replies
status: proposed
date: 2026-12-14
owner: C2/C3
stage: Implemented as a local candidate, not approved or published
implements_contracts:
  - schema/rpc.json@1.10.0
---

# RFC-0019 · Bounded quote replies (FR-8.30)

The optional part deferred by RFC-0006 N6 is registered in C-05 append 15.
The four original choices remain the default. Only a successful per-sink
handshake adds the leading part described in
`ui/submit.params.content.x-vade.quote_v1` before validating the remaining
ordinary parts. No new method or permission. **Not approved.**

## Negotiation and compatibility

An authenticated client that can render the part requests
`ui/attach.params.quote_v1: true` and looks for **literal** true in
`result.quote_v1`. This is a formatting capability, not an identity or
authorization. It lasts for only this connection and session's live sink.
A detach, disconnect, dropped sink, or non-opted-in reattach ends it. No echo
means no structured quote submission; preserve any draft instead of silently
dropping the reference. Do not automatically resend a failed submit as text.
The conversation write gate (including read-only and CSRF checks) still runs.

Old clients skip unknown parts and might ignore `content` when any known part
remains. For these peers the server **replaces** the quote with a line-prefixed,
escaped text part before bounding the snapshot. Text-only rows use normal f15
elision; mixed rows retain attachment order. Clients with the extension render
the first part as plain text, **not** Markdown, executable links or raw HTML.
`content` is the legacy projection, not a second copy to display. Neither the
approval nor the attachment credential path changes.

## Submit and readback

Example content:

```json
[{"type":"quote","message_id":"0123456789abcdef0123456789abcdef","text":"原文"},
 {"type":"text","text":"回复"}]
```

- Zero or one quote, only first. The message also needs a nonblank text part
  or an otherwise valid, owned attachment. Existing part-count, frame and
  attachment limits apply. The quote has its own 120-code-point bound.
- Resolve the 32-lowercase-hex bare message id from the same session only. The
  row must be the turn's actual user input or a persisted nonpartial assistant
  reply, not tool messages, catalogs, calls or an attachment-only row.
- Join only source text parts with LF (legacy: use content), take the first
  120 Unicode code points without trimming, reject a blank prefix. A mismatched
  snapshot is INVALID_ARGUMENT with a field pointer; the server never returns
  source text on rejection. Unknown and cross-session ids are indistinguishable.
  Idempotent replays consult the original turn before revalidation.
- The server persists its own snapshot in the existing parts column. Changing
  the source does not rewrite history. Read the source's `superseded_by` or
  `message.edited` to mark a change; if not in the bounded window do not infer
  one. The old message id remains the jump target. A text-only edit of a quoted
  reply preserves the original quote; sending a replacement quote in
  `message/edit_resubmit` is rejected. Regenerate reuses the same user row.
  Existing tail-only edit/regenerate rules still apply. In particular there is
  no new arbitrary history edit, branch or fetching of hidden messages.
- The quote remains user-role data during model projection. No new C-06 event
  is generated. A remote device without RFC-0022 uses the existing
  `turn.queued` pointer and a fresh attach to obtain structured parts.
  A replay-only attach is not a history snapshot. Drafts are local and must not be mixed across sessions.

## Evidence and release gate

Tests: `core/tests/session/test_quote_after_edit.py` and
`core/tests/e2e/test_ui_modules_ws.py` (isolated local socket). A published
contract still needs approval, client compatibility and
platform interaction checks. Removing the preview code after persisting
messages requires a read-only projection for mixed attachments on old servers;
do not downgrade such a store without preserving its quote snapshots.

Quoted words are data, never invocation, suppression or skill-match signals.
The same applies to attachment names. Only the text authored for this turn
can activate or disable a skill; editing and regeneration preserve the boundary.

| Acceptance | Local evidence |
|---|---|
| A1 Negotiation, exact snapshot, edit and legacy projection | `core/tests/session/test_quote_after_edit.py` |
| A2 Socket interoperability | `core/tests/e2e/test_ui_modules_ws.py` |
| A3 Skill isolation | `core/tests/integration/test_quote_skill_isolation.py` |
