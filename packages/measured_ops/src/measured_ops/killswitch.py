"""Kill switch (C10, ADR-0023): one flag that stops every agent run before it starts.

The flag is a file: `MEASURED_OPS_KILL_SWITCH_PATH` (an absolute path), default
`~/.measured_ops/kill_switch`. The default is under the home directory, not the working
directory, and a relative path is refused: every process on the machine must watch the
same file wherever it was started. While it exists:
- the supervisor's `call_agent` raises `KillSwitchEngaged` before running any agent, so
  no model is called and nothing is proposed; the run stops between nodes, its state
  saved, and continues normally once the switch is released (Retry, or the next start);
- the supervisor's `execute` raises it before running any executable action, so no
  approved or "auto" write happens either; the decision stays saved and the action runs
  once after release;
- `proofline golden` starts no item;
- the inbox doesn't continue stopped runs at start-up and refuses Retry;
- the worker skips its jobs that would run agents (digests still go out: they only read).

Engage it from anywhere that can touch the file (`python -m measured_ops.worker kill
--reason ...`, or by hand), with no process to reach. Every supervisor gets it by default
(`KillSwitch.from_env()`), so a runner can't forget to wire it.

With `MEASURED_OPS_DB_URL` set (ADR-0024) there are two switches, the file and the one in
/admin, and either one stops everything. If the database can't be read, the switch counts
as on: not knowing is not permission.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_DIR = ".measured_ops"  # under the home directory
DEFAULT_NAME = "kill_switch"
OLD_DEFAULT = ".data/kill_switch"  # the first default, relative to the working directory

log = logging.getLogger("measured_ops.killswitch")
ENV = "MEASURED_OPS_KILL_SWITCH_PATH"
REASON_MAX = 200


class KillSwitchEngaged(RuntimeError):
    """The kill switch is on: no agent runs until it's released."""


class KillSwitch:
    def __init__(self, path: Path) -> None:
        self.path = path

    @classmethod
    def from_env(cls) -> KillSwitch:
        switch = cls._file_from_env()
        url = os.environ.get("MEASURED_OPS_DB_URL", "").strip()
        return AdminKillSwitch(switch.path, url) if url else switch

    @classmethod
    def _file_from_env(cls) -> KillSwitch:
        raw = os.environ.get(ENV, "").strip()
        if not raw:
            switch = cls(Path.home() / DEFAULT_DIR / DEFAULT_NAME)
            old = Path(OLD_DEFAULT)
            if old.exists() and not switch.path.exists():
                log.warning(
                    "kill switch: %s exists but is no longer read; the switch is %s now. "
                    "Engage it with `python -m measured_ops.worker kill --reason ...`",
                    old.resolve(),
                    switch.path,
                )
            return switch
        path = Path(raw).expanduser()
        if not path.is_absolute():
            raise ValueError(f"{ENV} must be an absolute path, got {raw!r}")
        return cls(path)

    def engaged(self) -> bool:
        return self.path.exists()

    def reason(self) -> str | None:
        """What the person who engaged it wrote, or None when it's off."""
        try:
            return self.path.read_text(encoding="utf-8").strip() or "(no reason given)"
        except FileNotFoundError:
            return None

    def engage(self, reason: str) -> None:
        text = " ".join(reason.split())[:REASON_MAX] or "(no reason given)"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(f"{datetime.now(UTC).isoformat()} {text}\n", encoding="utf-8")

    def release(self) -> bool:
        """Turn it off. True if it was on."""
        try:
            self.path.unlink()
        except FileNotFoundError:
            return False
        return True

    def check(self) -> None:
        """Raise KillSwitchEngaged if it's on."""
        reason = self.reason()
        if reason is not None:
            raise KillSwitchEngaged(f"kill switch is on ({self.path}): {reason}")


class AdminKillSwitch(KillSwitch):
    """The file, plus the switch in /admin (`ops.controls`). `engage` and `release` here
    only touch the file: the row belongs to the person signed in to /admin."""

    def __init__(self, path: Path, url: str) -> None:
        super().__init__(path)
        self.url = url

    def engaged(self) -> bool:
        return self.reason() is not None

    def reason(self) -> str | None:
        here = super().reason()
        if here is not None:
            return here
        from measured_ops.ops_store import kill_reason_now  # needs the `postgres` extra

        try:
            return kill_reason_now(self.url)
        except Exception as exc:
            log.error("kill switch: can't read it from the database (%s)", type(exc).__name__)
            return "the database can't be read, so nothing runs"
