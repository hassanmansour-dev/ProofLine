"""One pass of the intake (ADR-0029): tell tickets what went out, read the open ones, delete
videos nothing needs. Everything it does can be repeated: a job's id comes from the ticket and
its content, a stored video's name from the file."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from pydantic import ValidationError

from measured_ops.intake.clients import Drive, DriveFile, Jira, RawTicket, Storage, as_doc
from measured_ops.intake.config import IntakeConfig, load_intake_config
from measured_ops.intake.ticket import PostTicket, TicketProblem, language_of, read_ticket
from measured_ops.intake.videos import VideoAsks, file_name
from measured_ops.ops_store import PgOpsStore, TicketRow, UntoldPost, VideoAsk
from measured_ops.posting.checks import SHAPE as VIDEO_ONLY
from measured_ops.posting.facts import PostingFacts
from measured_ops.tools.errors import ToolConfigError, ToolError
from measured_ops.tools.specs import PublishParams, megabytes

log = logging.getLogger("measured_ops.intake")

ENV = "MEASURED_OPS_INTAKE_CONFIG"
AGENT = "content"  # it takes a post in his own words, and calls no model for one
AHEAD = timedelta(days=28)  # a video's link lasts 30 days
LINK_DAYS = 30
KEEP = timedelta(days=1)
CLEAN_S = 3600.0
LIST_S = 600.0
LINK_WAIT = timedelta(hours=2)  # how long to wait for Buffer to know the post's address
NAMES = uuid5(NAMESPACE_URL, "measured-ops/drive")
NO_VIDEO_YET = "The video isn't made yet. It is picked up once {name} is in the Drive folder."

FindLink = Callable[[str], Awaitable[str | None]]  # a Buffer post id → where it can be seen


class Intake:
    def __init__(
        self,
        config: IntakeConfig,
        facts: PostingFacts,
        store: PgOpsStore,
        *,
        jira: Jira | None = None,
        drive: Drive | None = None,
        storage: Storage | None = None,
        find_link: FindLink | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if unknown := set(config.platforms.values()) - set(facts.channels):
            raise ToolConfigError(f"the intake names unknown channels: {sorted(unknown)}")
        self.config, self.facts, self.store = config, facts, store
        self.jira, self.drive, self.storage = jira, drive, storage
        self.find_link, self.now = find_link, now
        self._clean_at = self._list_at = 0.0
        self.videos = VideoAsks(config, store, jira)

    async def run(self) -> None:
        if self.jira is not None:
            await self._step("telling tickets", self._tell(self.jira))
            await self._step("moving videos along", self.videos.run())
            if await self.store.jira_on():
                await self._step("reading tickets", self._read(self.jira))
                if time.monotonic() >= self._list_at:
                    self._list_at = time.monotonic() + LIST_S
                    await self._step("listing open tickets", self._list(self.jira))
        if self.storage is not None and time.monotonic() >= self._clean_at:
            self._clean_at = time.monotonic() + CLEAN_S
            await self._step("deleting finished videos", self._clean(self.storage))

    @staticmethod
    async def _step(name: str, work: Awaitable[None]) -> None:
        """A service that is down holds up its own step only, until the next pass."""
        try:
            await work
        except ToolError as exc:
            log.warning("intake: %s: %s", name, exc)

    # ---- tickets → jobs -----------------------------------------------------------------

    async def _list(self, jira: Jira) -> None:
        """What he can start a video from in /admin."""
        j = self.config.jira
        await self.store.show_open_tickets(
            await jira.open_tickets((j.label, j.video_label, j.desk_label))
        )

    async def _read(self, jira: Jira) -> None:
        rows: list[TicketRow] = []
        files: list[DriveFile] | None = None
        asks = {a.jira_key: a for a in await self.store.video_asks(ticketed=True)}
        for raw in await jira.tickets():
            ask = asks.get(raw.key)
            if ask is not None and ask.state in ("stopping", "stopped"):
                continue  # he ended it: Jira just hasn't caught up with the label
            if ask is not None and ask.state == "redo":
                rows.append(_row(raw, "waiting", "Your changes are on their way."))
                continue
            try:
                ticket = read_ticket(
                    raw.key,
                    raw.summary,
                    # For a video he asked for, what he said in /admin counts, not the description:
                    # that is his own text on a ticket he started from, and on another one Jira
                    # may still give the words of before a change.
                    raw.description
                    if ask is None
                    else as_doc(
                        self.videos.ticket_text(ask, ask.caption or ask.script_caption or "")
                    ),
                    self.config.platforms,
                    self.config.zone,
                )
                if ticket.video.kind != "none" and files is None and self.drive is not None:
                    files = await self.drive.files()
                rows.append(await self._one(ticket, files, ask))
            except TicketProblem as exc:
                # A mistake in a ticket whose posts are already queued needs nothing from him.
                queued = await self.store.ticket_posts(raw.key)
                rows.append(_row(raw, "queued" if queued else "problem", str(exc)))
            except ToolError as exc:
                rows.append(_row(raw, "waiting", f"{exc}. Trying again in a few minutes."))
        await self.store.show_tickets(rows)

    async def _one(
        self, ticket: PostTicket, files: list[DriveFile] | None, ask: VideoAsk | None = None
    ) -> TicketRow:
        taken = await self.store.ticket_posts(ticket.key)
        left = [c for c in ticket.channels if c not in taken]
        if not left:
            return TicketRow(ticket.key, ticket.summary, "queued")
        # A time that passed while the video was being made is dropped: the post still waits for
        # his yes, and goes out after it.
        late = ask is not None and ticket.post_at is not None and ticket.post_at < self.now()
        if ticket.post_at is not None and not late:
            if ticket.post_at < self.now():
                raise TicketProblem('The time in "Post at" has passed. Write a new one.')
            if ticket.post_at > self.now() + AHEAD:
                return TicketRow(
                    ticket.key, ticket.summary, "waiting", "Picked up four weeks before its date."
                )
        file = self._file(ticket, files, ask)
        needs = [c for c in left if self.facts.channel(c).platform in VIDEO_ONLY]
        if ticket.video.kind == "none" and needs:
            raise TicketProblem("TikTok, Instagram and YouTube need a video.")
        if ticket.video.kind == "make" and file is None:
            name = file_name(ask) if ask is not None else f"{ticket.key}.mp4"
            note = NO_VIDEO_YET.format(name=name)
            return TicketRow(ticket.key, ticket.summary, "waiting", note)

        new = 0
        for channel in left:
            inputs = self._inputs(ticket, channel, file)
            blob = json.dumps(inputs, sort_keys=True).encode()
            key = f"ticket/{ticket.key}/{channel}/{hashlib.sha256(blob).hexdigest()[:16]}"
            if ask is not None and ask.round:  # words he went back to are asked again too
                key += f"/{ask.round}"
            if late:  # after the key: the same post without its time is not a new one
                inputs.pop("post_at", None)
            if await self.store.find(key):
                continue  # rejected or failed as it is: only a changed ticket is asked again
            if file is not None:
                await self._store(file)
            goal = f"Post from {ticket.key}: {ticket.summary}"
            await self.store.enqueue(key, AGENT, goal[:2000], inputs, ticket.key, source="schedule")
            log.info("intake: %s queued for %s", ticket.key, channel)
            new += 1
        if not new and not taken:
            raise TicketProblem(
                "You rejected this version, or it failed. Change the ticket to try again, or take"
                f' the label "{self.config.jira.label}" off it to end it.'
            )
        return TicketRow(ticket.key, ticket.summary, "queued")

    def _inputs(self, ticket: PostTicket, channel: str, file: DriveFile | None) -> dict[str, Any]:
        platform = self.facts.channel(channel).platform
        inputs: dict[str, Any] = {"text": ticket.text, "channel": channel}
        if ticket.post_at is not None:
            inputs["post_at"] = ticket.post_at.isoformat()
        if file is not None:
            inputs["video"] = {"path": _path(file), "name": file.name[:200], "size": file.size}
        if platform == "youtube":
            inputs["title"] = ticket.title
        if (ticket.language or _folder_language(file)) == "fr":
            inputs["language"] = "fr"
        try:
            connector = self.facts.channel(channel).connector
            PublishParams.model_validate({**inputs, "connector": connector})
        except ValidationError as exc:
            first = exc.errors(include_input=False)[0]
            where = ".".join(str(x) for x in first["loc"]) or "text"
            raise TicketProblem(f"The {where} can't be posted: {first['msg']}.") from None
        return inputs

    def _file(
        self, ticket: PostTicket, files: list[DriveFile] | None, ask: VideoAsk | None = None
    ) -> DriveFile | None:
        """The ticket's video in the folder. None: it has none, or it isn't made yet."""
        wish = ticket.video
        if wish.kind == "none":
            return None
        if files is None:
            raise TicketProblem("Google Drive isn't connected to the worker yet.")
        if self.storage is None:
            raise TicketProblem("Video storage isn't connected to the worker yet.")
        if wish.kind == "make":
            tail = r"(?!\d)"
            if ask is not None:  # exactly the version he is waiting for, never an older one
                tail = rf"-v{ask.version}(?!\d)" if ask.version > 1 else r"(?!\d|-v\d)"
            named = re.compile(re.escape(ticket.key) + tail, re.I)
            found = [f for f in files if named.match(f.name) and f.mime == "video/mp4"]
            if not found:
                return None
        else:
            found = [f for f in files if f.id == wish.ref] or _named(wish.ref, files)
            if not found:
                raise TicketProblem(
                    "That video isn't in the Measured Ops videos folder or a folder inside it."
                )
            if len({f.md5 for f in found}) > 1:
                where = ", ".join(sorted("/".join((*f.folder, f.name)) for f in found))
                raise TicketProblem(
                    f"More than one video has that name: {where}. Write its folder too, like"
                    " French/episode 4.mp4, or paste its Drive link."
                )
        file = found[0]
        if file.mime != "video/mp4":
            raise TicketProblem(f"{file.name} isn't an MP4 video.")
        limit = self.config.storage.max_mb * 1_000_000
        if file.size > limit:
            raise TicketProblem(
                f"{file.name} is {megabytes(file.size)}. The most is {megabytes(limit)}:"
                " export a smaller one."
            )
        return file

    async def _store(self, file: DriveFile) -> None:
        """Copy it from Drive to the private bucket, once, and leave the worker its link."""
        assert self.drive is not None  # _file checked both
        assert self.storage is not None
        path = _path(file)
        if await self.store.has_media(path):
            return
        await self.storage.put(path, await self.drive.download(file))
        link = await self.storage.link(path, LINK_DAYS * 86400)
        await self.store.add_media(path, file.name[:200], file.size, link, LINK_DAYS)

    # ---- posts → tickets ----------------------------------------------------------------

    async def _tell(self, jira: Jira) -> None:
        for post in await self.store.untold_posts():
            link = post.url or await self._link(post)
            waited = self.now() - post.posted_at > LINK_WAIT
            if link is None and post.connector == "buffer" and not waited:
                continue
            at = f"{post.posted_at.astimezone(self.config.zone):%Y-%m-%d %H:%M}"
            name = next((n for n, c in self.config.platforms.items() if c == post.channel), None)
            await jira.comment(
                post.jira_key, f"Posted on {name or post.channel}, approved in Ops, {at}.", link
            )
            await self.store.told(post.id, link)

    async def _link(self, post: UntoldPost) -> str | None:
        if self.find_link is None or post.connector != "buffer" or not post.external_id:
            return None
        try:
            return await self.find_link(post.external_id)
        except ToolError as exc:
            log.warning("intake: no link for a post yet: %s", exc)
            return None

    # ---- videos nothing needs -----------------------------------------------------------

    async def _clean(self, storage: Storage) -> None:
        old = await storage.older_than(self.now() - KEEP)
        done = [p for p in old if p not in await self.store.media_in_use()] if old else []
        if done:
            await storage.delete(done)
            await self.store.forget_media(done)
            log.info("intake: %d finished video(s) deleted from storage", len(done))


def _same(name: str) -> str:
    """Accents can be stored in two ways that look alike: a file from a Mac has the other one."""
    return unicodedata.normalize("NFC", name).strip().casefold()


def _named(ref: str, files: list[DriveFile]) -> list[DriveFile]:
    """The files with this name, with or without .mp4, and with the folders written before it."""
    names = (_same(ref), f"{_same(ref)}.mp4")
    if found := [f for f in files if _same(f.name) in names]:
        return found
    *folders, name = (_same(part) for part in ref.split("/"))
    return [
        f
        for f in files
        if folders
        and _same(f.name) in (name, f"{name}.mp4")
        and [_same(x) for x in f.folder][-len(folders) :] == folders
    ]


def _folder_language(file: DriveFile | None) -> str | None:
    """A video in a folder called French is in French: the nearest folder that names one."""
    folders = file.folder if file is not None else ()
    return next((found for name in reversed(folders) if (found := language_of(name))), None)


def _path(file: DriveFile) -> str:
    return f"{uuid5(NAMES, f'{file.id}/{file.md5}')}.mp4"


def _row(raw: RawTicket, state: Any, note: str) -> TicketRow:
    return TicketRow(raw.key, raw.summary, state, None if state == "queued" else note)


def intake_from_env(
    facts: PostingFacts | None, env: Mapping[str, str] | None = None
) -> Callable[[PgOpsStore, FindLink | None], Intake] | None:
    """What `MEASURED_OPS_INTAKE_CONFIG` names, or None when it is unset. A part whose secret
    isn't there yet is off and the log says so; the rest works."""
    values = os.environ if env is None else env
    path = values.get(ENV, "").strip()
    if not path:
        return None
    if facts is None:
        raise ToolConfigError("the intake needs a posting config: it queues posts")
    config = load_intake_config(Path(path))
    j, d, s = config.jira, config.drive, config.storage

    def secrets(part: str, *names: str) -> list[str] | None:
        found = [values.get(n, "").strip() for n in names]
        if missing := [n for n, v in zip(names, found, strict=True) if not v]:
            log.info("intake: %s is off, not set: %s", part, ", ".join(missing))
            return None
        return found

    account = secrets("Jira", j.email_env, j.token_env)
    key = secrets("Google Drive", d.key_env)
    login = secrets("video storage", s.key_env, s.password_env)
    jira = Jira(j.site, j.project, j.label, account[0], account[1]) if account else None
    drive = Drive(d.folder, key[0]) if key else None
    storage = Storage(s.url, s.bucket, login[0], s.email, login[1]) if login else None

    def build(store: PgOpsStore, find_link: FindLink | None = None) -> Intake:
        return Intake(
            config, facts, store, jira=jira, drive=drive, storage=storage, find_link=find_link
        )

    return build
