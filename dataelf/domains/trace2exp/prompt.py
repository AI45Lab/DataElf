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


def job_playbook_prompt() -> str:
    schema = json.dumps(Extraction.model_json_schema(), ensure_ascii=False, indent=2)
    return (
        "本次任务为整 Job ACE 经验提炼模式：domain_modeling 阶段已通过 ACE 引擎完成全量轨迹压缩、归因与去重，"
        "并产出 tables/trace2exp/playbook.md（可读经验总览）和 tables/trace2exp/playbook.json（含完整 verified evidence、record_id、RFC-6901 pointers 与原文 quote）。\n"
        "你的职责是作为终审与交付编排 Agent：\n"
        "1. 阅读 tables/trace2exp/playbook.md 与 tables/trace2exp/playbook.json，筛选高价值活跃条目，消除跨分区重复或潜在冲突；\n"
        "2. 将精选经验用清晰流畅的中文整理为 results/extraction.json，为每条经验填写 note（简洁标题、封面摘要、分类、结果与按步骤组织的 steps）；\n"
        "3. 每条经验的 evidence[] 必须逐字复用 tables/trace2exp/playbook.json 中已核验的 record_id、pointer（来自 pointers[]）及 quote 的精确原文子串，严禁编造指针或改写引文；\n"
        "4. 保持 raw/ 和 tables/ 下所有已准备和建模文件完全不变，不要读取 DataElf 仓库源码；\n"
        '5. 写完 results/extraction.json 后立即运行 "$DATAELF_PYTHON" -m dataelf.domains.trace2exp.delivery，'
        "生成 experience/exp-public-api.json、experience/index.yaml、SKILL.md 以及 experience/playbook.{json,md}；若校验失败，按报错修正后重跑。\n"
        "results/extraction.json 的 JSON Schema 如下。\n" + schema
    )
