# Trace2Exp

从 WT Serving 的一条记录提取可复用的经验。每个 job 独立运行。领域插件先只读查询 `test/serving_test`，将所选记录的 `chosen_trace` 原样纳入规范化输入；DataElf 随后启动 Pi，按本领域 Skill 归纳成功做法与失败教训。导出和审核使用本地 Python。

## 运行

从 DataElf 项目根目录安装依赖并准备 Pi 运行时。

```bash
uv pip install -e '.[trajectory]'
dataelf setup
```

按根 README 配置 Pi 模型和模型凭据。在启动 DataElf 的环境中提供 `WT_SDK_DB_URI`、`WT_SDK_S3_ENDPOINT`、`AWS_ACCESS_KEY_ID` 和 `AWS_SECRET_ACCESS_KEY`。WT 使用 test profile（可通过 `WT_SDK_PROFILE` 覆盖，但只允许 `test`）。默认用 DataElf 的 Python 运行读取进程；如 SDK 安装在另一环境，可将 `domains.trace2exp.tool_python`（或环境变量 `DATAELF_TRACE2EXP_TOOL_PYTHON`）设为该 Python 3.11+ 解释器的路径，该环境也需要能导入 DataElf 的依赖。

```bash
dataelf run --domain trace2exp --workflow-policy legacy \
  --param job_id=JOB_ID --param session_id=SESSION_ID \
  "从这条轨迹提取可以复用的成功做法和失败教训，并标明证据。"
```

将示例 ID 换成真实值。`record_id` 对应 WT 的 `id`。所有筛选条件都是可选的，`record_id`、`job_id`、`session_id` 和数值 `reward` 按等值组合；例如 `--param reward=0` 可选取零分样本。不指定 reward 时保留所有分值。对于纯数字字符串 ID，按 CLI 的 JSON 参数约定使用 `--param 'session_id="123"'`。每次最多选择一条匹配记录；需要复查同一条时，请提供 `record_id` 及已知的 `job_id`。

## 输入与交付

| workspace 路径 | 用途 |
|---|---|
| `experience/exp-public-api.json` | 主要交付。与 `exp-public-api-samples.json` 相同的顶层 JSON 数组，一条经验对应一条笔记 |
| `raw/trace2exp/record.json` | WT 记录的元数据及 `chosen_trace_sha256` / `chosen_trace_bytes` 摘要快照（避免与规范化轨迹双份落盘；如需保留完整原始轨迹，可设 `domains.trace2exp.persist_raw_trace: true`） |
| `tables/trace2exp/trajectory.json` | 临时规范化轨迹，含记录定位信息（含 `step_id`、`created_at`）、环境、模型、reward、轨迹摘要、完整轨迹和来源状态（审核通过后默认清理，仅在 `compact_workspace: false` 时保留） |
| `tables/trace2exp/trajectory_outline.json` | 面向 Pi 的临时紧凑摘要视图（跳过冗长 `system` 模板并保留原始 RFC 6901 pointer，严格控制在 24KB 内；审核通过后默认清理） |
| `results/extraction.json` | Pi 的结构化抽取底稿。每项含适用条件、经验正文和可回查的证据，`note` 提供标题、步骤及观察结果 |
| `experience/index.yaml` | 当前 job 的经验目录，按环境和标签检索 |
| `experience/<env_type>/<name>/SKILL.md` | 每条经验的 Markdown 正文，文件头记录来源和证据 |
| `reviews/quality_review.json` | DataElf 对来源完整性、证据指针和输出一致性的检查结果 |

Pi 从轨迹内容提取经验，reward 仅作为样本背景。每项证据包括指向规范化轨迹的 JSON Pointer、可核对的引文以及可选的 `record_id`（单轨迹可省略，多轨迹合并时必填）。领域导出器提供纯内存入口 `validate_and_render(...)` 与基于 workspace 的 `write_delivery(...)`，分别用于无本地落盘的批量流式核验以及单 job 落盘导出；审核阶段重新核对输入摘要和整套交付物。证据不足时，公开 JSON 为 `[]`，底稿的 `no_extraction` 和 `reason` 保留原因。未匹配到 WT 记录或 SDK 读取失败则在启动 Pi 前结束任务。

笔记使用附件中的 21 个字段，包括 `steps: [{mention, desc}]`、`stats: [{label, value}]`。本地笔记的点赞、浏览和收藏数初始为 0，发布时间和配图地址为空字符串。新 job 的 `createdAt` 使用保存在输入快照中的 UTC 准备时间。同一来源记录的同名经验有稳定的 `externalId`。只有经验文件的旧 workspace 可以再次运行领域导出器，按原始证据补出公开 JSON；旧记录的 `createdAt` 使用原抽取文件的写入时间。

```bash
DATAELF_JOB_WORKSPACE=/absolute/path/to/job python -m dataelf.domains.trace2exp.delivery
```

每次 CLI 调用只处理一条 WT 记录。取数、Pi 抽取、导出、审核按顺序执行。默认开启 `domains.trace2exp.compact_workspace: true`：审核通过后自动清理空目录（如 `artifacts/`、`notes/`、`scripts/`）、临时本地轨迹文件（`tables/trace2exp/*`）以及体积庞大的重复 Pi 流式日志（`logs/pi_events.jsonl`、`logs/pi_stdout.log`，同时生成轻量的 `logs/pi_summary.json`），使每个成功 workspace 聚焦于 `experience/` 核心产物与轻量溯源摘要；任务失败时保留全部现场便于排障，也可通过 `compact_workspace: false` 关闭自动清理。处理多条轨迹时，可以用不同的 `record_id` 分别启动独立的 CLI 进程，各 job 写入自己的 workspace。

随插件安装的 `pi/skills/trace2exp/SKILL.md` 指导 Pi 抽取；从数据中产生的经验保存在本次 workspace 的 `experience/` 下。
