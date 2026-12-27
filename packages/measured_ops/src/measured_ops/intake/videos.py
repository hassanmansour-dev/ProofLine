"""A video he asks for in /admin (ADR-0030, ADR-0032): pass the request to the video maker, bring
its script back for his yes, pass on what he wants changed, and only after his yes make a ticket
the intake reads. No model is called here and nothing here approves or posts. The script is
whatever a comment says; it is shown to him as text and decides nothing.

Where the request is written: on the ticket he started from, whose own text is never changed, or,
without one, on a single standing ticket (the desk). Then a video gets a ticket of its own only
after his yes to the script, and an idea he drops never becomes one."""

from __future__ import annotations

import logging
import re
from dataclasses import replace

from measured_ops.intake.clients import Jira, RawComment
from measured_ops.intake.config import IntakeConfig
from measured_ops.intake.ticket import TicketProblem, plain_text
from measured_ops.ops_store import PgOpsStore, VideoAsk
from measured_ops.tools.errors import ToolError

log = logging.getLogger("measured_ops.intake")

MAX_SCRIPT, MAX_CAPTION, MAX_TITLE = 20_000, 3_000, 100
_SCRIPT = re.compile(r"^\s*script\s*:?\s*$", re.I)
_CAPTION = re.compile(r"^\s*caption\s*:?\s*$", re.I)
NO_CAPTION = "The script came without a caption. A new one is being asked for."
TOO_LONG = "The script or its caption is too long to show. A shorter one is being asked for."
DESK = "Ops: videos asked for without a ticket (keep this open)"
DESK_TEXT = """Ops writes each video request here, and the video maker answers with a script.

A video gets its own ticket once its script is approved. Keep this ticket and its label: both \
sides find it by the label."""
ASKED = "VIDEO ASKED FOR IN OPS"
MAKE = "MAKE THE VIDEO"


def file_name(ask: VideoAsk) -> str:
    """What the finished video is called in Drive. A version he sent back keeps its own name."""
    return f"{ask.jira_key}{f'-v{ask.version}' if ask.version > 1 else ''}.mp4"


def short(ask: VideoAsk) -> str:
    return f"ask-{ask.id[:8]}"


def read_script(text: str, mark: str | None = None) -> tuple[str, str] | None:
    """A comment whose first line is SCRIPT (on the desk: SCRIPT and the request's mark), with an
    optional line CAPTION further down: the script, and the caption under it. None: the comment
    is something else."""
    lines = text.strip().split("\n")
    first = (
        _SCRIPT if mark is None else re.compile(rf"^\s*script\s+{re.escape(mark)}\s*:?\s*$", re.I)
    )
    if not first.match(lines[0]):
        return None
    cut = next((i for i, line in enumerate(lines) if i and _CAPTION.match(line)), len(lines))
    return "\n".join(lines[1:cut]).strip(), "\n".join(lines[cut + 1 :]).strip()


def one_line(text: str, most: int) -> str:
    return " ".join(text.split())[:most].strip()


def _words(comment: RawComment) -> str:
    try:
        return plain_text(comment.body).strip()
    except TicketProblem:  # a picture, a table: none of ours
        return ""


class VideoAsks:
    def __init__(self, config: IntakeConfig, store: PgOpsStore, jira: Jira | None) -> None:
        self.config, self.store, self.jira = config, store, jira
        self._names: dict[str, str] = {}
        for name, channel in config.platforms.items():
            self._names.setdefault(channel, name)
        self._desk_key: str | None = None

    async def run(self) -> None:
        if self.jira is None:
            return
        for ask in await self.store.video_asks():
            try:
                await self._one(self.jira, ask)
            except ToolError as exc:
                self._desk_key = None  # looked up again: it may have been deleted
                log.warning("intake: video %s: %s", ask.id[:8], exc)
                note = f"{exc}. Trying again in a few minutes."[:500]
                if note != ask.note:
                    await self.store.move_video(ask, ask.state, note=note)

    async def _one(self, jira: Jira, ask: VideoAsk) -> None:
        if ask.state == "asked":
            await self._ask(jira, ask)
        elif ask.state == "writing":
            await self._look(jira, ask)
        elif ask.state == "changes":
            said = f"Changes asked for:\n\n{ask.feedback or ''}"
            if ask.jira_key is None:
                said = f"Changes asked for, {short(ask)}:\n\n{ask.feedback or ''}"
            await jira.say(ask.jira_key or await self._desk(jira), said)
            await self.store.move_video(ask, "writing", note=None)
        elif ask.state == "approved":
            await self._approved(jira, ask)
        elif ask.state == "stopping":
            await self._stop(jira, ask)
        elif ask.jira_key is None:
            return  # from here on it has a ticket
        elif ask.state == "redo":
            await self._again(jira, ask, ask.jira_key)
        elif ask.state == "making" and (
            # A new version is only ready once a platform he sent back has it.
            set(ask.redo or ask.channels) & set(await self.store.ticket_posts(ask.jira_key))
        ):
            await self.store.move_video(ask, "made", note=None)

    # ---- passing it on ------------------------------------------------------------------

    async def _ask(self, jira: Jira, ask: VideoAsk) -> None:
        if unknown := [c for c in ask.channels if c not in self._names]:
            await self._refuse(
                ask, f"No ticket can name {', '.join(unknown)}. Ask again without it."
            )
            return
        mark = f"ask-{ask.id}"
        words = [line for line in self.ticket_text(ask, ask.caption or "").split("\n\n") if line]
        if not ask.caption:
            words.remove("Caption:")
        if ask.source_key is None:
            desk = await self._desk(jira)
            await self._once(jira, desk, f"{ASKED}, {short(ask)}", words)
            await self.store.move_video(ask, "writing", note=None)
            log.info("intake: a video without a ticket is asked for on %s", desk)
            return
        key, labels = ask.source_key, self.config.jira
        found = await jira.state(key)
        if found is None or found.closed:
            await self._refuse(ask, f"{key} isn't there, or it is closed. Choose another ticket.")
            return
        if mark not in found.labels:
            if {labels.label, labels.video_label, labels.desk_label} & set(found.labels):
                await self._refuse(ask, f"{key} is used for a post already. Choose another ticket.")
                return
            await jira.edit(key, add=(labels.video_label, mark))
        await self._once(
            jira, key, f"{ASKED}, {short(ask)}", ["What it is about: this ticket.", *words]
        )
        await self.store.move_video(ask, "writing", jira_key=key, note=None)
        log.info("intake: a video is asked for from %s", key)

    async def _refuse(self, ask: VideoAsk, note: str) -> None:
        await self.store.move_video(ask, "stopped", note=note)

    async def _desk(self, jira: Jira) -> str:
        if self._desk_key is None:
            label, kind = self.config.jira.desk_label, self.config.jira.issue_type
            self._desk_key = await jira.find(label) or await jira.create(
                kind, DESK, DESK_TEXT, [label]
            )
        return self._desk_key

    @staticmethod
    async def _once(jira: Jira, key: str, first: str, words: list[str]) -> None:
        """A comment known by its first line: a pass that was cut off does not say it twice."""
        if not any(_words(c).split("\n")[0] == first for c in await jira.comments(key)):
            await jira.say(key, "\n\n".join([first, *words]))

    # ---- the script ---------------------------------------------------------------------

    async def _look(self, jira: Jira, ask: VideoAsk) -> None:
        mark = short(ask) if ask.jira_key is None else None
        for comment in await jira.comments(ask.jira_key or await self._desk(jira)):  # newest first
            if comment.id == ask.script_seen:
                return  # nothing newer than the one he answered
            words = _words(comment) or "-"
            if words.split("\n")[0] == f"{ASKED}, {short(ask)}":
                return  # what is older was for another video
            found = read_script(words, mark)
            if found is None or not found[0]:
                continue
            script, caption = found
            if len(script) > MAX_SCRIPT or len(caption) > MAX_CAPTION:
                await self._note(ask, TOO_LONG)
            elif not caption and ask.caption is None:
                await self._note(ask, NO_CAPTION)
            else:
                await self.store.move_video(
                    ask,
                    "script",
                    script=script,
                    script_caption=caption or None,
                    script_seen=comment.id,
                    note=None,
                )
            return

    async def _note(self, ask: VideoAsk, note: str) -> None:
        if ask.note != note:
            await self.store.move_video(ask, ask.state, note=note)

    # ---- his yes, and what he sends back ------------------------------------------------

    async def _approved(self, jira: Jira, ask: VideoAsk) -> None:
        labels, caption = self.config.jira, ask.caption or ask.script_caption or ""
        key, text = ask.jira_key, self.ticket_text(ask, caption)
        if key is None:  # without a ticket until now: this is where it gets one
            mark = f"ask-{ask.id}"  # so a ticket opened twice is found, not opened again
            key = await jira.find(mark)
            if key is None:
                summary = f"Video: {one_line(ask.topic, 120)}"
                key = await jira.create(
                    labels.issue_type, summary, text, [labels.video_label, mark]
                )
                log.info("intake: opened %s for a video", key)
            await self._once(jira, key, "SCRIPT", [ask.script or "", "CAPTION", caption])
            await self._once(
                jira, await self._desk(jira), f"Approved, {short(ask)}: it is {key} now.", []
            )
        await self._make(jira, key, file_name(replace(ask, jira_key=key)))
        # The label goes on last: with it, the intake reads the ticket and the video is made.
        own = None if ask.source_key else text
        await jira.edit(key, text=own, add=(labels.label,))
        await self.store.move_video(ask, "making", jira_key=key, note=None)
        log.info("intake: %s is to be made", key)

    @staticmethod
    async def _make(jira: Jira, key: str, file: str, *more: str) -> None:
        """Tells the video maker what to make, once for each file name."""
        line = f"File: {file}"
        if not any(line in _words(c).split("\n") for c in await jira.comments(key)):
            await jira.say(key, "\n\n".join([MAKE, line, *more]))

    async def _again(self, jira: Jira, ask: VideoAsk, key: str) -> None:
        if await self.store.settling(key):
            return  # his no is still being recorded: those posts count as open until then
        caption = ask.caption or ask.script_caption or ""
        if ask.source_key is None:
            await jira.edit(key, text=self.ticket_text(ask, caption))
        if ask.feedback:
            await self._make(jira, key, file_name(ask), "Changes asked for:", ask.feedback)
        await self.store.move_video(ask, "making", note=None)
        log.info("intake: %s goes round again", key)

    async def _stop(self, jira: Jira, ask: VideoAsk) -> None:
        if ask.jira_key is None:
            await self._once(jira, await self._desk(jira), f"Stopped, {short(ask)}.", [])
        else:
            labels = self.config.jira
            await jira.edit(ask.jira_key, remove=(labels.label, labels.video_label))
            await jira.say(ask.jira_key, "Stopped. Nothing more is made or posted for this ticket.")
        await self.store.move_video(ask, "stopped", note=None)

    def ticket_text(self, ask: VideoAsk, caption: str) -> str:
        """The description the intake reads. Without a caption it is not a post yet, and it
        does not carry the label the intake looks for either."""
        title = re.sub(r"[<>]", "", ask.title or one_line(ask.topic, MAX_TITLE))
        lines = [f"Platforms: {', '.join(self._names[c] for c in ask.channels)}"]
        if ask.post_at is not None:
            lines.append(f"Post at: {ask.post_at.astimezone(self.config.zone):%Y-%m-%d %H:%M}")
        lines += ["Video: make it", f"Title: {title}", f"About: {one_line(ask.topic, 1000)}"]
        named = [one_line(s, 500) for s in (ask.sources or "").split("\n") if s.strip()]
        if named:
            rule = "only these" if ask.sources_only else "these first"
            lines += [f"Sources: {rule}", *(f"Source: {s}" for s in named)]
        return "\n\n".join([*lines, "Caption:", caption]).strip()
