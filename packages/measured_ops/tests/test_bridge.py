"""The bridge between the graph and /admin (ADR-0024), on a real Postgres with the portal's
schema and the worker's real rights. The local Postgres server comes from
MEASURED_OPS_TEST_DATABASE_URL, like the other Postgres cases."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, TypedDict
from zoneinfo import ZoneInfo

import psycopg
import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langgraph.graph import END, START, StateGraph
from ops_db import OpsDb, ops_database
from tool_fakes import FakeJira, TriageStubAgent
from worker_fakes import FileJira, approval_policy, triage_executors, worker_settings

from conftest import PG_ENV
from measured_evals import Usage
from measured_evals.budget import Budget
from measured_ops import PendingAction
from measured_ops.admin_worker import (
    Wiring,
    WorkerConfigError,
    WorkerSettings,
    queue_weekly_plan,
    serve,
)
from measured_ops.agent import AgentInput, AgentOutput
from measured_ops.bridge import MAX_AGENT_TRIES, MAX_TRIES, Bridge
from measured_ops.checkpoint import open_checkpointer
from measured_ops.contracts import AgentResult, Task
from measured_ops.echo import EchoAgent
from measured_ops.inbox import server
from measured_ops.inbox.service import Inbox
from measured_ops.judge_log import NullJudgeLog
from measured_ops.killswitch import AdminKillSwitch, KillSwitch
from measured_ops.ops_store import (
    AdminPostedLog,
    AgentRow,
    LockLost,
    PgOpsStore,
    WorkerLock,
    open_store,
    payload_hash,
)
from measured_ops.posting.errors import PublishUncertainError
from measured_ops.prices import load_model_prices
from measured_ops.spend import PostgresSpendLog
from measured_ops.supervisor import build_supervisor
from measured_ops.tools.errors import ToolError

pytestmark = pytest.mark.anyio
CHILD = Path(__file__).with_name("ops_worker_child.py")
ROWS = [AgentRow("ops", "Ops stub", "agent"), AgentRow("echo", "Echo", "agent")]


@pytest.fixture(autouse=True)
def _strict_serde(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGGRAPH_STRICT_MSGPACK", "true")


@pytest.fixture
def db() -> Iterator[OpsDb]:
    url = os.environ.get(PG_ENV)
    if not url:
        if os.environ.get("CI"):
            pytest.fail(f"{PG_ENV} must be set in CI: the bridge tests can't be skipped")
        pytest.skip(f"set {PG_ENV} to run the bridge tests")
    with ops_database(url) as found:
        yield found


@asynccontextmanager
async def bridge_on(
    db: OpsDb, jira: FakeJira | None = None, tmp: Path | None = None, **kwargs: Any
) -> AsyncIterator[tuple[Bridge, PgOpsStore, FakeJira]]:
    """A bridge as the worker builds it, without the loop: tests call `tick` themselves."""
    jira = jira or FakeJira()
    policy = kwargs.pop("policy", None) or approval_policy()
    url = db.worker_url
    switch = AdminKillSwitch(KillSwitch.from_env().path, url)
    async with open_store(url) as store, open_checkpointer(url) as saver:
        await store.register(ROWS)
        spend = PostgresSpendLog(url)
        graph = build_supervisor(
            kwargs.pop("agents", None) or [TriageStubAgent(jira), EchoAgent("approve_draft")],
            policy,
            executors=kwargs.pop("executors", None) or triage_executors(jira),
            kill_switch=switch,
            budget=kwargs.pop("budget", None),
            prices=load_model_prices(),
            spend=spend,
        ).compile(checkpointer=saver)
        inbox = Inbox(
            graph,
            policy,
            callbacks=[],
            judge_log=NullJudgeLog(),
            posted=AdminPostedLog(url),
            kill_switch=switch,
        )
        kwargs.setdefault("backoff_s", 0.0)
        bridge = Bridge(
            inbox, store, kill_switch=switch, prices=load_model_prices(), spend=spend, **kwargs
        )
        try:
            yield bridge, store, jira
        finally:
            await bridge.aclose()


async def settle(bridge: Bridge, passes: int = 3) -> None:
    for _ in range(passes):
        await bridge.tick()
        await bridge.wait_idle()


def states(db: OpsDb) -> tuple[Any, ...]:
    [row] = db.sql(
        "select j.state, r.status, a.state from ops.jobs j join ops.runs r on r.job_id = j.id"
        " left join ops.approvals a on a.run_id = r.id"
    )
    return tuple(row)


async def test_a_job_becomes_a_run_and_waits_in_admin(db: OpsDb) -> None:
    async with bridge_on(db) as (bridge, _, jira):
        db.enqueue("ops", "Triage.")
        await settle(bridge)
        [item] = db.queue()
    assert item["type"] == "triage_ticket"
    assert item["goal"] == "Triage."
    assert item["target"] == "jira:DEMO-1"
    assert "In Progress" in item["preview"]
    assert states(db) == ("waiting", "waiting", "waiting")
    assert jira.writes == []


async def test_his_yes_runs_it_once_and_is_written_down(db: OpsDb) -> None:
    async with bridge_on(db) as (bridge, _, jira):
        db.enqueue("ops", "Triage.")
        await settle(bridge)
        [item] = db.queue()
        assert db.decide(item, True) == "recorded"
        await settle(bridge, 4)
    assert len(jira.writes) == 1
    assert states(db) == ("done", "succeeded", "applied")
    assert db.queue() == []
    [(tool, mode, status)] = db.sql("select tool, mode, status from ops.tool_calls")
    assert (tool, mode, status) == ("triage_ticket", "write", "ok")


async def test_a_no_with_feedback_makes_a_revision_and_a_plain_no_ends_it(db: OpsDb) -> None:
    async with bridge_on(db) as (bridge, _, jira):
        db.enqueue("ops", "Triage.")
        await settle(bridge)
        [first] = db.queue()
        assert db.decide(first, False, "Say why.") == "recorded"
        await settle(bridge)
        [second] = db.queue()
        assert second["id"] != first["id"]
        assert second["revision"] == 1
        assert db.decide(second, False) == "recorded"
        await settle(bridge)
    assert jira.writes == []
    assert {r[0] for r in db.sql("select state from ops.approvals")} == {"rejected"}
    assert db.sql("select status, revision from ops.runs") == [("succeeded", 1)]


async def test_an_approved_draft_becomes_a_post_to_paste(db: OpsDb) -> None:
    async with bridge_on(db) as (bridge, _, _):
        db.enqueue("echo", "One idea.")
        await settle(bridge)
        [item] = db.queue()
        db.decide(item, True)
        await settle(bridge)
        assert states(db) == ("done", "succeeded", "manual")
        [(post, posted_at)] = db.sql("select id, posted_at from ops.posts")
        assert posted_at is None
        assert AdminPostedLog(db.worker_url).posted() == set()
        assert db.rpc("ops_mark_posted(%s, null)", post) == "recorded"
        assert AdminPostedLog(db.worker_url).posted() == {item["id"].replace("-", "")}


async def test_nothing_runs_when_the_content_is_not_what_he_saw(db: OpsDb) -> None:
    async with bridge_on(db) as (bridge, _, jira):
        db.enqueue("ops", "Triage.")
        await settle(bridge)
        [item] = db.queue()
        db.decide(item, True)
        db.sql("alter table ops.decisions disable trigger user")
        db.sql("update ops.decisions set payload_hash = repeat('0', 64)")
        await settle(bridge)
    assert jira.writes == []
    assert states(db) == ("failed", "failed", "withdrawn")


async def test_checks_travel_with_the_action_and_a_hold_cannot_be_approved(db: OpsDb) -> None:
    async def checks(action: PendingAction) -> list[dict[str, Any]]:
        return [{"id": "link", "level": "hold", "note": "The link does not open."}]

    async with bridge_on(db, checks=checks) as (bridge, _, jira):
        db.enqueue("ops", "Triage.")
        await settle(bridge)
        [item] = db.queue()
        assert item["checks"][0]["note"] == "The link does not open."
        assert db.decide(item, True) == "held"
        await settle(bridge)
    assert jira.writes == []


async def test_checks_that_cannot_run_hold_the_action(db: OpsDb) -> None:
    async def broken(action: PendingAction) -> list[dict[str, Any]]:
        raise RuntimeError("down")

    async with bridge_on(db, checks=broken) as (bridge, _, _):
        db.enqueue("ops", "Triage.")
        await settle(bridge)
        [item] = db.queue()
        assert db.decide(item, True) == "held"
        assert db.decide(item, False) == "recorded"
        await settle(bridge)
    assert states(db) == ("done", "succeeded", "rejected")


async def test_the_switch_in_admin_stops_new_work_and_writes(db: OpsDb) -> None:
    async with bridge_on(db) as (bridge, _, jira):
        db.enqueue("ops", "Triage.")
        await settle(bridge)
        [item] = db.queue()
        db.kill(True, "looks wrong")
        db.decide(item, True)
        db.enqueue("ops", "Another.")
        await settle(bridge)
        assert jira.writes == []
        assert db.sql("select count(*) from ops.runs") == [(1,)]
        db.kill(False)
        await settle(bridge, 5)
    assert len(jira.writes) >= 1


class _SlowState(TypedDict, total=False):
    task: Task
    result: AgentResult


class SlowAgent:
    """Works until it is cancelled, and counts how often it was started."""

    name = "ops"

    def __init__(self, *, error: Exception | None = None) -> None:
        self.starts = 0
        self.cancelled = 0
        self.error = error

    def build(self) -> Any:
        async def work(state: _SlowState) -> dict[str, Any]:
            self.starts += 1
            if self.error:
                raise self.error
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
            return {}

        graph = StateGraph(_SlowState, input_schema=AgentInput, output_schema=AgentOutput)
        graph.add_node("work", work)
        graph.add_edge(START, "work")
        graph.add_edge("work", END)
        return graph.compile()


async def test_the_switch_stops_an_agent_that_is_already_working(db: OpsDb) -> None:
    agent = SlowAgent()
    async with bridge_on(db, agents=[agent]) as (bridge, _, _):
        db.enqueue("ops", "Work.")
        await bridge.tick()
        await asyncio.sleep(0.2)
        assert (agent.starts, bridge.busy) == (1, True)
        db.kill(True)
        await bridge.tick()  # one reading could be a hiccup
        await bridge.tick()
        assert (agent.cancelled, bridge.busy) == (1, False)
        assert db.sql("select status, error from ops.runs") == [("stopped", "kill switch is on")]
        await bridge.tick()
        assert agent.starts == 1
        db.kill(False)
        await bridge.tick()
        await asyncio.sleep(0.2)
        assert agent.starts == 2


async def test_an_agent_that_keeps_failing_spends_two_passes_at_most(
    db: OpsDb, caplog: pytest.LogCaptureFixture
) -> None:
    agent = SlowAgent(error=ValueError("text of the draft"))
    async with bridge_on(db, agents=[agent]) as (bridge, _, _):
        db.enqueue("ops", "Work.")
        for _ in range(4):
            await settle(bridge, 1)
            db.kill(True)  # a stop in between doesn't give the tries back
            await settle(bridge, 1)
            db.kill(False)
    assert agent.starts == MAX_AGENT_TRIES
    assert db.sql("select status, error from ops.runs") == [
        ("failed", f"stopped {MAX_AGENT_TRIES} times: ValueError")
    ]
    assert "text of the draft" not in caplog.text


class PayingAgent:
    """Makes `calls` model calls of 100 tokens per start, then fails `failures` times."""

    name = "ops"

    def __init__(self, *, calls: int = 1, failures: int = 0) -> None:
        self.calls, self.failures = calls, failures
        self.made = 0

    def build(self) -> Any:
        async def work(state: _SlowState) -> dict[str, Any]:
            usage = {"input_tokens": 90, "output_tokens": 10, "total_tokens": 100}
            for _ in range(self.calls):
                message = AIMessage("ok", usage_metadata=usage)
                await GenericFakeChatModel(messages=iter([message])).ainvoke("hi")
                self.made += 1
            if self.failures:
                self.failures -= 1
                raise ValueError("cut off")
            task = state["task"]
            return {
                "result": AgentResult(
                    task_id=task.id, agent=self.name, status="succeeded", summary="ok"
                )
            }

        graph = StateGraph(_SlowState, input_schema=AgentInput, output_schema=AgentOutput)
        graph.add_node("work", work)
        graph.add_edge(START, "work")
        graph.add_edge("work", END)
        return graph.compile()


async def test_what_a_cut_off_pass_spent_is_counted_once(db: OpsDb) -> None:
    agent = PayingAgent(calls=2, failures=1)
    async with bridge_on(db, agents=[agent]) as (bridge, _, _):
        db.enqueue("ops", "Work.")
        await settle(bridge, 1)
        await settle(bridge, 3)
    assert db.sql("select status, calls, tokens from ops.runs") == [("succeeded", 4, 400)]


async def test_a_new_try_does_not_get_a_fresh_allowance(db: OpsDb) -> None:
    agent = PayingAgent(calls=2, failures=1)
    async with bridge_on(db, agents=[agent], budget=Budget(max_calls=3)) as (bridge, _, _):
        db.enqueue("ops", "Work.")
        await settle(bridge, 4)
    assert agent.made == 3
    [(status, calls, error)] = db.sql("select status, calls, error from ops.runs")
    assert (status, calls) == ("failed", 3)
    assert error.startswith("budget:")


async def test_a_run_given_up_shows_what_it_spent(db: OpsDb) -> None:
    agent = PayingAgent(calls=1, failures=9)
    async with bridge_on(db, agents=[agent]) as (bridge, _, _):
        db.enqueue("ops", "Work.")
        await settle(bridge, 5)
    assert db.sql("select status, calls, tokens from ops.runs") == [
        ("failed", MAX_AGENT_TRIES, 100 * MAX_AGENT_TRIES)
    ]


def test_spend_of_earlier_passes_is_forgotten(db: OpsDb) -> None:
    spend = PostgresSpendLog(db.worker_url)
    usage = Usage(agent="ops", model="m", input_tokens=5)
    for pass_ in (0, 1):
        spend.add("t", pass_, usage)
    spend.add("other", 0, usage)
    spend.forget_before("t", 1)
    assert (spend.lost("t", 0), spend.lost("t", 1)) == ([], [usage])
    assert spend.lost("other", 0) == [usage]


async def test_an_error_that_says_what_to_do_is_shown(db: OpsDb) -> None:
    agent = SlowAgent(error=PublishUncertainError("look at the channel, then forget abc"))
    async with bridge_on(db, agents=[agent]) as (bridge, _, _):
        db.enqueue("ops", "Work.")
        await settle(bridge, 4)
    [(error,)] = db.sql("select error from ops.runs")
    assert error.endswith("look at the channel, then forget abc")


async def test_a_run_that_cannot_be_handled_ends_as_failed(
    db: OpsDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with bridge_on(db) as (bridge, store, _):
        db.enqueue("ops", "Triage.")
        await settle(bridge)
        assert len(db.queue()) == 1

        async def broken(action_id: str) -> None:
            raise ValueError("unreadable")

        monkeypatch.setattr(store, "decision", broken)
        await settle(bridge, MAX_TRIES)
    assert states(db) == ("failed", "failed", "withdrawn")
    [(error,)] = db.sql("select error from ops.runs")
    assert error == "it could not be handled: ValueError"


async def test_retention_takes_the_checkpoints_too(db: OpsDb) -> None:
    async with bridge_on(db) as (bridge, store, _):
        db.enqueue("ops", "Triage.")
        await settle(bridge)
        db.decide(db.queue()[0], False)
        await settle(bridge)
        assert await store.purge() == 0
        count = "select count(*) from ops_graph.checkpoints"
        assert db.sql(count)[0][0] > 0
        with psycopg.connect(db.admin_url, autocommit=True) as conn:
            conn.execute("set session_replication_role = replica")
            conn.execute("update ops.decisions set decided_at = now() - interval '14 months'")
            conn.execute("update ops.jobs set updated_at = now() - interval '14 months'")
        assert await store.purge() == 1
        assert db.sql(count) == [(0,)]


async def test_a_plain_no_goes_through_while_the_switch_is_on(db: OpsDb) -> None:
    async with bridge_on(db) as (bridge, _, _):
        db.enqueue("ops", "Triage.")
        await settle(bridge)
        [item] = db.queue()
        db.kill(True)
        db.decide(item, False)
        await settle(bridge)
    assert states(db) == ("done", "succeeded", "rejected")


async def test_a_failing_write_is_tried_again_then_given_up(db: OpsDb) -> None:
    jira = FakeJira()
    async with bridge_on(db, jira) as (bridge, _, _):
        db.enqueue("ops", "Triage.")
        await settle(bridge)
        [item] = db.queue()
        jira.error, jira.fail_next, jira.fail_only = ToolError("no"), 1, {"transition"}
        db.decide(item, True)
        await settle(bridge, 4)
        assert states(db) == ("done", "succeeded", "applied")
        assert len(jira.writes) == 1

        db.sql("delete from ops.tool_calls")
        jira.issues["DEMO-3"] = {"summary": "Next", "status": "To Do"}
        db.enqueue("ops", "Again.")
        await settle(bridge)
        [item] = db.queue()
        jira.fail_next, jira.fail_only = 10**6, None
        db.decide(item, True)
        await settle(bridge, MAX_TRIES + 3)
    [(error,)] = db.sql("select error from ops.runs where status = 'failed'")
    assert "stopped 5 times: ToolError" in error
    assert db.sql("select count(*) from ops.approvals where state = 'failed'") == [(1,)]


async def test_a_policy_that_became_never_ends_the_run_without_running_it(db: OpsDb) -> None:
    async with bridge_on(db) as (bridge, _, _):
        db.enqueue("ops", "Triage.")
        await settle(bridge)
    [item] = db.queue()
    db.decide(item, True)
    async with bridge_on(db, policy=approval_policy(triage_ticket="never")) as (bridge, _, jira):
        await settle(bridge)
    assert jira.writes == []
    assert states(db) == ("done", "succeeded", "failed")


async def test_an_agent_that_is_off_gets_no_work(db: OpsDb) -> None:
    async with bridge_on(db) as (bridge, _, _):
        db.enqueue("ops", "Triage.")
        db.sql("update ops.agents set status = 'off' where id = 'ops'")
        await settle(bridge)
    assert db.sql("select state from ops.jobs") == [("queued",)]


async def test_queueing_the_same_key_twice_makes_one_job(db: OpsDb) -> None:
    async with open_store(db.worker_url) as store:
        await store.register(ROWS)
        assert await store.find("w1/a") is None
        first = await store.enqueue("w1/a", "echo", "Do it.", {"n": 1}, "DEMO-1")
        assert await store.enqueue("w1/a", "echo", "Do it.", {"n": 1}) == first
        assert await store.find("w1/a") == first
    assert db.sql("select count(*), max(source) from ops.jobs") == [(1, "orchestrator")]


async def test_the_weekly_plan_is_queued_once_and_only_on_a_sunday(db: OpsDb) -> None:
    tz = ZoneInfo("America/Toronto")
    sunday = datetime(2027, 1, 3, 7, tzinfo=tz)
    async with open_store(db.worker_url) as store:
        await store.register([AgentRow("orchestrator", "Orchestrator", "agent")])
        assert await queue_weekly_plan(store, sunday + timedelta(days=1), tz) is None
        first = await queue_weekly_plan(store, sunday, tz)
        evening = sunday + timedelta(hours=14)
        assert first == await queue_weekly_plan(store, evening, tz)
        db.sql("update ops.jobs set state = 'failed'")
        again = await queue_weekly_plan(store, evening, tz)
        assert again != first
        assert again == await queue_weekly_plan(store, evening, tz)
        db.sql("delete from ops.jobs where state = 'failed'")
    assert db.sql("select inputs, source from ops.jobs") == [({"week": "2027-W01"}, "schedule")]


# ---- the worker process ----------------------------------------------------------------


def start_worker(db: OpsDb, path: Path, *extra: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, str(CHILD), db.worker_url, str(path), *extra],
        stderr=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
    )


def wait_for(check: Any, proc: subprocess.Popen[bytes] | None = None, seconds: float = 40) -> Any:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        found = check()
        if found:
            return found
        if proc is not None and proc.poll() is not None:
            assert proc.stderr is not None
            raise AssertionError(proc.stderr.read().decode()[-3000:])
        time.sleep(0.1)
    raise AssertionError("timed out")


async def test_the_decision_survives_a_dead_worker_and_runs_exactly_once(
    db: OpsDb, tmp_path: Path
) -> None:
    """Pause, kill the worker, decide while nothing runs, start another that dies right
    after the write, start a third: the ticket moved once."""
    path = tmp_path / "tracker.json"
    first = start_worker(db, path)
    try:
        wait_for(lambda: db.sql("select 1 from ops.agents"), first)
        db.enqueue("ops", "Triage.")
        [item] = wait_for(db.queue, first)
    finally:
        first.kill()
        first.wait()
    assert db.decide(item, True) == "recorded"

    dying = start_worker(db, path, "die")
    assert dying.wait(timeout=40) == -9
    assert states(db)[2] != "applied"

    third = start_worker(db, path)
    try:
        wait_for(lambda: states(db)[2] == "applied", third)
    finally:
        third.terminate()
        assert third.wait(timeout=20) == 0  # asked to stop, it stops cleanly
    assert len(FileJira(path).writes) == 1
    [(status,)] = db.sql("select status from ops.tool_calls")
    assert status == "already_applied"  # the third one found the write and didn't repeat it


async def test_only_one_worker_holds_the_lock(db: OpsDb) -> None:
    one, two = WorkerLock(db.worker_url), WorkerLock(db.worker_url)
    assert await one.try_acquire()
    assert not await two.try_acquire()
    await two.release()
    await one.check()
    db.sql("select pg_terminate_backend(pid) from pg_stat_activity where usename = 'ops_worker'")
    with pytest.raises(LockLost):
        await one.check()
    assert await two.try_acquire()
    await two.release()


async def test_an_unreachable_database_runs_nothing_and_says_so(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stop = asyncio.Event()
    agent = TriageStubAgent(FakeJira())
    settings = worker_settings("postgresql://ops_worker:hunter2@127.0.0.1:1/ops")
    run = asyncio.create_task(
        serve(settings, lambda _: Wiring([agent]), rows=ROWS, retry_s=0.05, stop=stop)
    )
    await asyncio.sleep(0.5)
    stop.set()
    assert await asyncio.wait_for(run, 20) == 0
    assert agent.runs == 0
    assert "the database can't be used" in caplog.text
    assert "hunter2" not in caplog.text


# ---- settings --------------------------------------------------------------------------


def test_the_worker_needs_the_admin_surface_a_budget_and_a_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(WorkerConfigError, match="APPROVAL_SURFACE=admin"):
        WorkerSettings.from_env()
    monkeypatch.setenv("MEASURED_OPS_APPROVAL_SURFACE", "admin")
    with pytest.raises(WorkerConfigError, match="without a cap"):
        WorkerSettings.from_env()
    budget = tmp_path / "budget.toml"
    budget.write_text("version = 1\n[run]\nmax_calls = 5\n")
    monkeypatch.setenv("MEASURED_OPS_BUDGET_PATH", str(budget))
    with pytest.raises(WorkerConfigError, match="demo policy"):
        WorkerSettings.from_env()
    policy = tmp_path / "policy.toml"
    policy.write_text("version = 1\n[actions]\npublish_post = 'approval'\n")
    monkeypatch.setenv("MEASURED_OPS_POLICY_PATH", str(policy))
    with pytest.raises(WorkerConfigError, match="MEASURED_OPS_DB_URL"):
        WorkerSettings.from_env()
    monkeypatch.setenv("MEASURED_OPS_DB_URL", "postgresql://ops_worker@db/ops")
    assert WorkerSettings.from_env().budget.max_calls == 5


def test_the_local_inbox_steps_aside_for_admin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MEASURED_OPS_APPROVAL_SURFACE", "admin")
    monkeypatch.setenv("MEASURED_OPS_INBOX_CHECKPOINTER_URL", f"sqlite:///{tmp_path / 'cp.db'}")
    assert server.serve([EchoAgent()]) == 2
    assert "approvals happen in /admin" in capsys.readouterr().err


def test_an_unreadable_switch_counts_as_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEASURED_OPS_DB_URL", "postgresql://x:secret@127.0.0.1:1/ops")
    switch = KillSwitch.from_env()
    assert switch.engaged()
    assert "secret" not in (switch.reason() or "")


def test_the_hash_covers_everything_he_approves() -> None:
    action = PendingAction(
        task_id="0" * 32, type="t", target="x", preview="é\n", risk_level="low", params={"b": 1}
    )
    assert payload_hash(action) == payload_hash(action.model_copy(update={"id": "1" * 32}))
    for change in ({"type": "u"}, {"target": "y"}, {"preview": "e"}, {"params": {"b": 2}}):
        assert payload_hash(action.model_copy(update=change)) != payload_hash(action)
