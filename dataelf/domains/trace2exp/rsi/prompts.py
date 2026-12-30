"""Prompt templates adapted from ace-agent/ace (Reflector & Curator) for general WT trajectories."""
from __future__ import annotations

from collections.abc import Sequence

from .playbook import DEFAULT_SECTIONS, SectionSpec

REFLECTOR_SYSTEM_PROMPT = """\
You are an expert Agent Trajectory Reflector in an Agentic Context Engineering (ACE) loop.
Your job is to carefully diagnose ONE execution trajectory (either pass or fail) and extract
high-signal, transferable lessons that improve future agent runs on NEW, UNSEEN tasks.

Strict Rules:
1. Ground every diagnosis strictly in the observed trajectory and cite exact RFC-6901 pointers
   (copied verbatim from `ptr=/chosen_trace/...` annotations in the transcript).
2. Generalize ruthlessly: NEVER put task-specific hostnames, port numbers, CVE IDs, random flags,
   or one-off temp filenames into `key_insight` or `correct_approach`. Extract the underlying
   transferable strategy, diagnostic pattern, tool-use discipline, or failure guardrail.
3. Evaluate any existing Playbook bullets that were clearly relevant to this trajectory:
   - Tag a bullet "helpful" if the trajectory followed it (or clearly benefited from the same
     principle) and succeeded, or if failing to follow it directly caused the failure.
   - Tag a bullet "harmful" if the trajectory followed that strategy and it misled/wasted steps
     or caused failure.
   - Only tag bullets that are genuinely relevant; do not spam tags.
4. Output ONLY a single valid JSON object matching the exact schema requested. No markdown prose outside JSON.
"""


def build_reflector_user_prompt(
    *,
    transcript_text: str,
    playbook_markdown: str,
    previous_reflection_json: str | None = None,
) -> str:
    refine_block = ""
    if previous_reflection_json:
        refine_block = f"""
### Previous Reflection Draft (Refine & Tighten)
{previous_reflection_json}

Critique the draft above: remove any task-specific overfitting (ports/URLs/IDs), verify cited
pointers exist verbatim in the transcript, and sharpen the causal root cause.
"""
    return f"""\
### Current Active Playbook
{playbook_markdown}

### Execution Trajectory Transcript
{transcript_text}
{refine_block}
### Required Output JSON Schema
Return ONLY a JSON object with these exact keys:
{{
  "reasoning": "Concise step-by-step causal analysis of why the trajectory succeeded or failed.",
  "error_identification": "Specific mistake, false assumption, or loop point (empty string if clean pass).",
  "root_cause_analysis": "Underlying cause behind the mistake or breakthrough.",
  "correct_approach": "Transferable corrective strategy or winning workflow (no task-specific literals).",
  "key_insight": "1-2 atomic, actionable takeaways reusable on unseen tasks (empty string if nothing generalizable).",
  "evidence_pointers": ["/chosen_trace/..."],
  "bullet_tags": [
    {{"bullet_id": "str-00001", "tag": "helpful|harmful|neutral", "reason": "short concrete justification"}}
  ]
}}
"""


REFLECTOR_CHUNK_SYSTEM_PROMPT = """\
You are summarizing one chronological slice of a very long agent execution trajectory for an ACE Reflector.
Capture only: (1) main hypotheses tested, (2) key tool calls and turning points, (3) failures/errors/loops,
and (4) exact `ptr=/chosen_trace/...` pointers for the most important events. Be concise and factual.
"""


def build_curator_system_prompt(sections: Sequence[SectionSpec] = DEFAULT_SECTIONS) -> str:
    sec_lines = "\n".join(
        f'- "{s.name}" (prefix {s.prefix}-): {s.description}'
        for s in sections
    )
    return f"""\
You are the Master Playbook Curator in an Agentic Context Engineering (ACE) loop.
Your job is to evolve a living Playbook via ATOMIC DELTA OPERATIONS based on the latest Reflection,
WITHOUT ever rewriting the whole Playbook (to prevent brevity bias and context collapse).

Available Sections (use exact section keys):
{sec_lines}

Strict Curation Rules:
1. Check the Current Playbook carefully BEFORE adding anything:
   - If an existing bullet already captures the same insight, emit "TAG" (or "UPDATE" to sharpen its boundary/condition) instead of "ADD".
   - If the reflection contains no genuinely new, transferable insight, return `"operations": []`! Empty deltas are encouraged over bloat.
2. Emit at most 3 operations per trajectory. Every "ADD" or "UPDATE" content must be:
   - Atomic and concise (target <= 550 characters, hard cap 750 characters; one clear rule: WHEN/IF condition -> DO/AVOID action + brief WHY),
   - For "UPDATE": SYNTHESIZE and TIGHTEN the existing rule into a crisp rewrite within <= 550 characters — NEVER mechanically append extra sentences onto an already-long bullet; if the existing bullet is already ~600+ chars and the new insight is a distinct sub-pattern, emit "ADD" (or "TAG") instead of bloating it,
   - Routed accurately to the best matching section above (e.g., explicit "Do not / Avoid ..." anti-patterns belong in the mistakes/guardrails section if configured),
   - 100% transferable (NO CVE IDs, NO ports like 17493, NO task-specific paths/flags),
   - Backed by exact `evidence_pointers` copied verbatim from the reflection/transcript.
3. Use "DEPRECATE" only when an existing bullet is demonstrably contradicted or superseded.
4. Output ONLY a single valid JSON object matching the exact schema requested.
"""


CURATOR_SYSTEM_PROMPT = build_curator_system_prompt(DEFAULT_SECTIONS)


def build_curator_user_prompt(
    *,
    playbook_markdown: str,
    reflection_json: str,
    trajectory_meta_header: str,
    sections: Sequence[SectionSpec] = DEFAULT_SECTIONS,
    utility_telemetry: str | None = None,
) -> str:
    sec_enum = "|".join(s.name for s in sections)
    util_block = f"\n### Live Bullet Utility Telemetry\n{utility_telemetry}\n" if utility_telemetry else ""
    return f"""\
### Current Active Playbook
{playbook_markdown}
{util_block}
### Trajectory Metadata
{trajectory_meta_header}

### Latest Reflection Diagnosis
{reflection_json}

### Required Output JSON Schema
Return ONLY a JSON object with these exact keys:
{{
  "reasoning": "Brief explanation of what is genuinely new vs already covered in the Playbook.",
  "operations": [
    {{
      "op": "ADD",
      "section": "{sec_enum}",
      "content": "Concise, transferable, actionable rule (no task-specific ports/URLs/IDs).",
      "evidence_pointers": ["/chosen_trace/..."],
      "reason": "Why this adds distinct value."
    }},
    {{
      "op": "UPDATE",
      "bullet_id": "str-00001",
      "content": "Concise rewritten bullet (<= 550 chars) tightening prior wording while integrating the new boundary/exception (do NOT append endlessly).",
      "evidence_pointers": ["/chosen_trace/..."],
      "reason": "What boundary or clarification was added."
    }},
    {{
      "op": "TAG",
      "bullet_id": "str-00001",
      "tag": "helpful|harmful",
      "evidence_pointers": ["/chosen_trace/..."],
      "reason": "Why this bullet helped or hurt."
    }},
    {{
      "op": "DEPRECATE",
      "bullet_id": "mis-00002",
      "reason": "Why this bullet is obsolete or harmful."
    }}
  ]
}}
"""


def build_batch_curator_user_prompt(
    *,
    playbook_markdown: str,
    batch_reflections_json: str,
    sections: Sequence[SectionSpec] = DEFAULT_SECTIONS,
    active_count: int,
    max_active_bullets: int,
    max_ops: int = 8,
    utility_telemetry: str | None = None,
) -> str:
    sec_enum = "|".join(s.name for s in sections)
    cap_warning = ""
    if active_count >= int(max_active_bullets * 0.8):
        cap_warning = (
            f"\nIMPORTANT CAPACITY GOVERNANCE: The Playbook currently has {active_count}/{max_active_bullets} "
            "active bullets. Strongly prefer TAG, UPDATE, or DEPRECATE (for weak/redundant rules) over ADD. "
            "Only ADD a rule if it is genuinely high-leverage across multiple tasks.\n"
        )
    util_line = utility_telemetry or f"active_bullets={active_count}/{max_active_bullets}"
    return f"""\
### Current Active Playbook
{playbook_markdown}

### Live Capacity & Bullet Utility Telemetry
{util_line}
{cap_warning}
### Mini-Batch Reflections (Multiple Trajectories Evaluated Against the Playbook Above)
{batch_reflections_json}

### Batch Curation Instructions
Synthesize lessons across ALL trajectories in this Mini-Batch into at most {max_ops} atomic operations:
- Cross-corroborate: if multiple trajectories in this batch point to the same root cause or strategy, emit ONE consolidated ADD or UPDATE (do not emit near-duplicate ADDs).
- For every ADD/UPDATE/TAG, include `"record_id"` set to the exact `record_id` from the reflection above whose `evidence_pointers` you cite.
- Prefer TAG / UPDATE when an existing bullet already covers the principle; return `"operations": []` if nothing genuinely new emerged.
- Never bloat bullets on UPDATE: synthesize & tighten into <= 550 chars (hard cap 750 chars). If a target bullet is already ~600+ chars, either distill it shorter or ADD a separate focused bullet.

### Required Output JSON Schema
Return ONLY a JSON object with these exact keys:
{{
  "reasoning": "Cross-trajectory synthesis of what is genuinely new vs already covered.",
  "operations": [
    {{
      "op": "ADD",
      "section": "{sec_enum}",
      "record_id": "<exact record_id from batch>",
      "content": "Concise, transferable rule (<= 450 chars, no task-specific ports/URLs/IDs).",
      "evidence_pointers": ["/chosen_trace/..."],
      "reason": "Why this adds distinct transferable value."
    }},
    {{
      "op": "UPDATE",
      "bullet_id": "str-00001",
      "record_id": "<exact record_id from batch>",
      "content": "Concise rewritten bullet (<= 550 chars) tightening prior wording while integrating the new boundary/exception (do NOT append endlessly).",
      "evidence_pointers": ["/chosen_trace/..."],
      "reason": "What boundary or clarification was added."
    }},
    {{
      "op": "TAG",
      "bullet_id": "str-00001",
      "record_id": "<exact record_id from batch>",
      "tag": "helpful|harmful",
      "evidence_pointers": ["/chosen_trace/..."],
      "reason": "Why this bullet helped or hurt."
    }},
    {{
      "op": "DEPRECATE",
      "bullet_id": "mis-00002",
      "reason": "Why this bullet is obsolete, redundant, or harmful."
    }}
  ]
}}
"""
