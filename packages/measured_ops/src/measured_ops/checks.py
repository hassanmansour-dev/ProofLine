"""Checks shown beside a waiting action (ADR-0025): one hook for whatever mirrors the gate.

The approval surface calls an `ActionChecks` on each paused action and stores the result with
it. It scores nothing and decides nothing: the policy still decides who is asked, and an
executor runs its own checks again before it does anything.
"""

from __future__ import annotations

from typing import Any, Protocol

from measured_ops.contracts import PendingAction
from measured_ops.posting.checks import check_post
from measured_ops.posting.facts import PostingFacts
from measured_ops.posting.links import HttpLinkChecker, LinkChecker
from measured_ops.tools.specs import PUBLISH_POST


class ActionChecks(Protocol):
    async def __call__(self, action: PendingAction) -> list[dict[str, Any]]:
        """JSON-safe `{"id", "level", "note"}` items; [] for a type with no checks."""
        ...


class _ActionChecks:
    def __init__(self, facts: PostingFacts | None, links: LinkChecker) -> None:
        self._facts = facts
        self._links = links

    async def __call__(self, action: PendingAction) -> list[dict[str, Any]]:
        if action.type != PUBLISH_POST.type or self._facts is None:
            return []
        params = PUBLISH_POST.check(action)
        checks = await check_post(params, self._facts, self._links)
        return [c.model_dump(mode="json") for c in checks]


def build_action_checks(
    facts: PostingFacts | None, links: LinkChecker | None = None
) -> ActionChecks:
    """The checks for this deployment. `facts=None` (no posting config) checks nothing;
    `links` defaults to the real, SSRF-safe checker."""
    return _ActionChecks(facts, links or HttpLinkChecker())
