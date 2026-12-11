"""Render evidence-backed trace2exp experiences in the public notes array format."""

from __future__ import annotations

import hashlib
import json
import re
from typing import TYPE_CHECKING, Annotated

from pydantic import BaseModel, ConfigDict, Field, RootModel, StringConstraints

if TYPE_CHECKING:
    from .delivery import Experience


NonBlank = Annotated[str, StringConstraints(pattern=r"\S")]
Mention = Annotated[str, StringConstraints(pattern=r"^@[^@\s]+$")]
Hashtag = Annotated[str, StringConstraints(pattern=r"^#[^#\s]\S*$")]
UtcMillis = Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")]


class _Fields(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True, serialize_by_alias=True)


class Step(_Fields):
    mention: Mention
    desc: NonBlank


class DraftStep(Step):
    evidence_index: int = Field(ge=0, description="从 0 开始，指向本条经验 evidence 数组中支持该步骤的引文")


class NoteDraft(_Fields):
    title: NonBlank
    category: NonBlank
    coverText: NonBlank
    result: NonBlank
    steps: list[DraftStep] = Field(min_length=1)


class Stat(_Fields):
    label: NonBlank
    value: str


class Note(_Fields):
    id: str = Field(alias="_id", pattern=r"^[0-9a-f]{24}$")
    title: NonBlank
    category: NonBlank
    tags: list[Hashtag]
    mentions: list[Mention]
    description: NonBlank
    content: NonBlank
    steps: list[Step]
    result: NonBlank
    stats: list[Stat]
    likes: int = Field(ge=0)
    views: int = Field(ge=0)
    saves: int = Field(ge=0)
    externalId: NonBlank
    author: NonBlank
    coverText: NonBlank
    authorStatus: str
    publishedAt: str
    statusTags: list[str]
    createdAt: UtcMillis
    imageUrl: str


class PublicNotes(RootModel[list[Note]]):
    model_config = ConfigDict(strict=True, serialize_by_alias=True)


def _hashtags(tags: list[str]) -> list[str]:
    labels = (re.sub(r"^[#\s]+", "", tag).strip() for tag in tags)
    return list(dict.fromkeys("#" + "-".join(label.split()) for label in labels if label))


_CALL = re.compile(r"(/chosen_trace/(\d+)/tool_calls/(\d+)/function)/(name|arguments)(?:/.*)?")
_MESSAGE = re.compile(r"/chosen_trace/(\d+)/content(?:/.*)?")


def _legacy_steps(item: Experience, trace: object) -> tuple[list[tuple[Step, list[int]]], str]:
    """Group excerpts of a single function call without copying its other arguments."""
    groups: dict[str, list[int]] = {}
    for index, ref in enumerate(item.evidence):
        call = _CALL.fullmatch(ref.pointer)
        group = call[1] if call else ref.pointer
        groups.setdefault(group, []).append(index)

    cited_steps = []
    result = "这条经验未单独记录任务结果。"
    for indexes in groups.values():
        refs = [item.evidence[index] for index in indexes]
        pointer = refs[0].pointer
        excerpts = "、".join(f"「{ref.quote}」" for ref in refs)
        step = Step(mention="@trajectory", desc=f"轨迹记录{excerpts}")
        call = _CALL.fullmatch(pointer)
        message = _MESSAGE.fullmatch(pointer)
        if call and isinstance(trace, list):
            # The validated pointer resolves this message, call and function.
            calls = trace[int(call[2])]["tool_calls"]
            if isinstance(calls, list):
                name = calls[int(call[3])]["function"].get("name")
                if isinstance(name, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}", name):
                    arguments = [f"「{ref.quote}」" for ref in refs if ref.pointer != f"{call[1]}/name"]
                    desc = f"调用 {name}"
                    if arguments:
                        desc += f"，参数片段为{'、'.join(arguments)}"
                    step = Step(mention=f"@{name}", desc=desc)
        elif message and isinstance(trace, list) and trace[int(message[1])].get("role") == "tool":
            step = Step(mention="@tool", desc=f"工具返回{excerpts}")
            if indexes[-1] == len(item.evidence) - 1:
                result = f"最后一条引证的工具反馈为{excerpts}。"
        cited_steps.append((step, indexes))
    return cited_steps, result


def make_note(item: Experience, trajectory: dict, created_at: str) -> Note:
    """Format one experience after delivery has checked its evidence against chosen_trace."""
    draft = item.note
    if draft:
        title, category, cover = draft.title, draft.category, draft.coverText
        cited_steps = [
            (Step(mention=step.mention, desc=step.desc), [step.evidence_index]) for step in draft.steps
        ]
        result = draft.result
    else:
        title = re.split(r"[；。\n]", item.description.strip(), maxsplit=1)[0] or item.description
        category = "Debug" if item.kind == "failure_lesson" else "General"
        cover = title
        cited_steps, result = _legacy_steps(item, trajectory["chosen_trace"])
    identity = [trajectory.get("job_id"), trajectory["record_id"], trajectory.get("session_id"), item.name]
    encoded = json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()
    note_id = hashlib.sha256(encoded).hexdigest()[:24]
    steps = []
    cited_by: list[list[str]] = [[] for _ in item.evidence]
    for number, (step, indexes) in enumerate(cited_steps, 1):
        steps.append(step)
        for index in indexes:
            if index >= len(item.evidence):
                raise ValueError("note step evidence_index is outside this experience's evidence array")
            cited_by[index].append(str(number))

    references = []
    for ref, numbers in zip(item.evidence, cited_by, strict=True):
        link = f"（步骤 {'、'.join(numbers)}）" if numbers else ""
        references.append(f"{ref.pointer}{link}\n「{ref.quote}」")
    content = (
        f"【适用条件】\n{item.trigger}\n\n【经验正文】\n{item.content}\n\n"
        f"【轨迹证据】\nWT 记录 {trajectory['record_id']} · tables/trace2exp/trajectory.json\n"
        + "\n\n".join(references)
    )
    return Note(
        _id=note_id, title=title, category=category, tags=_hashtags(item.tags),
        mentions=list(dict.fromkeys(step.mention for step in steps)),
        description=item.description, content=content, steps=steps, result=result,
        stats=[
            Stat(label="复盘步骤数", value=str(len(steps))),
            Stat(label="轨迹引文数", value=str(len(item.evidence))),
        ],
        likes=0, views=0, saves=0, externalId=f"trace2exp_{note_id}", author="DataElf",
        coverText=cover, authorStatus="DataElf 生成", publishedAt="",
        statusTags=["失败教训" if item.kind == "failure_lesson" else "成功做法", "未发布"],
        createdAt=created_at, imageUrl="",
    )
