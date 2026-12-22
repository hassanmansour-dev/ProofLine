"""Which posts were sent, or might have been (ADR-0025): the memory that stops a second post.

The service has no idempotency key, so a request that timed out may or may not have been
published, and a post just published may not be listed yet. Before each send the executor
records an attempt; a definite "no" removes it; success adds the post's id. A retry that
finds an open attempt looks for the post, and if it can't find it, stops for a human.

A record is a hashed key (`PublishPostSpec.key`), a time and the post's id: never text.
Postgres when `MEASURED_OPS_LOGS_URL` is set (use it where the disk doesn't survive a
restart), else one small file per attempt under `MEASURED_OPS_POSTING_ATTEMPTS_PATH`
(default `~/.measured_ops/publish_attempts`). Synchronous: the executor uses a thread.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from measured_ops.pg_logs import ENV as ENV_LOGS
from measured_ops.pg_logs import _connect, _Pg

ENV = "MEASURED_OPS_POSTING_ATTEMPTS_PATH"
_KEY = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class Attempt:
    ref: str | None = None  # the post's id, once the service confirmed it

    @property
    def finished(self) -> bool:
        return self.ref is not None


class PublishAttempts(Protocol):
    def get(self, key: str) -> Attempt | None: ...

    def start(self, key: str) -> bool:
        """Record an attempt. False if there is one already: the caller must not send."""
        ...

    def finish(self, key: str, ref: str) -> None: ...

    def clear(self, key: str) -> bool:
        """Forget an attempt that published nothing. True if there was one."""
        ...


class FileAttempts:
    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def _path(self, key: str) -> Path:
        if not _KEY.match(key):
            raise ValueError("an attempt key is 64 hexadecimal characters")
        return self.folder / f"{key}.json"

    def get(self, key: str) -> Attempt | None:
        try:
            raw = self._path(key).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        try:
            ref = json.loads(raw).get("ref")
        except (json.JSONDecodeError, AttributeError):
            return Attempt()  # cut off while being written: still an attempt
        return Attempt(ref if isinstance(ref, str) and ref else None)

    def _write(self, path: Path, flags: int, ref: str | None) -> None:
        record = {"ref": ref, "at": datetime.now(UTC).isoformat()}
        with os.fdopen(os.open(path, flags, 0o600), "w", encoding="utf-8") as handle:
            handle.write(json.dumps(record))
            handle.flush()
            os.fsync(handle.fileno())

    def start(self, key: str) -> bool:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._write(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, None)
        except FileExistsError:
            return False
        return True

    def finish(self, key: str, ref: str) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        whole = path.with_suffix(".tmp")
        self._write(whole, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, ref)
        whole.replace(path)

    def clear(self, key: str) -> bool:
        try:
            self._path(key).unlink()
        except FileNotFoundError:
            return False
        return True


SCHEMA = """
CREATE TABLE IF NOT EXISTS measured_ops_publish_attempts (
    key text PRIMARY KEY CHECK (key ~ '^[0-9a-f]{64}$'),
    ref text,
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz
);
"""


class PostgresAttempts(_Pg):
    def setup(self) -> None:
        if self._ready:
            return
        with self._setup_lock:
            if not self._ready:
                with _connect(self.url) as conn:
                    conn.execute(SCHEMA)
                self._ready = True

    def get(self, key: str) -> Attempt | None:
        rows = self._execute("SELECT ref FROM measured_ops_publish_attempts WHERE key = %s", (key,))
        return Attempt(rows[0][0]) if rows else None

    def start(self, key: str) -> bool:
        return bool(
            self._execute(
                "INSERT INTO measured_ops_publish_attempts (key) VALUES (%s) "
                "ON CONFLICT (key) DO NOTHING RETURNING key",
                (key,),
            )
        )

    def finish(self, key: str, ref: str) -> None:
        self._execute(
            "INSERT INTO measured_ops_publish_attempts (key, ref, finished_at) "
            "VALUES (%s, %s, now()) ON CONFLICT (key) DO UPDATE "
            "SET ref = excluded.ref, finished_at = excluded.finished_at",
            (key, ref),
        )

    def clear(self, key: str) -> bool:
        return bool(
            self._execute(
                "DELETE FROM measured_ops_publish_attempts WHERE key = %s RETURNING key", (key,)
            )
        )


def attempts_from_env(env: Mapping[str, str] | None = None) -> PublishAttempts:
    values = os.environ if env is None else env
    url = values.get(ENV_LOGS, "").strip()
    if not url:  # the worker keeps them in its own database, so its commands look there too
        url = values.get("MEASURED_OPS_DB_URL", "").strip()
    if url.startswith(("postgresql://", "postgres://")):
        return PostgresAttempts(url)
    raw = values.get(ENV, "").strip()
    return FileAttempts(
        Path(raw).expanduser() if raw else Path.home() / ".measured_ops" / "publish_attempts"
    )
