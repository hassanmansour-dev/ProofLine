# ADR-0032: A video from a ticket or without one, and a finished one sent back

- Status: accepted
- Date: 2026-12-27

## Context
Every video he asked for in `/admin` opened a ticket at once (ADR-0030), also for an idea he then
dropped. He could not start from a ticket he already had. A finished video had only a yes or a no,
and the no asked for a note that nothing could act on.

## Decision
1. **From a ticket.** The worker lists the open tickets for `/admin` every ten minutes. The one he
   picks gets labels and comments; its own text is never rewritten. The post is read from what he
   asked for in `/admin`, not from the description. One live video a ticket.
2. **Without a ticket.** The request and its script go through one standing ticket (`desk_label`),
   each comment with the request's mark. The video gets its own ticket after his yes to the script:
   the video maker, the file name and the posts all go by a ticket's key, so not later than that.
3. **Sent back.** `ops_video_answer` records a "no" without a note for every post of the video that
   waits, so no agent retries, and raises the version. The worker asks for `KEY-v2.mp4` and takes
   only that file. New words alone reuse the file. His own words still go to no model.
4. **Ended.** The same function ends the ticked platforms. With none left, the ticket loses its labels.

## Consequences
- The database decides both answers in one transaction, with the hash of each post on his screen. It
  cannot approve anything, and the worker cannot write a version, a caption or a decision.
- A time that passes while a video is being made is dropped: the post goes out after his yes.
- The migration goes in before the worker: without its columns the worker sees no video requests.
- The standing ticket is read by its newest hundred comments.
