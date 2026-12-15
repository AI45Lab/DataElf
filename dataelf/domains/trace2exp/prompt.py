import json

from .delivery import Extraction


def extraction_prompt() -> str:
    schema = json.dumps(Extraction.model_json_schema(), ensure_ascii=False, indent=2)
    return (
        "按 trace2exp 领域 Skill，先阅读 tables/trace2exp/trajectory_outline.json 了解轨迹全貌，"
        "再按其中的 RFC 6901 pointer 定向从 tables/trace2exp/trajectory.json 核对原文引文，提取可复用经验。\n"
        "不要打印整份 trajectory.json 或 system 消息全文（单次命令输出控制在 4KB 内），"
        "也不要读取 DataElf 仓库源码（如 delivery.py / public_notes.py）。"
        "保持 raw/ 和 tables/ 下所有已准备文件不变。成功做法和失败教训都可以提取。\n"
        "用中文写入 results/extraction.json，并逐条提供可回查的精确证据。"
        "为每条经验填写 note，写明简洁的标题、封面摘要、按轨迹顺序的操作与反馈，以及实际观察到的结果。"
        "每步的 evidence_index 是本条经验 evidence 的零基下标。"
        "证据不足时交付 no_extraction、原因及空 experiences 数组。\n"
        '写完后立即运行 "$DATAELF_PYTHON" -m dataelf.domains.trace2exp.delivery，'
        "由领域代码生成主要交付 experience/exp-public-api.json、索引和 SKILL.md。若校验失败，按错误提示修正 results/extraction.json 并重新运行。\n"
        "results/extraction.json 的 JSON Schema 如下。\n" + schema
    )
