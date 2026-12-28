"""Posts from tickets, and posts with a date (ADR-0029): what a ticket says, what is queued,
when it goes out, what the ticket is told and what is deleted. Jira, Drive and the storage are
fakes behind their real HTTP clients; the database is real. Every value here is made up."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from ops_db import OpsDb, ops_database
from posting_fakes import FakeLinks, FakeService, PostStubAgent, buffer_facts, facts, post
from pydantic import ValidationError
from test_bridge import bridge_on, settle, states
from worker_fakes import approval_policy

from conftest import PG_ENV
from measured_ops.intake import Intake, IntakeConfig, intake_from_env
from measured_ops.intake.clients import Drive, Jira, Storage, as_doc
from measured_ops.intake.ticket import TicketProblem, plain_text, read_ticket
from measured_ops.ops_store import AgentRow, open_store
from measured_ops.posting import PublishExecutor, PublishNotSentError
from measured_ops.posting.attempts import FileAttempts
from measured_ops.posting.buffer import BufferPublisher
from measured_ops.tools.errors import ToolConfigError
from measured_ops.tools.executors import Executors
from measured_ops.tools.specs import PUBLISH_POST, ToolScope

pytestmark = pytest.mark.anyio
ZONE = ZoneInfo("America/Toronto")
NOW = datetime(2027, 1, 4, 12, tzinfo=UTC)
PLATFORMS = {"linkedin": "linkedin_personal", "tiktok": "tiktok", "youtube": "youtube"}
CLIP = b"not really a video"


@pytest.fixture
def db() -> Iterator[OpsDb]:
    url = os.environ.get(PG_ENV)
    if not url:
        if os.environ.get("CI"):
            pytest.fail(f"{PG_ENV} must be set in CI: these tests can't be skipped")
        pytest.skip(f"set {PG_ENV} to run the intake tests")
    with ops_database(url) as found:
        yield found


def text(value: str, **more: Any) -> dict[str, Any]:
    return {"type": "text", "text": value, **more}


def doc(*lines: str | dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "doc",
        "content": [
            line if isinstance(line, dict) else {"type": "paragraph", "content": [text(line)]}
            for line in lines
        ],
    }


def read(*lines: str | dict[str, Any], summary: str = "A sample") -> Any:
    return read_ticket("DEMO-1", summary, doc(*lines), PLATFORMS, ZONE)


# ---- the ticket ------------------------------------------------------------------------


def test_the_caption_is_taken_word_for_word() -> None:
    para = {
        "type": "paragraph",
        "content": [
            text("Bold *stays* as typed", marks=[{"type": "strong"}]),
            {"type": "hardBreak"},
            text("1_000 [not] a <link>  #ai "),
            {"type": "emoji", "attrs": {"text": "🤖"}},
        ],
    }
    items = [{"type": "listItem", "content": doc(x)["content"]} for x in ("one", "two")]
    ticket = read(
        "Platforms: LinkedIn, TikTok and YouTube",
        "Post at: 2027-01-05 9:00 am",
        "Video: episode 4.mp4",
        "Notes nobody posts",
        "Caption:",
        para,
        {"type": "bulletList", "content": items},
        "Video: this line is part of the caption",
    )
    assert ticket.text == (
        "Bold *stays* as typed\n1_000 [not] a <link>  #ai 🤖\n\n- one\n- two\n\n"
        "Video: this line is part of the caption"
    )
    assert ticket.channels == ("linkedin_personal", "tiktok", "youtube")
    assert ticket.post_at == datetime(2027, 1, 5, 9, tzinfo=ZONE)
    assert (ticket.video.kind, ticket.video.ref, ticket.title) == (
        "file",
        "episode 4.mp4",
        "A sample",
    )


def test_the_fields_can_share_one_paragraph_and_the_video_can_be_a_link() -> None:
    card = {
        "type": "inlineCard",
        "attrs": {"url": "https://drive.google.com/file/d/abcdefghijk/view"},
    }
    lines = [text("platform: linkedin"), {"type": "hardBreak"}, text("Video: "), card]
    ticket = read({"type": "paragraph", "content": lines}, "Caption: Words.")
    assert (ticket.video.kind, ticket.video.ref) == ("file", "abcdefghijk")
    assert (ticket.text, ticket.post_at) == ("Words.", None)
    assert read("Platforms: linkedin", "Video: make it", "Caption: W.").video.kind == "make"


@pytest.mark.parametrize(
    ("lines", "says"),
    [
        ((), '"Caption:"'),
        (("Platforms: LinkedIn",), '"Caption:"'),
        (("Platforms: LinkedIn", "Caption:"), "nothing under"),
        (("Caption: Words.",), '"Platforms:"'),
        (("Platforms: myspace", "Caption: Words."), "myspace"),
        (("Platforms: LinkedIn", "Post at: Tuesday", "Caption: Words."), "Tuesday"),
        (("Platforms: LinkedIn", "Video: https://example.com/a", "Caption: W."), "Google Drive"),
        (("Platforms: LinkedIn", "Language: Arabic", "Caption: W."), "English or French"),
        (("Platforms: LinkedIn", "Caption: W.", {"type": "mediaSingle"}), "mediaSingle"),
    ],
)
def test_a_ticket_that_cannot_be_a_post_says_why(lines: Any, says: str) -> None:
    with pytest.raises(TicketProblem, match=says):
        read(*lines)


def test_an_empty_description_has_no_text() -> None:
    assert plain_text(None) == ""


# ---- the services ----------------------------------------------------------------------


@pytest.fixture(scope="module")
def drive_key() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return json.dumps({"client_email": "reader@example.com", "private_key": pem.decode()})


class World:
    """Jira, Google Drive and the storage behind one HTTP transport."""

    def __init__(self) -> None:
        self.issues: list[dict[str, Any]] = []
        self.files: list[dict[str, Any]] = []
        self.listed: list[list[str]] = []  # the folders each question to Drive was about
        self.comments: list[tuple[str, str]] = []
        self.stored: dict[str, tuple[bytes, str]] = {}  # path → bytes, created_at
        self.jira_status = 200
        self.downloads = 0
        self.said: list[dict[str, Any]] = []  # every comment, oldest first
        self.search: list[dict[str, Any]] | None = None  # what a search still says, if it lags
        self.opened = 0

    def say(self, key: str, body: Any) -> str:
        """A comment on a ticket, by anyone. `body` is text or a tree."""
        tree = as_doc(body) if isinstance(body, str) else body
        self.said.append({"id": str(100 + len(self.said)), "key": key, "body": tree})
        return str(self.said[-1]["id"])

    def ticket(self, key: str, *lines: str) -> None:
        self.issues = [i for i in self.issues if i["key"] != key]
        self.issues.append({"key": key, "fields": {"summary": "S", "description": doc(*lines)}})

    def video(
        self,
        name: str,
        *,
        size: int = len(CLIP),
        file_id: str = "drivefile01",
        folder: str = "demofolder01",
        md5: str = hashlib.md5(CLIP, usedforsecurity=False).hexdigest(),
    ) -> None:
        meta = {"id": file_id, "name": name, "size": str(size), "mimeType": "video/mp4"}
        at = f"2027-01-01T00:00:{len(self.files):02}Z"
        self.files.insert(0, {**meta, "md5Checksum": md5, "parents": [folder], "modifiedTime": at})

    def folder(self, name: str, file_id: str, parent: str = "demofolder01") -> str:
        kind = "application/vnd.google-apps.folder"
        self.files.append({"id": file_id, "name": name, "mimeType": kind, "parents": [parent]})
        return file_id

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == "jira.example.com":
            assert request.headers["authorization"].startswith("Basic ")
            if self.jira_status != 200:
                return httpx.Response(self.jira_status)
            if path.endswith("/comment"):
                key = path.split("/")[-2]
                if request.method == "GET":
                    mine = [c for c in reversed(self.said) if c["key"] == key]
                    return httpx.Response(200, json={"comments": mine})
                body = json.loads(request.content)["body"]
                self.comments.append((key, plain_text(body).replace("\n\n", " ")))
                self.say(key, body)
                return httpx.Response(201, json={"id": "1"})
            if path.endswith("/issue"):
                fields = json.loads(request.content)["fields"]
                assert fields["project"] == {"key": "DEMO"}
                assert fields["issuetype"]["name"]
                key = f"DEMO-{50 + len(self.issues)}"
                self.issues.append({"key": key, "fields": fields})
                self.opened += 1
                return httpx.Response(201, json={"key": key})
            if request.method == "PUT":
                issue = next(i for i in self.issues if i["key"] == path.split("/")[-1])
                change = json.loads(request.content)
                issue["fields"].update(change.get("fields", {}))
                for label in change.get("update", {}).get("labels", []):
                    have = set(issue["fields"].setdefault("labels", []))
                    have = have | {label["add"]} if "add" in label else have - {label["remove"]}
                    issue["fields"]["labels"] = sorted(have)
                return httpx.Response(204)
            if request.method == "GET" and "/issue/" in path:
                issue = next((i for i in self.issues if i["key"] == path.split("/")[-1]), None)
                if issue is None:
                    return httpx.Response(404)
                category = {"statusCategory": {"key": issue.get("category", "new")}}
                have = issue["fields"].get("labels", [])
                fields = {"labels": have, "status": category}
                return httpx.Response(200, json={"key": issue["key"], "fields": fields})
            jql = request.url.params["jql"]
            if "not in" in jql:
                out = set(re.findall(r'"([^"]+)"', jql.split("not in")[1]))
                rest = [
                    i for i in self.issues if not out & set(i["fields"].get("labels", ["post"]))
                ]
                return httpx.Response(200, json={"issues": rest})
            [label] = re.findall(r'labels = "([^"]+)"', jql)
            known = self.issues if self.search is None else self.search
            found = [i for i in known if label in i["fields"].get("labels", ["post"])]
            return httpx.Response(200, json={"issues": found})
        if host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "g"})
        if host == "www.googleapis.com":
            if request.url.params.get("alt") == "media":
                self.downloads += 1
                return httpx.Response(200, content=CLIP)
            wanted = re.findall(r"'([^']+)' in parents", request.url.params["q"])
            self.listed.append(wanted)
            inside = [f for f in self.files if f["parents"][0] in wanted]
            start = int(request.url.params.get("pageToken", "0"))
            page = {"files": inside[start : start + 2]}  # two at a time: every list has pages
            more = {"nextPageToken": str(start + 2)} if inside[start + 2 :] else {}
            return httpx.Response(200, json={**page, **more})
        if path == "/auth/v1/token":
            return httpx.Response(200, json={"access_token": "s", "expires_in": 3600})
        assert request.headers["authorization"] == "Bearer s"
        name = path.rsplit("/", 1)[-1]
        if path.startswith("/storage/v1/object/list/"):
            rows = [{"name": n, "created_at": at} for n, (_, at) in self.stored.items()]
            return httpx.Response(200, json=rows)
        if path.startswith("/storage/v1/object/sign/"):
            return httpx.Response(200, json={"signedURL": f"/object/sign/v/{name}?token=t"})
        if request.method == "DELETE":
            for gone in json.loads(request.content)["prefixes"]:
                del self.stored[gone]
            return httpx.Response(200, json=[])
        self.stored[name] = (request.content, NOW.isoformat())
        return httpx.Response(200, json={"Key": name})


CONFIG = IntakeConfig.model_validate(
    {
        "version": 1,
        "time_zone": "America/Toronto",
        "platforms": PLATFORMS,
        "jira": {"site": "https://jira.example.com", "project": "DEMO", "label": "post"},
        "drive": {"folder": "demofolder01"},
        "storage": {"url": "https://db.example.com", "bucket": "v", "email": "w@example.com"},
    }
)


def all_channels() -> Any:
    channels = buffer_facts().model_dump()["channels"]
    for name in ("tiktok", "youtube"):
        channels[name] = {"platform": name, "connector": "manual"}
    return facts(channels=channels, buffer={"enabled": True})


class Desk:
    """An intake on a real database, with `now` in the test's hands."""

    def __init__(self, db: OpsDb, world: World, key: str) -> None:
        self.db, self.world, self.key, self.now = db, world, key, NOW
        self.links: dict[str, str] = {}

    async def run(self, passes: int = 1) -> list[tuple[Any, ...]]:
        web = httpx.MockTransport(self.world)
        c = CONFIG

        async def find(post_id: str) -> str | None:
            return self.links.get(post_id)

        async with open_store(self.db.worker_url) as store:
            await store.register([AgentRow("content", "Content", "agent")])
            for _ in range(passes):
                await Intake(
                    c,
                    all_channels(),
                    store,
                    jira=Jira(c.jira.site, "DEMO", "post", "me@example.com", "t", web),
                    drive=Drive(c.drive.folder, self.key, web),
                    storage=Storage(c.storage.url, "v", "k", "w@example.com", "p", web),
                    find_link=find,
                    now=lambda: self.now,
                ).run()
        return self.db.sql("select jira_key, state, note from ops.tickets order by 1")

    def jobs(self) -> list[Any]:
        return self.db.sql("select inputs, jira_key, source from ops.jobs order by created_at, id")


@pytest.fixture
def desk(db: OpsDb, drive_key: str) -> Desk:
    return Desk(db, World(), drive_key)


async def test_a_ticket_becomes_one_job_per_platform_once(desk: Desk) -> None:
    desk.world.video("Episode 4.mp4")
    lines = ("Platforms: LinkedIn, YouTube", "Post at: 2027-01-05 09:00", "Video: episode 4")
    desk.world.ticket("DEMO-1", *lines, "Caption: My words.")
    assert await desk.run(passes=3) == [("DEMO-1", "queued", None)]
    jobs = desk.jobs()
    assert {j[0]["channel"] for j in jobs} == {"linkedin_personal", "youtube"}
    [(path, (stored, _))] = desk.world.stored.items()
    assert (stored, desk.world.downloads) == (CLIP, 1)
    for inputs, key, source in jobs:
        assert (key, source) == ("DEMO-1", "schedule")
        assert inputs["text"] == "My words."
        assert inputs["post_at"] == "2027-01-05T09:00:00-05:00"
        assert inputs["video"] == {"path": path, "name": "Episode 4.mp4", "size": len(CLIP)}
        assert ("title" in inputs) == (inputs["channel"] == "youtube")
    [(link,)] = desk.db.sql("select link from ops.media")
    assert link == f"https://db.example.com/storage/v1/object/sign/v/{path}?token=t"


async def test_a_video_to_be_made_is_picked_up_when_it_is_there(desk: Desk) -> None:
    desk.world.ticket("DEMO-1", "Platforms: TikTok", "Video: make it", "Caption: My words.")
    desk.world.video("DEMO-12.mp4")  # another ticket's
    [(_, state, note)] = await desk.run()
    assert (state, desk.jobs()) == ("waiting", [])
    assert "DEMO-1.mp4" in note
    desk.world.video("DEMO-1 the gate.mp4", file_id="drivefile02")
    assert await desk.run() == [("DEMO-1", "queued", None)]
    assert len(desk.jobs()) == 1


@pytest.mark.parametrize(
    ("lines", "says"),
    [
        (("Platforms: TikTok",), "need a video"),
        (("Platforms: LinkedIn", "Video: other.mp4"), "isn't in the"),
        (("Platforms: LinkedIn", "Video: big.mp4"), "60.0 MB. The most is 50.0 MB"),
        (("Platforms: LinkedIn", "Post at: 2027-01-03 09:00"), "has passed"),
    ],
)
async def test_what_stops_a_ticket_is_said_in_admin(desk: Desk, lines: Any, says: str) -> None:
    desk.world.video("big.mp4", size=60_000_000)
    desk.world.ticket("DEMO-1", *lines, "Caption: Words.")
    [(_, state, note)] = await desk.run()
    assert (state, desk.jobs()) == ("problem", [])
    assert says in note
    assert desk.db.rpc("ops_plan()")["tickets"][0]["note"] == note


async def test_a_video_is_found_in_the_folders_inside_the_folder(desk: Desk) -> None:
    french = desk.world.folder("French", "folderfrench")
    level = desk.world.folder("Niveau 1", "folderlevel1", french)
    for n in range(3):
        desk.world.video(f"other {n}.mp4", file_id=f"otherfile{n}00")
    # The same name, with its accent stored the other way, as a Mac does.
    desk.world.video("De\u0301butant 3.mp4", file_id="drivefile09", folder=level)
    desk.world.ticket(
        "DEMO-1", "Platforms: LinkedIn", "Video: D\u00e9butant 3", "Caption:", "Des mots."
    )
    await desk.run()
    [[inputs, _, _]] = desk.jobs()
    assert inputs["video"]["name"] == "De\u0301butant 3.mp4"
    assert inputs["language"] == "fr"  # from the folder, two up
    assert desk.world.listed[-1] == ["folderlevel1"]


@pytest.mark.parametrize(
    ("line", "folder", "language"),
    [
        ("", "", None),
        ("", "English", None),
        ("", "Made by Claude", None),
        ("", "fran\u00e7ais", "fr"),
        ("Language: French", "", "fr"),
        ("Language: English", "French", None),  # the ticket's word counts
    ],
)
async def test_the_language_of_a_post(
    desk: Desk, line: str, folder: str, language: str | None
) -> None:
    where = desk.world.folder(folder, "foldernamed1") if folder else "demofolder01"
    desk.world.video("a.mp4", folder=where)
    desk.world.ticket("DEMO-1", "Platforms: LinkedIn", "Video: a.mp4", line, "Caption:", "W.")
    await desk.run()
    [[inputs, _, _]] = desk.jobs()
    assert inputs.get("language") == language


async def test_two_videos_with_one_name_are_not_guessed_between(desk: Desk) -> None:
    for name in ("English", "French"):
        desk.world.folder(name, f"folder{name}")
        desk.world.video(
            "a.mp4", file_id=f"file{name}000", folder=f"folder{name}", md5=f"{len(name):032}"
        )
    desk.world.ticket("DEMO-1", "Platforms: LinkedIn", "Video: a.mp4", "Caption:", "W.")
    [(_, state, note)] = await desk.run()
    assert state == "problem"
    assert "English/a.mp4, French/a.mp4" in note
    assert desk.jobs() == []
    for f in desk.world.files:
        f["md5Checksum"] = hashlib.md5(CLIP, usedforsecurity=False).hexdigest()
        if f["id"] == "fileEnglish000":
            f["md5Checksum"] = "0" * 32
    desk.world.ticket("DEMO-1", "Platforms: LinkedIn", "Video: french/a.mp4", "Caption:", "W.")
    await desk.run()
    [[inputs, _, _]] = desk.jobs()
    assert inputs["language"] == "fr"


async def test_a_ticket_far_ahead_waits_and_a_closed_one_leaves_the_list(desk: Desk) -> None:
    lines = ("Platforms: LinkedIn", "Post at: 2027-03-05 09:00", "Caption: Words.")
    desk.world.ticket("DEMO-1", *lines)
    assert [r[1] for r in await desk.run()] == ["waiting"]
    desk.now = datetime(2027, 2, 20, tzinfo=UTC)
    assert [r[1] for r in await desk.run()] == ["queued"]
    desk.world.issues = []
    assert await desk.run() == []
    assert len(desk.jobs()) == 1


async def test_after_a_no_only_a_changed_ticket_is_asked_again(desk: Desk) -> None:
    desk.world.ticket("DEMO-1", "Platforms: LinkedIn", "Caption: First words.")
    await desk.run()
    desk.world.ticket("DEMO-1", "Platforms: LinkedIn", "Caption: Second words.")
    await desk.run()
    assert len(desk.jobs()) == 1  # the first one still waits for him
    desk.db.sql("update ops.jobs set state = 'done'")
    desk.world.ticket("DEMO-1", "Platforms: LinkedIn", "Caption: First words.")
    [(_, state, note)] = await desk.run()
    assert (state, len(desk.jobs())) == ("problem", 1)
    assert "Change the ticket" in note
    desk.world.ticket("DEMO-1", "Platforms: LinkedIn", "Caption: Second words.")
    assert await desk.run() == [("DEMO-1", "queued", None)]
    assert len(desk.jobs()) == 2


async def test_with_the_switch_off_no_ticket_is_read(desk: Desk) -> None:
    desk.world.ticket("DEMO-1", "Platforms: LinkedIn", "Caption: Words.")
    assert desk.db.rpc("ops_jira(false)") is False
    assert await desk.run() == []
    assert desk.jobs() == []
    assert desk.db.rpc("ops_jira(true)") is True
    assert await desk.run() == [("DEMO-1", "queued", None)]


async def test_jira_being_down_changes_nothing(desk: Desk) -> None:
    desk.world.ticket("DEMO-1", "Platforms: myspace", "Caption: Words.")
    before = await desk.run()
    desk.world.jira_status = 503
    assert await desk.run() == before


# ---- a video he asked for ---------------------------------------------------------------


def ask(
    desk: Desk,
    *channels: str,
    caption: str | None = None,
    at: datetime | None = None,
    sources: str | None = None,
    only: bool = False,
    ticket: str | None = None,
) -> str:
    said = desk.db.rpc(
        "ops_video_ask(%s, %s, %s, %s, %s, %s, %s, %s)",
        "Why one good\nanswer proves nothing",
        list(channels),
        caption,
        None,
        at,
        sources,
        only,
        ticket,
    )
    assert said == "recorded"
    [[found]] = desk.db.sql("select id::text from ops.video_asks order by created_at desc limit 1")
    return str(found)


def video_ask(desk: Desk, ask_id: str) -> Any:
    cols = "state, jira_key, script, script_caption, script_seen, note"
    [row] = desk.db.sql(f"select {cols} from ops.video_asks where id = %s", ask_id)
    return row


def answer(desk: Desk, ask_id: str, verdict: str, seen: str | None, feedback: str | None) -> Any:
    return desk.db.rpc("ops_video_decide(%s, %s, %s, %s)", ask_id, verdict, seen, feedback)


def story(desk: Desk, key: str = "DEMO-7", *labels: str) -> dict[str, Any]:
    """A ticket of his that has nothing to do with posts yet."""
    desk.world.ticket(key, "As a reader I want", "Video: a word that is no field here")
    issue = desk.world.issues[-1]
    issue["fields"].update(summary="A story to tell", labels=list(labels))
    return issue


def said(desk: Desk, key: str) -> list[str]:
    return [plain_text(c["body"]) for c in desk.world.said if c["key"] == key]


def waiting(desk: Desk) -> list[dict[str, Any]]:
    """What /admin shows as waiting: the queued jobs, brought to their approval by hand."""
    for job, inputs in desk.db.sql("select id, inputs from ops.jobs where state = 'queued'"):
        desk.db.sql("update ops.jobs set state = 'waiting' where id = %s", job)
        [[run]] = desk.db.sql(
            "insert into ops.runs (job_id, thread_id, agent_id) values (%s, %s, 'content')"
            " returning id",
            job,
            str(job),
        )
        desk.db.sql(
            "insert into ops.approvals (id, run_id, interrupt_id, type, target, preview, params,"
            " payload_hash, risk_level) values (gen_random_uuid(), %s, 'i', 'publish_post', %s,"
            " 'p', %s::jsonb, %s, 'high')",
            run,
            f"post:{inputs['channel']}",
            json.dumps(inputs),
            hashlib.sha256(json.dumps(inputs).encode()).hexdigest(),
        )
    return desk.db.queue()


def settled(desk: Desk) -> None:
    """The worker closes what he said no to."""
    desk.db.sql(
        "update ops.jobs j set state = 'done' where exists (select 1 from ops.runs r"
        " join ops.approvals a on a.run_id = r.id join ops.decisions d on d.approval_id = a.id"
        " where r.job_id = j.id and not d.approved)"
    )


def reply(desk: Desk, items: list[Any], verdict: str, note: str | None, words: str | None) -> Any:
    ids, hashes = [i["id"] for i in items], [i["payload_hash"] for i in items]
    return desk.db.rpc(
        "ops_video_answer(%s::uuid[], %s, %s, %s, %s)", ids, hashes, verdict, note, words
    )


async def test_without_a_ticket_an_idea_gets_one_only_after_his_yes(desk: Desk) -> None:
    desk.now = datetime.now(UTC)  # the database checks his time against its own clock
    due = (desk.now + timedelta(days=3)).replace(second=0, microsecond=0)
    one = ask(desk, "linkedin_personal", "tiktok", at=due)
    mark = f"ask-{one[:8]}"
    assert await desk.run(2) == []
    [table] = desk.world.issues  # the standing ticket, and none for the idea
    assert table["fields"]["labels"] == ["video-desk"]
    [request] = said(desk, table["key"])
    assert request.startswith(f"VIDEO ASKED FOR IN OPS, {mark}\n\nPlatforms: linkedin, tiktok")
    assert "About: Why one good answer proves nothing" in request
    assert "Caption:" not in request  # so one is written with the script
    assert video_ask(desk, one)[:2] == ("writing", None)

    desk.world.say(table["key"], "SCRIPT ask-00000000\nN: For another.\nCAPTION\nNo.")
    desk.world.say(table["key"], "SCRIPT\nN: For nobody.\nCAPTION\nNo.")
    await desk.run()
    assert video_ask(desk, one)[0] == "writing"
    seen = desk.world.say(table["key"], f"SCRIPT {mark}\nN: A.\n\nG: B.\nCAPTION\nWords.\n#tag")
    await desk.run()
    assert video_ask(desk, one) == ("script", None, "N: A.\n\nG: B.", "Words.\n#tag", seen, None)
    assert answer(desk, one, "changes", seen, "Shorter.") == "recorded"
    await desk.run(2)
    assert said(desk, table["key"])[-1] == f"Changes asked for, {mark}:\n\nShorter."
    assert video_ask(desk, one)[0] == "writing"  # the old script is not shown again
    seen = desk.world.say(table["key"], f"Script {mark}:\nN: Short.\nCaption:\nFewer words.")
    await desk.run()
    assert len(desk.world.issues) == 1

    assert answer(desk, one, "approve", seen, None) == "recorded"
    rows = await desk.run()
    [_, own] = desk.world.issues
    assert own["fields"]["summary"] == "Video: Why one good answer proves nothing"
    assert own["fields"]["labels"] == [f"ask-{one}", "post", "video-ask"]
    assert said(desk, own["key"]) == [
        "SCRIPT\n\nN: Short.\n\nCAPTION\n\nFewer words.",
        f"MAKE THE VIDEO\n\nFile: {own['key']}.mp4",
    ]
    assert said(desk, table["key"])[-1] == f"Approved, {mark}: it is {own['key']} now."
    ticket = read_ticket(own["key"], "S", own["fields"]["description"], PLATFORMS, ZONE)
    assert (ticket.text, ticket.video.kind, ticket.post_at) == ("Fewer words.", "make", due)
    assert ticket.title == "Why one good answer proves nothing"
    assert rows[0][:2] == (own["key"], "waiting")
    assert video_ask(desk, one)[0] == "making"

    # A pass cut off after the ticket was opened finds it, and says nothing twice.
    before = len(desk.world.said)
    desk.db.sql("update ops.video_asks set state = 'approved', jira_key = null")
    await desk.run()
    assert (desk.world.opened, len(desk.world.said)) == (2, before)

    desk.world.video(f"{own['key']}.mp4")
    await desk.run(2)
    assert video_ask(desk, one)[0] == "made"
    assert [j[0]["channel"] for j in desk.jobs()] == ["linkedin_personal", "tiktok"]
    assert {j[0]["text"] for j in desk.jobs()} == {"Fewer words."}


async def test_an_idea_he_drops_never_becomes_a_ticket(desk: Desk) -> None:
    one = ask(desk, "tiktok", caption="My words.")
    await desk.run()
    [table] = desk.world.issues
    assert said(desk, table["key"])[0].endswith("Caption:\n\nMy words.")
    seen = desk.world.say(table["key"], f"SCRIPT ask-{one[:8]}\nN: A line.")
    await desk.run()
    assert video_ask(desk, one)[2:5] == ("N: A line.", None, seen)
    assert answer(desk, one, "stop", None, None) == "recorded"
    await desk.run(2)
    assert said(desk, table["key"])[-1] == f"Stopped, ask-{one[:8]}."
    assert video_ask(desk, one)[:2] == ("stopped", None)
    two = ask(desk, "tiktok")  # stopped before it was passed on: nothing is said
    assert answer(desk, two, "stop", None, None) == "recorded"
    before = len(desk.world.said)
    await desk.run()
    assert (len(desk.world.issues), len(desk.world.said)) == (1, before)


async def test_a_ticket_he_starts_from_keeps_its_own_text(desk: Desk) -> None:
    issue = story(desk)
    text_before = json.dumps(issue["fields"]["description"])
    await desk.run()
    assert desk.db.rpc("ops_open_tickets()") == [
        {"jira_key": "DEMO-7", "summary": "A story to tell"}
    ]
    one = ask(desk, "tiktok", ticket="DEMO-7")
    await desk.run(2)
    assert desk.world.opened == 0
    assert issue["fields"]["labels"] == [f"ask-{one}", "video-ask"]
    [request] = said(desk, "DEMO-7")
    assert "What it is about: this ticket." in request
    seen = desk.world.say("DEMO-7", "SCRIPT\nN: A.\nCAPTION\nWords.")
    await desk.run()
    assert answer(desk, one, "approve", seen, None) == "recorded"
    rows = await desk.run()
    assert rows[0][:2] == ("DEMO-7", "waiting")
    desk.world.video("DEMO-7.mp4")
    await desk.run(2)
    assert video_ask(desk, one)[0] == "made"
    [[inputs, key, _]] = desk.jobs()
    assert (inputs["text"], inputs["channel"], key) == ("Words.", "tiktok", "DEMO-7")
    assert json.dumps(issue["fields"]["description"]) == text_before


@pytest.mark.parametrize("why", ["closed", "used", "gone"])
async def test_a_ticket_that_cannot_be_used_is_said(desk: Desk, why: str) -> None:
    issue = story(desk, "DEMO-7", *(["post"] if why == "used" else []))
    issue["category"] = "done" if why == "closed" else "new"
    one = ask(desk, "tiktok", ticket="DEMO-8" if why == "gone" else "DEMO-7")
    await desk.run()
    assert video_ask(desk, one)[0] == "stopped"
    assert "Choose another ticket" in video_ask(desk, one)[5]
    assert desk.world.said == []


async def to_made(desk: Desk, one: str, key: str) -> None:
    await desk.run()
    seen = desk.world.say(key, "SCRIPT\nN: A.\nCAPTION\nWords.")
    await desk.run()
    assert answer(desk, one, "approve", seen, None) == "recorded"
    await desk.run()


async def test_a_finished_video_he_sends_back_is_made_again(desk: Desk) -> None:
    story(desk)
    one = ask(desk, "tiktok", "linkedin_personal", ticket="DEMO-7")
    await to_made(desk, one, "DEMO-7")
    desk.world.video("DEMO-7.mp4")
    await desk.run(2)
    first = waiting(desk)
    assert {i["video_ask"] for i in first} == {one}
    assert all(i["own_words"] for i in first)
    assert reply(desk, first, "changes", "Slower at the end.", None) == "recorded"
    await desk.run(2)  # his no is not recorded everywhere yet: nothing moves
    assert video_ask(desk, one)[0] == "redo"
    settled(desk)
    rows = await desk.run(2)
    assert said(desk, "DEMO-7")[-1] == (
        "MAKE THE VIDEO\n\nFile: DEMO-7-v2.mp4\n\nChanges asked for:\n\nSlower at the end."
    )
    assert video_ask(desk, one)[0] == "making"
    assert "DEMO-7-v2.mp4" in rows[0][2]  # the first version is still there and is not taken
    assert len(desk.jobs()) == 2
    desk.world.video("DEMO-7-v2.mp4", file_id="drivefile02")
    await desk.run(2)
    assert video_ask(desk, one)[0] == "made"
    second = waiting(desk)
    assert len(second) == 2
    assert second[0]["params"]["video"]["name"] == "DEMO-7-v2.mp4"

    # Only the words: the same video, at once. And back to the first words after that.
    for words in ("Better words.", "Words."):
        assert reply(desk, waiting(desk), "changes", None, words) == "recorded"
        settled(desk)
        before = len(desk.world.said)
        await desk.run(3)
        assert len(desk.world.said) == before
        again = waiting(desk)
        assert [i["params"]["text"] for i in again] == [words, words]
        assert again[0]["params"]["video"]["name"] == "DEMO-7-v2.mp4"
        assert video_ask(desk, one)[0] == "made"


async def test_no_can_simply_end_it(desk: Desk) -> None:
    issue = story(desk)
    one = ask(desk, "tiktok", "linkedin_personal", ticket="DEMO-7")
    await to_made(desk, one, "DEMO-7")
    desk.world.video("DEMO-7.mp4")
    await desk.run(2)
    items = {i["params"]["channel"]: i for i in waiting(desk)}
    assert reply(desk, [items["linkedin_personal"]], "end", None, None) == "recorded"
    settled(desk)
    assert (await desk.run(2))[0][1] == "queued"
    assert len(desk.jobs()) == 2  # it is not asked again
    assert reply(desk, [items["tiktok"]], "end", None, None) == "recorded"
    settled(desk)
    assert await desk.run(2) == []  # off the list, with nothing left to do
    assert issue["fields"]["labels"] == [f"ask-{one}"]
    assert video_ask(desk, one)[0] == "stopped"
    assert said(desk, "DEMO-7")[-1].startswith("Stopped.")

    # The same ticket for another video: neither the old script nor the old file counts.
    two = ask(desk, "tiktok", ticket="DEMO-7")
    await desk.run(2)
    assert video_ask(desk, two)[0] == "writing"
    await to_made(desk, two, "DEMO-7")
    assert said(desk, "DEMO-7")[-1] == "MAKE THE VIDEO\n\nFile: DEMO-7-v2.mp4"
    await desk.run(2)
    assert video_ask(desk, two)[0] == "making"


async def test_a_jira_search_that_lags_brings_nothing_old_back(desk: Desk) -> None:
    one = ask(desk, "tiktok", "linkedin_personal")
    await desk.run()
    [table] = desk.world.issues
    seen = desk.world.say(table["key"], f"SCRIPT ask-{one[:8]}\nN: A.\nCAPTION\nOld words.")
    await desk.run()
    assert answer(desk, one, "approve", seen, None) == "recorded"
    await desk.run()
    key = video_ask(desk, one)[1]
    desk.world.video(f"{key}.mp4")
    await desk.run(2)
    desk.world.search = json.loads(json.dumps(desk.world.issues))  # from here on it is behind
    assert reply(desk, waiting(desk), "changes", None, "New words.") == "recorded"
    settled(desk)
    await desk.run(2)
    again = waiting(desk)
    assert [i["params"]["text"] for i in again] == ["New words.", "New words."]
    desk.world.search = json.loads(json.dumps(desk.world.issues))  # it knows the new words now
    assert reply(desk, again, "end", None, None) == "recorded"
    settled(desk)
    await desk.run(3)
    assert video_ask(desk, one)[0] == "stopped"
    assert waiting(desk) == []


async def test_a_post_that_ended_does_not_come_back_when_its_time_passes(desk: Desk) -> None:
    desk.now = datetime.now(UTC)
    story(desk)
    one = ask(desk, "tiktok", at=desk.now + timedelta(hours=2), ticket="DEMO-7")
    await to_made(desk, one, "DEMO-7")
    desk.world.video("DEMO-7.mp4")
    await desk.run(2)
    [item] = waiting(desk)
    assert desk.db.decide(item, True) == "recorded"
    assert desk.db.rpc("ops_cancel(%s)", item["id"]) == "recorded"
    desk.db.sql("update ops.jobs set state = 'done'")
    desk.now += timedelta(hours=3)
    await desk.run(2)
    assert len(desk.jobs()) == 1


async def test_a_time_that_passed_while_it_was_made_is_dropped(desk: Desk) -> None:
    desk.now = datetime.now(UTC)
    story(desk)
    one = ask(desk, "tiktok", at=desk.now + timedelta(hours=2), ticket="DEMO-7")
    await to_made(desk, one, "DEMO-7")
    desk.world.video("DEMO-7.mp4")
    desk.now += timedelta(hours=3)
    await desk.run(2)
    [[inputs, _, _]] = desk.jobs()
    assert "post_at" not in inputs  # it waits for his yes, and goes out after it


async def test_the_sources_he_names_and_their_rule_are_passed_on(desk: Desk) -> None:
    ask(desk, "tiktok", sources="https://example.com/a\n\n  A book.pdf \nCaption: not a field")
    ask(desk, "tiktok", sources="A book.pdf", only=True)
    await desk.run()
    first, second = said(desk, desk.world.issues[0]["key"])
    assert "Sources: these first\n\nSource: https://example.com/a\n\nSource: A book.pdf" in first
    assert "Sources: only these\n\nSource: A book.pdf" in second
    assert "Source: Caption: not a field" in first  # a source cannot pass for the caption


async def test_a_script_that_cannot_be_shown_is_said_and_nothing_moves_by_itself(
    desk: Desk,
) -> None:
    one = ask(desk, "tiktok")
    await desk.run()
    [table] = desk.world.issues
    desk.world.say(table["key"], f"SCRIPT ask-{one[:8]}\nN: A line with no caption under it.")
    await desk.run()
    assert video_ask(desk, one)[0] == "writing"
    assert "without a caption" in video_ask(desk, one)[5]
    desk.world.jira_status = 503
    await desk.run()
    assert "Jira answered HTTP 503" in video_ask(desk, one)[5]
    desk.world.jira_status = 200
    # A request written by a pass that then lost the database is not written again.
    before = len(desk.world.said)
    desk.db.sql("update ops.video_asks set state = 'asked'")
    await desk.run()
    assert (desk.world.opened, len(desk.world.said)) == (1, before)
    assert video_ask(desk, one)[:2] == ("writing", None)
    # The worker's login cannot say yes for him.
    async with open_store(desk.db.worker_url) as store:
        [found] = await store.video_asks()
        with pytest.raises(Exception, match="cannot move a video"):
            await store.move_video(found, "making")
        with pytest.raises(ValueError, match="not the worker's"):
            await store.move_video(found, "writing", feedback="x")


def _posted(desk: Desk, *, video: str | None, connector: str = "buffer") -> None:
    """A finished job with its post, as the bridge leaves them."""
    params = json.dumps({"video": {"path": video}} if video else {})
    desk.db.sql(
        "with j as (insert into ops.jobs (agent_id, goal, inputs, source, state, jira_key,"
        " updated_at) values ('content', 'g', %s::jsonb || '{\"channel\": \"linkedin_personal\"}',"
        " 'schedule', 'done', 'DEMO-1', now() - interval '2 days') returning id),"
        " r as (insert into ops.runs (job_id, thread_id, agent_id) select id, 't', 'content'"
        " from j returning id), a as (insert into ops.approvals (id, run_id, interrupt_id, type,"
        " target, preview, params, payload_hash, risk_level) select gen_random_uuid(), id, 'i',"
        " 'publish_post', 'x', 'x', %s::jsonb, repeat('a', 64), 'high' from r returning id)"
        " insert into ops.posts (approval_id, channel, connector, external_id, jira_key,"
        " posted_at) select id, 'linkedin_personal', %s, 'b1', 'DEMO-1', %s from a",
        params,
        params,
        connector,
        NOW if connector == "buffer" else None,
    )


async def test_the_ticket_is_told_once_with_the_link(desk: Desk) -> None:
    await desk.run()
    _posted(desk, video=None)
    await desk.run()
    assert desk.world.comments == []  # Buffer has no address for it yet
    desk.links["b1"] = "https://example.com/live"
    await desk.run(passes=2)
    said = "Posted on linkedin, approved in Ops, 2027-01-04 07:00. https://example.com/live"
    assert desk.world.comments == [("DEMO-1", said)]
    assert desk.db.sql("select url from ops.posts") == [("https://example.com/live",)]


async def test_after_two_hours_the_ticket_is_told_without_a_link(desk: Desk) -> None:
    await desk.run()
    _posted(desk, video=None)
    desk.now = NOW + timedelta(hours=3)
    await desk.run()
    [(_, said)] = desk.world.comments
    assert said.endswith("07:00.")


@pytest.mark.parametrize(("connector", "kept"), [("buffer", False), ("manual", True)])
async def test_a_video_is_deleted_a_day_after_its_last_use(
    desk: Desk, connector: str, kept: bool
) -> None:
    await desk.run()
    path = "00000000-0000-4000-8000-000000000001.mp4"
    recent = "00000000-0000-4000-8000-000000000002.mp4"
    desk.world.stored = {
        path: (CLIP, (NOW - timedelta(days=2)).isoformat()),
        recent: (CLIP, (NOW - timedelta(hours=2)).isoformat()),
    }
    _posted(desk, video=path, connector=connector)
    async with open_store(desk.db.worker_url) as store:
        await store.add_media(path, "a.mp4", 1, "https://example.com/v", 30)
    await desk.run()
    assert (path in desk.world.stored) is kept
    assert recent in desk.world.stored
    assert bool(desk.db.sql("select 1 from ops.media")) is kept


def test_parts_without_their_secret_are_off(tmp_path: Path, drive_key: str) -> None:
    assert intake_from_env(all_channels(), {}) is None
    path = tmp_path / "intake.toml"
    path.write_text(
        'version = 1\ntime_zone = "America/Toronto"\n[platforms]\nlinkedin = "linkedin_personal"\n'
        '[jira]\nsite = "https://jira.example.com"\nproject = "DEMO"\nlabel = "post"\n'
        '[drive]\nfolder = "demofolder01"\n'
        '[storage]\nurl = "https://db.example.com"\nbucket = "v"\nemail = "w@example.com"\n'
    )
    env = {"MEASURED_OPS_INTAKE_CONFIG": str(path), "GOOGLE_DRIVE_KEY": drive_key}
    build = intake_from_env(all_channels(), env)
    assert build is not None
    intake = build(None, None)  # type: ignore[arg-type]
    assert (intake.jira, intake.storage) == (None, None)
    assert intake.drive is not None
    with pytest.raises(ToolConfigError, match="service account"):
        intake_from_env(all_channels(), {**env, "GOOGLE_DRIVE_KEY": "secret-value"})


async def test_buffer_says_where_a_post_is() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        live = "b1" in json.loads(request.content)["query"]
        link = "https://example.com/p" if live else None
        return httpx.Response(200, json={"data": {"post": {"externalLink": link}}})

    buffer = BufferPublisher("k", "o", {}, transport=httpx.MockTransport(answer))
    assert await buffer.live_link("b1") == "https://example.com/p"
    assert await buffer.live_link("b2") is None
    assert await buffer.live_link("not an id") is None


# ---- posts with a date -----------------------------------------------------------------


def at(delta: timedelta) -> str:
    return (datetime.now(ZONE) + delta).isoformat(timespec="microseconds")


def test_the_time_is_part_of_what_he_approves() -> None:
    dated = post(connector="buffer", post_at="2027-01-05T09:00:00-05:00")
    preview = PUBLISH_POST.preview(dated)
    assert "- Goes out: Tuesday 2027-01-05 09:00 (UTC-05:00)" in preview
    assert "right after approval" not in preview
    assert "right after approval" in PUBLISH_POST.preview(post(connector="buffer"))
    for wrong in ("2027-01-05T09:00:00", "tomorrow"):
        with pytest.raises(ValidationError):
            post(post_at=wrong)


def dated(tmp_path: Path) -> tuple[FakeService, dict[str, Any]]:
    service = FakeService()
    executor = PublishExecutor(
        buffer_facts(), FakeLinks(), {"buffer": service}, FileAttempts(tmp_path / "a")
    )
    scope = ToolScope(posting_channels=buffer_facts().connectors())
    parts = {"agents": [PostStubAgent()], "executors": Executors([executor], scope)}
    return service, {**parts, "policy": approval_policy(publish_post="approval")}


async def approve(db: OpsDb, bridge: Any, store: Any, delta: timedelta) -> dict[str, Any]:
    await store.register([AgentRow("poster", "Poster", "agent")])
    params = post(connector="buffer", post_at=at(delta)).model_dump(mode="json")
    db.enqueue("poster", "Post it.", {"post": params})
    await settle(bridge)
    [item] = db.queue()
    assert db.decide(item, True) == "recorded"
    await settle(bridge)
    return item


async def test_an_approved_post_waits_for_its_time_then_goes_out_once(
    db: OpsDb, tmp_path: Path
) -> None:
    service, parts = dated(tmp_path)
    async with bridge_on(db, **parts) as (bridge, store, _):
        item = await approve(db, bridge, store, timedelta(seconds=4))
        assert service.posts == []
        assert states(db) == ("waiting", "waiting", "waiting")
        assert list(await store.scheduled()) == [item["id"].replace("-", "")]
        [planned] = db.rpc("ops_plan()")["scheduled"]
        assert planned["id"] == item["id"]
        import asyncio

        await asyncio.sleep(4)
        await settle(bridge, 4)
        assert await store.scheduled() == {}
    assert len(service.posts) == 1
    assert states(db) == ("done", "succeeded", "applied")


async def test_a_cancelled_post_never_goes_out(db: OpsDb, tmp_path: Path) -> None:
    service, parts = dated(tmp_path)
    async with bridge_on(db, **parts) as (bridge, store, _):
        item = await approve(db, bridge, store, timedelta(hours=1))
        assert db.rpc("ops_cancel(%s)", item["id"]) == "recorded"
        assert not await store.take(item["id"])
        await settle(bridge, 4)
    assert service.posts == []
    assert states(db) == ("done", "succeeded", "withdrawn")


@pytest.mark.parametrize(("late", "sent"), [(timedelta(hours=2), 1), (timedelta(days=2), 0)])
async def test_a_post_that_missed_its_time_by_a_day_is_not_sent(
    db: OpsDb, tmp_path: Path, late: timedelta, sent: int
) -> None:
    """The worker was down, or the switch was on: a week of posts mustn't go out at once."""
    service, parts = dated(tmp_path)
    async with bridge_on(db, **parts) as (bridge, store, _):
        await store.register([AgentRow("poster", "Poster", "agent")])
        params = post(connector="buffer", post_at=at(-late)).model_dump(mode="json")
        db.enqueue("poster", "Post it.", {"post": params})
        await settle(bridge)
        [item] = db.queue()
        db.decide(item, True)
        db.sql("alter table ops.decisions disable trigger all")
        db.sql("update ops.decisions set decided_at = now() - %s", late)
        await settle(bridge, 4)
    assert len(service.posts) == sent
    assert states(db)[2] == ("applied" if sent else "withdrawn")


async def test_a_post_the_worker_had_started_is_never_called_missed(
    db: OpsDb, tmp_path: Path
) -> None:
    """It stopped between taking it and writing down the end, for two days."""
    service, parts = dated(tmp_path)
    async with bridge_on(db, **parts) as (bridge, store, _):
        await store.register([AgentRow("poster", "Poster", "agent")])
        late = post(connector="buffer", post_at=at(-timedelta(days=2))).model_dump(mode="json")
        db.enqueue("poster", "Post it.", {"post": late})
        await settle(bridge)
        [item] = db.queue()
        db.decide(item, True)
        db.sql("alter table ops.decisions disable trigger all")
        db.sql("update ops.decisions set decided_at = now() - interval '2 days'")
        assert await store.take(item["id"])
        await settle(bridge, 4)
    assert (len(service.posts), states(db)[2]) == (1, "applied")


async def test_nothing_sends_a_post_early(tmp_path: Path) -> None:
    service = FakeService()
    run = PublishExecutor(
        buffer_facts(), FakeLinks(), {"buffer": service}, FileAttempts(tmp_path / "a")
    ).run
    with pytest.raises(PublishNotSentError):
        await run(post(connector="buffer", post_at=at(timedelta(minutes=5))))
    assert service.calls == []
