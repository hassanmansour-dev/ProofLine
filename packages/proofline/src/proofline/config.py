"""Settings from environment (.env). Snapshotted into RunConfig per run (ADR-0004)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from proofline.schemas import MAX_WORDS, ModelSpec, RunConfig


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_prefix="PROOFLINE_", extra="ignore", frozen=True
    )

    env: str = "dev"
    # Who the scripts are written for; reaches every prompt via RunConfig (ADR-0012).
    brand_name: str = "Build Clearly"
    max_words: int = Field(default=MAX_WORDS, ge=50, le=1000)
    checkpointer_url: str = "sqlite:///.data/checkpoints.db"
    output_dir: Path = Path("outputs")
    brand_voice_path: Path = Path("docs/BRAND_VOICE.md")
    rubric_path: Path = Path("docs/RUBRIC.md")

    score_threshold: float = 8.0
    max_revisions: int = 3
    max_sources: int = 8
    results_per_query: int = 5
    max_source_chars: int = 4000
    # stub = fixed notes, no network (default); web = Tavily search + LLM extraction
    researcher: Literal["stub", "web"] = "stub"
    search_concurrency: int = Field(default=4, ge=1)
    recursion_limit: int = 40

    llm_provider: str = "anthropic"  # see llm.PROVIDERS
    planner_model: str = "claude-haiku-5-5"
    researcher_model: str = "claude-haiku-5-5"
    writer_model: str = "claude-sonnet-5-6"
    critic_model: str = "claude-fable-5-2"

    def run_config(self) -> RunConfig:
        return RunConfig(
            score_threshold=self.score_threshold,
            max_revisions=self.max_revisions,
            max_sources=self.max_sources,
            results_per_query=self.results_per_query,
            max_source_chars=self.max_source_chars,
            max_words=self.max_words,
            brand_name=self.brand_name,
            models={
                # No temperature: current Claude models reject it (ADR-0015).
                "planner": ModelSpec(model=self.planner_model, max_tokens=2048),
                "researcher": ModelSpec(model=self.researcher_model, max_tokens=4096),
                # Sonnet 5.6 and Fable 5.2 always think, and thinking counts toward the limit.
                "writer": ModelSpec(model=self.writer_model, max_tokens=16_000),
                "critic": ModelSpec(model=self.critic_model, max_tokens=16_000),
            },
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
