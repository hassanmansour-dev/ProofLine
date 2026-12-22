# ADR-0029: Posts from Jira tickets, posts with a date, and videos that don't stay

- Status: accepted
- Date: 2026-12-22

## Context
About three posts a week are planned as Jira tickets, with their videos in Google Drive. He
wants the worker to pick them up with his words unchanged, to approve a whole week in one
sitting, and to have each post go out at its own time. The lasting copy of a video is the one
in Drive.

## Decision
1. **A ticket is read by code, not by a model.** A label selects it. The caption is everything
   after `Caption:`, taken from Jira's document tree: Markdown would add marks he never typed.
   What has no plain-text form stops the ticket and says why.
2. **A ticket only queues.** One job and one approval per platform, as before (ADR-0028). The
   job's id comes from the ticket and its content: reading it again adds nothing, and after a
   no only a changed ticket is asked again.
3. **`post_at` is part of the approved content.** The bridge holds an approved post until then.
   `/admin` can cancel it up to the moment the worker takes it: taking and cancelling change
   the same row, so only one of them wins. The executor also refuses to send early.
4. **A post more than a day late isn't sent.** After an outage or a long stop, a week of posts
   must not go out at once.
5. **The worker stores videos through an account that can only touch one bucket.** Not the
   service key: that one could sign in as him and approve. Google access is a service account
   that can read what is shared with it.
6. **A stored video is deleted** a day after its last job ends, or once he marks a post made by
   hand as done. The day is for Buffer, which fetches the file after it says yes.
7. **The ticket gets one comment per post**, with the link once Buffer knows it.
8. **Jira is a second way in, with a switch.** `/admin` can turn it off: no ticket is read, and
   everything can be queued there by hand. Posts already queued from a ticket go on.
9. **A missing video is made elsewhere.** The worker waits for a file named after the ticket.

## Consequences
- Jira is read over its REST API with a personal token, beside the MCP tools the agents use:
  one read and one comment, and the exact text.
- Without a secret, its part is off and says so in the log. Text posts need only Jira.
- The Jira, Drive and storage clients were tested against fakes of their documented answers.
  The first real ticket is watched.
