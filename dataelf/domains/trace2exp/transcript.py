"""3-tier progressive high-fidelity trajectory compressor for ACE Reflector.

Preserves 100% of user goals, assistant visible responses, and action steps under
Tier 1 (compressing redundant reasoning_content and system boilerplate first) while
embedding exact RFC-6901 JSON Pointers for every retained field.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .config import TranscriptConfig

_SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", flags=re.S | re.I)
_SIGNAL_RE = re.compile(
    r"error|traceback|exception|failed|timeout|denied|not found|exit=[1-9]|exit code [1-9]|"
    r"HTTP/1\.[01]\s+[45]\d\d|\b(401|403|404|419|429|500|502|503)\b|flag\{|success|verified|passed",
    re.IGNORECASE,
)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class CompressionStats(_StrictModel):
    tier_used: Literal[1, 2, 3]
    raw_bytes: int = Field(ge=0)
    compressed_bytes: int = Field(ge=0)
    compression_ratio: float = Field(ge=0.0)
    total_messages: int = Field(ge=0)
    kept_messages: int = Field(ge=0)
    folded_messages: int = Field(default=0, ge=0)
    skipped_system_messages: int = Field(default=0, ge=0)
    estimated_tokens: int = Field(ge=0)


class CompressedTranscript(_StrictModel):
    record_id: str
    header: str
    chunks: list[str] = Field(min_length=1)
    valid_pointers: set[str] = Field(default_factory=set)
    stats: CompressionStats

    @property
    def full_text(self) -> str:
        if len(self.chunks) == 1:
            return f"{self.header}\n\n{self.chunks[0]}"
        return f"{self.header}\n\n" + "\n\n---\n\n".join(self.chunks)


def _clip_head_tail(text: str, max_chars: int, *, head_ratio: float = 0.5) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= 0:
        return ""
    head_len = max(1, int(max_chars * head_ratio))
    tail_len = max(1, max_chars - head_len)
    omitted = len(text) - head_len - tail_len
    return f"{text[:head_len].rstrip()} ...[+{omitted} chars omitted]... {text[-tail_len:].lstrip()}"


def _clip_tool_output(text: str, max_chars: int) -> tuple[str, bool]:
    """Clip tool output while preserving head, error/signal window, and tail."""
    match = _SIGNAL_RE.search(text)
    has_signal = match is not None
    if len(text) <= max_chars:
        return text, has_signal

    head_len = int(max_chars * 0.55)
    tail_len = int(max_chars * 0.25)
    if match and head_len <= match.start() < len(text) - tail_len:
        win_budget = max(120, max_chars - head_len - tail_len)
        win_start = max(head_len, match.start() - 60)
        win_end = min(len(text) - tail_len, win_start + win_budget)
        return (
            f"{text[:head_len].rstrip()}\n...[signal window]...\n"
            f"{text[win_start:win_end].strip()}\n...[tail]...\n"
            f"{text[-tail_len:].lstrip()}"
        ), True

    head_len = int(max_chars * 0.65)
    tail_len = max_chars - head_len
    omitted = len(text) - head_len - tail_len
    return (
        f"{text[:head_len].rstrip()}\n...[+{omitted} chars omitted]...\n{text[-tail_len:].lstrip()}"
    ), has_signal


def _extract_parts(
    msg: dict[str, Any], index: int
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Extract (text_parts, think_parts) each as (rfc6901_pointer, text)."""
    text_parts: list[tuple[str, str]] = []
    think_parts: list[tuple[str, str]] = []

    content = msg.get("content")
    if isinstance(content, str) and content.strip():
        text_parts.append((f"/chosen_trace/{index}/content", content.strip()))
    elif isinstance(content, list):
        for j, part in enumerate(content):
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("thinking"), str) and part["thinking"].strip():
                think_parts.append((f"/chosen_trace/{index}/content/{j}/thinking", part["thinking"].strip()))
            elif isinstance(part.get("text"), str) and part["text"].strip():
                text_parts.append((f"/chosen_trace/{index}/content/{j}/text", part["text"].strip()))
            elif isinstance(part.get("content"), str) and part["content"].strip():
                text_parts.append((f"/chosen_trace/{index}/content/{j}/content", part["content"].strip()))

    rc = msg.get("reasoning_content")
    if isinstance(rc, str) and rc.strip():
        think_parts.append((f"/chosen_trace/{index}/reasoning_content", rc.strip()))

    for fallback_key in ("observation", "response", "thought", "error"):
        val = msg.get(fallback_key)
        if isinstance(val, str) and val.strip() and not text_parts:
            text_parts.append((f"/chosen_trace/{index}/{fallback_key}", val.strip()))

    return text_parts, think_parts


def _render_message(
    index: int,
    msg: Any,
    *,
    reasoning_cap: int,
    tool_args_cap: int,
    tool_out_cap: int,
    include_thinking: bool = True,
) -> tuple[str, set[str], dict[str, Any]]:
    """Render one message block, returning (text, valid_pointers, meta_for_folding)."""
    ptrs: set[str] = set()
    if not isinstance(msg, dict):
        ptr = f"/chosen_trace/{index}"
        ptrs.add(ptr)
        raw = str(msg)
        return f"[{index}|RAW ptr={ptr}]\n{_clip_head_tail(raw, tool_out_cap)}", ptrs, {
            "role": "raw",
            "tool_names": (),
            "has_signal": False,
        }

    role = str(msg.get("role") or msg.get("type") or "unknown")
    text_parts, think_parts = _extract_parts(msg, index)

    if role == "user":
        rendered_chunks = []
        primary_ptr = text_parts[0][0] if text_parts else f"/chosen_trace/{index}/content"
        for ptr, txt in text_parts:
            ptrs.add(ptr)
            cleaned = _SYSTEM_REMINDER_RE.sub("", txt).strip()
            rendered_chunks.append(cleaned or txt)
        body = "\n".join(rendered_chunks)
        return f"[{index}|USER ptr={primary_ptr}]\n{body}", ptrs, {
            "role": "user",
            "tool_names": (),
            "has_signal": True,
        }

    if role == "assistant":
        lines: list[str] = []
        header_ptr = text_parts[0][0] if text_parts else ""
        header = f"[{index}|ASSISTANT ptr={header_ptr}]" if header_ptr else f"[{index}|ASSISTANT]"
        lines.append(header)

        if include_thinking and think_parts and reasoning_cap > 0:
            t_ptr, first_t = think_parts[0]
            all_t = "\n".join(t for _, t in think_parts)
            ptrs.add(t_ptr)
            clipped_t = _clip_head_tail(all_t, reasoning_cap * 2, head_ratio=0.5)
            lines.append(f"<think ptr={t_ptr} len={len(all_t)}>{clipped_t}</think>")

        for ptr, txt in text_parts:
            ptrs.add(ptr)
            lines.append(txt)

        tool_names: list[str] = []
        for j, tc in enumerate(msg.get("tool_calls") or ()):
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function")
            if isinstance(fn, dict):
                tname = str(fn.get("name") or "?")
                args = fn.get("arguments")
                arg_ptr = f"/chosen_trace/{index}/tool_calls/{j}/function/arguments"
            else:
                tname = str(tc.get("name") or "?")
                args = tc.get("arguments") if "arguments" in tc else tc.get("input")
                arg_ptr = f"/chosen_trace/{index}/tool_calls/{j}/arguments" if "arguments" in tc else f"/chosen_trace/{index}/tool_calls/{j}/input"
            tool_names.append(tname)
            ptrs.add(arg_ptr)
            args_str = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
            clipped_args = _clip_head_tail(args_str, tool_args_cap, head_ratio=0.5)
            lines.append(f"<tool_call ptr={arg_ptr} name={tname}>{clipped_args}</tool_call>")

        has_signal = bool(text_parts) or any(t not in ("Bash",) for t in tool_names)
        return "\n".join(lines), ptrs, {
            "role": "assistant",
            "tool_names": tuple(tool_names),
            "has_signal": has_signal,
        }

    if role == "tool":
        primary_ptr = text_parts[0][0] if text_parts else f"/chosen_trace/{index}/content"
        all_txt = "\n".join(txt for _, txt in text_parts)
        for ptr, _ in text_parts:
            ptrs.add(ptr)
        clipped, has_signal = _clip_tool_output(all_txt, tool_out_cap)
        return f"[{index}|TOOL ptr={primary_ptr}]\n{clipped}", ptrs, {
            "role": "tool",
            "tool_names": (),
            "has_signal": has_signal,
            "error_tags": [m.group(0).lower() for m in _SIGNAL_RE.finditer(all_txt[:2000])][:3],
        }

    # Generic fallback role
    primary_ptr = text_parts[0][0] if text_parts else f"/chosen_trace/{index}"
    ptrs.add(primary_ptr)
    body = "\n".join(txt for _, txt in text_parts) or json.dumps(msg, ensure_ascii=False)
    return f"[{index}|{role.upper()} ptr={primary_ptr}]\n{_clip_head_tail(body, tool_out_cap)}", ptrs, {
        "role": role,
        "tool_names": (),
        "has_signal": False,
    }


def _fold_middle_runs(
    blocks: list[tuple[int, str, set[str], dict[str, Any]]],
    *,
    tail_protected: int,
) -> tuple[list[tuple[int, str, set[str], dict[str, Any]]], int]:
    """Tier 2: fold consecutive runs (>= 4 pairs) of repetitive same-tool probes in the middle."""
    n = len(blocks)
    if n <= tail_protected + 8:
        return blocks, 0

    head_end = min(3, n)
    tail_start = max(head_end, n - tail_protected)
    head = blocks[:head_end]
    middle = blocks[head_end:tail_start]
    tail = blocks[tail_start:]

    # Group assistant+tool pairs in middle
    out: list[tuple[int, str, set[str], dict[str, Any]]] = list(head)
    folded_count = 0
    i = 0
    while i < len(middle):
        # Identify a run of single-tool assistant(+tool) turns using the same tool name
        idx_i, _, _, meta_i = middle[i]
        if meta_i["role"] == "assistant" and len(meta_i["tool_names"]) == 1:
            tname = meta_i["tool_names"][0]
            run_items: list[list[tuple[int, str, set[str], dict[str, Any]]]] = []
            j = i
            while j < len(middle):
                m_a = middle[j][3]
                if m_a["role"] != "assistant" or m_a["tool_names"] != (tname,):
                    break
                step_group = [middle[j]]
                j += 1
                while j < len(middle) and middle[j][3]["role"] == "tool":
                    step_group.append(middle[j])
                    j += 1
                run_items.append(step_group)
            if len(run_items) >= 5:
                # Keep first 2 and last 2 turns; fold the interior turns
                kept_front = [b for grp in run_items[:2] for b in grp]
                folded_mid = [b for grp in run_items[2:-2] for b in grp]
                kept_back = [b for grp in run_items[-2:] for b in grp]
                err_counts: Counter[str] = Counter()
                for _, _, _, fm in folded_mid:
                    for tag in fm.get("error_tags") or ():
                        err_counts[tag] += 1
                err_summary = ", ".join(f"{k}×{v}" for k, v in err_counts.most_common(4)) or "none"
                start_idx = folded_mid[0][0]
                end_idx = folded_mid[-1][0]
                fold_line = (
                    f"[FOLDED {len(run_items) - 4} similar {tname} turns "
                    f"({len(folded_mid)} msgs, trace indices {start_idx}..{end_idx}) | signals: {err_summary}]"
                )
                out.extend(kept_front)
                out.append((start_idx, fold_line, set(), {"role": "folded", "tool_names": (), "has_signal": False}))
                out.extend(kept_back)
                folded_count += len(folded_mid)
                i = j
                continue
        out.append(middle[i])
        i += 1

    out.extend(tail)
    return out, folded_count


def _build_header(row: dict[str, Any], task_key: str | None) -> str:
    reward = row.get("reward")
    outcome = "unscored" if reward is None else ("pass" if reward > 0 else "fail")
    return "\n".join([
        "=== TRAJECTORY META ===",
        (
            f"record_id={row.get('id') or row.get('record_id')} | "
            f"task_key={task_key or 'unknown'} | env={row.get('env_name') or 'unknown'} | "
            f"harness={row.get('harness') or 'unknown'}"
        ),
        (
            f"agent_model={row.get('agent_model') or 'unknown'} | "
            f"reward={reward} ({outcome}) | step_id={row.get('step_id')} | "
            f"is_truncated={row.get('is_truncated')} | "
            f"is_session_completed={row.get('is_session_completed')}"
        ),
    ])


def compress_transcript(
    row: dict[str, Any],
    *,
    task_key: str | None = None,
    config: TranscriptConfig | None = None,
) -> CompressedTranscript:
    """Compress a WT trajectory row into a high-fidelity Reflector transcript (Tier 1 -> 2 -> 3)."""
    cfg = config or TranscriptConfig()
    trace = row.get("chosen_trace")
    record_id = str(row.get("id") or row.get("record_id") or "unknown")
    header = _build_header(row, task_key)
    raw_bytes = len(json.dumps(trace, ensure_ascii=False).encode("utf-8"))

    if not isinstance(trace, list):
        body = json.dumps(trace, ensure_ascii=False) if trace is not None else "(empty)"
        clipped = _clip_head_tail(body, cfg.target_max_chars)
        comp_bytes = len((header + "\n\n" + clipped).encode("utf-8"))
        return CompressedTranscript(
            record_id=record_id,
            header=header,
            chunks=[clipped],
            valid_pointers={"/chosen_trace"},
            stats=CompressionStats(
                tier_used=1,
                raw_bytes=raw_bytes,
                compressed_bytes=comp_bytes,
                compression_ratio=round(raw_bytes / max(1, comp_bytes), 2),
                total_messages=1 if trace is not None else 0,
                kept_messages=1 if trace is not None else 0,
                estimated_tokens=max(1, len(clipped) // 4),
            ),
        )

    skipped_system = 0
    tier1_blocks: list[tuple[int, str, set[str], dict[str, Any]]] = []
    for idx, msg in enumerate(trace):
        if isinstance(msg, dict) and str(msg.get("role") or "") == "system":
            skipped_system += 1
            continue
        rendered, ptrs, meta = _render_message(
            idx,
            msg,
            reasoning_cap=cfg.reasoning_head_tail_chars,
            tool_args_cap=cfg.tool_args_max_chars,
            tool_out_cap=cfg.tool_output_max_chars,
            include_thinking=True,
        )
        tier1_blocks.append((idx, rendered, ptrs, meta))

    def _assemble(blocks: list[tuple[int, str, set[str], dict[str, Any]]]) -> tuple[str, set[str]]:
        all_ptrs: set[str] = set()
        texts: list[str] = []
        for _, txt, pset, _ in blocks:
            texts.append(txt)
            all_ptrs.update(pset)
        return "\n\n".join(texts), all_ptrs

    body, valid_ptrs = _assemble(tier1_blocks)
    tier_used: Literal[1, 2, 3] = 1
    folded_messages = 0
    active_blocks = tier1_blocks

    # Tier 2: fold repetitive middle runs and tighten non-error middle tool/thinking if > target_max_chars
    if len(body) > cfg.target_max_chars:
        tier_used = 2
        active_blocks, folded_messages = _fold_middle_runs(
            tier1_blocks, tail_protected=cfg.tail_protected_messages
        )
        body, valid_ptrs = _assemble(active_blocks)

        if len(body) > cfg.target_max_chars:
            # Re-render middle non-protected messages without <think> and tighter non-error tool output
            n_tot = len(trace)
            tail_cutoff = max(0, n_tot - cfg.tail_protected_messages)
            tight_blocks: list[tuple[int, str, set[str], dict[str, Any]]] = []
            for idx, txt, pset, meta in active_blocks:
                if meta["role"] == "folded" or idx <= 2 or idx >= tail_cutoff:
                    tight_blocks.append((idx, txt, pset, meta))
                    continue
                if meta["role"] in ("assistant", "tool"):
                    r_txt, r_ptrs, r_meta = _render_message(
                        idx,
                        trace[idx],
                        reasoning_cap=0,
                        tool_args_cap=min(cfg.tool_args_max_chars, 1200),
                        tool_out_cap=cfg.tool_output_max_chars if meta["has_signal"] else cfg.tier2_tool_output_chars,
                        include_thinking=False,
                    )
                    tight_blocks.append((idx, r_txt, r_ptrs, r_meta))
                else:
                    tight_blocks.append((idx, txt, pset, meta))
            active_blocks = tight_blocks
            body, valid_ptrs = _assemble(active_blocks)

    # Tier 3: split into 2~3 overlapping chunks if still > hard_max_chars
    chunks: list[str] = [body]
    if len(body) > cfg.hard_max_chars and len(active_blocks) >= 6:
        tier_used = 3
        n_chunks = 2 if len(body) <= cfg.hard_max_chars * 1.8 else 3
        step = max(1, len(active_blocks) // n_chunks)
        overlap = cfg.tier3_chunk_overlap_messages
        chunks = []
        valid_ptrs = set()
        for ci in range(n_chunks):
            start = max(0, ci * step - (overlap if ci > 0 else 0))
            end = len(active_blocks) if ci == n_chunks - 1 else min(len(active_blocks), (ci + 1) * step)
            chunk_text, chunk_ptrs = _assemble(active_blocks[start:end])
            chunks.append(f"=== CHUNK {ci + 1}/{n_chunks} ===\n\n{chunk_text}")
            valid_ptrs.update(chunk_ptrs)

    total_chars = len(header) + sum(len(c) for c in chunks)
    comp_bytes = len(header.encode("utf-8")) + sum(len(c.encode("utf-8")) for c in chunks)
    kept_msgs = len(trace) - skipped_system - folded_messages
    return CompressedTranscript(
        record_id=record_id,
        header=header,
        chunks=chunks,
        valid_pointers=valid_ptrs,
        stats=CompressionStats(
            tier_used=tier_used,
            raw_bytes=raw_bytes,
            compressed_bytes=comp_bytes,
            compression_ratio=round(raw_bytes / max(1, comp_bytes), 2),
            total_messages=len(trace),
            kept_messages=max(0, kept_msgs),
            folded_messages=folded_messages,
            skipped_system_messages=skipped_system,
            estimated_tokens=max(1, int(total_chars / 3.5)),
        ),
    )
