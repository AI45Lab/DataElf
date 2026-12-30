from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .playbook import DEFAULT_SECTIONS, SectionSpec


class _StrictConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ModelingConfig(_StrictConfig):
    enabled: bool = False


class TranscriptConfig(_StrictConfig):
    """Configuration for 3-tier progressive high-fidelity trajectory compression."""

    target_max_chars: int = Field(default=180_000, ge=8_000)
    hard_max_chars: int = Field(default=360_000, ge=16_000)
    reasoning_head_tail_chars: int = Field(default=200, ge=0)
    tool_args_max_chars: int = Field(default=2_000, ge=200)
    tool_output_max_chars: int = Field(default=1_200, ge=200)
    tier2_tool_output_chars: int = Field(default=400, ge=120)
    tail_protected_messages: int = Field(default=30, ge=4)
    tier3_chunk_overlap_messages: int = Field(default=5, ge=0)


class AceConfig(_StrictConfig):
    """Job-level offline ACE adaptation settings (Mini-Batch parallelism, KV-cache reuse, capacity cap)."""

    job_id: str | None = Field(default=None, min_length=1)
    profile: Literal["test"] = "test"
    limit: int | None = Field(default=None, ge=1)
    balanced_sample: bool = True
    dedup_sessions: bool = True

    # Mini-Batch parallel execution, KV-cache reuse, and checkpoint/resume
    batch_size: int = Field(default=8, ge=1, le=64)
    max_workers: int = Field(default=8, ge=1, le=32)
    kv_cache_warmup: bool = True
    reflector_snapshot_refresh_every: int = Field(default=1, ge=1, le=32)
    resume: bool = True

    # OpenAI-compatible LLM endpoint settings (secret is read from env var, never stored here)
    api_base_url: str = Field(default="https://token.pjlab.org.cn/v1", min_length=1)
    model: str = Field(default="DeepSeek-V4.1-Flash", min_length=1)
    api_key_env: str = Field(default="OPENAI_API_KEY", min_length=1)
    temperature: float = Field(default=0.2, ge=0.0, le=1.5)
    max_tokens: int = Field(default=8192, ge=256, le=32768)
    timeout_s: float = Field(default=180.0, gt=0.0)
    stream: bool = True
    reasoning_effort: Literal["low", "medium", "high"] | None = None
    disable_thinking: bool = False
    max_retries: int = Field(default=3, ge=0, le=8)

    # ACE Reflector / Curator / Playbook section & capacity governance
    sections: list[SectionSpec] = Field(
        default_factory=lambda: list(DEFAULT_SECTIONS),
        min_length=1,
    )
    max_reflect_rounds: int = Field(default=1, ge=1, le=3)
    max_ops_per_batch: int = Field(default=8, ge=1, le=30)
    dedup_every: int = Field(default=1, ge=0)
    dedup_threshold: float = Field(default=0.72, ge=0.5, le=0.99)
    max_bullets_per_section: int = Field(default=25, ge=2, le=200)
    max_active_bullets: int = Field(default=60, ge=4, le=500)
    max_bullet_chars: int = Field(default=800, ge=250, le=1000)
    transcript: TranscriptConfig = Field(default_factory=TranscriptConfig)

    @model_validator(mode="after")
    def _validate_unique_sections(self) -> AceConfig:
        names = [s.name for s in self.sections]
        prefixes = [s.prefix for s in self.sections]
        if len(set(names)) != len(names):
            raise ValueError("AceConfig.sections must have unique names")
        if len(set(prefixes)) != len(prefixes):
            raise ValueError("AceConfig.sections must have unique prefixes")
        return self


class Trace2ExpConfig(_StrictConfig):
    profile: Literal["test"] = "test"
    tool_python: str = Field(default_factory=lambda: sys.executable, min_length=1)
    persist_raw_trace: bool = False
    compact_workspace: bool = True
    modeling: ModelingConfig = Field(default_factory=ModelingConfig)
    ace: AceConfig = Field(default_factory=AceConfig)

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any]) -> Trace2ExpConfig:
        merged = dict(values)
        for env_name, field_name in (
            ("DATAELF_TRACE2EXP_TOOL_PYTHON", "tool_python"),
            ("WT_SDK_PROFILE", "profile"),
        ):
            if env_name in os.environ:
                merged[field_name] = os.environ[env_name]
        return cls.model_validate(merged)
