# Approval inbox: run it and reach it from your phone

> This is the local surface. With `MEASURED_OPS_APPROVAL_SURFACE=admin` it stays off and
> approvals happen in `/admin` (ADR-0024, `docs/ADMIN_WORKER.md`).

The inbox (C4, ADR-0017) lists the actions waiting at the supervisor's gate. You
approve or reject each one; the run resumes from its checkpoint. It runs on your own
machine, on `127.0.0.1` only, and your phone reaches it over **Tailscale Serve**
(tailnet only). **Never `tailscale funnel`**: that would put it on the public internet.

Everything in this repo is demo data. Real agents, the real policy and real secrets
live in `measured-ops-private` and your local env file.

## 1. Secrets (once)

```bash
uv sync                          # the dev group includes measured-ops[inbox,postgres]
# (outside the dev setup: uv sync --all-packages --extra inbox)
uv run python -m measured_ops.inbox hash
# type a passphrase of 12+ characters twice; it prints scrypt$131072$8$1$...
python3 -c "import secrets; print(secrets.token_urlsafe(48))"   # session secret
```

Put both in your local env file (never committed), plus where the runs are:

| Variable | Required | Default |
|---|---|---|
| `MEASURED_OPS_INBOX_PASSPHRASE_HASH` | yes, no default | |
| `MEASURED_OPS_INBOX_SESSION_SECRET` | yes, 32+ characters, no default | |
| `MEASURED_OPS_INBOX_CHECKPOINTER_URL` | no | `sqlite:///.data/ops_checkpoints.db` |
| `MEASURED_OPS_INBOX_PORT` | no | `8765` |
| `MEASURED_OPS_INBOX_LOCK_PATH` | no | `.data/inbox.lock` |
| `MEASURED_OPS_POLICY_PATH` | no | the bundled demo policy |
| `MEASURED_OPS_PRICES_PATH` | no | the bundled demo price table |
| `MEASURED_OPS_INBOX_REVISION_TIMEOUT_S` | no | `600` (one background revision) |
| `MEASURED_OPS_JUDGE_LOG_PATH` | no | `.data/judge_log.jsonl` (ids, scores, decisions; no text) |
| `MEASURED_OPS_POSTED_PATH` | no | `.data/posted.jsonl` (drafts you marked as posted) |
| `MEASURED_OPS_TOOLS_CONFIG` | no | none: approved ticket moves and calendar blocks can't run (C5, ADR-0022) |
| `MEASURED_OPS_POSTING_CONFIG` | no | none: no posts (ADR-0025); works with or without a tools config |
| `MEASURED_OPS_POSTING_ATTEMPTS_PATH` | no | `~/.measured_ops/publish_attempts` (hashed keys and post ids, no text); in Postgres instead with `MEASURED_OPS_LOGS_URL` |
| `MEASURED_OPS_LOGS_URL` | no | unset: the two JSONL files above; `postgresql://...` keeps both in Postgres (C10) |
| `MEASURED_OPS_KILL_SWITCH_PATH` | no, absolute path | `~/.measured_ops/kill_switch`: while it exists no agent runs and no approved action is executed (C10) |
| `MEASURED_OPS_INBOX_EXECUTE_TIMEOUT_S` | no | `120` (running approved actions after one decision) |
| `MEASURED_OPS_BUDGET_PATH` | no | unset: no caps; a budget table caps every run in every process that has it set; a run that crosses a cap ends as failed (C10) |

With `MEASURED_OPS_TOOLS_CONFIG` pointing at a tools config (the real one lives in
measured-ops-private), approving a ticket move or a calendar block runs it before the
page answers. Check a config first: `uv run python -m measured_ops.tools check --config
<path>` lists each server's tools and calls none of them. The config names the env vars
that hold each server's credentials; it never holds them.

With `MEASURED_OPS_POSTING_CONFIG` pointing at a posting config (the format is
`config/posting.demo.toml` in the package), `proofline propose --topic "..." --channel <alias>`
proposes a post. On a manual channel, approving it sends nothing and you paste the text. On a
Buffer channel, approving it publishes it. If the page says an earlier try may have gone out,
look at the channel first: the message has the command that allows another try.

Stop everything with `uv run python -m measured_ops.worker kill --reason "..."` and resume
with `... worker release`; `... worker status` shows the switch, the budget and where the
logs go. `... worker run` writes a digest to `outputs/digests/` at 07:00 and 21:00.

The inbox refuses to start if either secret is missing or unusable. To use your
local Postgres, set `MEASURED_OPS_INBOX_CHECKPOINTER_URL=postgresql://...` and give the
supervisor's checkpoints **their own database** (not the one the content pipeline
uses): the inbox lists every thread it finds, and skips, with an error in the log,
any it can't read. It reconnects on its own after a Postgres restart.

Rotating `MEASURED_OPS_INBOX_SESSION_SECRET` (and restarting) signs out every session.
Signing out already revokes that session on the server; restarting the inbox signs
everyone out.

## 2. Run it

```bash
uv run python -m measured_ops.inbox seed --count 3   # demo runs that pause at the gate
uv run python -m measured_ops.inbox serve            # 127.0.0.1:8765, one process
```

With the content agent (C8): `uv run proofline inbox` serves the same inbox with the
content agent (and the demo echo agent), so rejecting with feedback can revise a draft
in this process. It needs the same keys as `proofline run`. Put a topic in with
`uv run proofline propose --topic "..." --audience "..."`: it drafts one post, clip
script and lesson outline into the inbox's database and prints the run's id; the draft
then waits in the list. Until C6, that's how topics get in.

`serve` always binds `127.0.0.1` and runs one worker. Don't start it with
`uvicorn --workers N`: decisions are serialised in memory, and a second process
refuses to start (it can't take the lock file).

Check it from the machine itself:

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8765/login   # → 200
```

(`curl -I` sends `HEAD`; `/login` answers it too, but the line above checks the
same `GET` your phone sends.)

## 3. Reach it from your phone with Tailscale Serve

**Use Tailscale on the Windows host.** It's what Tailscale's WSL guide recommends and
what the phone check passed with (2026-11-14). Run Tailscale in **one** place only:
running it on both the Windows host and inside WSL 2 breaks traffic.

**Option A: Tailscale on the Windows host (recommended).**
1. Install Tailscale for Windows and sign in.
2. Check that Windows reaches the inbox in WSL. In PowerShell (`curl.exe`, not the
   `curl` alias, and `NUL` instead of `/dev/null`):
   `curl.exe -s -o NUL -w "%{http_code}" http://127.0.0.1:8765/login` → `200`.
   (WSL 2 forwards localhost to Windows by default. If this fails, check
   `localhostForwarding` in `.wslconfig`, or use option B.)
3. In PowerShell: `tailscale serve --bg --https=443 http://127.0.0.1:8765`

**Option B: Tailscale inside WSL 2 (only if Windows can't run it).**
1. Enable systemd in WSL if it isn't (`tailscaled` runs as a service): add
   `[boot]` / `systemd=true` to `/etc/wsl.conf`, then `wsl --shutdown` from PowerShell.
2. `curl -fsSL https://tailscale.com/install.sh | sh`
3. `sudo tailscale up`, then open the printed URL and sign in.
4. Rename the node on the admin console's Machines page if it clashes with Windows.
5. `sudo tailscale serve --bg --https=443 http://127.0.0.1:8765`

Then, either way:
- `tailscale serve status` shows the HTTPS address, `https://<machine>.<tailnet>.ts.net`.
- If Serve says HTTPS isn't enabled, enable MagicDNS and HTTPS certificates in the
  Tailscale admin console (DNS page), then run the serve command again.
- On your phone: install Tailscale, sign in to the same tailnet, open the address,
  sign in with your passphrase.
- Turn it off: `tailscale serve reset`.

Never run `tailscale funnel` for this port.

## 4. What to expect

- The list shows waiting actions, oldest first. Tap one for its full preview.
- Each action shows its checks (quality, injection, PII): passed or failed, with a
  plain reason such as "email found" or "link with query parameters". A failed check
  is why an action that would run on its own is waiting for you. Reasons never show
  the matched text; the preview shows the draft as written. Runs paused before the
  checks existed show "Not evaluated".
- "Cost of this run" shows tokens and dollars per agent from the price table. A
  model the table doesn't list shows "unknown".
- With LangSmith tracing on, the inbox sends traces with emails, phone numbers, SINs
  and card numbers redacted. The page itself shows the preview as written.
- **Approve** clears it to `ready` (nothing executes before C5; an `approve_draft` never
  executes: you paste the post yourself). **Reject and stop** ends the run and ignores
  any text in the box. **Revise with this feedback** (needs text, and a revision left)
  revises it (C8, ADR-0019, ADR-0020); the page shows "First draft" or "Revision 2 of 3": the page answers at once
  ("Revising…"), the agent writes a new draft in the background, and it comes back to
  the list when it's ready, at most 3 times per run. One revision runs at a time; the
  others wait as "Revision queued". Edit comes with C9.
- **Ready to paste** (link at the top) lists approved drafts, newest first: the
  LinkedIn post, the clip script and the lesson outline, each in its own box with a
  **Copy** button (if the browser won't copy, it selects the text for you). **Mark as
  posted** only records that you posted it and hides it; nothing is ever published from
  here. `proofline ready` prints the same list in the terminal.
- "In progress" lists runs not waiting for you. "Stopped" means a revision hit the
  timeout, failed, or was cut off by a restart, or an approved action failed to run
  (C5: a tool was down or refused it; your decision stands): tap **Retry**. Retrying
  never applies a change twice: executors check what's already in place first. The inbox also
  continues stopped runs once when it starts. "In progress elsewhere" is a run another
  process is working on (e.g. `proofline propose`, which gives up after the same timeout);
  it's left alone, and shows as stopped only after twice the timeout.
- "Failed (last 7 days)" lists runs that ended without a draft: the agent failed, or the
  run crossed its budget (the line says which cap). Nothing more is coming from those;
  raise the cap or propose the topic again.
- An action marked **Blocked by policy** was paused before the policy changed to
  "never". It can only be rejected.
- Tapping twice is safe: the second tap says "Already decided".
- If an answer is refused, the page says why and the run is still waiting; answer again.
- Sign-in lasts 12 hours from when you signed in. Five wrong passphrases lock sign-in
  for 15 minutes.

## 5. Troubleshooting

| Symptom | Cause |
|---|---|
| `inbox: MEASURED_OPS_INBOX_... is not set` | a secret is missing from the environment |
| `another inbox process is already running` | a second `serve`, or `--workers` > 1 |
| `PASSPHRASE_HASH can't be checked` | the hash's parameters can't run here: make a new one with `hash` |
| Phone can't load the page | the laptop is asleep or off the tailnet, or Serve is off (`tailscale serve status`) |
| Signed out unexpectedly | the inbox restarted, or 12 hours passed since sign-in |
| A run is missing from the list | it couldn't be read: the log has `can't read run <id>; skipped` |
| "Something went wrong" page | an error in the inbox: the terminal has `inbox: error on ...` with the traceback |
| Errors right after updating the code | restart the inbox after every `git pull`: a running inbox keeps the code and templates it started with |
