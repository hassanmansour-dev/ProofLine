# The worker behind /admin

`proofline worker` runs the agents, waits for decisions made in `/admin` and applies them
(ADR-0024). It keeps nothing on its own disk, so it can run anywhere that stays up.

## Settings

| Variable | Required | What |
|---|---|---|
| `MEASURED_OPS_APPROVAL_SURFACE` | yes | `admin`. The local inbox then refuses to start |
| `MEASURED_OPS_DB_URL` | yes | the `ops_worker` login on the database that has the `ops` schema. Use a direct or **session** connection, never a transaction pooler: the one-worker lock lives on it |
| `MEASURED_OPS_BUDGET_PATH` | yes | caps per run. Without it the worker doesn't start |
| `ANTHROPIC_API_KEY`, `TAVILY_API_KEY` | yes | model and search |
| `MEASURED_OPS_POLICY_PATH` | yes | what needs approval. The demo table isn't used here: it lets some writes run without asking |
| `MEASURED_OPS_PRICES_PATH` | no | model prices; the demo table when unset |
| `MEASURED_OPS_TOOLS_CONFIG` | no | ticket moves and calendar blocks |
| `MEASURED_OPS_POSTING_CONFIG` | no | channels and pre-publish checks (ADR-0025) |
| `MEASURED_OPS_INTAKE_CONFIG` | no | posts from Jira tickets with videos from Google Drive (ADR-0029) |
| `JIRA_EMAIL`, `JIRA_API_TOKEN` | no | the intake's Jira account |
| `GOOGLE_DRIVE_KEY` | no | a service account's JSON; the video folder is shared with it as a viewer |
| `SUPABASE_PUBLISHABLE_KEY`, `OPS_STORAGE_PASSWORD` | no | the storage account that keeps a video until it is posted, then deletes it |
| `MEASURED_OPS_PLAN_CONFIG` | no | plan blocks for the weekly plan (ADR-0026) |

The judge log and the record of what was posted go to the same database
(`MEASURED_OPS_LOGS_URL` overrides that).

## Publishing through Buffer

Channels are `manual` until the posting config says otherwise: an approved post then waits
in `/admin` under "Ready to post", to be copied. To turn Buffer on, set `[buffer] enabled =
true`, the channel's `connector` and `channel_id_env`, and give the worker `BUFFER_API_KEY`,
`BUFFER_ORGANIZATION_ID` and the channel ids. The connector was written from Buffer's
documentation and has never been run against the real service (ADR-0025): make the first
post on a test channel, and watch it.

If a send may or may not have gone through, the worker stops and never sends it again by
itself. Look at the channel; if the post isn't there, run `python -m measured_ops.posting
forget KEY` with the worker's settings and start a new job.

## A post ticket

Give the ticket the intake's label and write its description like this:

```
Platforms: LinkedIn, TikTok
Post at: 2027-01-05 09:00
Video: episode 4.mp4
Language: French
Title: only YouTube shows it
Caption:
Everything from here on, word for word.
```

`Post at` can be left out: the post goes out after the yes. `Video` is a file name in the
folder or in any folder inside it, with folders before it when two videos share a name
(`French/episode 4.mp4`), a Drive link, `none`, or `make it`, which waits for a file named after the ticket.
`Language` is English or French. Without it, a video in a folder called French or English says it,
and anything else is English. A French post gets the check of its French. A
ticket that can't be used shows in `/admin` with the reason.

A video asked for in `/admin` can start from an open ticket or without one (ADR-0032). Without one,
requests and scripts go through a single standing ticket with the label `video-desk`: keep
the ticket and its label. Apply the portal's `0023_ops_video_choices.sql` before this version of the worker.

## Stop it

- **Everything, now:** the switch in `/admin`, or `python -m measured_ops.worker kill
  --reason ...` on the machine. Either one is enough. Nothing new starts. An
  agent at work is cancelled within about 10 seconds and starts over when both are off. A
  write that is already going out finishes, because half a write is worse.
- **The process:** `SIGTERM`. A run in progress continues in the next worker.

## When something looks wrong

| You see | It means |
|---|---|
| `/admin` says the worker hasn't been seen | the process is down, or it can't reach the database |
| `another worker holds the lock; waiting` | an older copy is still running; it goes on by itself |
| a run "stopped 5 times" | the same write failed five times, over about 20 minutes. The error's name is in the run |
| a run "stopped 2 times" | the agent failed twice. It isn't tried again, because a pass that stops can have spent up to the run's cap |
| "it could not be handled" | the run's saved state couldn't be read. Start a new job |
| `its time passed while nothing ran` | the post was more than a day late, so it wasn't sent. Give the ticket a new time |
| `the content changed after it was shown` | the approval didn't match what was waiting; nothing ran. Start a new job |
