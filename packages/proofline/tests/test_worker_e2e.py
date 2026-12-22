"""`proofline worker` end to end (ADR-0024, ADR-0025): a job typed in /admin becomes a post
that waits with its checks, his yes makes it ready to copy, and he marks it as posted. The
real wiring, a real Postgres with the portal's schema, fake models and a fake link check."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
from collections.abc import Iterator
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from measured_ops import admin_worker
from measured_ops.posting.links import HttpLinkChecker, LinkResult
from measured_ops.tools.errors import ToolConfigError
from proofline import cli
from proofline.worker import build_wiring
from tests.conftest import PG_ENV
from tests.fakes import FakeLLM, make_critique, make_deps, make_draft, make_outline

CONFIG = files("measured_ops") / "config"


def _ops_db() -> Any:
    """measured_ops' own test helper: its test folder isn't a package."""
    path = Path(__file__).parents[2] / "measured_ops" / "tests" / "ops_db.py"
    spec = importlib.util.spec_from_file_location("ops_db", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["ops_db"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def db() -> Iterator[Any]:
    url = os.environ.get(PG_ENV)
    if not url:
        if os.environ.get("CI"):
            pytest.fail(f"{PG_ENV} must be set in CI: the worker e2e can't be skipped")
        pytest.skip(f"set {PG_ENV} to run the worker e2e")
    with _ops_db().ops_database(url) as found:
        yield found


async def _until(check: Any, seconds: float = 20) -> Any:
    for _ in range(int(seconds / 0.1)):
        found = check()
        if found:
            return found
        await asyncio.sleep(0.1)
    raise AssertionError("timed out")


@pytest.mark.anyio
async def test_from_a_typed_job_to_a_post_he_marked_as_posted(
    db: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def opens(self: HttpLinkChecker, url: str) -> LinkResult:
        return LinkResult("ok")

    monkeypatch.setattr(HttpLinkChecker, "check", opens)
    for name, value in {
        "LANGGRAPH_STRICT_MSGPACK": "true",
        "MEASURED_OPS_APPROVAL_SURFACE": "admin",
        "MEASURED_OPS_DB_URL": db.worker_url,
        "MEASURED_OPS_LOGS_URL": db.worker_url,
        "MEASURED_OPS_POLICY_PATH": str(CONFIG / "approval_policy.demo.toml"),
        "MEASURED_OPS_BUDGET_PATH": str(CONFIG / "budget.demo.toml"),
        "MEASURED_OPS_POSTING_CONFIG": str(CONFIG / "posting.demo.toml"),
    }.items():
        monkeypatch.setenv(name, value)
    llm = FakeLLM().queue(make_outline(), make_draft(), make_critique(9))
    settings = admin_worker.WorkerSettings.from_env()
    wire, rows, judge_log = build_wiring(make_deps(tmp_path, llm))
    stop = asyncio.Event()
    worker = asyncio.create_task(
        admin_worker.serve(settings, wire, rows=rows, judge_log=judge_log, poll_s=0.1, stop=stop)
    )
    try:
        await _until(lambda: db.sql("select 1 from ops.worker"))
        db.enqueue(
            "content",
            "LinkedIn post: loops need exits",
            {"topic": "Loops need exits", "audience": "devs", "channel": "linkedin_page"},
        )
        [item] = await _until(db.queue)
        assert (item["type"], item["target"]) == ("publish_post", "post:linkedin_page")
        assert item["params"]["connector"] == "manual"
        assert len(item["checks"]) == 11
        assert {c["level"] for c in item["checks"]} <= {"ok", "warn"}, item["checks"]
        assert db.decide(item, True) == "recorded"

        [(post, channel, connector, posted_at)] = await _until(
            lambda: db.sql("select id, channel, connector, posted_at from ops.posts")
        )
        assert (channel, connector, posted_at) == ("linkedin_page", "manual", None)
        await _until(lambda: db.sql("select 1 from ops.runs where status = 'succeeded'"))
        assert db.rpc("ops_mark_posted(%s, 'https://example.com/p')", post) == "recorded"
        [shown] = db.rpc("ops_overview()")["posts"]
        assert shown["url"] == "https://example.com/p"
        assert db.rpc("ops_overview()")["worker"]["note"] in ("idle", "working")
    finally:
        stop.set()
        assert await asyncio.wait_for(worker, 20) == 0
    # Worker-owned tables landed in its own schema, never beside the site's.
    tables = db.sql("select schemaname from pg_tables where tablename like 'measured_ops%%'")
    assert {t[0] for t in tables} == {"ops_graph"}


def test_the_worker_command_refuses_without_the_admin_surface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "build_deps", lambda settings: make_deps(tmp_path, FakeLLM()))
    result = CliRunner().invoke(cli.app, ["worker"])
    assert result.exit_code == 2
    assert "MEASURED_OPS_APPROVAL_SURFACE=admin" in result.output


def test_a_plan_without_tools_stops_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEASURED_OPS_PLAN_CONFIG", str(CONFIG / "plan.demo.toml"))
    with pytest.raises(RuntimeError, match="MEASURED_OPS_TOOLS_CONFIG"):
        build_wiring(make_deps(tmp_path, FakeLLM()))


def test_a_plan_for_an_unknown_agent_stops_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    demo = (CONFIG / "plan.demo.toml").read_text("utf-8")
    plan = tmp_path / "plan.toml"
    plan.write_text(demo.replace('agent = "content"', 'agent = "nobody"'), "utf-8")
    monkeypatch.setenv("MEASURED_OPS_PLAN_CONFIG", str(plan))
    monkeypatch.setenv("MEASURED_OPS_TOOLS_CONFIG", str(CONFIG / "tools.demo.toml"))
    with pytest.raises(ToolConfigError):
        build_wiring(make_deps(tmp_path, FakeLLM()))
