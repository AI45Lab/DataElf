from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ModelingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool = False


class Trace2ExpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    profile: Literal["test"] = "test"
    tool_python: str = Field(default_factory=lambda: sys.executable, min_length=1)
    persist_raw_trace: bool = False
    compact_workspace: bool = True
    modeling: ModelingConfig = Field(default_factory=ModelingConfig)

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
