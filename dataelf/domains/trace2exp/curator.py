"""ACE Curator: converts a Reflection into atomic DeltaOperations without rewriting the Playbook."""
from __future__ import annotations

import json
from typing import Any

from .llm import LLMClientProtocol, TokenUsage
from .playbook import (
    CuratorOutput,
    DeltaOperation,
    Playbook,
    ReflectionOutput,
)
from .ace_prompts import (
    build_batch_curator_user_prompt,
    build_curator_system_prompt,
    build_curator_user_prompt,
)


def _coerce_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val.strip()
    return str(val).strip()


def _parse_curator(
    raw: dict[str, Any],
    *,
    valid_sections: set[str],
    default_section: str,
    max_ops: int = 3,
) -> CuratorOutput:
    ops: list[DeltaOperation] = []
    raw_ops = raw.get("operations")
    if isinstance(raw_ops, list):
        for item in raw_ops:
            if not isinstance(item, dict):
                continue
            op_name = _coerce_str(item.get("op")).upper()
            if op_name not in ("ADD", "UPDATE", "TAG", "DEPRECATE"):
                continue
            section = _coerce_str(item.get("section")) or None
            if section is not None and section not in valid_sections:
                section = default_section
            bullet_id = _coerce_str(item.get("bullet_id")) or None
            content = _coerce_str(item.get("content")) or None
            if content is not None:
                # Keep full sentences intact so Playbook._trim_clean performs clean sentence-boundary trimming
                content = content[:4000]
            tag = _coerce_str(item.get("tag")).lower() or None
            if tag not in ("helpful", "harmful"):
                tag = None
            record_id = _coerce_str(item.get("record_id")) or None
            raw_ptrs = item.get("evidence_pointers")
            ptrs = [
                p.strip()
                for p in (raw_ptrs if isinstance(raw_ptrs, list) else [])
                if isinstance(p, str) and p.strip().startswith("/")
            ]
            reason = _coerce_str(item.get("reason"))[:300]
            try:
                ops.append(
                    DeltaOperation(
                        op=op_name,  # type: ignore[arg-type]
                        section=section,
                        bullet_id=bullet_id,
                        content=content,
                        tag=tag,  # type: ignore[arg-type]
                        record_id=record_id,
                        evidence_pointers=list(dict.fromkeys(ptrs)),
                        reason=reason,
                    )
                )
            except ValueError:
                continue
            if len(ops) >= max_ops:
                break

    return CuratorOutput(
        reasoning=_coerce_str(raw.get("reasoning")),
        operations=ops,
    )


class Curator:
    """Offline ACE Curator emitting bounded atomic Playbook delta operations."""

    def __init__(self, llm: LLMClientProtocol, *, max_ops_per_trace: int = 3):
        self.llm = llm
        self.max_ops_per_trace = max(1, max_ops_per_trace)

    def curate(
        self,
        reflection: ReflectionOutput,
        playbook: Playbook,
        *,
        trajectory_meta_header: str,
    ) -> tuple[CuratorOutput, TokenUsage]:
        system_prompt = build_curator_system_prompt(playbook.sections)
        user_prompt = build_curator_user_prompt(
            playbook_markdown=playbook.render_cache_stable_markdown(include_empty_sections=True),
            reflection_json=json.dumps(reflection.model_dump(), ensure_ascii=False, indent=2),
            trajectory_meta_header=trajectory_meta_header,
            sections=playbook.sections,
            utility_telemetry=playbook.render_utility_telemetry(),
        )
        raw, usage = self.llm.complete_json(system_prompt, user_prompt)
        return _parse_curator(
            raw,
            valid_sections={s.name for s in playbook.sections},
            default_section=playbook.sections[0].name,
            max_ops=self.max_ops_per_trace,
        ), usage

    def curate_batch(
        self,
        batch_reflections: list[dict[str, Any]],
        playbook: Playbook,
        *,
        max_active_bullets: int = 60,
        max_ops: int = 8,
    ) -> tuple[CuratorOutput, TokenUsage]:
        """Curate a Mini-Batch of Reflections into a single consolidated Delta list."""
        system_prompt = build_curator_system_prompt(playbook.sections)
        user_prompt = build_batch_curator_user_prompt(
            playbook_markdown=playbook.render_cache_stable_markdown(include_empty_sections=True),
            batch_reflections_json=json.dumps(batch_reflections, ensure_ascii=False, indent=2),
            sections=playbook.sections,
            active_count=len(playbook.active_bullets()),
            max_active_bullets=max_active_bullets,
            max_ops=max_ops,
            utility_telemetry=playbook.render_utility_telemetry(max_active_bullets=max_active_bullets),
        )
        raw, usage = self.llm.complete_json(system_prompt, user_prompt)
        return _parse_curator(
            raw,
            valid_sections={s.name for s in playbook.sections},
            default_section=playbook.sections[0].name,
            max_ops=max(1, max_ops),
        ), usage
