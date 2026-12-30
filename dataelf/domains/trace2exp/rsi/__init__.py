"""Offline ACE (Agentic Context Engineering) core for Trace2Exp RSI."""
from __future__ import annotations

from .config import RsiConfig, TranscriptConfig
from .dedup import DedupReport, PruneReport, deduplicate_playbook, enforce_capacity, wilson_lower_bound
from .playbook import (
    DEFAULT_SECTIONS,
    Bullet,
    BulletTag,
    CuratorOutput,
    DeltaApplySummary,
    DeltaOperation,
    EvidenceRef,
    Playbook,
    ReflectionOutput,
    SectionName,
    SectionSpec,
)
from .transcript import CompressedTranscript, CompressionStats, compress_transcript

__all__ = [
    "Bullet",
    "BulletTag",
    "CompressedTranscript",
    "CompressionStats",
    "CuratorOutput",
    "DEFAULT_SECTIONS",
    "DedupReport",
    "DeltaApplySummary",
    "DeltaOperation",
    "EvidenceRef",
    "Playbook",
    "PruneReport",
    "ReflectionOutput",
    "RsiConfig",
    "SectionName",
    "SectionSpec",
    "TranscriptConfig",
    "compress_transcript",
    "deduplicate_playbook",
    "enforce_capacity",
    "wilson_lower_bound",
]
