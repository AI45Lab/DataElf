"""ACE Reflector: diagnoses compressed trajectories against the living Playbook."""
from __future__ import annotations

import json
from typing import Any

from .llm import LLMClientProtocol, TokenUsage
from .playbook import BulletTag, Playbook, ReflectionOutput
from .ace_prompts import (
    REFLECTOR_CHUNK_SYSTEM_PROMPT,
    REFLECTOR_SYSTEM_PROMPT,
    build_reflector_user_prompt,
)
from .transcript import CompressedTranscript


def _coerce_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, list):
        return "\n".join(str(x).strip() for x in val if x is not None and str(x).strip())
    return str(val).strip()


def _parse_reflection(raw: dict[str, Any]) -> ReflectionOutput:
    raw_ptrs = raw.get("evidence_pointers")
    ptrs: list[str] = []
    if isinstance(raw_ptrs, list):
        for p in raw_ptrs:
            if isinstance(p, str) and p.strip().startswith("/"):
                ptrs.append(p.strip())

    tags: list[BulletTag] = []
    raw_tags = raw.get("bullet_tags")
    if isinstance(raw_tags, list):
        for item in raw_tags:
            if not isinstance(item, dict):
                continue
            bid = _coerce_str(item.get("bullet_id"))
            tag = _coerce_str(item.get("tag")).lower()
            if bid and tag in ("helpful", "harmful", "neutral"):
                tags.append(
                    BulletTag(
                        bullet_id=bid,
                        tag=tag,  # type: ignore[arg-type]
                        reason=_coerce_str(item.get("reason"))[:240],
                    )
                )

    return ReflectionOutput(
        reasoning=_coerce_str(raw.get("reasoning")),
        error_identification=_coerce_str(raw.get("error_identification")),
        root_cause_analysis=_coerce_str(raw.get("root_cause_analysis")),
        correct_approach=_coerce_str(raw.get("correct_approach")),
        key_insight=_coerce_str(raw.get("key_insight")),
        evidence_pointers=list(dict.fromkeys(ptrs)),
        bullet_tags=tags,
    )


class Reflector:
    """Offline ACE Reflector supporting single-pass, multi-round refine, and Tier-3 chunk synthesis."""

    def __init__(self, llm: LLMClientProtocol, *, max_rounds: int = 1):
        self.llm = llm
        self.max_rounds = max(1, max_rounds)

    def reflect(
        self,
        transcript: CompressedTranscript,
        playbook: Playbook,
        *,
        playbook_markdown: str | None = None,
    ) -> tuple[ReflectionOutput, TokenUsage]:
        usage = TokenUsage()
        # Use append-stable, counter-free Playbook prefix to maximize LLM KV-cache reuse
        playbook_md = (
            playbook_markdown
            if playbook_markdown is not None
            else playbook.render_cache_stable_markdown(include_empty_sections=True)
        )

        # Tier 3 Map-Reduce if transcript was split into multiple overlapping chunks
        if len(transcript.chunks) > 1:
            summaries: list[str] = []
            for idx, chunk in enumerate(transcript.chunks, start=1):
                chunk_prompt = f"{transcript.header}\n\n{chunk}"
                summary_text, u_chunk = self.llm.complete_text(
                    REFLECTOR_CHUNK_SYSTEM_PROMPT, chunk_prompt
                )
                usage.add(u_chunk)
                summaries.append(f"### Slice {idx}/{len(transcript.chunks)} Summary\n{summary_text.strip()}")
            transcript_text = f"{transcript.header}\n\n" + "\n\n".join(summaries)
        else:
            transcript_text = transcript.full_text

        prev_json: str | None = None
        reflection = ReflectionOutput()
        for _ in range(self.max_rounds):
            user_prompt = build_reflector_user_prompt(
                transcript_text=transcript_text,
                playbook_markdown=playbook_md,
                previous_reflection_json=prev_json,
            )
            raw, u_ref = self.llm.complete_json(REFLECTOR_SYSTEM_PROMPT, user_prompt)
            usage.add(u_ref)
            reflection = _parse_reflection(raw)
            prev_json = json.dumps(reflection.model_dump(), ensure_ascii=False, indent=2)

        return reflection, usage
