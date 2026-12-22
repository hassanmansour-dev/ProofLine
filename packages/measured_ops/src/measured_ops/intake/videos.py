"""A video he asks for in /admin (ADR-0030): open its ticket, bring the script written on the
ticket back for his yes, pass on what he wants changed, and only after his yes make the ticket
one the intake reads. No model is called here and nothing here approves or posts. The script
is whatever a comment on the ticket says; it is shown to him as text and decides nothing."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from measured_ops.intake.clients import Jira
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


@dataclass(frozen=True)
class Script:
    seen: str  # the comment it came from
    text: str
    caption: str


def read_script(text: str) -> tuple[str, str] | None:
    """A comment whose first line is SCRIPT, with an optional line CAPTION further down: the
    script, and the caption under it. None: the comment is something else."""
    lines = text.strip().split("\n")
    if not _SCRIPT.match(lines[0]):
        return None
    cut = next((i for i, line in enumerate(lines) if i and _CAPTION.match(line)), len(lines))
    return "\n".join(lines[1:cut]).strip(), "\n".join(lines[cut + 1 :]).strip()


def one_line(text: str, most: int) -> str:
    return " ".join(text.split())[:most].strip()


class VideoAsks:
    def __init__(self, config: IntakeConfig, store: PgOpsStore, jira: Jira | None) -> None:
        self.config, self.store, self.jira = config, store, jira
        self._names: dict[str, str] = {}
        for name, channel in config.platforms.items():
            self._names.setdefault(channel, name)

    async def run(self) -> None:
        if self.jira is None:
            return
        for ask in await self.store.video_asks():
            try:
                await self._one(self.jira, ask)
            except ToolError as exc:
                log.warning("intake: video %s: %s", ask.id[:8], exc)
                note = f"{exc}. Trying again in a few minutes."[:500]
                if note != ask.note:
                    await self.store.move_video(ask, ask.state, note=note)

    async def _one(self, jira: Jira, ask: VideoAsk) -> None:
        if ask.state == "asked":
            await self._open(jira, ask)
        elif ask.jira_key is None:
            return  # only an asked one has no ticket
        elif ask.state == "writing":
            await self._look(jira, ask, ask.jira_key)
        elif ask.state == "changes":
            await jira.say(ask.jira_key, f"Changes asked for:\n\n{ask.feedback or ''}")
            await self.store.move_video(ask, "writing", note=None)
        elif ask.state == "approved":
            text = self.ticket_text(ask, ask.caption or ask.script_caption or "")
            await jira.edit(ask.jira_key, text=text, add=(self.config.jira.label,))
            await self.store.move_video(ask, "making", note=None)
            log.info("intake: %s is to be made", ask.jira_key)
        elif ask.state == "making":
            if await self.store.ticket_posts(ask.jira_key):
                await self.store.move_video(ask, "made", note=None)
        elif ask.state == "stopping":
            both = (self.config.jira.label, self.config.jira.video_label)
            await jira.edit(ask.jira_key, remove=both)
            await jira.say(ask.jira_key, "Stopped. Nothing more is made for this ticket.")
            await self.store.move_video(ask, "stopped", note=None)

    async def _open(self, jira: Jira, ask: VideoAsk) -> None:
        if unknown := [c for c in ask.channels if c not in self._names]:
            note = f"No ticket can name {', '.join(unknown)}. Ask again without it."
            await self.store.move_video(ask, "stopped", note=note)
            return
        mark = f"ask-{ask.id}"  # so a ticket opened twice is found, not opened again
        key = await jira.find(mark)
        if key is None:
            labels = [self.config.jira.video_label, mark]
            summary = f"Video: {one_line(ask.topic, 120)}"
            key = await jira.create(
                self.config.jira.issue_type, summary, self.ticket_text(ask, ""), labels
            )
            log.info("intake: opened %s for a video", key)
        await self.store.move_video(ask, "writing", jira_key=key, note=None)

    async def _look(self, jira: Jira, ask: VideoAsk, key: str) -> None:
        for comment in await jira.comments(key):  # newest first
            if comment.id == ask.script_seen:
                return  # nothing newer than the one he answered
            try:
                found = read_script(plain_text(comment.body))
            except TicketProblem:
                continue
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
