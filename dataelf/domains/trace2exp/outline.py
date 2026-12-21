"""Build a compact, pointer-preserving outline of a normalized WT trajectory."""
from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any

OUTLINE = "tables/trace2exp/trajectory_outline.json"
MAX_ENTRIES = 60
HEAD_ENTRIES = 14
TAIL_ENTRIES = 24
MAX_OUTLINE_BYTES = 24 * 1024

_SIGNAL_RE = re.compile(
    r"error|traceback|failed|exception|timeout|denied|not found|exit code|40[134]|419|429|50[023]|"
    r"flag\{|success|verified|fixed|passed|reconciled|retry|fallback|bypass|confirm",
    re.IGNORECASE,
)


def _escape_token(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _clip(text: str, limit: int) -> str:
    collapsed = re.sub(r"[ \t]+", " ", text.replace("\r\n", "\n")).strip()
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[:limit].rstrip() + "..."


def _extract_text_field(message: dict[str, Any], index: int) -> tuple[str | None, str, int]:
    """Return (pointer, text, total_length) for the primary text content of a message."""
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        return f"/chosen_trace/{index}/content", content, len(content)
    if isinstance(content, list):
        for j, part in enumerate(content):
            if not isinstance(part, dict):
                continue
            for key in ("text", "content", "thinking"):
                val = part.get(key)
                if isinstance(val, str) and val.strip():
                    return f"/chosen_trace/{index}/content/{j}/{key}", val, len(val)
    for key in ("observation", "response", "reasoning_content", "thought", "error"):
        val = message.get(key)
        if isinstance(val, str) and val.strip():
            return f"/chosen_trace/{index}/{key}", val, len(val)
    return None, "", 0


def _summarize_message(index: int, message: Any) -> tuple[dict[str, Any], bool]:
    """Return (entry_dict, is_high_signal)."""
    if not isinstance(message, dict):
        text = str(message)
        return {
            "index": index,
            "role": type(message).__name__,
            "pointer": f"/chosen_trace/{index}",
            "preview": _clip(text, 160),
            "length": len(text),
        }, False

    role = str(message.get("role") or message.get("type") or "unknown")
    pointer, text, total_len = _extract_text_field(message, index)
    entry: dict[str, Any] = {"index": index, "role": role}
    high_signal = False

    if pointer is not None:
        limit = 280 if role == "user" else (200 if role == "assistant" else 180)
        entry["pointer"] = pointer
        entry["length"] = total_len
        if role == "tool" and len(text) > limit:
            match = _SIGNAL_RE.search(text)
            if match and match.start() > 40:
                start = max(0, match.start() - 40)
                entry["preview"] = "..." + _clip(text[start:], limit)
                high_signal = True
            else:
                entry["preview"] = _clip(text, limit)
                if match:
                    high_signal = True
        else:
            entry["preview"] = _clip(text, limit)
            if role == "assistant" or _SIGNAL_RE.search(text):
                high_signal = True

    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        tools = []
        for j, call in enumerate(tool_calls[:4]):
            if not isinstance(call, dict):
                continue
            fn = call.get("function")
            if isinstance(fn, dict):
                name = fn.get("name")
                args = fn.get("arguments")
                arg_ptr = f"/chosen_trace/{index}/tool_calls/{j}/function/arguments"
            else:
                name = call.get("name")
                args = call.get("arguments") or call.get("input")
                arg_ptr = f"/chosen_trace/{index}/tool_calls/{j}/arguments"
            args_str = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
            tools.append({
                "name": str(name or "?"),
                "pointer": arg_ptr,
                "args_preview": _clip(args_str, 110),
            })
            if str(name) in {"Write", "Edit", "MultiEdit"}:
                high_signal = True
        if tools:
            entry["tools"] = tools
            if len(tool_calls) > 4:
                entry["more_tool_calls"] = len(tool_calls) - 4

    return entry, high_signal


def _select_entries(items: list[tuple[dict[str, Any], bool]]) -> tuple[list[dict[str, Any]], int]:
    if len(items) <= MAX_ENTRIES:
        return [entry for entry, _ in items], 0

    head = items[:HEAD_ENTRIES]
    tail = items[-TAIL_ENTRIES:]
    middle = items[HEAD_ENTRIES:-TAIL_ENTRIES]
    budget = MAX_ENTRIES - len(head) - len(tail)

    high = [(idx, entry) for idx, (entry, is_sig) in enumerate(middle) if is_sig]
    if len(high) >= budget:
        step = len(high) / budget
        chosen = [high[int(i * step)] for i in range(budget)]
    else:
        chosen_idx = {idx for idx, _ in high}
        remaining = [(idx, entry) for idx, (entry, _) in enumerate(middle) if idx not in chosen_idx]
        need = budget - len(high)
        if remaining and need > 0:
            step = max(1.0, len(remaining) / need)
            extra = [remaining[min(len(remaining) - 1, int(i * step))] for i in range(min(need, len(remaining)))]
        else:
            extra = []
        chosen = sorted(high + extra, key=lambda pair: pair[0])

    selected = [entry for entry, _ in head] + [entry for _, entry in chosen] + [entry for entry, _ in tail]
    return selected, len(items) - len(selected)


def _enforce_byte_budget(payload: dict[str, Any]) -> dict[str, Any]:
    """Ensure the outline stays compact even when previews are dense Unicode."""
    def encoded_len(obj: dict[str, Any]) -> int:
        return len(json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8"))

    if encoded_len(payload) <= MAX_OUTLINE_BYTES:
        return payload

    entries = list(payload.get("entries") or [])
    omitted = int(payload.get("omitted_entries") or 0)
    # Trim previews first before dropping middle entries.
    for entry in entries:
        if isinstance(entry.get("preview"), str) and len(entry["preview"]) > 110:
            entry["preview"] = entry["preview"][:110].rstrip() + "..."
        for tool in entry.get("tools") or ():
            if isinstance(tool.get("args_preview"), str) and len(tool["args_preview"]) > 70:
                tool["args_preview"] = tool["args_preview"][:70].rstrip() + "..."
    payload["entries"] = entries

    while encoded_len(payload) > MAX_OUTLINE_BYTES and len(entries) > 12:
        mid = len(entries) // 2
        entries.pop(mid)
        omitted += 1
        payload["entries"] = entries
        payload["omitted_entries"] = omitted
    return payload


def build_outline(normalized: dict[str, Any]) -> dict[str, Any]:
    """Build a compact summary view of a normalized trajectory for low-context inspection."""
    trace = normalized.get("chosen_trace")
    base: dict[str, Any] = {
        "record_id": normalized["record_id"],
        "job_id": normalized.get("job_id"),
        "session_id": normalized.get("session_id"),
        "env_type": normalized.get("env_type"),
        "env_name": normalized.get("env_name"),
        "agent_model": normalized.get("agent_model"),
        "reward": normalized.get("reward"),
        "is_truncated": normalized.get("is_truncated"),
        "is_session_completed": normalized.get("is_session_completed"),
        "trace_type": type(trace).__name__,
        "note": (
            "本文件仅提供压缩摘要与原始 RFC 6901 pointer（已跳过 system 模板消息正文）。"
            "核对确切引文时请按 pointer 定向读取 tables/trace2exp/trajectory.json 中的单个字段。"
        ),
    }

    if isinstance(trace, list):
        role_counts: Counter[str] = Counter()
        tool_counts: Counter[str] = Counter()
        skipped_system: list[int] = []
        summarized: list[tuple[dict[str, Any], bool]] = []
        for idx, msg in enumerate(trace):
            if isinstance(msg, dict):
                role = str(msg.get("role") or msg.get("type") or "unknown")
                role_counts[role] += 1
                for tc in msg.get("tool_calls") or ():
                    if isinstance(tc, dict):
                        fn = tc.get("function")
                        tname = fn.get("name") if isinstance(fn, dict) else tc.get("name")
                        if tname:
                            tool_counts[str(tname)] += 1
                if role == "system":
                    skipped_system.append(idx)
                    continue
            else:
                role_counts[type(msg).__name__] += 1
            summarized.append(_summarize_message(idx, msg))

        entries, omitted = _select_entries(summarized)
        base.update({
            "message_count": len(trace),
            "role_counts": dict(role_counts),
            "tool_counts": dict(tool_counts),
            "skipped_system_indices": skipped_system,
            "omitted_entries": omitted,
            "entries": entries,
        })
        return _enforce_byte_budget(base)

    if isinstance(trace, dict):
        entries = []
        for key, value in list(trace.items())[:30]:
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            entries.append({
                "key": str(key),
                "pointer": f"/chosen_trace/{_escape_token(str(key))}",
                "type": type(value).__name__,
                "preview": _clip(text, 180),
            })
        base.update({
            "key_count": len(trace),
            "omitted_entries": max(0, len(trace) - len(entries)),
            "entries": entries,
        })
        return _enforce_byte_budget(base)

    if isinstance(trace, str):
        base.update({
            "pointer": "/chosen_trace",
            "length": len(trace),
            "preview": _clip(trace, 1000),
        })
        return base

    base["preview"] = None
    return base
