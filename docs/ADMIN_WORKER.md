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
| `MEASURED_OPS_POLICY_PATH`, `MEASURED_OPS_PRICES_PATH` | real use | the real tables; demo ones when unset |
| `MEASURED_OPS_TOOLS_CONFIG` | no | ticket moves and calendar blocks |
| `MEASURED_OPS_POSTING_CONFIG` | no | channels and pre-publish checks (ADR-0025) |
| `MEASURED_OPS_PLAN_CONFIG` | no | plan blocks for the weekly plan (ADR-0026) |

## Stop it

- **Everything, now:** the switch in `/admin`, or `python -m measured_ops.worker kill
  --reason ...` on the machine. Either one is enough. Nothing new starts, no model is
  called and nothing is written until both are off.
- **The process:** `SIGTERM`. A run in progress continues in the next worker.

## When something looks wrong

| You see | It means |
|---|---|
| `/admin` says the worker hasn't been seen | the process is down, or it can't reach the database |
| `another worker holds the lock; waiting` | an older copy is still running; it goes on by itself |
| a run "stopped 5 times" | the same step failed five times, over about 20 minutes. The error's name is in the run |
| `the content changed after it was shown` | the approval didn't match what was waiting; nothing ran. Start a new job |
