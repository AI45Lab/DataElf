# Trace2Exp

`trace2exp` 从 WT Serving（只读 `test/serving_test`）提取可复用、可回查证据的 Agent 经验，并导出统一的公开笔记 JSON、索引、Skill Markdown 与 ACE Playbook。

支持两种运行模式：

1. **单轨迹模式（默认，`mode="single_record"`）**：只读拉取单条 WT 记录，生成紧凑 `trajectory_outline.json` 后由内置 Pi Agent 抽取中文经验，经 `delivery.py` 严格校验 RFC 6901 pointer 与逐字引文后交付。
2. **整 Job ACE 经验提炼模式（`mode="job_playbook"`）**：面向整批轨迹（几十到数千条），在 `domain_modeling` 阶段通过内嵌 **ACE（Agentic Context Engineering）引擎**（`AceJobModeler`）完成高保真压缩、并发 Reflector 归因与打标、Batch Curator 增量演化、语义去重与 Wilson 容量治理，再交由内置 **Pi Agent** 终审合并为高质量中文经验卡片与 `SKILL.md`。

---

## 环境准备

从 DataElf 仓库根目录安装依赖并初始化 Pi 运行时：

```bash
uv pip install -e '.[trajectory]'
dataelf setup
```

- **WT Serving 只读凭据**：在启动 DataElf 的环境中提供 `WT_SDK_DB_URI`、`WT_SDK_S3_ENDPOINT`、`AWS_ACCESS_KEY_ID` 和 `AWS_SECRET_ACCESS_KEY`。`WT_SDK_PROFILE` 仅允许 `test`（底层统一复用 [dataelf/integrations/wt_serving](../../integrations/wt_serving/)）。
- **LLM API 凭据**：按根 README 配置 Pi provider；`job_playbook` 模式的 ACE 引擎默认从 `OPENAI_API_KEY`（可通过 `domains.trace2exp.ace.api_key_env` 修改）读取密钥并调用 OpenAI 兼容接口（默认 `https://token.pjlab.org.cn/v1` / `DeepSeek-V4.1-Flash`）。
- **Node.js 与 Python 解释器**：
  - 受管 `pi-coding-agent` 依赖支持 ES2024 正则 `/v` 标志的较新 Node.js（建议 Node 22/24+，避免系统旧版 Node 16 导致启动失败）。
  - 单轨迹读取子进程默认复用当前 Python；若 WT SDK 安装在独立解释器中，可通过 `domains.trace2exp.tool_python` 或环境变量 `DATAELF_TRACE2EXP_TOOL_PYTHON` 指定（需 Python 3.11+ 且可导入 DataElf 依赖）。

---

## 运行方式

### 1. 单轨迹模式（`single_record`）

```bash
dataelf run --domain trace2exp --workflow-policy legacy \
  --param job_id=JOB_ID --param session_id=SESSION_ID \
  "从这条轨迹提取可以复用的成功做法和失败教训，并标明证据。"
```

- 筛选参数均为可选，`record_id`（对应 WT `id`）、`job_id`、`session_id`、数值 `reward` 按等值组合；不指定 `reward` 时保留所有分值。
- 纯数字字符串 ID 按 CLI JSON 约定写作 `--param 'session_id="123"'`。
- 每次调用最多选取一条匹配记录；复查同一条记录时请显式传入 `record_id` 与 `job_id`。

### 2. 整 Job ACE + Pi 终审模式（`job_playbook`）

通过 `mode=job_playbook` 启用整 Job 提炼（必须指定 `job_id`）：

```bash
dataelf run --domain trace2exp --workflow-policy legacy \
  --param mode=job_playbook \
  --param job_id='selfdev#claudecode#glm-5.3#exploit#202611191724#nisonghao0918' \
  --param limit=400 \
  --param balanced_sample=true \
  --param dedup_sessions=true \
  "对整个 WT Job 提炼可复用的 Playbook 与中文经验卡片。"
```

关键筛选参数：

| 参数 | 说明 |
|---|---|
| `mode` | 设为 `job_playbook` 开启整 Job ACE + Pi 终审流水线（默认 `single_record`） |
| `job_id` | 目标 WT `job_id`（`job_playbook` 模式必填） |
| `limit` | 最多送入 ACE 的轨迹条数；省略时处理该 Job 去重后的全部会话 |
| `balanced_sample` | 默认 `true`：按 `task_key` 优先配对成败对照样本，再按成败交替平衡抽样 |
| `dedup_sessions` | 默认 `true`：同一 `session_id` 按 `(is_session_completed DESC, is_terminal DESC, step_id DESC, created_at DESC)` 仅保留终态 Top-1 |

### 3. 仅运行离线 ACE 引擎（独立 CLI）

如需单独跑批量 ACE Playbook 演化与断点续跑（不启动 Pi 终审阶段），可直接调用 `ace_runner`：

```bash
python -m dataelf.domains.trace2exp.ace_runner \
  --job-id 'selfdev#claudecode#glm-5.3#exploit#202611191724#nisonghao0918' \
  --limit 400 \
  --batch-size 8 --max-workers 8 \
  --snapshot-refresh-every 4 \
  --disable-thinking \
  --output-dir .dataelf/workspaces/ace_run_400
```

常用参数：`--limit 0` 处理全量会话、`--no-kv-warmup` 关闭单请求缓存预热、`--no-resume` 忽略断点重跑、`--sections-json <path>` 自定义 Playbook 分区、`--max-active-bullets` / `--max-bullets-per-section` 控制 Playbook 规模上限。

---

## 整 Job ACE + Pi 核心流程

```text
WT Serving (test/serving_test)
  └─ [1. prepare] 仅拉取轻量元数据 → 会话终态去重 → 按 task 平衡抽样 → raw/trace2exp/job_manifest.json
        └─ [2. domain_modeling: AceJobModeler] 按 Mini-Batch 懒加载 chosen_trace
              ├─ 3 级高保真压缩 (transcript.py): 剔除 system 模板/保留原始 RFC-6901 pointer，超长依次触发重复工具折叠与重叠分块
              ├─ 并发 Reflector (reflector.py): 归因提炼 insight，并对当前 Playbook 快照逐条打 helpful / harmful 标签
              │     └─ KV-Cache 优化: 首条预热 + 跨批复用稳定前缀 (render_cache_stable_markdown) + AIMD 限流礼让
              ├─ 串行 Batch Curator (curator.py): 聚合批内反思，输出原子增量操作 ADD / UPDATE / TAG / DEPRECATE
              ├─ 确定性应用 (playbook.py): 无 LLM 重写，自动从原文回填 verified evidence.quote
              ├─ 周期治理 (dedup.py): 停用词过滤 TF-IDF (≥0.72) + Jaccard (≥0.62) 语义去重 + 95% Wilson 下界容量裁剪
              └─ 每批原子落盘 checkpoint.json（断点续跑）→ tables/trace2exp/playbook.{json,md}
                    └─ [3. explore: 内置 Pi Agent] 阅读 playbook.{md,json}，终审去重并生成中文 results/extraction.json
                          └─ [4. delivery.py & domain_review] 校验 pointer/quote 哈希一致性 → 导出 experience/* → compact_workspace
```

- **Wilson 95% 置信下界（[dedup.py](dedup.py)）**：容量裁剪和经验排序统一以 `wilson_lower_bound(helpful, harmful, z=1.96)` 为主指标，既避免小样本（如 `+1/-0`）虚高，也防止高频核心规则因偶发负反馈被误淘汰。
- **失败教训冷启动**：`ADD` 来自 `pass` 轨迹的新条目初始记 `helpful=1, harmful=0`；来自 `fail` 轨迹的反推教训初始记 `helpful=0, harmful=0`，待后续轨迹的 Reflector 实证打标后再积累置信度。

---

## 配置项（`domains.trace2exp`）

所有配置由 [config.py](config.py) 的严格 Pydantic v2 Schema 校验（`extra="forbid"`）：

```yaml
domains:
  trace2exp:
    profile: test
    persist_raw_trace: false
    compact_workspace: true
    modeling:
      enabled: false          # 仅单轨迹模式检查；job_playbook 模式自动启用 AceJobModeler
    ace:
      batch_size: 8
      max_workers: 8
      kv_cache_warmup: true
      reflector_snapshot_refresh_every: 4
      resume: true
      api_base_url: https://token.pjlab.org.cn/v1
      model: DeepSeek-V4.1-Flash
      api_key_env: OPENAI_API_KEY
      temperature: 0.2
      max_tokens: 8192
      timeout_s: 240.0
      stream: true
      disable_thinking: true
      max_retries: 3
      max_reflect_rounds: 1
      max_ops_per_batch: 8
      dedup_every: 1
      dedup_threshold: 0.72
      max_bullets_per_section: 25
      max_active_bullets: 60
      max_bullet_chars: 800
      # sections: [...]       # 可选：自定义分区列表（默认 4 个通用分区）
```

---

## 输入与交付产物

| workspace 路径 | 模式 | 用途 |
|---|---|---|
| `experience/exp-public-api.json` | 通用 | 主要交付。与公开笔记契约一致的顶层 JSON 数组（21 个字段），一条经验对应一条笔记 |
| `experience/index.yaml` | 通用 | 经验目录，按环境与标签索引，含处理记录数、会话数及 Playbook 统计 |
| `experience/<env_type>/<name>/SKILL.md` | 通用 | 每条经验的 Markdown 正文，YAML Frontmatter 记录来源、会话与精确证据 |
| `experience/playbook.json` / `experience/playbook.md` | `job_playbook` | ACE 演化的结构化 Playbook（含 `helpful` / `harmful` 计数与已核验 `evidence`）及可读 Markdown |
| `results/extraction.json` | 通用 | Pi 终审生成的结构化中文抽取底稿（含 `note` 标题、封面摘要、`steps`、`result` 与逐字证据） |
| `raw/trace2exp/record.json` | `single_record` | 单条 WT 记录元数据及 `chosen_trace_sha256` / `chosen_trace_bytes` 摘要快照 |
| `raw/trace2exp/job_manifest.json` | `job_playbook` | 整 Job 轻量元数据清单与抽样统计（不含全量轨迹正文） |
| `tables/trace2exp/run_metrics.json` | `job_playbook` | ACE 全流程运行指标（耗时、压缩层级分布、Token 与 KV-Cache 命中、Delta 统计、限流次数） |
| `tables/trace2exp/delta_history.jsonl` | `job_playbook` | 逐 Mini-Batch 反思、Curator 操作与去重/裁剪审计日志 |
| `tables/trace2exp/trajectory*.json` / `tables/trace2exp/playbook.*` / `checkpoint.json` | 临时 | 中间轨迹、摘要与 Playbook 缓存；审核通过后在 `compact_workspace: true` 时自动清理 |
| `logs/pi_summary.json` | 通用 | 审核通过后由 `compact_workspace` 从 `pi_events.jsonl` 提取的轻量轮次与缓存命中摘要 |
| `reviews/quality_review.json` | 通用 | DataElf 对输入哈希完整性、证据指针与交付树一致性的终审结果 |

### 证据核验与导出器

Pi 仅根据证据提炼经验，reward 只作为样本背景。每条证据包含指向 `chosen_trace` 非空标量字段的合法 RFC 6901 `pointer`、逐字连续原文 `quote` 以及 `record_id`（单轨迹可省略，多轨迹 / `job_playbook` 必填）。证据不足时输出 `status: "no_extraction"` 与空数组 `[]`。

导出器支持单轨迹内存校验 `validate_and_render(...)`、Playbook 模式校验 `validate_and_render_from_playbook(...)` 与工作区原子发布 `write_delivery(...)`，也可手工重跑导出：

```bash
DATAELF_JOB_WORKSPACE=/absolute/path/to/job python -m dataelf.domains.trace2exp.delivery
```

默认开启 `compact_workspace: true`：审核通过后自动清理空目录、临时轨迹/缓存文件与冗长流式日志，聚焦保留 `experience/`、`reviews/` 与轻量审计文件；任务失败时保留全部现场便于排障。

---

## 模块结构

| 文件 | 职责 |
|---|---|
| [domain.yaml](domain.yaml)、[plugin.py](plugin.py)、[config.py](config.py) | 领域声明、双模式 `prepare`/`create_modeler`/`build_prompt`/`review`/`compact_workspace` 与配置 Schema |
| [source.py](source.py) | 基于 [wt_serving](../../integrations/wt_serving/) 的只读单条/整 Job 元数据获取、会话去重、平衡抽样与按批懒加载 |
| [outline.py](outline.py)、[transcript.py](transcript.py) | 单轨迹 24KB 摘要视图与整 Job 3 级高保真轨迹压缩（保留原始 RFC 6901 pointer） |
| [playbook.py](playbook.py)、[dedup.py](dedup.py) | Playbook Pydantic 模型、确定性 `apply_delta`/`apply_batch_delta`、quote 自动回填、TF-IDF+Jaccard 去重与 Wilson 容量治理 |
| [ace_prompts.py](ace_prompts.py)、[reflector.py](reflector.py)、[curator.py](curator.py)、[llm.py](llm.py) | KV-Cache 友好的 Reflector/Curator 提示词、归因与增量合并逻辑及 OpenAI 兼容流式客户端 |
| [ace_runner.py](ace_runner.py) | Mini-Batch 并行 ACE 引擎、AIMD 限流礼让、断点续跑、`AceJobModeler` 及独立 CLI |
| [prompt.py](prompt.py)、[pi/skills/trace2exp/SKILL.md](pi/skills/trace2exp/SKILL.md) | 单轨迹与整 Job 终审 Prompt 及随包分发的 Pi Domain Skill |
| [delivery.py](delivery.py)、[public_notes.py](public_notes.py) | 证据指针/原文严格核验、公开笔记 21 字段渲染、`index.yaml` 与 `SKILL.md` 原子交付 |

---

## 测试验证

```bash
.venv/bin/pytest -q \
  tests/test_trace2exp_ace.py \
  tests/test_trace2exp_delivery.py \
  tests/test_trace2exp_domain.py \
  tests/test_trace2exp_source.py \
  tests/test_wt_serving_common.py
```
