# ADR-0030: A video asked for in /admin, with its script approved first

- Status: accepted
- Date: 2026-12-22

## Context
Posts from tickets (ADR-0029) can wait for a video that is still to be made. He wants to ask
for such a video from `/admin`: a topic and the platforms. Making a video costs time, so he
wants to read its script before anything is made, and the finished video must still wait for
his yes like any other post.

## Decision
1. **The ask is a row, the ticket is the record.** `/admin` writes `ops.video_asks`. The worker
   opens one Jira ticket for it, marked with the ask's id so a ticket opened twice is found
   instead. Until his yes the ticket does not carry the label the intake reads.
2. **The worker calls no model for this.** The script is written elsewhere, as a comment on the
   ticket: a first line `SCRIPT`, and under a line `CAPTION` the caption. The worker copies it
   to the row as text. A comment decides nothing: it is only shown to him.
3. **Two yeses.** His yes to the script (bound to the comment he read, so a newer script is
   never approved unread) writes the caption into the ticket and adds the label. From there it
   is an ordinary ticket with `Video: make it`, and each post still needs its own approval.
4. **The database keeps the order.** The worker's login can move an ask only forward along the
   line, and never out of "script": that step exists only in the functions his session calls.
5. **Asking for changes and stopping go to the ticket as comments**, so whoever writes the
   script sees them where the script is.

## Consequences
- With Jira not connected, an ask waits and says so; nothing else changes.
- Whoever can comment on the ticket can propose a script. It still needs his yes, and the
  caption he approves is checked again by the posting rules before it can go out.
- A caption's line breaks are Jira's: a new paragraph there is a blank line in the post.
- He may name sources and a rule, "these first" or "only these". They go into the ticket as
  lines; the worker reads none of them, and a source line can never pass for the caption.
