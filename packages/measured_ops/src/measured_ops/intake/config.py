"""The intake config (ADR-0029): TOML, no secret in it, only the names of the variables that
hold them."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Literal, Self
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

from measured_ops.contracts import NAME_PATTERN
from measured_ops.tools.config import ENV_NAME, PROJECT_KEY
from measured_ops.tools.errors import ToolConfigError
from measured_ops.tools.specs import LABEL_PATTERN

HTTPS = r"^https://[a-z0-9.-]+$"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class JiraSection(_Model):
    site: str = Field(pattern=HTTPS)
    project: str = Field(pattern=PROJECT_KEY)
    label: str = Field(pattern=LABEL_PATTERN, description="Only tickets with it are read.")
    video_label: str = Field(
        default="video-ask",
        pattern=LABEL_PATTERN,
        description="On a ticket opened for a video he asked for, until it is closed.",
    )
    desk_label: str = Field(
        default="video-desk",
        pattern=LABEL_PATTERN,
        description="On the one ticket where videos asked for without a ticket are written.",
    )
    issue_type: str = Field(default="Task", pattern=r"^[A-Za-z][A-Za-z ]{0,39}$")
    email_env: str = Field(default="JIRA_EMAIL", pattern=ENV_NAME)
    token_env: str = Field(default="JIRA_API_TOKEN", pattern=ENV_NAME)


class DriveSection(_Model):
    folder: str = Field(pattern=r"^[A-Za-z0-9_-]{10,100}$")
    key_env: str = Field(default="GOOGLE_DRIVE_KEY", pattern=ENV_NAME)


class StorageSection(_Model):
    url: str = Field(pattern=HTTPS)
    bucket: str = Field(pattern=r"^[a-z0-9-]{1,60}$")
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+$", description="The storage account's.")
    max_mb: int = Field(default=50, gt=0, le=200)
    password_env: str = Field(default="OPS_STORAGE_PASSWORD", pattern=ENV_NAME)
    key_env: str = Field(default="SUPABASE_PUBLISHABLE_KEY", pattern=ENV_NAME)


class IntakeConfig(_Model):
    version: Literal[1]
    time_zone: str
    platforms: dict[str, str] = Field(min_length=1, description="What a ticket says → channel.")
    jira: JiraSection
    drive: DriveSection
    storage: StorageSection

    @model_validator(mode="after")
    def _usable(self) -> Self:
        ZoneInfo(self.time_zone)
        if bad := [n for n in self.platforms if n != n.lower().strip()]:
            raise ValueError(f"platform names are lower case: {bad}")
        if bad := [c for c in self.platforms.values() if not re.match(NAME_PATTERN, c)]:
            raise ValueError(f"channel aliases are snake_case: {bad}")
        return self

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.time_zone)


def load_intake_config(path: Path) -> IntakeConfig:
    try:
        return IntakeConfig.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))
    except (OSError, tomllib.TOMLDecodeError, ValueError) as exc:
        raise ToolConfigError(f"intake config {path} is unusable: {exc}") from exc
