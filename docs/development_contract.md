# DataElf Case Development Contract

本文是接入新 case/domain 时必须遵守的开发契约。它描述当前代码的稳定边界，而不是未来设想。示例实现是 `ai_index`，但新 case 不应复制其中的领域细节。

## 0. 修改 core 的前置检查

**如果你正在做以下任何一件事，先停下来跟维护者确认，不要直接改**：

1. 在 `dataelf/discovery/` 或 `dataelf/` 下新建子模块（如 `dataelf/ontology/`）
2. 修改 `dataelf/discovery/contracts.py` 的任何字段
3. 在 core 任何文件里出现 `ai_index` / `finance` / `trajectory_analysis` 字符串或 import
4. 把某个 domain 的模块"提炼"到 core
5. 新增 Pi explorer / workflow / runtime 实现（包括复制现有实现）
6. 在 core 新增非 Python 文件（如 Pi extension TS/JS）

**为什么这些动作危险**：core 的稳定性依赖于"domain 数量增长时 core 不被修改"。以上任何一项都意味着你正在把 domain 概念或新业务耦合进 core，会让未来所有 domain 的接入成本上升。

**正确做法**：先用 `DomainPlugin` 协议表达你的需求。如果协议不够用，先跟维护者讨论协议扩展（一次性的 core 改动，所有未来 domain 受益），而不是绕过协议加一次性分支。

**关于 core 中的 Pi extension TS/JS 文件**：core 的 Python 模块不得直接维护写死 domain 名的 Pi extension。所有 domain-specific extension 必须放在 `dataelf/domains/<domain>/pi/extensions/`。如果确实需要跨 domain 共享的 extension 辅助模块，内容必须不包含任何 domain 名（按 1.1 节 grep 验证），并集中放在 core 专门的公共目录，在本文档登记位置和所有权。

## 1. 核心原则

DataElf 将“分析什么”和“由什么 agent runtime 执行”拆成两个独立维度：

```text
DomainPlugin：数据源、领域语义、可选建模、分析要求、输出和审核
Explorer：在给定 workspace 和 contract 下执行探索
Core：job、workspace、artifact、调度、验证和 finalization
```

当前 explorer 只有 Pi。新增 case 必须新增 domain，不得新增 `pi_<domain>` explorer，也不得为 case 复制 workflow。

稳定依赖方向：

```text
CLI / API
  -> discovery contracts / workflow
       -> DomainRegistry -> DomainPlugin -> domain adapter / modeler / prompt / review
       -> ExplorerFactory -> Pi explorer
```

必须满足：

- `dataelf/discovery/` 不得 import `dataelf.domains.*`。
- domain 可以 import discovery contracts 和 core config types。
- domain 之间不得直接依赖对方的 connector、schema 或内部模型。
- domain-specific 类型、字段和默认值不得进入 core `DataElfConfig`。
- 通用抽象只能从至少两个真实 domain 的相同需求中提炼，不能提前把 AI Index 设计泛化为平台 contract。

  **Why**：基于单一 domain 提炼的"通用"模块几乎必然把该 domain 的隐含假设编码进接口，第二个 domain 接入时会发现接口不匹配，需要再改 core——这比一开始就不提炼的成本更高。

  **How to apply**：如果你在做"通用化"重构，先列出至少两个已经通过 `DomainPlugin` 协议表达过这个能力的真实 domain；如果列不出来，说明时机未到，把模块留在原 domain 内。如果你认为某个能力"未来一定会有多个 domain 用"，先用一个 domain 把它在协议下跑通，等第二个 domain 出现时再提炼。

### 1.1 Core 的物理边界

以下目录属于 core，**禁止出现任何 domain 名（`ai_index` / `finance` / `trajectory_analysis` 等）和 domain-specific import**：

- `dataelf/cli.py`、`dataelf/config.py`、`dataelf/schemas.py`
- `dataelf/discovery/`
- `dataelf/stores/`
- `dataelf/tools/`
- 任何未来在 `dataelf/` 下新建的、不属于 `domains/` 的子模块（例如 `dataelf/ontology/`）

使用 Git 跟踪文件核对依赖边界：

```bash
git grep -nE 'ai_index|finance|trajectory_analysis' -- dataelf/context/
git grep -nE 'ai_index|finance|trajectory_analysis' -- dataelf/discovery/ dataelf/ontology/ dataelf/cli.py dataelf/config.py dataelf/schemas.py dataelf/stores/
```

首条命令预期没有命中。第二条与 `ca4d106` 的同路径对比：仅保留 policies.py 的历史别名、artifacts.py 中的说明与 ontology/README.md 中的旧配置说明。比较时按文件和命中文本匹配，行号可因改动而移动。

**共享组件的所有权**

- `dataelf/context/` 由研究运行时维护，保存任务内不可变结果、角色访问范围和分页引用。`context/runtime.ts` 将 Pi 的工具完成事件接至档案桥接，`context/adapter.ts` 使用 Pi 的原生截断函数构造模型看到的预览。宿主通过显式的 `context_offload` 策略能力挂载。领域在自己的服务中声明已经分页的工具与登记来源的工具。
- `dataelf/ontology/runtime/backend.ts` 由 ontology 运行时维护，是 Pi 扩展与宿主子进程之间的公共传输及错误诊断组件。模型可见错误、业务校验、宿主控制回执和审核决定仍由各自调用方负责。两个目录下的扩展随 Python 包分发。

当前研究协议默认启用外置。通过 `DATAELF_CONTEXT_OPTIONS` 可按任务覆盖两项设置。`{"enabled":false}` 关闭本次角色扩展及读回工具；`{"result_offload_enabled":false}` 保留之前被授权引用的读回能力，后续结果照原样传递。默认阈值 12,000 字节、预览 3,000 字节适用于符合条件的自定义文本结果。Bash 的原生输出文件使用 Pi 自己的预览，来源的分页工具继续使用原来的续页协议。

宿主按进程环境、配置环境、当前角色环境的顺序确定本次档案设置。系统提示、输入清单和 Pi 扩展挂载共用这份设置。读回工具由档案扩展执行，领域业务桥接的工具清单只登记本桥接能执行的工具。建图工具集合刷新时仍需保留本角色实际注册的读回工具。

外置回执的顶层 `next_request` 用于读取本次工具结果。该引用读到 `eof=true` 后，如需更多来源记录，使用原工具的 `original_tool_next_request`（若有）。预览足以支撑当前判断时，角色可以直接继续任务。

`context_read` 和 `context_find` 按当前任务及角色过滤。读回按 UTF-8 字节偏移分页，模型可以直接使用返回的 `next_request`。跨会话读回沿用当前任务的对象和审核绑定。角色会话目录里的 `context_offload.jsonl` 记录安装、归档或失败；验证真实启用时，核对下一轮请求中的引用、对应工具结果预览以及后续读回字节的 hash。组装角色输入前，宿主一次准备临时目录、档案库和域工具绑定。准备失败时，该角色使用原业务工具继续运行，原因记录在会话诊断中。启动后归档失败时向模型保留该工具原来给 Pi 的返回内容。

宿主归档固定使用工作区根目录下的私有目录 `.dataelf-context/`。业务可使用名为 `context` 的文件，也可以在 `context/` 下保存报告和业务数据库。正式产物清单与送审快照排除 `.dataelf-context/`、`.dataelf-context-logs.json`、`.pi-tmp/` 和 `domain_services.json`。宿主创建启用外置的角色会话时，将诊断日志的实际相对路径登记在工作区私有的 `.dataelf-context-logs.json`。每个启用的会话尝试登记一次。写入方持独立锁，写满并同步同目录临时文件后原子替换登记表。登记失败时会话继续执行，诊断回退到标准错误。业务读取、送审和最终清单使用已提交的登记表，锁与临时文件同属宿主私有项。清点、业务遍历和送审在返回前复核登记表版本；并发登记时使用新快照重新收集。自定义建图目录同样生效；未登记的同名业务交付物保留声明的角色和校验和。业务读取、列举和来源导入遵循同一目录边界；读取档案内容需携带当前角色获准的引用。归档时流式记录 UTF-8 有效性与分块摘要，每次分页核验文件长度及本页涉及的字节。

**允许的例外**：

- `dataelf/domains/` 内部（domain 自己的代码）
- core 中**通过 manifest / registry 显式发现** domain 的通用机制代码（例如 `domain_registry.py` 读取 domain.yaml 的代码，不包含具体 domain 名）
- 测试 fixture 中的 domain 名（仅测试目录）

**Why**：物理边界比口头约定可靠。把"core 不知道 domain 细节"这条规则转成可机器验证的形式（grep 为空），让 AI 和 CI 都能独立检查，不依赖 reviewer 的记忆力。

**How to apply**：改完代码后、提交前，先跑上面的 grep。如果有命中，说明你正在把 domain 概念泄漏进 core，需要停下来重新设计——通常的解法是把这段逻辑移到对应 domain 内，或者通过 `DomainPlugin` 协议注入。

## 2. Job contract

所有执行从 `dataelf.discovery.contracts.JobSpec` 开始：

```python
JobSpec(
    domain="example",
    objective="用户希望完成的研究目标",
    inputs={},
    parameters={},
    constraints={},
    requested_outputs=[],
    modeling_strategy=None,
    explorer="pi",
)
```

字段职责：

- `domain`：显式选择 domain，必须匹配 `^[a-z][a-z0-9_]*$`。
- `objective`：保留用户自然语言意图，不得被 domain 改写成另一项任务。
- `inputs`：执行所需的输入标识、文件引用或数据引用；不要埋在 prompt 文本中。
- `parameters`：结构化运行参数，例如 topic、time window、期望输出数量。
- `constraints`：预算、范围、合规或其他限制。
- `requested_outputs`：调用方期望的逻辑结果类型。
- `modeling_strategy`：可选 domain modeling 策略；其值和语义由 domain 负责。
- `explorer`：agent runtime 选择；当前只能是 `pi`。

`DomainPlugin.normalize_spec()` 可以补充 domain 默认值，但必须保留调用方已经显式提供的字段。建议使用 `setdefault`，并确保相同输入得到确定性结果。

当前 CLI 入口是 `dataelf run --domain <domain> "<objective>"`，由调用方显式选择 domain 并构造对应的 `JobSpec`。新 domain 的测试和程序化入口也应直接使用 `run_job()`；CLI 不应从自然语言猜测 domain，也不应把某个 domain 的参数写成全局必需参数。

### 2.1 宿主执行选择与历史任务

`workflow_profile` 表示研究/服务的宿主边界；`workflow_policy` 表示宿主选择并保存的执行协议；`modeling_strategy` 只表达领域建模策略。Domain 不需要声明 legacy、新旧 Pi 内核或 core 模块路径，也不应重写宿主的运行选择。

普通 domain 沿用默认 plugin 流程，不声明 `legacy_entry`。确需独立业务编排时，manifest 可以提供 `workflows.reviewed_analysis.entry` 这样的业务入口；不得在其中配置 profiles、恢复、预算或运行时别名。这些由宿主策略负责。历史任务缺少 policy 时恢复为 legacy，不采用今天的配置默认值。

合法组合、选择优先级、业务入口声明和三个执行器的退出条件见 [执行选择说明](runtime/workflow_selection.md)。本版 `research/legacy` 是兼容流程，`research/cli_skill_review_v1` 要求 reviewed_analysis 业务入口，`server` 仅支持 legacy 并要求服务宿主提供组件。

## 3. Domain manifest 和加载

每个 domain 必须提供：

```text
dataelf/domains/<domain>/domain.yaml
```

最小示例：

```yaml
domain: example
version: "1"
display_name: Example Domain
plugin: dataelf.domains.example.plugin:create_plugin
capabilities:
  - dynamic_data_access
workspace_dirs:
  - raw/example
  - results
```

约束：

- manifest 由 `DomainManifest` 校验。
- manifest 中的 `domain` 必须与目录名和请求的 `JobSpec.domain` 一致。
- `plugin` 必须使用 `module:function` 形式。
- factory 签名必须兼容 `create_plugin(config, manifest)`。
- plugin 返回对象的 `plugin.manifest.domain` 必须与 manifest 一致。
- `workspace_dirs` 必须是 workspace-relative path，不允许绝对路径或 `..`。
- `capabilities` 是声明信息，不替代代码级校验。

不要在 core registry 中添加 `if domain == ...`。`DomainRegistry` 应仅通过 manifest 加载 plugin。

## 4. DomainPlugin contract

稳定接口定义在 `dataelf/discovery/contracts.py`：

```python
class DomainPlugin(Protocol):
    manifest: DomainManifest

    def normalize_spec(self, spec: JobSpec) -> JobSpec: ...
    def prepare(self, spec: JobSpec, workspace_path: str, config: Any) -> StageResult: ...
    def create_modeler(self, spec: JobSpec, config: Any) -> DomainModeler | None: ...
    def build_prompt(self, job: DiscoveryJob, context: DiscoveryContext) -> str: ...
    def output_contract(self, spec: JobSpec) -> OutputContract: ...
    def review(self, job: DiscoveryJob, workspace_path: str) -> ReviewResult: ...
    def result_ids(self, workspace_path: str) -> list[str]: ...
```

### 4.1 `normalize_spec`

负责把用户输入补全为稳定、结构化的 domain spec：

- 补充缺省 parameters、requested outputs 和 modeling strategy；
- 保留用户显式值；
- 不进行网络访问或写 workspace；
- 不读取 explorer 内部状态。

### 4.2 `prepare`

负责 domain 数据准备边界：

- 创建 manifest 声明的 domain 目录；
- 初始化 domain table/schema；
- 准备数据访问能力、初始 raw/tables 或工具入口；
- 返回后续阶段所需的 `context`、`env` 和 `ArtifactRef`。

返回 `StageResult`。`status="completed"` 时声明的 artifact 必须真实存在。可预期的准备失败应返回稳定 `error_code` 和可操作的 `error_message`，不要留下半成功状态。

secret 可以通过 `StageResult.env` 传给 explorer，但不得写入 prompt、artifact metadata、普通日志或提交文件。

### 4.3 `create_modeler`

不需要额外建模时返回 `None`。需要时返回实现以下接口的 domain-owned modeler：

```python
class DomainModeler(Protocol):
    def run(self, job: DiscoveryJob, context: DiscoveryContext) -> ModelingStageResult: ...
```

规则：

- modeling 是可选 domain stage，不是 core 或 explorer 的特殊模式。
- `status="completed"` 的 `ModelingStageResult` 至少包含一个 artifact。
- modeling artifact 的 `role` 通常是 `evidence`，并明确 `producer_stage="domain_modeling"`。
- modeling 失败必须阻止 explorer 启动，并以 domain modeling stage 归因。
- 不得把某次运行产生的 graph/RDF/模型结果回写到静态配置。

AI Index ontology 是 domain 私有实现，不是新 case 必须采用的架构。事件表、关系表、事件图或完全不建模都可以是合法策略。

### 4.4 `build_prompt`

只返回 domain-specific instructions，例如数据含义、分析方法、领域工具和质量要求。

不得重复或接管以下 core 内容：

- workspace 绝对路径和 containment 规则；
- 完整 `JobSpec`；
- prepared/modeling artifact inventory；
- required output paths；
- 通用 completion rule。

这些内容由 `dataelf/discovery/prompt_builder.py` 统一合成。Pi 不应根据 domain-specific Python 类型分支；领域差异通过 `DiscoveryContext`、artifacts、env 和 prompt 注入。

### 4.5 `output_contract`

声明 explorer 必须产出的正式文件：

```python
OutputContract(
    contract_id="example.result",
    version="1",
    artifacts=[
        OutputArtifactSpec(
            artifact_id="example_result",
            path="results/result.json",
            kind="example_result",
            media_type="application/json",
            required=True,
            json_root="items",
        )
    ],
)
```

规则：

- `artifact_id` 和 `path` 在一个 contract 内必须唯一。
- path 必须相对 workspace，不能逃逸 workspace。
- required output 不得在 explorer 运行前创建空占位文件。
- JSON output 应声明 `media_type`，有稳定 list root 时应声明 `json_root`。
- generic validator 只判断文件存在、非空、JSON 可解析、root 类型正确和路径安全，不承担领域语义审核。

### 4.6 `review`

负责 output contract 通过后的领域语义检查，例如必填业务字段、数量约束、evidence/provenance、confidence 和领域质量门槛。

状态语义：

- `pass`：满足领域要求，无 warning。
- `pass_with_warnings`：job 可以完成，但需要保留质量警告。
- `failed`：领域结果不可接受，最终 job 失败并记录 `DOMAIN_REVIEW_FAILED`。
- `skipped`：通常由 core 在更早阶段失败时生成，不是正常 review 成功状态。

review 必须只读取当前 workspace，不得依赖另一个 job 的隐式状态。

### 4.7 `result_ids`

从已通过的正式输出中提取稳定结果 ID，供 `workspace_index.json` 使用。解析失败时应安全返回空列表，不能改变正式输出。

## 5. Configuration contract

DataElf 只支持 nested schema：

```yaml
runtime: ...
explorer:
  type: pi
  pi: ...
domains:
  example: ...
env: ...
```

规则：

- domain 配置必须位于 `domains.<domain>`。
- domain 在自己的 `config.py` 中使用 typed model 校验配置。
- unknown key、错误类型和无效枚举必须尽早报错。
- 不得向 core `DataElfConfig` 添加 domain fields。
- 不得添加旧 flat schema alias 或双结构兼容层。
- 环境变量覆盖配置文件；domain-specific env 的映射由 domain config 负责。
- 只验证当前会执行的能力。功能关闭时，其保留参数是 dormant config，不应触发该功能的文件、模板或凭证校验。
- 功能开启时，必须在启动昂贵任务前完成 URL、凭证、文件、schema 和相互依赖的 preflight。

配置文件按第一个存在者加载：

```text
dataelf.local.yaml
dataelf.local.yml
dataelf.yaml
dataelf.yml
.dataelf/config.yaml
.dataelf/config.yml
.dataelf/config.json
```

不要读取或打印用户的 `dataelf.local.yaml` secret。提交版示例只能使用占位值。

## 6. Workspace and artifact contract

core 只创建 domain-neutral skeleton：

```text
<workspace>/
  job_spec.json
  raw/
  tables/
  scripts/
  notes/
  prompts/
  logs/
  reviews/
  artifacts/
```

domain-specific 目录由 manifest/`prepare()` 创建。required final outputs 由 explorer 创建。完成时 core 写入：

```text
reviews/quality_review.json
artifact_manifest.json
workspace_index.json
```

所有物质性阶段输出都必须通过 `ArtifactRef` 声明：

```text
artifact_id
kind
path                 workspace-relative
role                 input / evidence / output / log
producer_stage
media_type           optional
schema_id/version    optional
checksum             optional
provenance           optional
metadata             optional
```

必须使用 core artifact helper 校验路径。不得接受绝对 artifact path、`..`、symlink 逃逸或 workspace 外写入。

数据层职责应清晰：

- `raw/`：可审计的源响应或原始输入；
- `tables/`：稳定的结构化分析输入和派生数据；
- `scripts/`：可复现分析代码；
- domain modeling 目录：可选 graph/RDF/其他建模产物；
- domain result 目录：由 output contract 定义的正式结果。

不要把规划中的 `domain/objects.jsonl`、`relations.jsonl` 或完整知识图谱当作所有 case 的强制结构。

## 7. Runtime and failure contract

`run_job()` 的稳定顺序：

```text
load plugin
  -> normalize spec
  -> initialize job/workspace
  -> domain prepare
  -> optional domain modeling
  -> compose prompt
  -> explorer
  -> generic output validation
  -> domain review
  -> artifact manifest / workspace index / finalization
```

阶段之间只能通过 `DiscoveryContext`、result objects 和 artifact paths 传递数据。

失败规则：

- prepare/modeling/explorer 失败后不得继续启动下游昂贵阶段。
- 使用稳定、可测试的 `error_code`；message 应说明可操作原因。
- stage 声明不存在或越界 artifact 时使用 artifact contract failure。
- explorer process 成功、output contract 成功、domain review 成功是三个独立判断，不能互相替代。
- 无论成功或失败，尽可能写出 review、artifact manifest 和 workspace index，保留可审计状态。
- 不得通过预创建结果、吞异常或把 warning 当成功数据来伪造完成。

SQLite registry 是可选索引，不是 artifact source of truth。`runtime.enable_sqlite: false` 时 job 仍必须仅靠 workspace 完整复盘。

## 8. Explorer boundary

新 case 复用宿主选定的 Pi 执行器，不在 explorer 中加入 domain 分支。普通 plugin 流程当前使用 `LegacyPiExplorer`；明确选择审核研究协议时使用 `PiCliInsightsExplorer`；Serve 使用自己的 `ServerPiProcess`。这些是宿主实现细节，不由 domain manifest 选择。

Pi 接收 core 合成的 prompt、当前 `JobSpec`、prepared/modeling artifact inventory、domain/context env 和 output contract。Pi 必须把正式结果写入 workspace，不能修改 DataElf 源码。DataElf 不从 stdout 提取最终业务结果；stdout/stderr/event stream 只作为日志和运行状态。

模型职责边界：

- `explorer.pi.model` 选择 Pi 的 `provider/model`；
- `.pi/agent/models.json` 注册 provider endpoint、协议和模型 metadata；
- `.pi/settings.json` 只提供 Pi 未收到显式 model 时的 fallback；
- credential 通过本地 `env` 或环境变量注入，不能硬编码到 tracked provider 配置。

新增 case 通常不应修改 Pi provider。只有新增 runtime 能力时才考虑扩展 `ExplorerFactory`，并且必须保留相同 `InsightsExplorer` contract。

项目级 Pi runtime 由 `dataelf setup` 管理。它负责准备锁定的 Node/Pi CLI、Pi 分析包和项目内 npm cache，并在 `.dataelf/runtime/pi.json` 写入不含凭证的运行时清单。`dataelf run` 只消费已准备好的 runtime；不要在 domain plugin、case 脚本或用户文档中要求手工执行 npm/Pi 安装命令。Node.js/npm 仍是当前短期方案的主机前置依赖。

### 8.1 Pi skills、extensions 和 tools

Pi 内置 tools 由 Pi core 提供，是所有 domain 的公共 agent 能力。DataElf 不定义第二套 tool registry，也不把 Python `tools.py` 转换成 Pi tool。

需要模型直接调用自定义能力时，domain 使用 Pi 官方 extension 机制：

```text
dataelf/domains/<domain>/
  tools.py                 # Python helper，供脚本或 Python adapter 调用
  pi/extensions/*.js|*.mjs|*.ts
  pi/skills/**/SKILL.md
```

一个 extension 可以多次调用 `pi.registerTool(...)` 注册多个 custom tools，也可以订阅 Pi 生命周期事件。开发者负责 tool schema、执行逻辑、错误处理和依赖；DataElf 负责在选中该 domain 的 job 中发现、校验并传递 extension 路径。

skill 是 Markdown 指令，不是可执行 tool。目录必须包含 Pi 识别的 `SKILL.md`。DataElf 关闭自动 extension/skill discovery，然后显式加载公共 Pi resources 和当前 domain resources：

```text
pi --no-extensions --extension <common> --extension <domain>
   --no-skills --skill <domain-skill>
```

普通 domain 只需按约定目录放置资源，不需要新增顶层配置字段。需要动态选择资源时，才在 DomainPlugin 的 agent resource hook 中返回路径。新增资源时应增加命令构造或 fake Pi 测试，验证未选中的 domain resource 不会被加载。

通过 `run_job(..., plugin=..., explorer=..., control=...)` 注入的执行组件不会被 registry 覆盖，任务只初始化一次。注入的 plugin 仅加载其 hook 显式声明的 domain resources，不自动加载同目录的 research 扩展和 skills；路径仍遵守 domain 目录边界校验。资源必须传入实际使用的 `DiscoveryContext`。

Pi 执行器的 `required_packages` 同时决定依赖检查与公共资源加载。research 默认使用全部受管包（Fusion、`pi-web-access`）；Server 显式传空元组并加载服务扩展，因此不会检查或加载 research 包，也不会向临时 agent 目录安装它们。核心不反向导入服务包。

AI Index 当前不提供正式 Pi custom tools。它通过 prompt 指导 Pi 编写 Python 脚本，脚本调用 `AIIndexClient`；这是 domain 内部 Python 模式，不是 DataElf 的通用 tool 转换机制。

## 9. Recommended package layout

```text
dataelf/domains/example/
  __init__.py
  domain.yaml
  config.py
  plugin.py
  connector.py
  table_builder.py
  prompt.py
  review.py
  modeling/              # optional, domain-owned
  schemas/               # optional
  templates/             # optional
```

可以按 case 复杂度拆分文件，但 ownership 不变：connector/adapter 负责数据访问、raw persistence 和 provenance；normalizer/table builder 负责稳定结构化表示；modeler 负责可选语义建模；prompt 负责领域分析方法；output contract 负责文件接口；reviewer 负责领域质量。

## 10. 接入新 case 的最短路径

新 case 的推荐开发顺序如下：

1. **先定义 case contract**：明确输入数据、需要保留的 raw/provenance、分析用 tables、可选 modeling 产物、正式输出文件和领域质量标准。不要先改 core workflow。
2. **创建 domain package**：新增 `dataelf/domains/<name>/`、`domain.yaml`、`config.py` 和 `plugin.py`。先让 manifest 能被 `DomainRegistry` 加载。
3. **实现 typed config**：把所有 case 参数放在 `domains.<name>`，用 domain-owned Pydantic model 校验；为 API 和 fixture/offline 测试定义清楚必填项和环境变量覆盖规则。
4. **实现 `prepare()`**：创建 domain workspace 目录，接入 connector/adapter，保存 raw，生成 normalized tables，返回 `StageResult(context, env, artifacts)`。
5. **按需实现 modeling**：不需要建模就让 `create_modeler()` 返回 `None`；需要时实现 domain-owned modeler，并返回 workspace 内的 `ModelingStageResult` artifacts。建模失败必须在 explorer 前终止。
6. **实现 prompt、output contract 和 review**：`build_prompt()` 只写领域分析方法；`output_contract()` 声明相对 workspace 的正式文件；`review()` 检查领域语义、证据、数量和质量，不重复 generic validator。
7. **按需添加 Pi resources**：需要模型直接调用 custom tool 时，在 domain 的 `pi/extensions/` 编写 JS/TS extension 并用 `pi.registerTool()` 注册；需要领域指令时，在 `pi/skills/` 添加 `SKILL.md`。仅供 Python 脚本调用的能力放在 `tools.py`。
8. **先用 fake Pi 跑通 core**：通过 `run_job(JobSpec(domain="<name>", ...), config, registry=...)` 做离线端到端测试，确认不需要改 `dataelf/discovery/`。现有最小参考是 `tests/test_discovery_mvp.py` 中的 `FakePlugin`、`_fake_registry()` 和 `test_fake_domain_runs_without_core_changes()`。
9. **再接真实数据和真实 Pi**：先跑 fixture/offline tests，再做显式 smoke/integration test；保留 job workspace、review、artifact manifest 和日志用于诊断。

完成后，新增 case 的主链路应是：

```text
domain.yaml
  -> DomainRegistry.load_plugin()
  -> normalize_spec()
  -> prepare()
  -> optional create_modeler()
  -> build_prompt() + core prompt composer
  -> Pi explorer
  -> output_contract() validation
  -> review()
  -> result_ids() / workspace_index.json
```

如果新增 case 必须修改 core workflow、给 explorer 增加 domain 分支、把参数放到顶层 flat config，或依赖另一个 job 的隐式文件，说明边界设计有问题，应先重新划分 ownership。

## 11. Minimum test contract

每个新 domain 至少覆盖：

1. manifest 能被 `DomainRegistry` 加载，factory 和 domain 名一致；
2. typed config 接受有效配置并拒绝 unknown/malformed 配置；
3. fixture/offline connector 能保存 raw 并生成预期 normalized 数据；
4. core workspace 不包含该 domain 的硬编码目录；
5. `prepare()` 返回的 artifact 全部存在且位于 workspace；
6. modeling disabled 时不校验或执行 dormant modeling 参数；
7. modeling enabled 的成功和失败路径都可归因，失败时 explorer 不启动；
8. prompt 同时包含 domain instructions、prepared artifacts 和 output contract；
9. fake Pi 可以通过 `run_job()` 完成整个新 domain，且不修改 discovery core；
10. required output 缺失、空文件、非法 JSON、错误 root 和 workspace escape 都会失败；
11. domain review 覆盖 pass、warning 和 hard failure；
12. `workspace_index.json` 包含正确 status/result IDs，`artifact_manifest.json` 可审计。

单元测试和默认 CI 不得依赖真实 API、真实模型、联网服务或用户 secret。真实 provider/API 只做显式 smoke/integration test，并保留 workspace 和日志用于诊断。

建议运行：

```bash
.venv/bin/python -m pytest -q
.venv/bin/python -m compileall -q dataelf
```

## 12. Review checklist

提交新 case 前逐项确认：

- [ ] 没有修改 core workflow 来加入 domain-specific 分支；
- [ ] 没有在 `dataelf/discovery/` import domain package；
- [ ] 所有 domain config 都位于 `domains.<domain>`；
- [ ] 没有兼容旧 flat config；
- [ ] `normalize_spec()` 保留调用方显式参数；
- [ ] prepare/modeling artifacts 全部 workspace-relative；
- [ ] required final outputs 没有被提前创建；
- [ ] output contract 和 review 职责分离；
- [ ] 失败有稳定 stage 和 error code；
- [ ] secret 不进入代码、prompt、日志、fixtures 或 artifacts；
- [ ] fake/offline 端到端测试通过；
- [ ] 新 domain 不要求复制 Pi runner；
- [ ] README、配置示例和本开发契约涉及的公共接口已同步。

最终判断标准：**删除这个新 domain 包后，core 仍然是完整、可运行、domain-neutral 的 runtime；把同一个 domain plugin 换到 fake Pi 下，也能仅依赖 contracts 和 workspace 完成测试。**
