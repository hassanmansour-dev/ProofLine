# ADR-0026: The orchestrator plans the week by order and free time, and assigns tasks

- Status: accepted (Hassan's go, 2026-12-22)
- Date: 2026-12-22
- Phase/Step: Phase 1 / C6 (GROW-85)

## Context
GROW-85: the orchestrator respects plan blocks, moves slipped tickets instead of cramming,
plans by order and available time and never by deadlines, and produces the Sunday review
draft. Done when an e2e test generates a plan for a sample week and dispatches to stub
agents. C5 (ADR-0022) gives it read ports for Jira and a personal calendar, and calendar
blocks as an approved action. Open questions:

1. Does planning need a model?
2. How can it be sure that work hours are never scheduled?
3. How does a planned ticket reach an agent, without agents that start each other in a loop?
4. What happens when the same week is planned twice?
5. Ticket and event titles are written by anyone. Where may they end up?

## Decision

**1. Plain Python, no model** (`measured_ops.planning`). `plan_week(config, week, issues,
events=, last_week=, now=)` is pure: the same week in gives the same plan out.
`OrchestratorAgent` is an ordinary agent (ADR-0014) around it: read ports in, proposals out.

**2. Time comes from config, not from exclusions.** `plan.toml` lists weekly blocks (day,
local start and end, label, `work` or `review`). Free time is the `work` blocks minus busy
events, so an hour nobody listed can't be produced. `review` blocks are shown, never filled.
Arithmetic is in UTC, so a clock-change week gives real hours; a wall-clock time that the
spring change skips becomes the moment of the jump. The real file is private, named by
`MEASURED_OPS_PLAN_CONFIG`.

**3. Order, one block each, move the rest.** Tickets come from one configured JQL, in its
order. A ticket gets one whole block of `block_minutes`, or an agent, or moves to a later
week with the reason ("no whole block is left", "the weekly limit is N tickets"). Nothing is
shortened. No due date exists in the read port, and a JQL that names one is refused at load.
Tickets with a configured blocked status or label are listed and take no time.

**4. The calendar is the memory.** A block's title is `KEY title [2026-W49]`. An event of
that shape that is still ahead means the ticket is already placed: it is kept. One that has
passed, for a ticket that is still open, means it slipped: the ticket gets one new block in
its normal place in the order.

**5. Three proposals, at most 10 per result:**
- `approve_plan` (policy: approval): the review draft in Markdown. No spec and no executor,
  like `approve_draft`: approving it runs nothing;
- `schedule_calendar_block` (approval), unchanged from C5, one per ticket;
- `assign_task` (new, policy: auto in the demo): one task for one agent.
What doesn't fit in 10 is named in the draft and sent when the week is planned again.

**6. `assign_task`** renders its preview from its params (agent, goal, inputs, issue, week)
like every spec. Its executor holds a `JobQueue` port (`find`, `enqueue`) and looks before it
writes. The key is agent + ticket + ISO week, so a retry, a second plan or a renamed ticket
never queues it twice; without a ticket and a week it is the whole content. It is "auto"
because it only creates internal work: every action that work proposes is gated on its own.
Three limits keep it from looping:
- only agents a label route in the plan config names are in scope (`ToolScope.agents`);
- the orchestrator itself is always refused, whatever the config says;
- the supervisor refuses `assign_task` from any agent but the orchestrator.

**7. Titles are data.** Bounded, on one line, without invisible characters; escaped in the
draft; without links or markup in a calendar title; and inside a JSON code block in an
`assign_task` preview, unescaped, so the eval node's injection check sees the text as the
agent will. A title that gives orders fails that check and the task waits for a person
(ADR-0018). The goal an agent gets is config text plus the ticket key; the title is an input.
Other calendar events are only "busy time": their titles never appear.

**8. Feedback fails the revision.** Nothing here can read a sentence, and planning again
would propose the same week, so a revision task ends as a failed result that says what to
change (order, labels, plan blocks) before asking for a new plan.

## Alternatives considered
- **A model that plans** — costs money each week, can't be tested for "never outside plan
  blocks", and reads untrusted titles as text to reason about.
- **Work hours as an exclusion list** — one missing row schedules a personal task at work.
- **Shorter blocks when the week is full** — that is cramming, the thing GROW-85 rules out.
- **A table of past plans** — a second source of truth beside the calendar, wrong as soon as
  a block is moved by hand.
- **The orchestrator calls agents itself** — no gate, no budget and no record per task; a
  queued job runs through the same supervisor as one typed by hand.
- **`assign_task` needs approval** — a tap to start a draft that itself needs a tap.

## Consequences
- Good: the choice of what to do next is readable and testable; the first agent work starts
  without being typed; planning twice is safe.
- Bad / cost: every ticket is one block, there are no estimates; all-day events have no
  times in the read port, so they are counted in the draft and not subtracted; if a week is
  planned again while old block proposals still wait, both can be approved at different
  times; tasks the previous week queued are queued again if the ticket still matches the
  JQL, so an agent's tickets should leave that status once they are in progress.
- The week starts from a job with agent `orchestrator`. Starting that job every Sunday, the
  Postgres `JobQueue` and running queued jobs belong to the worker.
- Revisit when: tickets carry estimates; the read port gives all-day dates or issue links;
  another agent has a real reason to assign work.
