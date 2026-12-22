# ADR-0024: Approvals move to /admin: it records, a worker acts

- Status: accepted (2026-12-22, Hassan's go for the build)
- Date: 2026-12-22
- Phase/Step: Phase 1 / C10 (GROW-89), after C5
- Changes: ADR-0017's surface (a second one, chosen by a setting). Its gate, its decision
  rules and `Inbox.decide` stay as they are. Closes the open points of ADR-0023 §digest
  and "revisions moved to the worker".

## Context
The local inbox works only while Hassan's own machine is on and reached through a private
network. He already has a private, signed-in `/admin` page for his sites. One place to look
is worth more than two, and an unattended week needs a worker that isn't his laptop.

A website must not run agents or hold write credentials: its functions are short-lived, and
it is the part exposed to the internet.

## Decision

**1. /admin records, the worker acts.** The page lists what waits and writes one row per
decision. One long-running process (`proofline worker`, `measured_ops.admin_worker`) polls
Postgres, resumes the paused run by its interrupt id and applies the action. Neither can do
the other's half: the page has no agent and no tool credential; the worker's database login
can read `ops.decisions` and can't insert into it (a grant, tested).

**2. Exactly one surface.** `MEASURED_OPS_APPROVAL_SURFACE=inbox` (default) or `admin`. The
local inbox refuses to start under `admin`, the worker under anything else.

**3. The bridge reuses `Inbox.decide`.** `bridge.py` adds no second way to resume a run. One
pass reads each open run's checkpoint, brings its rows up to date, acts on a recorded
decision and claims one job. The checkpoint is the truth and the rows are a projection of
it, so a crash at any point is repaired by the next pass.

**4. He approves exact content.** `payload_hash` is SHA-256 over the action's type, target,
preview and params. The page sends back the hash it showed; the database refuses another
one, and the worker compares again with the checkpoint before resuming. On a mismatch
nothing runs, the approval is withdrawn and the run fails, visibly.

**5. Fails closed.** No budget file and no policy file, no start. The kill switch is the file or the row in
/admin, whichever is on, and a switch that can't be read counts as on. With the database
unreachable the worker does nothing and logs it. A switch that is on cancels an
agent at work; a write already going out finishes. A run that stops is continued with a
growing wait. After five starts without progress it fails, or after two when the next step
is an agent's pass, because every try pays for its calls again. Each finished call is written
to `measured_ops_spend` at once, so a stopped pass counts against the run's cap; only the
call under way when it was stopped does not. Starts are counted in the database and survive a restart.

**6. One worker.** A Postgres advisory lock on its own connection. A new deploy waits for
the old one to go; a worker that loses the lock exits.

**7. The schema lives with the page**, as a migration in the Measured portal's repo. The
tests here run on a copy of it (`packages/measured_ops/tests/sql/ops_schema.sql`), as the
worker's real role. LangGraph's own tables are in a separate schema.

## Alternatives considered
- **/admin resumes the graph itself**: a serverless function would hold every tool
  credential and be cut off in the middle of a revision.
- **The worker exposes an API the page calls**: a public endpoint to defend, and a decision
  is lost when the worker is down. A row waits.
- **LangGraph's server**: a second product to run and pay for, for one user.
- **LISTEN/NOTIFY instead of polling**: saves seconds on a decision a person takes hours to
  make, and needs a fallback poll anyway.

## Consequences
- Good: approvals work from any phone he is signed in on; the worker's machine can be
  replaced without losing a run, a decision or a digest.
- Bad / cost: two repos share a schema. A change to it is a migration there and a new copy
  here. Drafts and params are now in a hosted database (row-level security, one admin, a
  13-month purge), where they used to stay on his machine. No learner data goes there.
- Accepted: approvals are acted on within one poll (5 seconds), not at once. A decision
  that arrives while its own agent is running waits for it.
- Revisit when: a second person approves, or two agents have to run at the same time.
