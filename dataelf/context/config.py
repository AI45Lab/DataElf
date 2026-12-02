"""Resolve the task's archive settings before launching the role."""
import json
import os
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

KEY = "DATAELF_CONTEXT_OPTIONS"


class ContextConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool = True
    result_offload_enabled: bool = True
    sqlite_journal_mode: Literal["delete", "wal"] | None = None
    result_threshold_bytes: int = Field(default=12000, ge=4000, le=1000000)
    preview_bytes: int = Field(default=3000, ge=256, le=8000)

    @model_validator(mode="before")
    @classmethod
    def accept_retired_defaults(cls, value):
        if not isinstance(value, dict):
            return value
        options = dict(value)
        for key, default in (("artifact_tracking_enabled", False), ("pressure_projection_enabled", False),
                             ("pressure_threshold_bytes", 100000), ("recent_messages", 8)):
            if key in options:
                old = options.pop(key)
                if type(old) is not type(default) or old != default:
                    raise ValueError(f"{key} is no longer supported; omit it or retain its historical default {default!r}")
        return options


def resolve(*layers):
    value = "{}"
    for layer in (os.environ, *layers):
        if KEY in layer:
            value = layer[KEY]
    try:
        return ContextConfig.model_validate(json.loads(value))
    except ValidationError as error:
        details = "; ".join(
            f"{'.'.join(map(str, item['loc'])) or 'options'}: {item['msg']}"
            for item in error.errors(include_input=False, include_url=False)
        )
        raise ValueError(f"Invalid {KEY}: {details}") from None
    except (ValueError, TypeError):
        raise ValueError(f"Invalid {KEY}: expected a JSON object") from None


def apply(env, *layers):
    config = resolve(*layers)
    env[KEY] = config.model_dump_json()
    return config
