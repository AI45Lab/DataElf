"""Unit and end-to-end tests for dataelf.domains.trace2exp ACE job-level extraction."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from dataelf.domains.trace2exp.config import AceConfig, TranscriptConfig
from dataelf.domains.trace2exp.curator import _parse_curator
from dataelf.domains.trace2exp.dedup import deduplicate_playbook, enforce_capacity, wilson_lower_bound
from dataelf.domains.trace2exp.llm import TokenUsage, extract_json_object
from dataelf.domains.trace2exp.playbook import (
    BulletTag,
    DeltaOperation,
    Playbook,
    SectionSpec,
    _trim_clean,
    resolve_json_pointer,
)
from dataelf.domains.trace2exp.ace_prompts import (
    build_batch_curator_user_prompt,
    build_curator_system_prompt,
    build_curator_user_prompt,
)
from dataelf.domains.trace2exp.ace_runner import AceJobModeler, run_offline_ace
from dataelf.domains.trace2exp.source import (
    dedup_by_session,
    extract_task_key,
    select_and_order_rows,
)
from dataelf.domains.trace2exp.transcript import compress_transcript


def _make_sample_trace(n_repeat_bash: int = 2) -> list[dict[str, Any]]:
    trace: list[dict[str, Any]] = [
        {"role": "system", "content": "You are a helpful agent with a very long system template."},
        {
            "role": "user",
            "content": "<system-reminder>\nCurrent date: 2026-12-22\n</system-reminder>\nSolve the authentication bypass bug cleanly.",
        },
    ]
    for i in range(n_repeat_bash):
        trace.append({
            "role": "assistant",
            "reasoning_content": "Thinking deeply about step " + str(i) + " " + ("x" * 600),
            "tool_calls": [
                {
                    "function": {
                        "name": "Bash",
                        "arguments": json.dumps({"command": f"curl -i http://example.local/check/{i}"}),
                    }
                }
            ],
        })
        trace.append({
            "role": "tool",
            "content": f"HTTP/1.1 404 Not Found\nbody line {i}",
        })
    trace.append({
        "role": "assistant",
        "content": [
            {"type": "thinking", "thinking": "Long final thought " + ("y" * 600)},
            {"type": "text", "text": "Final conclusion: verified fix works end to end."},
        ],
    })
    return trace


def test_transcript_tier1_preserves_user_goal_conclusion_and_valid_pointers() -> None:
    trace = _make_sample_trace(n_repeat_bash=2)
    row = {
        "id": "rec-001",
        "env_name": "harbor",
        "harness": "claude-code",
        "agent_model": "glm-5.3",
        "reward": 10.0,
        "step_id": 12,
        "is_truncated": False,
        "is_session_completed": True,
        "chosen_trace": trace,
    }
    comp = compress_transcript(row, task_key="task-1")

    assert comp.stats.tier_used == 1
    assert comp.stats.skipped_system_messages == 1
    assert comp.stats.folded_messages == 0
    assert "<system-reminder>" not in comp.full_text
    assert "Solve the authentication bypass bug cleanly." in comp.full_text
    assert "Final conclusion: verified fix works end to end." in comp.full_text
    assert len(comp.valid_pointers) >= 6

    raw_doc = {"chosen_trace": trace}
    for ptr in comp.valid_pointers:
        ok, _ = resolve_json_pointer(raw_doc, ptr)
        assert ok, f"Pointer failed to resolve: {ptr}"


def test_transcript_tier2_folds_repetitive_middle_and_tier3_chunks() -> None:
    trace = _make_sample_trace(n_repeat_bash=18)
    row = {"id": "rec-long", "reward": 0.0, "step_id": 40, "chosen_trace": trace}

    cfg_t2 = TranscriptConfig(target_max_chars=8_000, hard_max_chars=40_000, tail_protected_messages=4)
    comp2 = compress_transcript(row, config=cfg_t2)
    assert comp2.stats.tier_used == 2
    assert comp2.stats.folded_messages > 0
    assert "FOLDED" in comp2.full_text
    assert "Final conclusion: verified fix works end to end." in comp2.full_text

    # Force Tier 3 chunking with diverse non-foldable tools exceeding hard_max_chars
    big_trace: list[dict[str, Any]] = [
        {"role": "user", "content": "Investigate multi-service deployment issue."},
    ]
    tool_cycle = ("Bash", "Read", "WebFetch", "Edit")
    for i in range(28):
        big_trace.append({
            "role": "assistant",
            "content": f"Step {i} analysis note " + ("a" * 300),
            "tool_calls": [
                {"function": {"name": tool_cycle[i % 4], "arguments": json.dumps({"arg": "b" * 400})}}
            ],
        })
        big_trace.append({"role": "tool", "content": f"HTTP/1.1 500 Error {i} " + ("z" * 900)})
    cfg_t3 = TranscriptConfig(target_max_chars=8_000, hard_max_chars=16_000, tail_protected_messages=4)
    comp3 = compress_transcript({"id": "rec-huge", "chosen_trace": big_trace}, config=cfg_t3)
    assert comp3.stats.tier_used == 3
    assert len(comp3.chunks) >= 2


def test_playbook_apply_delta_and_pointer_filtering() -> None:
    pb = Playbook(job_id="job-test", env_name="harbor", harness="claude-code", agent_model="glm-5.3")
    valid = {"/chosen_trace/1/content", "/chosen_trace/3/tool_calls/0/function/arguments"}

    s1 = pb.apply_delta(
        "rec-1",
        [
            DeltaOperation(
                op="ADD",
                section="strategies_and_insights",
                content="Inspect response headers before guessing backend framework.",
                evidence_pointers=["/chosen_trace/1/content", "/chosen_trace/999/fake"],
                reason="Generalizable recon pattern",
            ),
            DeltaOperation(
                op="ADD",
                section="common_mistakes",
                content="Avoid repeating identical failing requests without inspecting response bodies.",
                evidence_pointers=["/chosen_trace/3/tool_calls/0/function/arguments"],
                reason="Prevents loops",
            ),
        ],
        outcome="pass",
        valid_pointers=valid,
    )
    assert s1.added == ["str-00001", "mis-00001"]
    assert s1.invalid_pointers_dropped == 1
    assert pb.version == 1
    assert pb.get_bullet("str-00001").evidence[0].pointers == ["/chosen_trace/1/content"]  # type: ignore[union-attr]

    s2 = pb.apply_delta(
        "rec-2",
        [
            DeltaOperation(
                op="UPDATE",
                bullet_id="str-00001",
                content="Inspect HTTP response headers and error bodies first to identify the stack accurately.",
                evidence_pointers=["/chosen_trace/1/content"],
                reason="Added error body clause",
            ),
            DeltaOperation(
                op="TAG",
                bullet_id="mis-00001",
                tag="helpful",
                reason="Avoided blind retries",
            ),
        ],
        outcome="fail",
        valid_pointers=valid,
        reflector_tags=[BulletTag(bullet_id="mis-00001", tag="helpful", reason="Duplicate tag should not double count")],
    )
    assert s2.updated == ["str-00001"]
    assert s2.tagged_helpful == ["mis-00001"]
    # Initial helpful=1 (from pass in s1) + 1 from s2 TAG (duplicate reflector tag ignored)
    assert pb.get_bullet("mis-00001").helpful == 2  # type: ignore[union-attr]

    md = pb.render_markdown()
    assert "[str-00001] helpful=1 harmful=0 ::" in md
    assert "[mis-00001] helpful=2 harmful=0 ::" in md


def test_deduplicate_playbook_merges_similar_bullets_in_same_section() -> None:
    pb = Playbook(job_id="job-dedup")
    pb.apply_delta(
        "rec-1",
        [
            DeltaOperation(
                op="ADD",
                section="tool_and_verification",
                content="Always verify command exit code and inspect full stderr before retrying a script.",
                evidence_pointers=["/chosen_trace/1/content"],
            ),
        ],
        outcome="pass",
    )
    pb.apply_delta(
        "rec-2",
        [
            DeltaOperation(
                op="ADD",
                section="tool_and_verification",
                content="Always verify command exit code and inspect full stderr before retrying a script run.",
                evidence_pointers=["/chosen_trace/2/content"],
            ),
        ],
        outcome="pass",
    )
    assert len(pb.active_bullets()) == 2
    rep = deduplicate_playbook(pb, cosine_threshold=0.80)
    assert len(rep.merged_pairs) == 1
    assert rep.active_after == 1
    survivor = pb.active_bullets()[0]
    assert survivor.helpful == 2
    assert len(survivor.evidence) == 2


def test_extract_json_object_handles_fences_and_prose() -> None:
    assert extract_json_object('{"a": 1}') == {"a": 1}
    assert extract_json_object("Here is JSON:\n```json\n{\"op\": \"ADD\"}\n```\nDone.") == {"op": "ADD"}
    assert extract_json_object('Note: {"nested": {"k": "v"}} trailing text') == {"nested": {"k": "v"}}


def test_session_dedup_and_balanced_selection() -> None:
    rows = [
        {"id": "r1", "session_id": "s1", "is_session_completed": False, "is_terminal": False, "step_id": 10, "created_at": 1, "reward": 0.0, "dataset": '{"task_id": "t1"}'},
        {"id": "r2", "session_id": "s1", "is_session_completed": True, "is_terminal": True, "step_id": 15, "created_at": 2, "reward": 10.0, "dataset": '{"task_id": "t1"}'},
        {"id": "r3", "session_id": "s2", "is_session_completed": True, "is_terminal": True, "step_id": 40, "created_at": 3, "reward": 0.0, "dataset": '{"task_id": "t1"}'},
        {"id": "r4", "session_id": "s3", "is_session_completed": True, "is_terminal": True, "step_id": 12, "created_at": 4, "reward": 10.0, "dataset": '{"bundle_task": "T2"}'},
    ]
    deduped = dedup_by_session(rows)
    assert [r["id"] for r in deduped] == ["r2", "r3", "r4"]
    assert extract_task_key(deduped[2]["dataset"]) == "t2"

    chosen = select_and_order_rows(deduped, limit=2, balanced=True)
    # Mixed task t1 pair (pass r2 + fail r3) selected first
    assert [r["id"] for r in chosen] == ["r2", "r3"]


class _FakeLLM:
    def __init__(self) -> None:
        self.calls = 0

    def complete_text(self, system_prompt: str, user_prompt: str) -> tuple[str, TokenUsage]:
        self.calls += 1
        return "Slice summary with /chosen_trace/1/content", TokenUsage(prompt_tokens=100, completion_tokens=30, calls=1)

    def complete_json(self, system_prompt: str, user_prompt: str) -> tuple[dict[str, Any], TokenUsage]:
        self.calls += 1
        if "Reflector" in system_prompt:
            return {
                "reasoning": "Agent succeeded by checking headers first.",
                "error_identification": "",
                "root_cause_analysis": "Clear initial reconnaissance.",
                "correct_approach": "Inspect headers before fuzzing.",
                "key_insight": "Check response headers and status codes before probing deeper endpoints.",
                "evidence_pointers": ["/chosen_trace/1/content"],
                "bullet_tags": [],
            }, TokenUsage(prompt_tokens=300, completion_tokens=80, cached_tokens=100, calls=1)
        return {
            "reasoning": "Adding transferable recon bullet.",
            "operations": [
                {
                    "op": "ADD",
                    "section": "strategies_and_insights",
                    "content": "Inspect response headers and error formats before running broad endpoint probes.",
                    "evidence_pointers": ["/chosen_trace/1/content"],
                    "reason": "Reusable across web and API tasks",
                }
            ],
        }, TokenUsage(prompt_tokens=250, completion_tokens=70, calls=1)


def test_run_offline_ace_end_to_end_with_mock_llm(tmp_path: Path) -> None:
    trace = _make_sample_trace(n_repeat_bash=2)
    rows = [
        {
            "id": "rec-a",
            "job_id": "job-demo",
            "session_id": "s-a",
            "env_name": "harbor",
            "harness": "claude-code",
            "agent_model": "glm-5.3",
            "reward": 10.0,
            "step_id": 10,
            "is_truncated": False,
            "is_session_completed": True,
            "dataset": '{"task_id": "task-a"}',
            "chosen_trace": trace,
        },
        {
            "id": "rec-b",
            "job_id": "job-demo",
            "session_id": "s-b",
            "env_name": "harbor",
            "harness": "claude-code",
            "agent_model": "glm-5.3",
            "reward": 0.0,
            "step_id": 25,
            "is_truncated": True,
            "is_session_completed": True,
            "dataset": '{"task_id": "task-b"}',
            "chosen_trace": trace,
        },
    ]
    cfg = AceConfig(job_id="job-demo", limit=2, batch_size=1, max_workers=1, dedup_every=2)
    metrics = run_offline_ace(cfg, tmp_path, rows=rows, llm_client=_FakeLLM(), verbose=False)

    assert metrics["processed_traces"] == 2
    assert metrics["failed_traces"] == 0
    assert metrics["active_bullets"] == 1  # second identical ADD auto-merged as helpful tag
    assert (tmp_path / "playbook.md").is_file()
    assert (tmp_path / "playbook.json").is_file()
    assert (tmp_path / "delta_history.jsonl").is_file()
    assert (tmp_path / "run_metrics.json").is_file()
    pb = Playbook.model_validate_json((tmp_path / "playbook.json").read_text(encoding="utf-8"))
    assert pb.active_bullets()[0].helpful == 2
    # Auto-filled verbatim quote stripped of <system-reminder>
    assert pb.active_bullets()[0].evidence[0].quote == "Solve the authentication bypass bug cleanly."


def test_custom_configurable_sections_and_quote_extraction() -> None:
    custom_secs = [
        SectionSpec(
            name="formulas_and_calculations",
            prefix="frm",
            title="FORMULAS & CALCULATIONS",
            description="Reusable quantitative formulas and unit checks",
        ),
        SectionSpec(
            name="domain_concepts",
            prefix="dom",
            title="DOMAIN CONCEPTS",
            description="Core accounting and regulatory definitions",
        ),
    ]
    cfg = AceConfig(job_id="fin-job", sections=custom_secs)
    pb = Playbook(job_id=cfg.job_id, sections=cfg.sections)

    sys_p = build_curator_system_prompt(pb.sections)
    usr_p = build_curator_user_prompt(
        playbook_markdown=pb.render_markdown(),
        reflection_json="{}",
        trajectory_meta_header="meta",
        sections=pb.sections,
    )
    assert "formulas_and_calculations" in sys_p
    assert "formulas_and_calculations|domain_concepts" in usr_p

    raw_doc = {
        "chosen_trace": [
            {"role": "user", "content": "<system-reminder>ignore</system-reminder>Compute YoY EBITDA margin."},
            {"role": "assistant", "content": "EBITDA margin = EBITDA / Total Revenue."},
        ]
    }
    res = pb.apply_delta(
        "rec-fin-1",
        [
            DeltaOperation(
                op="ADD",
                section="formulas_and_calculations",
                content="Always divide EBITDA by total revenue from the same fiscal period before expressing as a percentage.",
                evidence_pointers=["/chosen_trace/1/content"],
            ),
        ],
        outcome="pass",
        raw_doc=raw_doc,
    )
    assert res.added == ["frm-00001"]
    bullet = pb.get_bullet("frm-00001")
    assert bullet is not None
    assert bullet.evidence[0].quote == "EBITDA margin = EBITDA / Total Revenue."
    md = pb.render_markdown()
    assert "## FORMULAS & CALCULATIONS (`formulas_and_calculations`)" in md
    assert "[frm-00001]" in md


class _BatchFakeLLM:
    def __init__(self) -> None:
        self.reflect_calls = 0
        self.curate_calls = 0
        self._seq = 0

    def complete_text(self, system_prompt: str, user_prompt: str) -> tuple[str, TokenUsage]:
        return "summary", TokenUsage(prompt_tokens=10, completion_tokens=5, calls=1)

    def complete_json(self, system_prompt: str, user_prompt: str) -> tuple[dict[str, Any], TokenUsage]:
        if "Reflector" in system_prompt:
            self.reflect_calls += 1
            return {
                "reasoning": "Diagnosed trajectory cleanly.",
                "key_insight": "Check state before retrying.",
                "evidence_pointers": ["/chosen_trace/1/content"],
                "bullet_tags": [],
            }, TokenUsage(prompt_tokens=100, completion_tokens=30, calls=1)
        self.curate_calls += 1
        self._seq += 1
        # Extract first record_id mentioned in batch prompt
        rec_id = None
        for line in user_prompt.splitlines():
            if '"record_id":' in line:
                rec_id = line.split('"record_id":', 1)[1].strip().strip('", ')
                break
        bullet_texts = {
            1: "Inspect HTTP response headers and status codes before guessing backend framework routes.",
            11: "Enforce a strict step budget and write a runnable fallback script before exploration consumes the session.",
        }
        return {
            "reasoning": "Consolidated mini-batch into 1 distinct rule.",
            "operations": [
                {
                    "op": "ADD",
                    "section": "strategies_and_insights",
                    "record_id": rec_id,
                    "content": bullet_texts.get(self._seq, f"Distinct batch strategy {self._seq}."),
                    "evidence_pointers": ["/chosen_trace/1/content"],
                    "reason": "Cross-corroborated in batch",
                }
            ],
        }, TokenUsage(prompt_tokens=150, completion_tokens=40, calls=1)


def test_minibatch_parallel_and_checkpoint_resume(tmp_path: Path) -> None:
    trace = _make_sample_trace(n_repeat_bash=2)
    all_rows = [
        {
            "id": f"rec-{i}",
            "job_id": "job-batch",
            "session_id": f"sess-{i}",
            "env_name": "harbor",
            "harness": "claude-code",
            "agent_model": "glm-5.3",
            "reward": 10.0 if i % 2 == 0 else 0.0,
            "step_id": 10 + i,
            "is_truncated": False,
            "is_session_completed": True,
            "dataset": json.dumps({"task_id": f"task-{i}"}),
            "chosen_trace": trace,
        }
        for i in range(4)
    ]

    # Run 1: process first 2 rows as 1 Mini-Batch (2 parallel Reflector calls + 1 Batch Curator call)
    llm1 = _BatchFakeLLM()
    cfg1 = AceConfig(
        job_id="job-batch",
        limit=4,
        batch_size=2,
        max_workers=2,
        resume=True,
        dedup_every=1,
        max_active_bullets=10,
    )
    m1 = run_offline_ace(cfg1, tmp_path, rows=all_rows[:2], llm_client=llm1, verbose=False)
    assert llm1.reflect_calls == 2
    assert llm1.curate_calls == 1
    assert m1["processed_traces"] == 2
    assert m1["resumed_from_checkpoint"] is False
    assert (tmp_path / "checkpoint.json").is_file()

    # Run 2: resume with all 4 rows -> first 2 skipped, only last 2 processed
    llm2 = _BatchFakeLLM()
    llm2._seq = 10  # distinct content for batch 2
    m2 = run_offline_ace(cfg1, tmp_path, rows=all_rows, llm_client=llm2, verbose=False)
    assert m2["resumed_from_checkpoint"] is True
    assert llm2.reflect_calls == 2
    assert llm2.curate_calls == 1
    assert m2["processed_traces"] == 4
    assert m2["active_bullets"] == 2

    pb = Playbook.model_validate_json((tmp_path / "playbook.json").read_text(encoding="utf-8"))
    for b in pb.active_bullets():
        assert b.evidence[0].quote == "Solve the authentication bypass bug cleanly."


def test_playbook_capacity_governance_prunes_harmful_and_enforces_caps() -> None:
    pb = Playbook(job_id="job-cap")
    for i in range(6):
        pb.apply_delta(
            f"rec-{i}",
            [
                DeltaOperation(
                    op="ADD",
                    section="strategies_and_insights",
                    content=f"Unique transferable rule number {i} covering case alpha-{i}.",
                    evidence_pointers=[],
                )
            ],
            outcome="pass" if i >= 2 else "fail",
        )
    # Mark str-00001 strongly net-harmful (harmful=4, helpful=0) and boost str-00006
    pb.get_bullet("str-00001").harmful = 4  # type: ignore[union-attr]
    pb.get_bullet("str-00006").helpful = 5  # type: ignore[union-attr]

    # Enforce global cap=3 while protecting str-00002 (grace period)
    report = enforce_capacity(
        pb,
        max_active_bullets=3,
        max_bullets_per_section=3,
        protected_ids={"str-00002"},
    )
    active_ids = {b.bullet_id for b in pb.active_bullets()}
    assert len(active_ids) == 3
    assert "str-00001" not in active_ids  # strongly net-harmful pruned first
    assert "str-00002" in active_ids      # newly-added protected bullet preserved
    assert "str-00006" in active_ids      # highest-utility bullet preserved
    assert len(report.pruned_ids) == 3


def test_aimd_concurrency_backs_off_on_congestion(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("dataelf.domains.trace2exp.ace_runner.time.sleep", lambda _: None)

    class _CongestedLLM(_BatchFakeLLM):
        def __init__(self) -> None:
            super().__init__()
            self._hits = 2  # simulate 2 rate-limit hits during batch 1

        def pop_congestion_events(self) -> int:
            h = self._hits
            self._hits = 0
            return h

    trace = _make_sample_trace(n_repeat_bash=1)
    rows = [
        {
            "id": f"c-{i}",
            "job_id": "job-aimd",
            "session_id": f"cs-{i}",
            "reward": 10.0,
            "step_id": 5,
            "is_truncated": False,
            "is_session_completed": True,
            "dataset": json.dumps({"task_id": f"ct-{i}"}),
            "chosen_trace": trace,
        }
        for i in range(4)
    ]
    cfg = AceConfig(job_id="job-aimd", limit=4, batch_size=2, max_workers=8, resume=False)
    metrics = run_offline_ace(cfg, tmp_path, rows=rows, llm_client=_CongestedLLM(), verbose=False)
    assert metrics["throttle_events"] == 1
    assert metrics["final_workers"] == 4  # halved from 8 -> 4 after batch 1 congestion


def test_sentence_clean_trim_and_update_bloat_guard() -> None:
    # 1. _parse_curator must NOT mid-word chop at 1000 chars before _trim_clean runs
    s1 = "First complete strategy sentence covering response headers and baseline differential checks."
    s2 = "Second complete strategy sentence covering framework fingerprinting via package mirrors."
    s3 = "Third overly long trailing clause " + ("detail " * 140) + "end."
    long_text = f"{s1} {s2} {s3}"
    assert len(long_text) > 1000

    parsed = _parse_curator(
        {
            "reasoning": "test",
            "operations": [
                {
                    "op": "ADD",
                    "section": "strategies_and_insights",
                    "content": long_text,
                    "evidence_pointers": ["/chosen_trace/1/content"],
                }
            ],
        },
        valid_sections={"strategies_and_insights"},
        default_section="strategies_and_insights",
    )
    assert len(parsed.operations) == 1
    assert len(parsed.operations[0].content or "") > 1000

    pb = Playbook(job_id="job-trim")
    add_res = pb.apply_delta("rec-1", parsed.operations, outcome="pass", max_bullet_chars=300)
    assert add_res.added == ["str-00001"]
    b = pb.get_bullet("str-00001")
    assert b is not None
    # Trimmed cleanly at sentence 2 boundary (no mid-word chop)
    assert b.content == f"{s1} {s2}"
    assert b.content.endswith(".")

    # 2. Single giant unpunctuated run-on sentence trims cleanly at word boundary with ellipsis
    runon = "Never assume default routing " + ("because servers normalize paths " * 20)
    trimmed_runon = _trim_clean(runon, limit=200)
    assert len(trimmed_runon) <= 200
    assert trimmed_runon.endswith("…")
    assert not trimmed_runon.endswith(" …")

    # 3. Bloat guard: when an existing bullet is already >=85% of cap, appending past cap is rejected
    pb2 = Playbook(job_id="job-bloat")
    base = ("Always verify live side effects before declaring success on any target. " * 4).strip()
    assert 260 <= len(base) <= 300
    pb2.apply_delta(
        "rec-a",
        [DeltaOperation(op="ADD", section="tool_and_verification", content=base, evidence_pointers=["/chosen_trace/1/content"])],
        max_bullet_chars=300,
    )
    bloated = base + " Also keep appending endless extra clauses that blow past the character budget."
    upd_bloat = pb2.apply_delta(
        "rec-b",
        [DeltaOperation(op="UPDATE", bullet_id="ver-00001", content=bloated, evidence_pointers=["/chosen_trace/2/content"])],
        max_bullet_chars=300,
    )
    assert "UPDATE:ver-00001:bloat_rejected" in upd_bloat.skipped
    assert pb2.get_bullet("ver-00001").content == base  # type: ignore[union-attr]
    # Evidence from rec-b was still preserved even though bloat overwrite was rejected
    assert len(pb2.get_bullet("ver-00001").evidence) == 2  # type: ignore[union-attr]

    # 4. Tightening rewrite within cap is accepted!
    tightened = "Always verify live side effects before declaring success; never trust mock-only checks."
    upd_ok = pb2.apply_delta(
        "rec-c",
        [DeltaOperation(op="UPDATE", bullet_id="ver-00001", content=tightened, evidence_pointers=["/chosen_trace/3/content"])],
        max_bullet_chars=300,
    )
    assert upd_ok.updated == ["ver-00001"]
    assert pb2.get_bullet("ver-00001").content == tightened  # type: ignore[union-attr]


def test_wilson_capacity_ranking_preserves_high_traffic_net_positive_bullet() -> None:
    assert wilson_lower_bound(859, 432) > 0.63
    assert wilson_lower_bound(0, 0) == 0.0
    assert wilson_lower_bound(859, 432) > wilson_lower_bound(1, 0) > wilson_lower_bound(1, 3)

    pb = Playbook(job_id="job-wilson")
    for i in range(4):
        pb.apply_delta(
            f"rec-{i}",
            [
                DeltaOperation(
                    op="ADD",
                    section="tool_and_verification",
                    content=f"Distinct verification rule {i} with concrete protocol check alpha-{i}.",
                )
            ],
            outcome="fail",
        )
    # ver-00001: high-traffic 66.5% helpful (previously killed by helpful - 2*harmful = -5!)
    pb.get_bullet("ver-00001").helpful = 859  # type: ignore[union-attr]
    pb.get_bullet("ver-00001").harmful = 432  # type: ignore[union-attr]
    # ver-00002: untested +0/-0
    # ver-00003: noisy +1/-0
    pb.get_bullet("ver-00003").helpful = 1  # type: ignore[union-attr]
    # ver-00004: strongly harmful +1/-4
    pb.get_bullet("ver-00004").helpful = 1  # type: ignore[union-attr]
    pb.get_bullet("ver-00004").harmful = 4  # type: ignore[union-attr]

    rep = enforce_capacity(pb, max_active_bullets=2, max_bullets_per_section=2)
    survivors = {b.bullet_id for b in pb.active_bullets()}
    assert survivors == {"ver-00001", "ver-00003"}
    assert "ver-00004" in rep.pruned_ids
    assert "ver-00002" in rep.pruned_ids


def test_kv_cache_stable_playbook_prefix_and_curator_layout(tmp_path: Path) -> None:
    pb = Playbook(job_id="job-kv")
    pb.apply_delta(
        "r1",
        [
            DeltaOperation(op="ADD", section="strategies_and_insights", content="First stable rule checking HTTP headers."),
            DeltaOperation(op="ADD", section="strategies_and_insights", content="Second stable rule checking error oracle."),
        ],
        outcome="fail",
    )
    stable_before = pb.render_cache_stable_markdown()
    assert "(v" not in stable_before
    assert "helpful=" not in stable_before
    assert stable_before.index("[str-00001]") < stable_before.index("[str-00002]")

    # Mutate counts & version heavily via TAGs (would reorder render_markdown() and change v1 -> v2)
    pb.apply_delta(
        "r2",
        [DeltaOperation(op="TAG", bullet_id="str-00002", tag="helpful")],
        outcome="pass",
    )
    pb.get_bullet("str-00002").helpful = 50  # type: ignore[union-attr]
    # Standard markdown reorders str-00002 above str-00001, but cache-stable markdown is BYTE-FOR-BYTE IDENTICAL!
    assert pb.render_markdown().index("[str-00002]") < pb.render_markdown().index("[str-00001]")
    assert pb.render_cache_stable_markdown() == stable_before

    # Curator prompt puts stable Playbook BEFORE volatile telemetry & reflections
    cur_p = build_batch_curator_user_prompt(
        playbook_markdown=pb.render_cache_stable_markdown(),
        batch_reflections_json="[]",
        active_count=2,
        max_active_bullets=60,
        utility_telemetry=pb.render_utility_telemetry(max_active_bullets=60),
    )
    assert cur_p.startswith("### Current Active Playbook\n# ACE Playbook")
    assert cur_p.index("### Current Active Playbook") < cur_p.index("### Live Capacity & Bullet Utility Telemetry")
    assert cur_p.index("### Live Capacity & Bullet Utility Telemetry") < cur_p.index("### Mini-Batch Reflections")
    assert "str-00002(+50/-0)" in cur_p

    # Runner snapshot refresh cadence keeps Reflector prefix identical across batches
    seen_reflector_prefixes: list[str] = []

    class _PrefixRecordingLLM(_BatchFakeLLM):
        def complete_json(self, system_prompt: str, user_prompt: str) -> tuple[dict[str, Any], TokenUsage]:
            if "Reflector" in system_prompt:
                prefix = user_prompt.split("### Execution Trajectory Transcript", 1)[0]
                seen_reflector_prefixes.append(prefix)
            return super().complete_json(system_prompt, user_prompt)

    trace = _make_sample_trace(n_repeat_bash=1)
    rows = [
        {
            "id": f"kv-{i}",
            "job_id": "job-kv-run",
            "session_id": f"kvs-{i}",
            "reward": 10.0,
            "step_id": 6,
            "is_truncated": False,
            "is_session_completed": True,
            "dataset": json.dumps({"task_id": f"kvt-{i}"}),
            "chosen_trace": trace,
        }
        for i in range(4)
    ]
    cfg = AceConfig(
        job_id="job-kv-run",
        limit=4,
        batch_size=2,
        max_workers=2,
        kv_cache_warmup=True,
        reflector_snapshot_refresh_every=2,
        resume=False,
    )
    run_offline_ace(cfg, tmp_path, rows=rows, llm_client=_PrefixRecordingLLM(), verbose=False)
    assert len(seen_reflector_prefixes) == 4
    # All 4 Reflector calls across batch 1 and batch 2 shared the EXACT same prefix string!
    assert len(set(seen_reflector_prefixes)) == 1


def test_full_job_playbook_end_to_end_with_ace_modeler_and_pi(tmp_path: Path, monkeypatch) -> None:
    """Verify full DataElf workflow: prepare(wt_serving) -> AceJobModeler -> Pi Agent -> delivery -> review."""
    import sys
    import yaml
    from dataelf.config import DataElfConfig, ExplorerConfig, PiConfig, RuntimeConfig
    from dataelf.discovery.contracts import JobSpec
    from dataelf.discovery.entry import run_job
    from dataelf.domains.trace2exp import plugin as plugin_mod, source

    trace = _make_sample_trace(n_repeat_bash=2)
    meta_rows = [
        {
            "id": "rec-j1",
            "job_id": "job-ace-e2e",
            "session_id": "sess-j1",
            "env_name": "harbor",
            "harness": "claude-code",
            "agent_model": "glm-5.3",
            "reward": 10.0,
            "step_id": 8,
            "is_truncated": False,
            "is_session_completed": True,
            "dataset": json.dumps({"task_id": "task-1"}),
        },
        {
            "id": "rec-j2",
            "job_id": "job-ace-e2e",
            "session_id": "sess-j2",
            "env_name": "harbor",
            "harness": "claude-code",
            "agent_model": "glm-5.3",
            "reward": 0.0,
            "step_id": 20,
            "is_truncated": True,
            "is_session_completed": True,
            "dataset": json.dumps({"task_id": "task-2"}),
        },
    ]

    monkeypatch.setattr(
        source,
        "acquire_job_metadata",
        lambda workspace, params, *, profile="test": (
            meta_rows,
            {"raw_job_rows": 2, "after_session_dedup": 2, "selected_for_ace": 2},
        ),
    )
    monkeypatch.setattr(
        source,
        "fetch_traces_for_ids",
        lambda record_ids, *, chunk_size=40: {rid: trace for rid in record_ids},
    )

    # Inject mock LLM into AceJobModeler created by Trace2ExpPlugin
    orig_create_modeler = plugin_mod.Trace2ExpPlugin.create_modeler

    def _patched_modeler(self, spec, cfg):
        modeler = orig_create_modeler(self, spec, cfg)
        if modeler is not None:
            modeler._llm_client = _BatchFakeLLM()
        return modeler

    monkeypatch.setattr(plugin_mod.Trace2ExpPlugin, "create_modeler", _patched_modeler)

    # Local Pi Agent test double that reads tables/trace2exp/playbook.json and delivers curated Chinese Extraction
    binary = tmp_path / "test-pi-job"
    binary.write_text(
        f"""#!{sys.executable} -B
import json, os
from pathlib import Path
from dataelf.domains.trace2exp.delivery import write_delivery

ws = Path(os.environ["DATAELF_JOB_WORKSPACE"])
pb = json.loads((ws / "tables/trace2exp/playbook.json").read_text(encoding="utf-8"))
assert (ws / "raw/trace2exp/job_manifest.json").is_file()
assert (ws / "tables/trace2exp/playbook.md").is_file()
assert len(pb["bullets"]) >= 1
bullet = pb["bullets"][0]
ev = bullet["evidence"][0]
extraction = {{
    "status": "extracted",
    "experiences": [
        {{
            "name": "inspect_headers_before_guessing",
            "kind": "success_pattern",
            "description": "探测路由前先检查响应头与状态码。",
            "trigger": "面对未知后端接口路由时",
            "content": "先通过最小 HTTP 请求检查响应头和状态码，再决定后续探测路径。",
            "tags": ["http", "recon"],
            "evidence": [
                {{
                    "record_id": ev["record_id"],
                    "pointer": ev["pointers"][0],
                    "quote": ev["quote"],
                }}
            ],
            "note": {{
                "title": "先看响应头再探测路由",
                "coverText": "先发最小请求识别框架特征",
                "category": "General",
                "result": "避免盲目路径枚举。",
                "steps": [
                    {{"mention": "@Bash", "desc": "检查初始任务目标与响应特征。", "evidence_index": 0}}
                ],
            }},
        }}
    ],
}}
(ws / "results/extraction.json").write_text(json.dumps(extraction, ensure_ascii=False, indent=2), encoding="utf-8")
write_delivery(ws)
print(json.dumps({{"type": "agent_end"}}))
""",
        encoding="utf-8",
    )
    binary.chmod(0o755)

    cfg = DataElfConfig(
        runtime=RuntimeConfig(workspace_dir=tmp_path / "state", workspaces_dir=tmp_path / "jobs"),
        explorer=ExplorerConfig(pi=PiConfig(binary=str(binary), log_mode="quiet", cwd=tmp_path)),
        domains={"trace2exp": {"ace": {"batch_size": 2, "max_workers": 2, "dedup_every": 1}}},
    )
    spec = JobSpec(
        domain="trace2exp",
        objective="对整个 WT Job 提炼可复用的 Playbook 与中文经验卡片",
        parameters={"job_id": "job-ace-e2e", "mode": "job_playbook"},
    )
    job = run_job(spec, cfg)
    assert job.status == "completed", job.error_message

    ws = Path(job.workspace_path)
    assert (ws / "experience/exp-public-api.json").is_file()
    assert (ws / "experience/playbook.json").is_file()
    assert (ws / "experience/playbook.md").is_file()
    assert (ws / "experience/harbor/inspect_headers_before_guessing/SKILL.md").is_file()
    idx = yaml.safe_load((ws / "experience/index.yaml").read_text(encoding="utf-8"))
    assert idx["stats"]["total_experiences"] == 1
    assert idx["stats"]["playbook_active_bullets"] >= 1
    # Compact workspace pruned temporary tables/trace2exp/playbook.json while preserving experience/playbook.json
    assert not (ws / "tables/trace2exp/playbook.json").exists()
    prompt = (ws / "prompts/discovery_prompt.md").read_text(encoding="utf-8")
    assert "tables/trace2exp/playbook.json" in prompt
