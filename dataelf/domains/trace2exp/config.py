from __future__ import annotations

import sys
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ModelingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool = False


class Trace2ExpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    profile: Literal["test"] = "test"
    tool_python: str = Field(default_factory=lambda: sys.executable, min_length=1)
    persist_raw_trace: bool = False
    modeling: ModelingConfig = Field(default_factory=ModelingConfig)
