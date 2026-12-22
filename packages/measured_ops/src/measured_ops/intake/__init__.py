"""Posts from Jira tickets (ADR-0029): read the ticket, fetch its video from Google Drive,
queue one job per channel, tell the ticket what went out, delete finished videos.

No model reads or writes anything here, and nothing here approves or posts: a ticket only
puts a post in front of him."""

from measured_ops.intake.config import IntakeConfig, load_intake_config
from measured_ops.intake.service import Intake, intake_from_env

__all__ = ["Intake", "IntakeConfig", "intake_from_env", "load_intake_config"]
