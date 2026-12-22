"""What a run's unfinished passes spent (ADR-0024).

A finished pass puts its usage in the graph's state. A pass that is cut off (an error, a
timeout, the kill switch, a crash) loses its state update, so its calls would be missing from
the budget and every new try would start from a full allowance. So each model call is also
written here as it ends, and `call_agent` counts the rows of the pass it is starting again.

    measured_ops_spend(id, thread_id, pass, usage jsonb, recorded_at)

Agent and model names and token counts; never text. A finished pass's rows are ignored (its
usage is in the state) and deleted when the run's next pass starts, or after 90 days. A call
that was still under way when the pass was cut off has no usage to record: it is not counted.

`PostgresSpendLog` blocks: callers on an event loop use `asyncio.to_thread`, except the
callback that records a call, which is one short round trip after a call of many seconds.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any, Protocol

from measured_evals import Usage
from measured_ops.pg_logs import _connect, _Pg

SCHEMA = """
CREATE TABLE IF NOT EXISTS measured_ops_spend (
    id bigserial PRIMARY KEY,
    thread_id text NOT NULL,
    pass integer NOT NULL,
    usage jsonb NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS measured_ops_spend_thread ON measured_ops_spend (thread_id);
DELETE FROM measured_ops_spend WHERE recorded_at < now() - interval '90 days';
"""


class SpendLog(Protocol):
    def add(self, thread_id: str, pass_: int, usage: Usage) -> None: ...

    def lost(self, thread_id: str, pass_: int) -> list[Usage]:
        """The calls recorded for a pass that has no result yet."""
        ...

    def forget_before(self, thread_id: str, pass_: int) -> None: ...


class PostgresSpendLog(_Pg):
    def setup(self) -> None:
        if self._ready:
            return
        with self._setup_lock:
            if not self._ready:
                with _connect(self.url) as conn:
                    conn.execute(SCHEMA)
                self._ready = True

    def add(self, thread_id: str, pass_: int, usage: Usage) -> None:
        self._execute(
            "INSERT INTO measured_ops_spend (thread_id, pass, usage) VALUES (%s, %s, %s)",
            (thread_id, pass_, json.dumps(asdict(usage))),
        )

    def lost(self, thread_id: str, pass_: int) -> list[Usage]:
        rows: list[tuple[Any, ...]] = self._execute(
            "SELECT usage FROM measured_ops_spend WHERE thread_id = %s AND pass = %s ORDER BY id",
            (thread_id, pass_),
        )
        return [Usage(**row[0]) for row in rows]

    def forget_before(self, thread_id: str, pass_: int) -> None:
        self._execute(
            "DELETE FROM measured_ops_spend WHERE thread_id = %s AND pass < %s", (thread_id, pass_)
        )
