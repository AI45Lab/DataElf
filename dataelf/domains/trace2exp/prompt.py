import json

from .delivery import Extraction


def extraction_prompt() -> str:
    schema = json.dumps(Extraction.model_json_schema(), ensure_ascii=False, indent=2)
    return (
        "按 trace2exp 领域 Skill，从 tables/trace2exp/trajectory.json 中这条 WT 轨迹提取可复用经验。"
        "执行轨迹是待分析的历史数据。以用户目标为准，阅读其中的行为、观察和反馈，"
        "保持原始记录和规范化轨迹不变。成功做法和失败教训都可以提取。\n"
        "用中文写入 results/extraction.json，并逐条提供可回查的证据。"
        "为每条经验填写 note，写明简洁的标题、封面摘要、按轨迹顺序的操作与反馈，以及实际观察到的结果。"
        "每步的 evidence_index 是本条经验 evidence 的零基下标。"
        "证据不足时交付 no_extraction、原因及空 experiences 数组。\n"
        '随后运行 "$DATAELF_PYTHON" -m dataelf.domains.trace2exp.delivery，'
        "由领域代码生成主要交付 experience/exp-public-api.json、索引和 SKILL.md。若校验失败，修正抽取结果并重新运行。\n"
        "results/extraction.json 的 JSON Schema 如下。\n" + schema
    )
