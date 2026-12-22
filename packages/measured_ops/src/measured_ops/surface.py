"""Where approvals happen (ADR-0024): `MEASURED_OPS_APPROVAL_SURFACE` = `inbox` (default)
or `admin`. Exactly one place decides. The local inbox refuses to start under `admin`, and
the admin worker refuses to start under anything else."""

from __future__ import annotations

import os
from typing import Literal, cast

ENV = "MEASURED_OPS_APPROVAL_SURFACE"
Surface = Literal["inbox", "admin"]


def approval_surface() -> Surface:
    raw = os.environ.get(ENV, "").strip() or "inbox"
    if raw not in ("inbox", "admin"):
        raise ValueError(f"{ENV} must be inbox or admin, got {raw!r}")
    return cast(Surface, raw)
