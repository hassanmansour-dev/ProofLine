"""Publishing errors (ADR-0025). Messages name channels, checks and error kinds, never a key
or the post's text. What the executor does next depends on the class: was anything sent?"""

from __future__ import annotations

from measured_ops.tools.errors import ToolError, ToolUnavailableError


class PostHeldError(ToolError):
    """A pre-publish check holds the post. Nothing was sent."""

    showable = True


class PublishRejectedError(ToolError):
    """The service answered no: nothing was published, and asking again won't help."""


class PublishNotSentError(ToolUnavailableError):
    """The request never reached the service: nothing was published. Safe to retry."""


class PublishUncertainError(ToolError):
    """An earlier attempt may have been published and it can't be found. Never sent again
    without a human looking at the channel first."""

    showable = True
