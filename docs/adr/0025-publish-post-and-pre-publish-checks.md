# ADR-0025: `publish_post` and the pre-publish checks

- Status: accepted (Hassan's go, 2026-12-22)
- Date: 2026-12-22
- Phase/Step: outside the current plan step, approved explicitly by Hassan

## Context
Until now nothing was ever published: the content agent proposes `approve_draft`, and Hassan
pastes the post himself (ADR-0019, ADR-0020). He now wants an approved post to go out on its
own, on some channels, after his approval. A public post under his name can't be taken back,
so three things must hold: what he approves is exactly what is sent, a post that breaks a
rule is never sent, and nothing is ever sent twice.

The posting service considered first is Buffer. Its API has no idempotency key; its docs say
to look for the post before retrying a request that timed out.

## Decision
1. **A new action type, `publish_post`.** One post on one channel, with typed params, and a
   preview that renders all of them (ADR-0022's rule). `approve_draft` is unchanged and never
   gets an executor. The approval names the connector too: if the config moves a channel from
   manual to Buffer after the approval, the action is refused.
2. **Never "auto".** `ApprovalPolicy` refuses to load a table that says so. A code rule, not a
   default: a wrong line in a private table must not publish.
3. **Ten checks, `ok` / `warn` / `hold`** (the tenth keeps business offers off personal
   channels)**:** email footer, statistic, job title, link, book
   price, episode order, length, hashtags, French. Rules in code, facts in a TOML config; the
   real config is private. They run for the approval page (`ActionChecks`) and **again in the
   executor**, where any hold refuses. A link can break, and the config can change, between
   the two. A tenth keeps
   business offers (`business_terms`, e.g. a workshop) off channels marked `personal`. All
   of them always report, so he sees what was looked at.
   - A figure passes only if the config lists it with a source. Figures are compared by value
     (`35%` = `35 percent` = `35 pour cent`). Small counts and durations are not figures here.
   - The link check reads an address that came from a draft, so it is written against SSRF:
     https names only, every resolved address public, the connection goes to the address that
     was checked, each redirect goes through the same rules, 10 seconds in total. 401, 403,
     429 and 999 are a warning: some sites refuse automated visits.
4. **At most once, and it stops when unsure.** The executor looks for the post, records an
   attempt, then publishes. Only an error that promises nothing went out removes the record.
   A later try with an open attempt looks again; if it finds nothing it raises
   `PublishUncertainError` and sends nothing until a human has looked at the channel and run
   `python -m measured_ops.posting forget KEY`. A missed post is a small problem; the same post
   twice is a public one. The record holds a hash, a time and the post's id. It lives in
   Postgres when `MEASURED_OPS_LOGS_URL` is set, else in files. **Where the disk doesn't
   survive a restart, Postgres is required** for this guarantee.
5. **Manual is the default connector.** It sends nothing: the outcome is "manual" and he posts
   the text himself. `Execution.status` gains "manual" (`ActionOutcome` already had it).
6. **Buffer, off by default** (`[buffer] enabled`), over its GraphQL API with `httpx`, now a
   direct dependency (it was already installed through LangGraph). The config names the env
   vars for the key, the organization and each channel's id.
7. **The content agent** proposes one `publish_post` when its task names a `channel`. It is
   given the channel map; it reads no config. The text is plain (LinkedIn shows Markdown as
   typed) and the sources' links go to the first comment.
8. **Models.** The writer moves to `claude-sonnet-5-6` and the critic to `claude-fable-5-2`,
   priced from Anthropic's pricing page on 2026-12-22. Both always think and thinking counts
   toward `max_tokens`, so both limits are now 16,000. Fable 5.2 needs an account with 30-day
   data retention.

### What is not confirmed about Buffer
Its docs could only be read through a search tool, and no request was ever sent to it.
- Read in the docs: `createPost` with `text`, `channelId`, `schedulingType: automatic`, `mode:
  shareNow`; the result union; `metadata.linkedin.firstComment` (≤ 1,250 characters, a paid
  feature); `posts` with its filter and sort; `post { metrics }` (personal keys, early and
  experimental); the error codes.
- Not confirmed: whether `assets` and `needsApproval`, marked required in the reference and
  absent from every example, can be left out; what happens to a first comment on a plan
  without the feature; whether Buffer changes stored text (it may shorten links). A changed
  text would hide a post from the look, and the attempt record then stops the retry.
- "applied" means Buffer accepted the post and is sending it. LinkedIn can still refuse it.
- The look reads the 100 newest posts of the channel.

## Alternatives considered
- **An executor for `approve_draft`.** Its preview holds three pieces and its approvals mean
  "I will paste this". Changing what an existing approval does is the worst way to start.
- **Retry on a timeout and accept a rare double post.** Rejected: it is public.
- **Checks only on the approval page.** They would go stale, and another surface could skip
  them.
- **An LLM to judge the title, the figures or the French.** It would cost money on each view
  and could be talked out of a hold by the text it reads. The French check only warns.
- **LinkedIn's own API.** It needs an approved app and per-member tokens. The `Publisher` port
  leaves room for it.

## Consequences
- The checks are nets, not proof: a figure in words ("half of them"), a title in an unusual
  sentence or a bare domain without `https://` can get past them. His reading still decides.
- An uncertain post needs him at a terminal. Rare, and on purpose.
- Not built: posting at a set time, images, editing or deleting a post, email sending, and
  marking an episode as published in the config (he does it by hand; until then the next
  episode is held).
- Before Buffer is turned on for real: one supervised post on a test channel.
