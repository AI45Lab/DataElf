"""Single job_id offline ACE orchestrator supporting Mini-Batch parallelism, checkpoint/resume, and Playbook capacity governance."""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from dataelf.integrations.wt_serving import (
    TEST_SERVING_TABLE,
    create_client,
    mute_sdk,
    sql_string_literal,
)

from .config import RsiConfig
from .curator import Curator
from .dedup import deduplicate_playbook, enforce_capacity
from .llm import LLMClientProtocol, OpenAICompatibleClient, TokenUsage
from .playbook import Playbook, ReflectionOutput, SectionSpec
from .reflector import Reflector
from .transcript import CompressedTranscript, compress_transcript

META_COLUMNS = [
    "id",
    "job_id",
    "session_id",
    "step_id",
    "created_at",
    "dataset_type",
    "env_name",
    "harness",
    "agent_model",
    "reward",
    "is_terminal",
    "is_truncated",
    "is_session_completed",
    "is_trainable",
    "dataset",
]


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def load_dotenv_if_present(dotenv_path: Path | None = None) -> None:
    path = dotenv_path or Path(".env")
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        if key and key not in os.environ:
            os.environ[key] = v.strip().strip("'\"")


def extract_task_key(dataset_raw: Any) -> str | None:
    obj = dataset_raw
    if isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except ValueError:
            return None
    if isinstance(obj, dict):
        for key in ("task_id", "bundle_task", "instance_id", "question_id", "id"):
            val = obj.get(key)
            if val is not None and str(val).strip():
                return str(val).strip().lower()
    return None


def dedup_by_session(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep Top-1 terminal/furthest snapshot per session_id."""
    by_sess: dict[str, list[dict[str, Any]]] = defaultdict(list)
    orphan: list[dict[str, Any]] = []
    for row in rows:
        sid = row.get("session_id")
        if not sid:
            orphan.append(row)
        else:
            by_sess[str(sid)].append(row)

    kept: list[dict[str, Any]] = []
    for srows in by_sess.values():
        srows.sort(
            key=lambda r: (
                1 if r.get("is_session_completed") else 0,
                1 if r.get("is_terminal") else 0,
                r.get("step_id") if isinstance(r.get("step_id"), int) else -1,
                r.get("created_at") if isinstance(r.get("created_at"), int) else -1,
            ),
            reverse=True,
        )
        kept.append(srows[0])
    kept.extend(orphan)
    kept.sort(key=lambda r: (r.get("created_at") or 0, str(r.get("id") or "")))
    return kept


def select_and_order_rows(
    rows: list[dict[str, Any]],
    *,
    limit: int | None,
    balanced: bool,
) -> list[dict[str, Any]]:
    """Select up to `limit` rows with balanced pass/fail & mixed-task pairing, interleaved for ACE."""
    if not rows:
        return []
    if not balanced and (limit is None or limit >= len(rows)):
        return list(rows)
    if not balanced and limit is not None:
        return rows[:limit]

    target = len(rows) if limit is None else min(limit, len(rows))
    by_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        tk = extract_task_key(r.get("dataset")) or str(r.get("id"))
        by_task[tk].append(r)

    mixed_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    pure_pass: list[dict[str, Any]] = []
    pure_fail: list[dict[str, Any]] = []

    for tk in sorted(by_task.keys()):
        trows = by_task[tk]
        passes = sorted(
            [r for r in trows if (r.get("reward") or 0) > 0],
            key=lambda r: r.get("step_id") or 999999,
        )
        fails = sorted(
            [r for r in trows if (r.get("reward") or 0) <= 0],
            key=lambda r: (1 if r.get("is_truncated") else 0, -(r.get("step_id") or 0)),
        )
        if passes and fails:
            mixed_pairs.append((passes[0], fails[0]))
        elif passes:
            pure_pass.append(passes[0])
        elif fails:
            pure_fail.append(fails[0])

    selected: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    max_mixed_pairs = max(1, target // 4) if mixed_pairs else 0
    for p_row, f_row in mixed_pairs[:max_mixed_pairs]:
        if len(selected) + 2 <= target:
            selected.append(p_row)
            selected.append(f_row)
            used_ids.add(str(p_row["id"]))
            used_ids.add(str(f_row["id"]))

    p_idx = 0
    f_idx = 0
    want_pass = True
    while len(selected) < target and (p_idx < len(pure_pass) or f_idx < len(pure_fail)):
        if want_pass and p_idx < len(pure_pass):
            cand = pure_pass[p_idx]
            p_idx += 1
        elif not want_pass and f_idx < len(pure_fail):
            cand = pure_fail[f_idx]
            f_idx += 1
        elif p_idx < len(pure_pass):
            cand = pure_pass[p_idx]
            p_idx += 1
        else:
            cand = pure_fail[f_idx]
            f_idx += 1
        if str(cand["id"]) not in used_ids:
            selected.append(cand)
            used_ids.add(str(cand["id"]))
        want_pass = not want_pass

    if len(selected) < target:
        for r in rows:
            if len(selected) >= target:
                break
            if str(r["id"]) not in used_ids:
                selected.append(r)
                used_ids.add(str(r["id"]))

    return selected


def fetch_job_metadata(
    job_id: str,
    *,
    limit: int | None = 20,
    balanced_sample: bool = True,
    dedup_sessions: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Fetch only lightweight metadata columns for a single job_id via shared wt_serving client."""
    predicate = f"job_id = {sql_string_literal(job_id)}"
    with mute_sdk():
        client = create_client()
        try:
            meta_rows = client.query_data(
                table=TEST_SERVING_TABLE,
                filter_query=predicate,
                limit=200_000,
                columns=META_COLUMNS,
                order_by=None,
                ascending=True,
                checkout_latest=True,
                exclude_none=False,
                deserialize_json=True,
            )
        finally:
            client.close()

    raw_count = len(meta_rows)
    if dedup_sessions:
        meta_rows = dedup_by_session(meta_rows)
    dedup_count = len(meta_rows)
    chosen_meta = select_and_order_rows(meta_rows, limit=limit, balanced=balanced_sample)
    return chosen_meta, {
        "raw_job_rows": raw_count,
        "after_session_dedup": dedup_count,
        "selected_for_ace": len(chosen_meta),
    }


def fetch_traces_for_ids(record_ids: list[str], *, chunk_size: int = 40) -> dict[str, Any]:
    """Fetch chosen_trace only for the requested record_ids (on-demand per Mini-Batch)."""
    if not record_ids:
        return {}
    traces_by_id: dict[str, Any] = {}
    with mute_sdk():
        client = create_client()
        try:
            for start in range(0, len(record_ids), chunk_size):
                chunk = record_ids[start : start + chunk_size]
                in_clause = ", ".join(sql_string_literal(rid) for rid in chunk)
                trace_rows = client.query_data(
                    table=TEST_SERVING_TABLE,
                    filter_query=f"id IN ({in_clause})",
                    limit=len(chunk) + 5,
                    columns=["id", "chosen_trace"],
                    order_by=None,
                    ascending=True,
                    checkout_latest=True,
                    exclude_none=False,
                    deserialize_json=True,
                )
                for tr in trace_rows:
                    traces_by_id[str(tr["id"])] = tr.get("chosen_trace")
        finally:
            client.close()
    return traces_by_id


def fetch_job_trajectories(
    job_id: str,
    *,
    limit: int | None = 20,
    balanced_sample: bool = True,
    dedup_sessions: bool = True,
    fetch_batch_size: int = 40,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Convenience helper fetching metadata + chosen_trace for a single job_id."""
    chosen_meta, stats = fetch_job_metadata(
        job_id,
        limit=limit,
        balanced_sample=balanced_sample,
        dedup_sessions=dedup_sessions,
    )
    traces_by_id = fetch_traces_for_ids(
        [str(r["id"]) for r in chosen_meta],
        chunk_size=fetch_batch_size,
    )
    enriched: list[dict[str, Any]] = []
    for row in chosen_meta:
        merged = dict(row)
        merged["chosen_trace"] = traces_by_id.get(str(row["id"]))
        enriched.append(merged)
    return enriched, stats


def _load_checkpoint(output_dir: Path, job_id: str) -> tuple[Playbook, dict[str, Any]] | None:
    ckpt_path = output_dir / "checkpoint.json"
    pb_path = output_dir / "playbook.json"
    if not (ckpt_path.is_file() and pb_path.is_file()):
        return None
    try:
        ckpt = json.loads(ckpt_path.read_text(encoding="utf-8"))
        if ckpt.get("job_id") != job_id:
            return None
        pb = Playbook.model_validate_json(pb_path.read_text(encoding="utf-8"))
        return pb, ckpt
    except (OSError, ValueError):
        return None


def _save_checkpoint(
    output_dir: Path,
    playbook: Playbook,
    ckpt_state: dict[str, Any],
) -> None:
    _atomic_write_text(output_dir / "playbook.json", playbook.model_dump_json(indent=2) + "\n")
    _atomic_write_text(output_dir / "playbook.md", playbook.render_markdown())
    _atomic_write_text(
        output_dir / "checkpoint.json",
        json.dumps(ckpt_state, ensure_ascii=False, indent=2) + "\n",
    )


def run_offline_ace(
    config: RsiConfig,
    output_dir: Path,
    *,
    rows: list[dict[str, Any]] | None = None,
    llm_client: LLMClientProtocol | None = None,
    verbose: bool = True,
) -> dict[str, Any]:
    """Run offline ACE over a single job_id with Mini-Batch parallelism, checkpoint/resume, and capacity cap."""
    t_start = time.monotonic()
    output_dir.mkdir(parents=True, exist_ok=True)

    # 1. Load metadata (or pre-supplied in-memory rows for tests)
    stream_traces_from_db = rows is None
    if rows is None:
        t_fetch0 = time.monotonic()
        meta_rows, fetch_stats = fetch_job_metadata(
            config.job_id,
            limit=config.limit,
            balanced_sample=config.balanced_sample,
            dedup_sessions=config.dedup_sessions,
        )
        fetch_s = round(time.monotonic() - t_fetch0, 2)
    else:
        meta_rows = list(rows)
        fetch_stats = {
            "raw_job_rows": len(meta_rows),
            "after_session_dedup": len(meta_rows),
            "selected_for_ace": len(meta_rows),
        }
        fetch_s = 0.0

    # 2. Restore checkpoint if resume=True and matching checkpoint exists
    resumed_from_checkpoint = False
    succeeded_ids: list[str] = []
    succeeded_set: set[str] = set()
    completed_batches = 0
    total_usage = TokenUsage()
    op_counter: Counter[str] = Counter()
    tier_counter: Counter[int] = Counter()
    per_trace_s: list[float] = []
    errors: list[dict[str, str]] = []
    dedup_merges = 0
    capacity_pruned = 0
    invalid_ptrs_dropped = 0
    current_workers = config.max_workers
    clean_streak = 0
    throttle_events = 0

    first = meta_rows[0] if meta_rows else {}
    loaded = _load_checkpoint(output_dir, config.job_id) if config.resume else None
    if loaded is not None:
        playbook, ckpt = loaded
        resumed_from_checkpoint = True
        succeeded_ids = [str(x) for x in ckpt.get("succeeded_record_ids", [])]
        succeeded_set = set(succeeded_ids)
        completed_batches = int(ckpt.get("completed_batches", 0))
        u_saved = ckpt.get("llm_usage") or {}
        total_usage = TokenUsage(
            prompt_tokens=int(u_saved.get("prompt_tokens") or 0),
            completion_tokens=int(u_saved.get("completion_tokens") or 0),
            cached_tokens=int(u_saved.get("cached_tokens") or 0),
            latency_ms=float(u_saved.get("latency_ms") or 0.0),
            calls=int(u_saved.get("calls") or 0),
        )
        op_counter = Counter({k: int(v) for k, v in (ckpt.get("delta_operations") or {}).items()})
        tier_counter = Counter({int(k): int(v) for k, v in (ckpt.get("compression_tiers") or {}).items()})
        per_trace_s = [float(x) for x in ckpt.get("per_trace_s", [])]
        dedup_merges = int(ckpt.get("dedup_merges", 0))
        capacity_pruned = int(ckpt.get("capacity_pruned", 0))
        invalid_ptrs_dropped = int(ckpt.get("invalid_pointers_dropped", 0))
        saved_workers = ckpt.get("current_workers")
        if isinstance(saved_workers, int) and 1 <= saved_workers <= config.max_workers:
            current_workers = saved_workers
        throttle_events = int(ckpt.get("throttle_events", 0))
        if verbose:
            print(
                f"[resume] Loaded checkpoint: version=v{playbook.version}, "
                f"active_bullets={len(playbook.active_bullets())}, "
                f"already_succeeded={len(succeeded_set)}/{len(meta_rows)}",
                flush=True,
            )
    else:
        playbook = Playbook(
            job_id=config.job_id,
            env_name=first.get("env_name"),
            harness=first.get("harness"),
            agent_model=first.get("agent_model"),
            sections=list(config.sections),
        )

    pending_rows = [r for r in meta_rows if str(r.get("id") or "") not in succeeded_set]

    owned_client: OpenAICompatibleClient | None = None
    if llm_client is None:
        owned_client = OpenAICompatibleClient(
            api_base_url=config.api_base_url,
            model=config.model,
            api_key_env=config.api_key_env,
            temperature=config.temperature,
            max_tokens=config.max_tokens,
            timeout_s=config.timeout_s,
            stream=config.stream,
            reasoning_effort=config.reasoning_effort,
            disable_thinking=config.disable_thinking,
            max_retries=config.max_retries,
        )
        llm_client = owned_client

    reflector = Reflector(llm_client, max_rounds=config.max_reflect_rounds)
    curator = Curator(llm_client)

    history_path = output_dir / "delta_history.jsonl"
    hist_mode = "a" if (resumed_from_checkpoint and history_path.is_file()) else "w"
    total_selected = len(meta_rows)

    def _reflect_one(
        row: dict[str, Any],
        pb_snapshot: Playbook,
        pb_md: str,
    ) -> tuple[dict[str, Any], CompressedTranscript, ReflectionOutput | None, TokenUsage, float, str | None]:
        t0 = time.monotonic()
        tk = extract_task_key(row.get("dataset"))
        transcript = compress_transcript(row, task_key=tk, config=config.transcript)
        try:
            ref, u_ref = reflector.reflect(transcript, pb_snapshot, playbook_markdown=pb_md)
            return row, transcript, ref, u_ref, round(time.monotonic() - t0, 2), None
        except Exception as exc:
            return row, transcript, None, TokenUsage(), round(time.monotonic() - t0, 2), f"{type(exc).__name__}: {exc}"

    cached_pb_snapshot: Playbook | None = None
    cached_pb_md: str | None = None
    last_warmed_pb_hash: str | None = None
    batches_since_refresh = 0

    try:
        with history_path.open(hist_mode, encoding="utf-8") as hist_f:
            batch_size = config.batch_size
            for b_start in range(0, len(pending_rows), batch_size):
                batch_meta = pending_rows[b_start : b_start + batch_size]
                completed_batches += 1
                t_batch0 = time.monotonic()

                # On-demand fetch chosen_trace only for this Mini-Batch (keeps RAM bounded < 50 MB)
                if stream_traces_from_db:
                    t_bf0 = time.monotonic()
                    batch_ids = [str(r["id"]) for r in batch_meta]
                    traces_map = fetch_traces_for_ids(batch_ids)
                    fetch_s = round(fetch_s + (time.monotonic() - t_bf0), 2)
                    batch_rows = []
                    for r in batch_meta:
                        m = dict(r)
                        m["chosen_trace"] = traces_map.get(str(r["id"]))
                        batch_rows.append(m)
                else:
                    batch_rows = batch_meta

                # Freeze read-only cache-stable Playbook snapshot for parallel Reflector workers
                if (
                    cached_pb_snapshot is None
                    or cached_pb_md is None
                    or batches_since_refresh >= config.reflector_snapshot_refresh_every
                ):
                    cached_pb_snapshot = playbook.model_copy(deep=True)
                    cached_pb_md = cached_pb_snapshot.render_cache_stable_markdown(include_empty_sections=True)
                    batches_since_refresh = 0
                pb_snapshot = cached_pb_snapshot
                pb_md = cached_pb_md
                pb_md_hash = hashlib.sha256(pb_md.encode("utf-8")).hexdigest()[:16]
                batches_since_refresh += 1

                workers = min(current_workers, len(batch_rows))

                ref_results: list[
                    tuple[dict[str, Any], CompressedTranscript, ReflectionOutput | None, TokenUsage, float, str | None]
                ] = []
                if workers <= 1 or len(batch_rows) == 1:
                    for r in batch_rows:
                        ref_results.append(_reflect_one(r, pb_snapshot, pb_md))
                    last_warmed_pb_hash = pb_md_hash
                else:
                    # Single-request KV-cache prefill warmup whenever the Playbook prefix changed,
                    # preventing cold-prefill races across concurrent worker threads.
                    rest_rows = batch_rows
                    if config.kv_cache_warmup and pb_md_hash != last_warmed_pb_hash:
                        ref_results.append(_reflect_one(batch_rows[0], pb_snapshot, pb_md))
                        last_warmed_pb_hash = pb_md_hash
                        rest_rows = batch_rows[1:]
                    if rest_rows:
                        with concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(rest_rows))) as pool:
                            futures = [pool.submit(_reflect_one, r, pb_snapshot, pb_md) for r in rest_rows]
                            for fut in futures:
                                ref_results.append(fut.result())

                # Collect successful reflections for Curator
                batch_contexts: dict[str, dict[str, Any]] = {}
                batch_ref_payloads: list[dict[str, Any]] = []
                batch_ref_usage = TokenUsage()
                batch_ok_ids: list[str] = []

                for row, transcript, ref, u_ref, ref_s, err_str in ref_results:
                    rid = str(row.get("id") or "unknown")
                    tk = extract_task_key(row.get("dataset"))
                    reward = row.get("reward")
                    outcome = "unscored" if reward is None else ("pass" if reward > 0 else "fail")
                    tier_counter[transcript.stats.tier_used] += 1
                    total_usage.add(u_ref)
                    batch_ref_usage.add(u_ref)
                    per_trace_s.append(ref_s)

                    if err_str is not None or ref is None:
                        errors.append({"batch": str(completed_batches), "record_id": rid, "error": err_str or "unknown"})
                        continue

                    batch_ok_ids.append(rid)
                    batch_contexts[rid] = {
                        "task_key": tk,
                        "outcome": outcome,
                        "step_id": row.get("step_id"),
                        "is_truncated": row.get("is_truncated"),
                        "valid_pointers": transcript.valid_pointers,
                        "raw_doc": {"chosen_trace": row.get("chosen_trace")},
                        "reflector_tags": ref.bullet_tags,
                        "compression": transcript.stats.model_dump(),
                        "reflection": ref.model_dump(),
                        "header": transcript.header,
                    }
                    batch_ref_payloads.append({
                        "record_id": rid,
                        "task_key": tk,
                        "outcome": outcome,
                        "step_id": row.get("step_id"),
                        "is_truncated": row.get("is_truncated"),
                        "reflection": ref.model_dump(),
                    })

                newly_added_ids: set[str] = set()
                u_cur = TokenUsage()
                curator_dump: dict[str, Any] = {}
                applied_dump: dict[str, Any] = {}
                curate_err: str | None = None

                if batch_ok_ids:
                    try:
                        if len(batch_ok_ids) == 1:
                            only_rid = batch_ok_ids[0]
                            ctx = batch_contexts[only_rid]
                            curator_out, u_cur = curator.curate(
                                ReflectionOutput.model_validate(ctx["reflection"]),
                                playbook,
                                trajectory_meta_header=ctx["header"],
                            )
                            total_usage.add(u_cur)
                            summary = playbook.apply_delta(
                                only_rid,
                                curator_out.operations,
                                outcome=ctx["outcome"],
                                valid_pointers=ctx["valid_pointers"],
                                raw_doc=ctx["raw_doc"],
                                reflector_tags=ctx["reflector_tags"],
                                max_bullets_per_section=config.max_bullets_per_section,
                                max_bullet_chars=config.max_bullet_chars,
                            )
                        else:
                            curator_out, u_cur = curator.curate_batch(
                                batch_ref_payloads,
                                playbook,
                                max_active_bullets=config.max_active_bullets,
                                max_ops=config.max_ops_per_batch,
                            )
                            total_usage.add(u_cur)
                            summary = playbook.apply_batch_delta(
                                curator_out.operations,
                                batch_contexts=batch_contexts,
                                max_bullets_per_section=config.max_bullets_per_section,
                                max_bullet_chars=config.max_bullet_chars,
                            )

                        curator_dump = curator_out.model_dump()
                        applied_dump = summary.model_dump()
                        newly_added_ids.update(summary.added)
                        invalid_ptrs_dropped += summary.invalid_pointers_dropped
                        op_counter["added"] += len(summary.added)
                        op_counter["updated"] += len(summary.updated)
                        op_counter["tagged_helpful"] += len(summary.tagged_helpful)
                        op_counter["tagged_harmful"] += len(summary.tagged_harmful)
                        op_counter["deprecated"] += len(summary.deprecated)
                        op_counter["skipped"] += len(summary.skipped)

                        for rid in batch_ok_ids:
                            if rid not in succeeded_set:
                                succeeded_set.add(rid)
                                succeeded_ids.append(rid)
                    except Exception as exc:
                        curate_err = f"{type(exc).__name__}: {exc}"
                        errors.append({
                            "batch": str(completed_batches),
                            "record_id": ",".join(batch_ok_ids),
                            "error": f"Curator failed: {curate_err}",
                        })

                # Periodic deduplication + Playbook capacity governance
                dedup_merged_now = 0
                pruned_now: list[str] = []
                if config.dedup_every > 0 and completed_batches % config.dedup_every == 0:
                    drep = deduplicate_playbook(playbook, cosine_threshold=config.dedup_threshold)
                    dedup_merged_now = len(drep.merged_pairs)
                    dedup_merges += dedup_merged_now

                prep = enforce_capacity(
                    playbook,
                    max_active_bullets=config.max_active_bullets,
                    max_bullets_per_section=config.max_bullets_per_section,
                    protected_ids=newly_added_ids,
                )
                pruned_now = prep.pruned_ids
                capacity_pruned += len(pruned_now)

                batch_elapsed = round(time.monotonic() - t_batch0, 2)

                # Polite AIMD adaptive concurrency: halve workers & cool down on any congestion/error
                pop_cong = getattr(llm_client, "pop_congestion_events", None)
                congestion_hits = int(pop_cong()) if callable(pop_cong) else 0
                batch_failed = (len(batch_rows) - len(batch_ok_ids)) + (1 if curate_err else 0)
                if congestion_hits > 0 or batch_failed > 0:
                    clean_streak = 0
                    throttle_events += 1
                    new_workers = max(1, current_workers // 2)
                    if verbose:
                        print(
                            f"  [throttle] congestion={congestion_hits} batch_failed={batch_failed}: "
                            f"yielding workers {current_workers} -> {new_workers}",
                            flush=True,
                        )
                    current_workers = new_workers
                    if congestion_hits > 0:
                        time.sleep(10.0)
                else:
                    clean_streak += 1
                    if clean_streak >= 3 and current_workers < config.max_workers:
                        current_workers += 1
                        clean_streak = 0
                        if verbose:
                            print(
                                f"  [ramp-up] 3 clean batches: gently raising workers -> {current_workers}/{config.max_workers}",
                                flush=True,
                            )

                hist_entry = {
                    "batch": completed_batches,
                    "batch_size": len(batch_rows),
                    "succeeded_in_batch": len(batch_ok_ids) if curate_err is None else 0,
                    "record_ids": [str(r.get("id") or "") for r in batch_rows],
                    "task_keys": [extract_task_key(r.get("dataset")) for r in batch_rows],
                    "elapsed_s": batch_elapsed,
                    "usage": {
                        "reflector_total": batch_ref_usage.to_dict(),
                        "curator": u_cur.to_dict(),
                    },
                    "reflections": batch_ref_payloads,
                    "curator": curator_dump,
                    "applied": applied_dump,
                    "dedup_merged": dedup_merged_now,
                    "capacity_pruned": pruned_now,
                    "curator_error": curate_err,
                    "playbook_version_after": playbook.version,
                    "active_bullets_after": len(playbook.active_bullets()),
                }
                hist_f.write(json.dumps(hist_entry, ensure_ascii=False) + "\n")
                hist_f.flush()

                # Atomic checkpoint save after EVERY Mini-Batch
                ckpt_state = {
                    "job_id": config.job_id,
                    "model": config.model,
                    "completed_batches": completed_batches,
                    "total_selected": total_selected,
                    "succeeded_record_ids": succeeded_ids,
                    "failed_count": len(errors),
                    "llm_usage": total_usage.to_dict(),
                    "delta_operations": dict(op_counter),
                    "compression_tiers": {str(k): v for k, v in tier_counter.items()},
                    "per_trace_s": per_trace_s,
                    "dedup_merges": dedup_merges,
                    "capacity_pruned": capacity_pruned,
                    "invalid_pointers_dropped": invalid_ptrs_dropped,
                    "current_workers": current_workers,
                    "throttle_events": throttle_events,
                    "playbook_version": playbook.version,
                    "active_bullets": len(playbook.active_bullets()),
                }
                _save_checkpoint(output_dir, playbook, ckpt_state)

                if verbose:
                    print(
                        f"[Batch {completed_batches:3d} | {len(succeeded_set):4d}/{total_selected}] "
                        f"n={len(batch_rows)} w={workers} ok={len(batch_ok_ids) if not curate_err else 0} "
                        f"({batch_elapsed:5.1f}s) | +add={len(applied_dump.get('added', []))} "
                        f"upd={len(applied_dump.get('updated', []))} "
                        f"tag+={len(applied_dump.get('tagged_helpful', []))} "
                        f"tag-={len(applied_dump.get('tagged_harmful', []))} "
                        f"dedup={dedup_merged_now} prune={len(pruned_now)} "
                        f"| active={len(playbook.active_bullets())}/{config.max_active_bullets}",
                        flush=True,
                    )

        # Final dedup + capacity enforcement pass
        final_dedup = deduplicate_playbook(playbook, cosine_threshold=config.dedup_threshold)
        dedup_merges += len(final_dedup.merged_pairs)
        final_prune = enforce_capacity(
            playbook,
            max_active_bullets=config.max_active_bullets,
            max_bullets_per_section=config.max_bullets_per_section,
        )
        capacity_pruned += len(final_prune.pruned_ids)
    finally:
        if owned_client is not None:
            owned_client.close()

    # Persist final artifacts cleanly
    final_ckpt = {
        "job_id": config.job_id,
        "model": config.model,
        "completed_batches": completed_batches,
        "total_selected": total_selected,
        "succeeded_record_ids": succeeded_ids,
        "failed_count": len(errors),
        "llm_usage": total_usage.to_dict(),
        "delta_operations": dict(op_counter),
        "compression_tiers": {str(k): v for k, v in tier_counter.items()},
        "per_trace_s": per_trace_s,
        "dedup_merges": dedup_merges,
        "capacity_pruned": capacity_pruned,
        "invalid_pointers_dropped": invalid_ptrs_dropped,
        "current_workers": current_workers,
        "throttle_events": throttle_events,
        "playbook_version": playbook.version,
        "active_bullets": len(playbook.active_bullets()),
    }
    _save_checkpoint(output_dir, playbook, final_ckpt)

    sec_counts = Counter(b.section for b in playbook.active_bullets())
    metrics: dict[str, Any] = {
        "job_id": config.job_id,
        "model": config.model,
        "resumed_from_checkpoint": resumed_from_checkpoint,
        "batch_size": config.batch_size,
        "max_workers": config.max_workers,
        "final_workers": current_workers,
        "throttle_events": throttle_events,
        "max_active_bullets": config.max_active_bullets,
        "fetch_s": fetch_s,
        "total_elapsed_s": round(time.monotonic() - t_start, 2),
        "fetch_stats": fetch_stats,
        "processed_traces": len(succeeded_set),
        "failed_traces": len(errors),
        "errors": errors,
        "completed_batches": completed_batches,
        "per_trace_elapsed_s": {
            "min": round(min(per_trace_s), 2) if per_trace_s else 0.0,
            "avg": round(sum(per_trace_s) / len(per_trace_s), 2) if per_trace_s else 0.0,
            "max": round(max(per_trace_s), 2) if per_trace_s else 0.0,
        },
        "compression_tiers": {f"tier_{k}": v for k, v in sorted(tier_counter.items())},
        "llm_usage": total_usage.to_dict(),
        "delta_operations": dict(op_counter),
        "dedup_merges": dedup_merges,
        "capacity_pruned": capacity_pruned,
        "invalid_pointers_dropped": invalid_ptrs_dropped,
        "playbook_version": playbook.version,
        "active_bullets": len(playbook.active_bullets()),
        "deprecated_bullets": len(playbook.bullets) - len(playbook.active_bullets()),
        "active_by_section": dict(sec_counts),
        "artifacts": {
            "playbook_md": str(output_dir / "playbook.md"),
            "playbook_json": str(output_dir / "playbook.json"),
            "checkpoint_json": str(output_dir / "checkpoint.json"),
            "delta_history_jsonl": str(history_path),
            "run_metrics_json": str(output_dir / "run_metrics.json"),
        },
    }
    _atomic_write_text(
        output_dir / "run_metrics.json",
        json.dumps(metrics, ensure_ascii=False, indent=2) + "\n",
    )
    return metrics


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run offline ACE RSI extraction on a single WT job_id.")
    parser.add_argument("--job-id", required=True, help="WT Serving job_id to process")
    parser.add_argument("--limit", type=int, default=20, help="Max trajectories to process (0 for all)")
    parser.add_argument("--output-dir", required=True, help="Directory to write playbook & audit artifacts")
    parser.add_argument("--model", default=os.environ.get("TRACE2EXP_RSI_MODEL", "DeepSeek-V4.1-Flash"))
    parser.add_argument("--api-base-url", default=os.environ.get("OPENAI_BASE_URL", "https://token.pjlab.org.cn/v1"))
    parser.add_argument("--batch-size", type=int, default=8, help="Mini-Batch size (1 = sequential)")
    parser.add_argument("--max-workers", type=int, default=8, help="Parallel Reflector worker threads per Mini-Batch")
    parser.add_argument("--no-kv-warmup", action="store_true", help="Disable single-request KV-cache prefill warmup on prefix change")
    parser.add_argument("--snapshot-refresh-every", type=int, default=1, help="Refresh Reflector Playbook snapshot every N batches for higher KV-cache reuse")
    parser.add_argument("--max-active-bullets", type=int, default=60, help="Global active Playbook cap")
    parser.add_argument("--max-bullets-per-section", type=int, default=25, help="Per-section active bullet cap")
    parser.add_argument("--max-ops-per-batch", type=int, default=8, help="Max Curator operations per Mini-Batch")
    parser.add_argument("--max-reflect-rounds", type=int, default=1)
    parser.add_argument("--dedup-every", type=int, default=1, help="Run dedup every N batches (0 disables)")
    parser.add_argument("--max-tokens", type=int, default=8192)
    parser.add_argument("--timeout-s", type=float, default=180.0)
    parser.add_argument("--reasoning-effort", choices=["low", "medium", "high"], default=None)
    parser.add_argument("--disable-thinking", action="store_true", help="Send thinking={type:disabled} for fast explicit-JSON reasoning")
    parser.add_argument("--no-stream", action="store_true", help="Disable SSE streaming")
    parser.add_argument("--no-balanced", action="store_true", help="Disable balanced pass/fail sampling")
    parser.add_argument("--no-resume", action="store_true", help="Ignore existing checkpoint and start fresh")
    parser.add_argument("--sections-json", default=None, help="Optional JSON file defining custom Playbook sections")
    parser.add_argument("--dotenv", default=".env", help="Optional .env file path")
    args = parser.parse_args(argv)

    load_dotenv_if_present(Path(args.dotenv))
    cfg_kwargs: dict[str, Any] = {
        "job_id": args.job_id,
        "limit": None if args.limit <= 0 else args.limit,
        "balanced_sample": not args.no_balanced,
        "batch_size": args.batch_size,
        "max_workers": args.max_workers,
        "kv_cache_warmup": not args.no_kv_warmup,
        "reflector_snapshot_refresh_every": args.snapshot_refresh_every,
        "resume": not args.no_resume,
        "api_base_url": args.api_base_url,
        "model": args.model,
        "max_reflect_rounds": args.max_reflect_rounds,
        "max_ops_per_batch": args.max_ops_per_batch,
        "dedup_every": args.dedup_every,
        "max_active_bullets": args.max_active_bullets,
        "max_bullets_per_section": args.max_bullets_per_section,
        "max_tokens": args.max_tokens,
        "timeout_s": args.timeout_s,
        "stream": not args.no_stream,
        "reasoning_effort": args.reasoning_effort,
        "disable_thinking": args.disable_thinking,
    }
    if args.sections_json:
        raw_secs = json.loads(Path(args.sections_json).read_text(encoding="utf-8"))
        cfg_kwargs["sections"] = [SectionSpec.model_validate(item) for item in raw_secs]
    cfg = RsiConfig(**cfg_kwargs)
    metrics = run_offline_ace(cfg, Path(args.output_dir), verbose=True)
    print(
        f"\nDONE: active_bullets={metrics['active_bullets']}/{cfg.max_active_bullets}, "
        f"deprecated={metrics['deprecated_bullets']} (dedup={metrics['dedup_merges']}, pruned={metrics['capacity_pruned']}), "
        f"processed={metrics['processed_traces']}, failed={metrics['failed_traces']}, "
        f"elapsed={metrics['total_elapsed_s']}s, tokens_in={metrics['llm_usage']['prompt_tokens']}, "
        f"cached={metrics['llm_usage']['cached_tokens']}, tokens_out={metrics['llm_usage']['completion_tokens']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
