"""Strongly-typed Pydantic v2 Playbook, Reflection, and Curator Delta models for ACE RSI."""
from __future__ import annotations

import json
import re
from collections import defaultdict
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

_SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", flags=re.S | re.I)

# Type alias kept for backwards compatibility; sections are dynamically configurable via SectionSpec.
SectionName = str


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SectionSpec(_StrictModel):
    """Configurable Playbook section definition (name, ID prefix, display title, curator guidance)."""

    name: str = Field(pattern=r"^[a-z][a-z0-9_]{1,48}$")
    prefix: str = Field(pattern=r"^[a-z]{2,8}$")
    title: str = Field(min_length=2, max_length=80)
    description: str = Field(min_length=4, max_length=240)


DEFAULT_SECTIONS: tuple[SectionSpec, ...] = (
    SectionSpec(
        name="strategies_and_insights",
        prefix="str",
        title="STRATEGIES & INSIGHTS",
        description="Transferable problem-solving strategies, diagnostic ordering, and breakthrough patterns",
    ),
    SectionSpec(
        name="common_mistakes",
        prefix="mis",
        title="COMMON MISTAKES & GUARDRAILS",
        description="Recurring traps, false assumptions, and explicit 'Do not / Avoid' anti-patterns",
    ),
    SectionSpec(
        name="tool_and_verification",
        prefix="ver",
        title="TOOL USE & VERIFICATION",
        description="Reliable tool-use conventions, command hygiene, positive/negative controls, and verification checks",
    ),
    SectionSpec(
        name="termination_and_recovery",
        prefix="rec",
        title="TERMINATION & RECOVERY",
        description="Time-boxing, loop detection, fallback pivots, and preventing timeout/truncation",
    ),
)

SECTION_ORDER: tuple[str, ...] = tuple(s.name for s in DEFAULT_SECTIONS)
SECTION_PREFIX: dict[str, str] = {s.name: s.prefix for s in DEFAULT_SECTIONS}
SECTION_TITLES: dict[str, str] = {s.name: s.title for s in DEFAULT_SECTIONS}


def _trim_clean(text: str, limit: int = 800) -> str:
    """Normalize whitespace and trim to ``limit`` chars without chopping mid-sentence or mid-word."""
    collapsed = " ".join(text.strip().split())
    if len(collapsed) <= limit:
        return collapsed
    cut = collapsed[:limit]

    # 1. Prefer a complete sentence boundary within the upper 65% of the budget
    min_sent_pos = int(limit * 0.35)
    best_sent_end = -1
    if cut and cut[-1] in ".!?。！？" and (len(collapsed) == limit or collapsed[limit].isspace() or cut[-1] in "。！？"):
        best_sent_end = len(cut)
    for sep, keep_len in ((". ", 1), ("! ", 1), ("? ", 1), ("。", 1), ("！", 1), ("？", 1)):
        pos = cut.rfind(sep)
        if pos >= min_sent_pos:
            best_sent_end = max(best_sent_end, pos + keep_len)
    if best_sent_end > 0:
        return cut[:best_sent_end].rstrip()

    # 2. Fallback to a clean clause boundary
    min_clause_pos = int(limit * 0.45)
    best_clause_end = -1
    for sep, keep_len in (("; ", 1), ("；", 1)):
        pos = cut.rfind(sep)
        if pos >= min_clause_pos:
            best_clause_end = max(best_clause_end, pos + keep_len)
    if best_clause_end > 0:
        return cut[:best_clause_end].rstrip()

    # 3. Last resort for a single giant run-on sentence: break at word boundary with ellipsis
    word_cut = collapsed[: max(1, limit - 1)]
    sp = word_cut.rfind(" ")
    if sp >= int(limit * 0.4):
        word_cut = word_cut[:sp]
    return word_cut.rstrip(" ,;:-—(") + "…"


def resolve_json_pointer(doc: Any, pointer: str) -> tuple[bool, Any]:
    """Resolve an RFC-6901 JSON Pointer against an in-memory Python object."""
    if not isinstance(pointer, str) or (pointer != "" and not pointer.startswith("/")):
        return False, None
    if pointer == "":
        return True, doc
    current = doc
    for raw_token in pointer[1:].split("/"):
        token = raw_token.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict):
            if token not in current:
                return False, None
            current = current[token]
        elif isinstance(current, list):
            if not token.isdigit():
                return False, None
            idx = int(token)
            if idx < 0 or idx >= len(current):
                return False, None
            current = current[idx]
        else:
            return False, None
    return True, current


def extract_verbatim_quote(
    raw_doc: dict[str, Any] | None,
    pointers: list[str],
    *,
    max_chars: int = 220,
) -> str:
    """Deterministically extract a verbatim snippet from raw_doc at the first resolvable pointer."""
    if raw_doc is None or not pointers:
        return ""
    for ptr in pointers:
        ok, value = resolve_json_pointer(raw_doc, ptr)
        if not ok or value is None:
            continue
        if isinstance(value, str):
            cleaned = _SYSTEM_REMINDER_RE.sub("", value).strip() or value.strip()
        else:
            cleaned = json.dumps(value, ensure_ascii=False)
        snippet = _trim_clean(cleaned, max_chars)
        if snippet:
            return snippet
    return ""


class EvidenceRef(_StrictModel):
    """Traceable source pointer + verbatim quote tying a Playbook bullet back to WT Serving records."""

    record_id: str = Field(min_length=1)
    pointers: list[str] = Field(default_factory=list)
    quote: str = Field(default="", max_length=240)


class Bullet(_StrictModel):
    """Atomic strategy item inside an evolving ACE Playbook."""

    bullet_id: str = Field(pattern=r"^[a-z]{2,8}-\d{5}$")
    section: str = Field(pattern=r"^[a-z][a-z0-9_]{1,48}$")
    content: str = Field(min_length=6, max_length=1000)
    helpful: int = Field(default=0, ge=0)
    harmful: int = Field(default=0, ge=0)
    evidence: list[EvidenceRef] = Field(default_factory=list)
    status: Literal["active", "deprecated"] = "active"

    def render_line(self) -> str:
        return f"[{self.bullet_id}] helpful={self.helpful} harmful={self.harmful} :: {self.content}"


class BulletTag(_StrictModel):
    """Reflector retrospective tag on an existing Playbook bullet."""

    bullet_id: str = Field(min_length=1)
    tag: Literal["helpful", "harmful", "neutral"]
    reason: str = Field(default="", max_length=240)


class ReflectionOutput(_StrictModel):
    """Structured diagnostic output produced by the ACE Reflector."""

    reasoning: str = Field(default="")
    error_identification: str = Field(default="")
    root_cause_analysis: str = Field(default="")
    correct_approach: str = Field(default="")
    key_insight: str = Field(default="")
    evidence_pointers: list[str] = Field(default_factory=list)
    bullet_tags: list[BulletTag] = Field(default_factory=list)


class DeltaOperation(_StrictModel):
    """Atomic delta emitted by the ACE Curator (never rewrites the whole Playbook)."""

    op: Literal["ADD", "UPDATE", "TAG", "DEPRECATE"]
    section: str | None = None
    bullet_id: str | None = None
    content: str | None = None
    tag: Literal["helpful", "harmful"] | None = None
    record_id: str | None = None  # Optional source record_id for Mini-Batch Curator ops
    evidence_pointers: list[str] = Field(default_factory=list)
    reason: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def _validate_op_fields(self) -> DeltaOperation:
        if self.op == "ADD":
            if not self.section or not (self.content and self.content.strip()):
                raise ValueError("ADD requires section and non-empty content")
        elif self.op == "UPDATE":
            if not self.bullet_id or not (self.content and self.content.strip()):
                raise ValueError("UPDATE requires bullet_id and non-empty content")
        elif self.op == "TAG":
            if not self.bullet_id or self.tag is None:
                raise ValueError("TAG requires bullet_id and tag (helpful/harmful)")
        elif self.op == "DEPRECATE":
            if not self.bullet_id:
                raise ValueError("DEPRECATE requires bullet_id")
        return self


class CuratorOutput(_StrictModel):
    """Curator response containing only incremental delta operations."""

    reasoning: str = Field(default="")
    operations: list[DeltaOperation] = Field(default_factory=list)


class DeltaApplySummary(_StrictModel):
    """Deterministic audit summary for one Curator delta application."""

    added: list[str] = Field(default_factory=list)
    updated: list[str] = Field(default_factory=list)
    tagged_helpful: list[str] = Field(default_factory=list)
    tagged_harmful: list[str] = Field(default_factory=list)
    deprecated: list[str] = Field(default_factory=list)
    skipped: list[str] = Field(default_factory=list)
    invalid_pointers_dropped: int = 0


def _default_sections() -> list[SectionSpec]:
    return list(DEFAULT_SECTIONS)


class Playbook(_StrictModel):
    """Living ACE Playbook persisted as strict JSON and rendered to compact Markdown."""

    version: int = Field(default=0, ge=0)
    job_id: str = Field(min_length=1)
    env_name: str | None = None
    harness: str | None = None
    agent_model: str | None = None
    sections: list[SectionSpec] = Field(default_factory=_default_sections, min_length=1)
    next_seq: dict[str, int] = Field(default_factory=dict)
    bullets: list[Bullet] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_sections_and_seq(self) -> Playbook:
        names = [s.name for s in self.sections]
        prefixes = [s.prefix for s in self.sections]
        if len(set(names)) != len(names):
            raise ValueError("Playbook sections must have unique names")
        if len(set(prefixes)) != len(prefixes):
            raise ValueError("Playbook sections must have unique prefixes")
        for s in self.sections:
            self.next_seq.setdefault(s.name, 1)
        return self

    def section_map(self) -> dict[str, SectionSpec]:
        return {s.name: s for s in self.sections}

    def active_bullets(self) -> list[Bullet]:
        return [b for b in self.bullets if b.status == "active"]

    def get_bullet(self, bullet_id: str) -> Bullet | None:
        for b in self.bullets:
            if b.bullet_id == bullet_id:
                return b
        return None

    def _allocate_id(self, section: str) -> str:
        spec = self.section_map()[section]
        seq = self.next_seq.get(section, 1)
        self.next_seq[section] = seq + 1
        return f"{spec.prefix}-{seq:05d}"

    def _filter_pointers(
        self,
        pointers: list[str],
        *,
        valid_pointers: set[str] | None,
        raw_doc: dict[str, Any] | None,
    ) -> tuple[list[str], int]:
        kept: list[str] = []
        dropped = 0
        seen: set[str] = set()
        for ptr in pointers:
            if not isinstance(ptr, str):
                dropped += 1
                continue
            p = ptr.strip()
            if not p or p in seen:
                continue
            ok = True
            if valid_pointers is not None:
                ok = p in valid_pointers
            if not ok and raw_doc is not None:
                ok, _ = resolve_json_pointer(raw_doc, p)
            if ok:
                seen.add(p)
                kept.append(p)
            else:
                dropped += 1
        return kept, dropped

    def apply_delta(
        self,
        record_id: str,
        operations: list[DeltaOperation],
        *,
        outcome: Literal["pass", "fail", "unscored"] = "unscored",
        valid_pointers: set[str] | None = None,
        raw_doc: dict[str, Any] | None = None,
        reflector_tags: list[BulletTag] | None = None,
        max_bullets_per_section: int = 40,
        max_bullet_chars: int = 800,
    ) -> DeltaApplySummary:
        """Deterministically apply Curator delta operations without LLM rewriting."""
        summary = DeltaApplySummary()
        mutated = False
        already_tagged: set[tuple[str, str]] = set()
        sec_map = self.section_map()
        char_cap = min(max(200, max_bullet_chars), 1000)

        def _append_evidence(bullet: Bullet, ptrs: list[str]) -> None:
            quote = extract_verbatim_quote(raw_doc, ptrs)
            for existing in bullet.evidence:
                if existing.record_id == record_id:
                    existing.pointers = list(dict.fromkeys(existing.pointers + ptrs))
                    if not existing.quote and quote:
                        existing.quote = quote
                    return
            bullet.evidence.append(EvidenceRef(record_id=record_id, pointers=ptrs, quote=quote))

        for op in operations:
            ptrs, dropped = self._filter_pointers(
                op.evidence_pointers,
                valid_pointers=valid_pointers,
                raw_doc=raw_doc,
            )
            summary.invalid_pointers_dropped += dropped

            if op.op == "ADD":
                assert op.section is not None and op.content is not None
                sec_name = op.section if op.section in sec_map else self.sections[0].name
                sec_active = [b for b in self.bullets if b.section == sec_name and b.status == "active"]
                if len(sec_active) >= max_bullets_per_section:
                    summary.skipped.append(f"ADD:{sec_name}:section_full")
                    continue
                cleaned = _trim_clean(op.content, char_cap)
                if len(cleaned) < 6:
                    summary.skipped.append(f"ADD:{sec_name}:too_short")
                    continue
                dup = next((b for b in sec_active if b.content.lower() == cleaned.lower()), None)
                if dup is not None:
                    dup.helpful += 1
                    _append_evidence(dup, ptrs)
                    summary.tagged_helpful.append(dup.bullet_id)
                    already_tagged.add((dup.bullet_id, "helpful"))
                    mutated = True
                    continue
                bid = self._allocate_id(sec_name)
                quote = extract_verbatim_quote(raw_doc, ptrs)
                bullet = Bullet(
                    bullet_id=bid,
                    section=sec_name,
                    content=cleaned,
                    helpful=1 if outcome == "pass" else 0,
                    harmful=0,
                    evidence=[EvidenceRef(record_id=record_id, pointers=ptrs, quote=quote)],
                    status="active",
                )
                self.bullets.append(bullet)
                summary.added.append(bid)
                mutated = True

            elif op.op == "UPDATE":
                assert op.bullet_id is not None and op.content is not None
                target = self.get_bullet(op.bullet_id)
                if target is None or target.status != "active":
                    summary.skipped.append(f"UPDATE:{op.bullet_id}:missing_or_inactive")
                    continue
                collapsed_new = " ".join(op.content.strip().split())
                if (
                    len(collapsed_new) > char_cap
                    and len(target.content) >= int(char_cap * 0.85)
                    and len(collapsed_new) > len(target.content)
                ):
                    if ptrs:
                        _append_evidence(target, ptrs)
                        mutated = True
                    summary.skipped.append(f"UPDATE:{op.bullet_id}:bloat_rejected")
                    continue
                cleaned = _trim_clean(collapsed_new, char_cap)
                if len(cleaned) < 6:
                    summary.skipped.append(f"UPDATE:{op.bullet_id}:too_short")
                    continue
                if cleaned.lower() == target.content.lower():
                    if ptrs:
                        _append_evidence(target, ptrs)
                        mutated = True
                    summary.skipped.append(f"UPDATE:{op.bullet_id}:unchanged_after_trim")
                    continue
                target.content = cleaned
                _append_evidence(target, ptrs)
                summary.updated.append(target.bullet_id)
                mutated = True

            elif op.op == "TAG":
                assert op.bullet_id is not None and op.tag is not None
                target = self.get_bullet(op.bullet_id)
                if target is None or target.status != "active":
                    summary.skipped.append(f"TAG:{op.bullet_id}:missing_or_inactive")
                    continue
                key = (target.bullet_id, op.tag)
                if key in already_tagged:
                    continue
                already_tagged.add(key)
                if op.tag == "helpful":
                    target.helpful += 1
                    summary.tagged_helpful.append(target.bullet_id)
                else:
                    target.harmful += 1
                    summary.tagged_harmful.append(target.bullet_id)
                if ptrs:
                    _append_evidence(target, ptrs)
                mutated = True

            elif op.op == "DEPRECATE":
                assert op.bullet_id is not None
                target = self.get_bullet(op.bullet_id)
                if target is None or target.status != "active":
                    summary.skipped.append(f"DEPRECATE:{op.bullet_id}:missing_or_inactive")
                    continue
                target.status = "deprecated"
                summary.deprecated.append(target.bullet_id)
                mutated = True

        # Apply non-neutral Reflector bullet_tags if Curator didn't already tag them
        for btag in reflector_tags or ():
            if btag.tag == "neutral":
                continue
            target = self.get_bullet(btag.bullet_id)
            if target is None or target.status != "active":
                continue
            key = (target.bullet_id, btag.tag)
            if key in already_tagged:
                continue
            already_tagged.add(key)
            if btag.tag == "helpful":
                target.helpful += 1
                summary.tagged_helpful.append(target.bullet_id)
            else:
                target.harmful += 1
                summary.tagged_harmful.append(target.bullet_id)
            mutated = True

        if mutated:
            self.version += 1
        return summary

    def apply_batch_delta(
        self,
        operations: list[DeltaOperation],
        *,
        batch_contexts: dict[str, dict[str, Any]],
        max_bullets_per_section: int = 40,
        max_bullet_chars: int = 800,
    ) -> DeltaApplySummary:
        """Deterministically apply a Mini-Batch Curator output across multiple source trajectories.

        ``batch_contexts`` maps ``record_id`` -> ``{outcome, valid_pointers, raw_doc, reflector_tags}``.
        """
        combined = DeltaApplySummary()
        mutated = False
        already_tagged: set[tuple[str, str, str]] = set()  # (record_id, bullet_id, tag)
        sec_map = self.section_map()
        char_cap = min(max(200, max_bullet_chars), 1000)
        default_rid = next(iter(batch_contexts.keys()), "batch")

        def _append_ev(bullet: Bullet, rec_id: str, ptrs: list[str], raw_doc: dict[str, Any] | None) -> None:
            quote = extract_verbatim_quote(raw_doc, ptrs)
            for existing in bullet.evidence:
                if existing.record_id == rec_id:
                    existing.pointers = list(dict.fromkeys(existing.pointers + ptrs))
                    if not existing.quote and quote:
                        existing.quote = quote
                    return
            bullet.evidence.append(EvidenceRef(record_id=rec_id, pointers=ptrs, quote=quote))

        def _resolve_op_source(op: DeltaOperation) -> tuple[str, list[str], int, dict[str, Any] | None, str]:
            # Prefer explicitly named record_id if present in batch_contexts
            if op.record_id and op.record_id in batch_contexts:
                ctx = batch_contexts[op.record_id]
                ptrs, dropped = self._filter_pointers(
                    op.evidence_pointers,
                    valid_pointers=ctx.get("valid_pointers"),
                    raw_doc=ctx.get("raw_doc"),
                )
                return op.record_id, ptrs, dropped, ctx.get("raw_doc"), str(ctx.get("outcome") or "unscored")
            # Otherwise pick the batch record whose valid_pointers match the most cited pointers
            best_rid = default_rid
            best_ptrs: list[str] = []
            best_dropped = len(op.evidence_pointers)
            best_raw: dict[str, Any] | None = batch_contexts.get(default_rid, {}).get("raw_doc")
            best_outcome = str(batch_contexts.get(default_rid, {}).get("outcome") or "unscored")
            for cand_rid, ctx in batch_contexts.items():
                ptrs, dropped = self._filter_pointers(
                    op.evidence_pointers,
                    valid_pointers=ctx.get("valid_pointers"),
                    raw_doc=ctx.get("raw_doc"),
                )
                if len(ptrs) > len(best_ptrs):
                    best_rid, best_ptrs, best_dropped = cand_rid, ptrs, dropped
                    best_raw = ctx.get("raw_doc")
                    best_outcome = str(ctx.get("outcome") or "unscored")
            return best_rid, best_ptrs, best_dropped, best_raw, best_outcome

        for op in operations:
            rec_id, ptrs, dropped, raw_doc, outcome = _resolve_op_source(op)
            combined.invalid_pointers_dropped += dropped

            if op.op == "ADD":
                assert op.section is not None and op.content is not None
                sec_name = op.section if op.section in sec_map else self.sections[0].name
                sec_active = [b for b in self.bullets if b.section == sec_name and b.status == "active"]
                if len(sec_active) >= max_bullets_per_section:
                    combined.skipped.append(f"ADD:{sec_name}:section_full")
                    continue
                cleaned = _trim_clean(op.content, char_cap)
                if len(cleaned) < 6:
                    combined.skipped.append(f"ADD:{sec_name}:too_short")
                    continue
                dup = next((b for b in sec_active if b.content.lower() == cleaned.lower()), None)
                if dup is not None:
                    dup.helpful += 1
                    _append_ev(dup, rec_id, ptrs, raw_doc)
                    combined.tagged_helpful.append(dup.bullet_id)
                    already_tagged.add((rec_id, dup.bullet_id, "helpful"))
                    mutated = True
                    continue
                bid = self._allocate_id(sec_name)
                quote = extract_verbatim_quote(raw_doc, ptrs)
                bullet = Bullet(
                    bullet_id=bid,
                    section=sec_name,
                    content=cleaned,
                    helpful=1 if outcome == "pass" else 0,
                    harmful=0,
                    evidence=[EvidenceRef(record_id=rec_id, pointers=ptrs, quote=quote)],
                    status="active",
                )
                self.bullets.append(bullet)
                combined.added.append(bid)
                mutated = True

            elif op.op == "UPDATE":
                assert op.bullet_id is not None and op.content is not None
                target = self.get_bullet(op.bullet_id)
                if target is None or target.status != "active":
                    combined.skipped.append(f"UPDATE:{op.bullet_id}:missing_or_inactive")
                    continue
                collapsed_new = " ".join(op.content.strip().split())
                if (
                    len(collapsed_new) > char_cap
                    and len(target.content) >= int(char_cap * 0.85)
                    and len(collapsed_new) > len(target.content)
                ):
                    if ptrs:
                        _append_ev(target, rec_id, ptrs, raw_doc)
                        mutated = True
                    combined.skipped.append(f"UPDATE:{op.bullet_id}:bloat_rejected")
                    continue
                cleaned = _trim_clean(collapsed_new, char_cap)
                if len(cleaned) < 6:
                    combined.skipped.append(f"UPDATE:{op.bullet_id}:too_short")
                    continue
                if cleaned.lower() == target.content.lower():
                    if ptrs:
                        _append_ev(target, rec_id, ptrs, raw_doc)
                        mutated = True
                    combined.skipped.append(f"UPDATE:{op.bullet_id}:unchanged_after_trim")
                    continue
                target.content = cleaned
                _append_ev(target, rec_id, ptrs, raw_doc)
                combined.updated.append(target.bullet_id)
                mutated = True

            elif op.op == "TAG":
                assert op.bullet_id is not None and op.tag is not None
                target = self.get_bullet(op.bullet_id)
                if target is None or target.status != "active":
                    combined.skipped.append(f"TAG:{op.bullet_id}:missing_or_inactive")
                    continue
                key = (rec_id, target.bullet_id, op.tag)
                if key in already_tagged:
                    continue
                already_tagged.add(key)
                if op.tag == "helpful":
                    target.helpful += 1
                    combined.tagged_helpful.append(target.bullet_id)
                else:
                    target.harmful += 1
                    combined.tagged_harmful.append(target.bullet_id)
                if ptrs:
                    _append_ev(target, rec_id, ptrs, raw_doc)
                mutated = True

            elif op.op == "DEPRECATE":
                assert op.bullet_id is not None
                target = self.get_bullet(op.bullet_id)
                if target is None or target.status != "active":
                    combined.skipped.append(f"DEPRECATE:{op.bullet_id}:missing_or_inactive")
                    continue
                target.status = "deprecated"
                combined.deprecated.append(target.bullet_id)
                mutated = True

        # Apply non-neutral Reflector bullet_tags from each trace in the batch (no double-counting per trace)
        for rec_id, ctx in batch_contexts.items():
            for btag in ctx.get("reflector_tags") or ():
                if btag.tag == "neutral":
                    continue
                target = self.get_bullet(btag.bullet_id)
                if target is None or target.status != "active":
                    continue
                key = (rec_id, target.bullet_id, btag.tag)
                if key in already_tagged:
                    continue
                already_tagged.add(key)
                if btag.tag == "helpful":
                    target.helpful += 1
                    combined.tagged_helpful.append(target.bullet_id)
                else:
                    target.harmful += 1
                    combined.tagged_harmful.append(target.bullet_id)
                mutated = True

        if mutated:
            self.version += 1
        return combined

    def render_markdown(self, *, include_empty_sections: bool = True) -> str:
        """Render active bullets into the classic ACE Playbook markdown text format."""
        grouped: dict[str, list[Bullet]] = defaultdict(list)
        for bullet in self.active_bullets():
            grouped[bullet.section].append(bullet)

        lines: list[str] = [
            f"# ACE Playbook (v{self.version})",
            (
                f"<!-- job_id={self.job_id} | env={self.env_name or 'unknown'} | "
                f"harness={self.harness or 'unknown'} | model={self.agent_model or 'unknown'} | "
                f"active_bullets={len(self.active_bullets())} -->"
            ),
            "",
        ]
        for spec in self.sections:
            items = sorted(
                grouped.get(spec.name, []),
                key=lambda b: (b.helpful - b.harmful, b.helpful, -int(b.bullet_id.split("-")[1])),
                reverse=True,
            )
            if not items and not include_empty_sections:
                continue
            lines.append(f"## {spec.title} (`{spec.name}`)")
            if not items:
                lines.append("(empty)")
            else:
                for b in items:
                    lines.append(b.render_line())
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def render_cache_stable_markdown(self, *, include_empty_sections: bool = True) -> str:
        """Render active bullets in an append-only, KV-cache-friendly format.

        Omits volatile version numbers and live helpful/harmful counters, and sorts
        each section by ascending bullet_id so TAG-only batches keep the entire prefix
        100% byte-for-byte identical and new ADDs only append at section tails.
        """
        grouped: dict[str, list[Bullet]] = defaultdict(list)
        for bullet in self.active_bullets():
            grouped[bullet.section].append(bullet)

        lines: list[str] = ["# ACE Playbook", ""]
        for spec in self.sections:
            items = sorted(
                grouped.get(spec.name, []),
                key=lambda b: int(b.bullet_id.split("-")[1]) if "-" in b.bullet_id else 0,
            )
            if not items and not include_empty_sections:
                continue
            lines.append(f"## {spec.title} (`{spec.name}`)")
            if not items:
                lines.append("(empty)")
            else:
                for b in items:
                    lines.append(f"[{b.bullet_id}] :: {b.content}")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def render_utility_telemetry(self, *, max_active_bullets: int | None = None) -> str:
        """Render compact volatile counters placed AFTER the stable Playbook prefix."""
        active = self.active_bullets()
        cap_str = f"{len(active)}/{max_active_bullets}" if max_active_bullets else str(len(active))
        header = f"Playbook v{self.version} | active_bullets={cap_str}"
        if not active:
            return header + "\n(no active bullets yet)"
        ranked = sorted(
            active,
            key=lambda b: (b.helpful - b.harmful, b.helpful, -int(b.bullet_id.split("-")[1])),
            reverse=True,
        )
        items = [f"{b.bullet_id}(+{b.helpful}/-{b.harmful})" for b in ranked]
        return header + "\n" + ", ".join(items)
