"""`publish_post`: the spec, the executor, the attempt record, Buffer and the wiring
(ADR-0025). Buffer is a fake transport: nothing here reaches the network."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from ops_fakes import PASSED
from posting_fakes import COMMENT, TEXT, FakeLinks, FakeService, buffer_facts, facts, post
from pydantic import ValidationError

from measured_ops.policy import ApprovalPolicy, load_policy
from measured_ops.posting import (
    ManualPublisher,
    PostHeldError,
    PublishedRef,
    PublishExecutor,
    PublishNotSentError,
    PublishRejectedError,
    PublishUncertainError,
    posting_facts_from_env,
)
from measured_ops.posting.__main__ import main
from measured_ops.posting.attempts import (
    Attempt,
    FileAttempts,
    PostgresAttempts,
    PublishAttempts,
    attempts_from_env,
)
from measured_ops.posting.buffer import BufferPublisher, buffer_channels, buffer_from_env
from measured_ops.tools.config import tools_config_from_env
from measured_ops.tools.errors import ScopeError, ToolConfigError, ToolError, ToolUnavailableError
from measured_ops.tools.mcp import build_executors, executors_from_env
from measured_ops.tools.specs import PUBLISH_POST, SPECS, ToolScope

pytestmark = pytest.mark.anyio
SENT = post(connector="buffer", first_comment=COMMENT)
KEY = PUBLISH_POST.key(SENT)

# ── the action ──────────────────────────────────────────────────────────────────────────


def test_the_preview_shows_everything_that_would_be_sent() -> None:
    assert SPECS["publish_post"] is PUBLISH_POST
    p = post(first_comment=COMMENT, kind="episode", episode=4, language="fr")
    action = PUBLISH_POST.propose("t1", p)
    assert action.target == "post:linkedin_personal"
    for shown in (TEXT, COMMENT, "linkedin_personal", "manual", "French", "episode 4"):
        assert shown in action.preview
    assert PUBLISH_POST.check(action) == p
    assert "buffer (published right after approval)" in PUBLISH_POST.preview(SENT)


@pytest.mark.parametrize(
    "change",
    [
        {"text": ""},
        {"text": "a" * 3001},
        {"text": "hidden \u202e order"},
        {"text": "bell \x07"},
        {"text": "35\u200b%"},  # a zero-width space would hide a figure from the checks
        {"first_comment": "a" * 1251},
        {"channel": "Not An Alias"},
        {"connector": "carrier_pigeon"},
        {"kind": "episode"},
        {"episode": 2},
        {"language": "de"},
        {"schedule": "later"},
    ],
)
def test_bad_params_are_refused(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        post(**change)


def test_the_key_is_the_channel_and_the_text() -> None:
    assert PUBLISH_POST.key(post(first_comment="Later.")) == PUBLISH_POST.key(SENT)
    assert PUBLISH_POST.key(post(channel="linkedin_page")) != KEY
    assert PUBLISH_POST.key(post(text="Other.")) != KEY


def test_the_channel_and_its_connector_must_be_the_configured_ones() -> None:
    scope = ToolScope(posting_channels={"linkedin_personal": "manual"})
    PUBLISH_POST.check_scope(post(), scope)
    for p in (post(channel="linkedin_page"), SENT):
        with pytest.raises(ScopeError):
            PUBLISH_POST.check_scope(p, scope)
    with pytest.raises(ScopeError):
        PUBLISH_POST.check_scope(post(), ToolScope())


def test_no_policy_can_publish_without_a_human(tmp_path: Path) -> None:
    demo = load_policy()
    assert demo.decide_type("publish_post") == "approval"
    with pytest.raises(ValidationError, match="never auto"):
        ApprovalPolicy(version=1, actions={**demo.actions, "publish_post": "auto"})
    path = tmp_path / "policy.toml"
    path.write_text('version = 1\n[actions]\npublish_post = "auto"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="never auto"):
        load_policy(path)
    # with every score passing, and even if the table doesn't mention it, it is asked about
    action = PUBLISH_POST.propose("t1", post(), risk_level="low")
    action = action.model_copy(update={"eval_scores": PASSED})
    assert ApprovalPolicy(version=1, actions={}).decide(action) == "approval"


# ── the executor ────────────────────────────────────────────────────────────────────────


@pytest.fixture
def service() -> FakeService:
    return FakeService()


@pytest.fixture
def executor(service: FakeService, tmp_path: Path) -> PublishExecutor:
    return PublishExecutor(
        buffer_facts(),
        FakeLinks(),
        {"manual": ManualPublisher(), "buffer": service},
        FileAttempts(tmp_path / "attempts"),
    )


async def test_publishes_once_then_says_already_applied(
    executor: PublishExecutor, service: FakeService
) -> None:
    done = await executor.run(SENT)
    assert (done.status, done.ref) == ("applied", "post-0")
    service.listed = False  # the record is enough, whatever the service lists
    assert (await executor.run(SENT)).status == "already_applied"
    assert service.calls == ["find", "publish"]


async def test_a_post_already_on_the_channel_is_not_sent(
    executor: PublishExecutor, service: FakeService
) -> None:
    service.posts.append((SENT.channel, SENT.text, None))
    assert (await executor.run(SENT)).status == "already_applied"
    assert "publish" not in service.calls


async def test_any_hold_refuses_before_the_service_is_asked(
    executor: PublishExecutor, service: FakeService
) -> None:
    with pytest.raises(PostHeldError, match="held by: statistic"):
        await executor.run(post(connector="buffer", text="It is 90% better."))
    with pytest.raises(PostHeldError):  # a manual post too: nobody is told to paste it
        await executor.run(post(channel="linkedin_page", text="It is 90% better."))
    assert service.calls == []


async def test_a_failed_look_never_leads_to_a_post(
    executor: PublishExecutor, service: FakeService
) -> None:
    service.fail_find = ToolUnavailableError("can't look")
    with pytest.raises(ToolUnavailableError):
        await executor.run(SENT)
    assert service.calls == ["find"]
    assert executor.attempts.get(KEY) is None


@pytest.mark.parametrize("error", [PublishRejectedError("no"), PublishNotSentError("no")])
async def test_a_definite_no_can_be_retried(
    executor: PublishExecutor, service: FakeService, error: ToolError
) -> None:
    service.fail_before = error
    with pytest.raises(type(error)):
        await executor.run(SENT)
    assert (await executor.run(SENT)).status == "applied"
    assert len(service.posts) == 1


async def test_an_unfound_attempt_is_never_sent_again_until_it_is_forgotten(
    executor: PublishExecutor,
    service: FakeService,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service.fail_before = ToolUnavailableError("timed out")
    with pytest.raises(ToolUnavailableError):
        await executor.run(SENT)
    with pytest.raises(PublishUncertainError, match=f"forget {KEY}") as caught:
        await executor.run(SENT)
    assert TEXT not in str(caught.value)
    assert service.calls.count("publish") == 1

    monkeypatch.setenv("MEASURED_OPS_POSTING_ATTEMPTS_PATH", str(tmp_path / "attempts"))
    assert main(["forget", KEY]) == 0
    assert main(["forget", KEY]) == 1  # gone
    assert main(["forget", "../../etc"]) == 1
    assert (await executor.run(SENT)).status == "applied"
    assert main(["forget", KEY]) == 1  # published: never forgotten
    assert "nothing changed" in capsys.readouterr().err


async def test_a_config_that_changed_since_the_approval_is_refused(
    executor: PublishExecutor, service: FakeService
) -> None:
    with pytest.raises(ScopeError):
        await executor.run(post(connector="manual"))
    assert service.calls == []


async def test_a_lost_record_of_success_doesnt_fail_the_post(
    executor: PublishExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(key: str, ref: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(executor.attempts, "finish", broken)
    assert (await executor.run(SENT)).status == "applied"
    assert executor.attempts.get(KEY) == Attempt()  # still open: a retry looks first


# ── the attempt record ──────────────────────────────────────────────────────────────────


@pytest.fixture(params=["file", "postgres"])
def attempts(request: pytest.FixtureRequest, tmp_path: Path) -> PublishAttempts:
    if request.param == "file":
        return FileAttempts(tmp_path / "attempts")
    url = os.environ.get("MEASURED_OPS_TEST_DATABASE_URL")
    if not url:
        if os.environ.get("CI"):
            pytest.fail("the Postgres case can't be skipped in CI")
        pytest.skip("set MEASURED_OPS_TEST_DATABASE_URL to run the Postgres case")
    return PostgresAttempts(url)


def test_attempts_start_once_finish_and_clear(attempts: PublishAttempts) -> None:
    key = os.urandom(32).hex()
    assert attempts.get(key) is None
    assert attempts.start(key)
    assert not attempts.start(key)  # one winner
    assert attempts.get(key) == Attempt()
    attempts.finish(key, "post-1")
    found = attempts.get(key)
    assert found is not None
    assert (found.ref, found.finished) == ("post-1", True)
    assert attempts.clear(key)
    assert not attempts.clear(key)


def test_a_half_written_attempt_is_still_an_attempt(tmp_path: Path) -> None:
    (tmp_path / f"{KEY}.json").write_text('{"ref', encoding="utf-8")
    assert FileAttempts(tmp_path).get(KEY) == Attempt()


def test_the_store_follows_the_environment(tmp_path: Path) -> None:
    chosen = attempts_from_env({"MEASURED_OPS_POSTING_ATTEMPTS_PATH": str(tmp_path)})
    assert isinstance(chosen, FileAttempts)
    assert chosen.folder == tmp_path


# ── Buffer ──────────────────────────────────────────────────────────────────────────────

SECRET = "demo-key-not-a-real-one"
Answer = Callable[[dict[str, Any]], httpx.Response]


def _buffer(answer: Answer) -> tuple[BufferPublisher, list[dict[str, Any]]]:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.buffer.com"
        assert request.headers["authorization"] == f"Bearer {SECRET}"
        body = json.loads(request.content)
        seen.append(body)
        return answer(body)

    env = {
        "BUFFER_API_KEY": SECRET,
        "BUFFER_ORGANIZATION_ID": "org-1",
        "DEMO_CHANNEL_ID": "chan-1",
    }
    return buffer_from_env(buffer_facts(), env, transport=httpx.MockTransport(handler)), seen


def _data(**data: Any) -> httpx.Response:
    return httpx.Response(200, json={"data": data})


def _page(*nodes: dict[str, Any], cursor: str | None = None) -> httpx.Response:
    return _data(
        posts={
            "edges": [{"node": n} for n in nodes],
            "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
        }
    )


async def test_buffer_sends_only_the_documented_fields() -> None:
    success = {"__typename": "PostActionSuccess", "post": {"id": "b1"}}
    buffer, seen = _buffer(lambda _: _data(createPost=success))
    ref = await buffer.publish(KEY, "linkedin_personal", TEXT, COMMENT)
    assert ref.id == "b1"
    assert seen[0]["variables"]["input"] == {
        "text": TEXT,
        "channelId": "chan-1",
        "schedulingType": "automatic",
        "mode": "shareNow",
        "metadata": {"linkedin": {"firstComment": COMMENT}},
    }
    await buffer.publish(KEY, "linkedin_personal", TEXT, None)
    assert "metadata" not in seen[1]["variables"]["input"]


async def test_a_first_comment_buffer_cant_post_is_left_to_the_human() -> None:
    transport = httpx.MockTransport(
        lambda _: _data(createPost={"__typename": "PostActionSuccess", "post": {"id": "b1"}})
    )
    buffer = BufferPublisher(SECRET, "org-1", {"tiktok": "chan-2"}, transport=transport)
    assert "by hand" in (await buffer.publish(KEY, "tiktok", TEXT, COMMENT)).note
    with pytest.raises(ToolConfigError):
        await buffer.publish(KEY, "linkedin_personal", TEXT, None)


def _raises(error: type[httpx.HTTPError]) -> Answer:
    def answer(_: dict[str, Any]) -> httpx.Response:
        raise error("boom")

    return answer


def _errors(code: str, status: int = 200) -> Answer:
    body = {"errors": [{"message": f"{SECRET} {TEXT}", "extensions": {"code": code}}]}
    return lambda _: httpx.Response(status, json=body)


def _refused(kind: str, message: str) -> Answer:
    return lambda _: _data(createPost={"__typename": kind, "message": message})


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (_refused("InvalidInputError", "Too long"), PublishRejectedError),
        (_refused("LimitReachedError", f"No room for {TEXT} {SECRET}"), PublishRejectedError),
        (_errors("UNAUTHORIZED"), PublishRejectedError),
        (_errors("RATE_LIMIT_EXCEEDED", 429), PublishRejectedError),
        (lambda _: httpx.Response(401), PublishRejectedError),
        (_raises(httpx.ConnectError), PublishNotSentError),
        # it may have gone out: never a "definite no"
        (_raises(httpx.ReadTimeout), ToolUnavailableError),
        (_errors("UNEXPECTED"), ToolUnavailableError),
        (_refused("SomethingNew", "Hm"), ToolUnavailableError),
        (lambda _: httpx.Response(502, text="<html>"), ToolUnavailableError),
        (lambda _: httpx.Response(200, text="not json"), ToolUnavailableError),
        (lambda _: _data(createPost=None), ToolUnavailableError),
    ],
)
async def test_buffer_errors_say_if_the_post_can_have_gone_out(
    answer: Answer, error: type[ToolError]
) -> None:
    buffer, _ = _buffer(answer)
    with pytest.raises(ToolError) as caught:
        await buffer.publish(KEY, "linkedin_personal", TEXT, COMMENT)
    assert type(caught.value) is error
    message = str(caught.value)
    assert SECRET not in message
    assert TEXT not in message
    assert "A gate stops the run" not in message
    assert SECRET not in repr(buffer)


async def test_buffer_finds_a_post_by_its_text() -> None:
    def answer(body: dict[str, Any]) -> httpx.Response:
        if body["variables"]["after"] is None:
            return _page({"id": "b1", "text": "Another."}, cursor="next")
        return _page({"id": "b2", "text": TEXT.replace("\n\n", "\n"), "externalLink": None})

    buffer, seen = _buffer(answer)
    assert await buffer.find(KEY, "linkedin_personal", TEXT) == PublishedRef("b2")
    query = seen[0]["variables"]["input"]
    assert query["organizationId"] == "org-1"
    assert query["filter"]["channelIds"] == ["chan-1"]


async def test_buffer_says_when_there_is_no_such_post_and_when_it_failed_there() -> None:
    buffer, _ = _buffer(lambda _: _page())
    assert await buffer.find(KEY, "linkedin_personal", TEXT) is None

    def failed(body: dict[str, Any]) -> httpx.Response:
        wanted = body["variables"]["input"]["filter"]["status"] == ["error"]
        return _page({"id": "b1", "text": TEXT}) if wanted else _page()

    buffer, _ = _buffer(failed)
    with pytest.raises(ToolError, match="marked as failed"):
        await buffer.find(KEY, "linkedin_personal", TEXT)


@pytest.mark.parametrize(
    "answer",
    [
        _raises(httpx.ReadTimeout),
        _errors("UNAUTHORIZED"),
        lambda _: httpx.Response(503),
        lambda _: _data(posts=None),
        lambda _: _data(posts={"edges": []}),
        lambda _: httpx.Response(200, text="not json"),
    ],
)
async def test_buffer_never_calls_a_failed_look_no_post(answer: Answer) -> None:
    buffer, _ = _buffer(answer)
    with pytest.raises(ToolError) as caught:
        await buffer.find(KEY, "linkedin_personal", TEXT)
    assert SECRET not in str(caught.value)


async def test_buffer_metrics() -> None:
    metrics = [{"type": "impressions", "name": "Impressions", "value": 12, "unit": "count"}]
    buffer, seen = _buffer(
        lambda _: _data(post={"metrics": metrics, "metricsUpdatedAt": "2026-01-02T00:00:00Z"})
    )
    found = await buffer.read_metrics(PublishedRef("b1"))
    assert found is not None
    assert (found.metrics[0].type, found.metrics[0].value) == ("impressions", 12.0)
    assert await buffer.read_metrics(PublishedRef('b1" }) { x } #')) is None
    assert await buffer.read_metrics(PublishedRef(None)) is None
    assert len(seen) == 1

    buffer, _ = _buffer(lambda _: _data(post={"metrics": None, "metricsUpdatedAt": None}))
    assert await buffer.read_metrics(PublishedRef("b1")) is None


def test_the_key_alone_lists_the_channels() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {SECRET}"
        body = json.loads(request.content)
        if "organizations" in body["query"]:
            return _data(account={"organizations": [{"id": "org-1"}]})
        assert 'channels(input: { organizationId: "org-1" })' in body["query"]
        return _data(channels=[{"id": "chan-1", "name": "Demo", "service": "linkedin"}])

    env = {"BUFFER_API_KEY": SECRET}
    assert buffer_channels(env, transport=httpx.MockTransport(answer)) == [
        "organization org-1, channel chan-1: linkedin, Demo"
    ]
    assert buffer_channels({}) == []
    refused = httpx.MockTransport(lambda _: httpx.Response(401, json={}))
    with pytest.raises(ToolError, match="HTTP 401"):
        buffer_channels(env, transport=refused)


def test_buffer_names_the_missing_variable() -> None:
    with pytest.raises(ToolConfigError, match="BUFFER_API_KEY"):
        buffer_from_env(buffer_facts(), {})


# ── wiring ──────────────────────────────────────────────────────────────────────────────

CONFIG = 'version = 1\n[channels.demo]\nplatform = "linkedin"\npersonal = false\n[author]\ntitle = "Demo Engineer"\n'


def test_posting_alone_builds_the_executor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert tools_config_from_env({}) is None
    assert posting_facts_from_env({}) is None
    path = tmp_path / "posting.toml"
    path.write_text(CONFIG, encoding="utf-8")
    monkeypatch.setenv("MEASURED_OPS_POSTING_CONFIG", str(path))
    executors = executors_from_env()
    assert executors is not None
    assert executors.types == {"publish_post"}
    assert executors.scope == ToolScope(posting_channels={"demo": "manual"})


def test_the_tools_config_can_name_the_posting_config(tmp_path: Path) -> None:
    (tmp_path / "posting.toml").write_text(CONFIG, encoding="utf-8")
    tools = tmp_path / "tools.toml"
    tools.write_text('version = 1\n[posting]\nconfig = "posting.toml"\n', encoding="utf-8")
    env = {"MEASURED_OPS_TOOLS_CONFIG": str(tools)}
    config = tools_config_from_env(env)
    assert config is not None
    assert build_executors(config, env=env).types == {"publish_post"}
    found = posting_facts_from_env(env)
    assert found is not None
    assert found.connectors() == {"demo": "manual"}


def test_a_broken_posting_config_stops_the_start(tmp_path: Path) -> None:
    with pytest.raises(ToolConfigError):
        posting_facts_from_env({"MEASURED_OPS_POSTING_CONFIG": str(tmp_path / "none.toml")})


def test_the_demo_config_sends_nothing() -> None:
    assert set(facts().connectors().values()) == {"manual"}


def test_the_worker_database_holds_the_attempts_when_no_log_url_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEASURED_OPS_TEST_DATABASE_URL", "postgresql://a@db/a")
    url = "postgresql://ops_worker@db/ops_t_1"  # nothing connects here
    for logs in ({}, {"MEASURED_OPS_LOGS_URL": " "}):
        found = attempts_from_env({"MEASURED_OPS_DB_URL": url, **logs})
        assert type(found).__name__ == "PostgresAttempts"
