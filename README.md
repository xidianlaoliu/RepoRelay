# RepoRelay · 带版本记忆的研发交接 Agent

[![Python](https://img.shields.io/badge/Python-3.11%2B-2563eb)](pyproject.toml)
[![Release](https://img.shields.io/badge/release-v0.8.0-0f766e)](https://github.com/xidianlaoliu/RepoRelay/releases/tag/v0.8.0)
[![Offline](https://img.shields.io/badge/demo-offline-475569)](#快速开始)
[![Tests](https://img.shields.io/badge/tests-coverage-16803c)](tests/test_question_coverage.py)

**只搜到测试命令，怎样把运行条件也找齐？条件临时变了，已经生成的回答还能交付吗？**

RepoRelay 是基于 [PaiCLI-Python](#项目来源) 二次开发的本机研发交接 Agent。开发者确认命令与运行限制，系统按版本保存。模型按需读取已授权的组，程序交付原始记录和同组条件。跨进程只保留上次引用，来源失效就停止交付。

**v0.8.0 · 按依赖装配上下文。** 同一条公开 pytest 查询，单搜只找到测试断言。登记 `requires` 后，系统把解析器依据一并找回。用户逐项确认后才能形成交接。真实问答回放中，第二次模型返回 `finish` 后，脚本增加了一条必需关系。程序拒绝过时的交接，返回 0 条正文，会话保持 v1。

[快速开始](#快速开始) · [从一条依赖读懂整个流程](docs/依赖图与交接复核.md) · [下载交互回放](https://github.com/xidianlaoliu/RepoRelay/releases/download/v0.8.0/graph-replay.html) · [真实运行 JSON](docs/graph-run.json) · [设计与边界](docs/v0.8_contract.md)

```mermaid
flowchart LR
    S[本机命中] --> P[补齐声明的依赖]
    P --> R[人工核对并确认版本]
    R --> G{前提仍成立吗}
    G -->|是| A[完整交接]
    G -->|否| B[暂停交付]
    B --> D[本机定位阻塞点]
    D --> P
```

单次回放用四条人工笔记和人为安排的关系变更来验证交付路径。已经外发的上下文无法收回。首次可写打开会升级旧账本，使用关系后请统一客户端版本，旧程序无法识别这些约束。

<details>
<summary>v0.7.0 · 逐问查找与证据缺口检查</summary>

在同一个公开 pytest 问题上，模型一度把测试断言同时用来解释设计动机。现在可以按子问查找和引用。缺少引用，或某问的依据全部与其他问重合时，暂停自动交付，不写回会话。该规则发现结构风险，引用的语义仍需判断。

[快速开始](#快速开始) · [下载交互回放](https://github.com/xidianlaoliu/RepoRelay/releases/download/v0.7.0/multi-replay.html) · [架构、记录和复现](docs/多问检索与证据缺口.md) · [真实调用 JSON](docs/multi-run.json)

```mermaid
flowchart LR
    Q["原问题或明确分行的子问"] --> U["discover · 仅在本机查候选"] --> V["按版本查看整组，人工选择"]
    V --> A["本轮指定交接版本"]
    A --> B{"核对最新来源和旧引用"}
    B -->|通过| C["模型先看目录"]
    C --> D{"读新组、引用或拒答"}
    D -->|读一组| E["复核后重建上下文"]
    E --> D
    D -->|提交引用| F{"版本、期限与逐问引用"}
    F -->|通过| G["原文、同组条件与出处"]
    B -->|失效| X["不交付正文"]
    F -->|失效、缺项或仅共享| X
    D -->|拒答| X
```

</details>

**v0.6.0 · 关联查找。** 通过 [discover](docs/关联交接检索.md) 找到候选交接，再按指定版本读取完整条件。参见[目录与换版记录](docs/discovery-run.json)。

[问答操作](docs/交接问答.md) · [v0.5 回放](docs/pytest-replay.html) · [历史用量](docs/pytest-run.json)

**v0.5.0 真实记录**　在 [SWE-QA-Bench 的 pytest 原题](https://github.com/peng-weihan/SWE-QA-Bench/blob/c13deac7a0d99b0ca2e593e004c4739475785b08/Benchmark/pytest.jsonl#L34)上，人工整理四条证据。原题读了两组，追问只读一组。单独重复追问时，验证脚本在模型提交引用后、交付前修改了一份本地笔记。程序返回 `source_changed` 和空正文，会话仍为 v2。这里没有测试自动构建知识库或测量题库正确率。

<details>
<summary>已有能力 · 只读 MCP、临时覆盖与整组交接</summary>

### 怎样让外部 Agent 只读一份确认过的交接？

v0.4.0 新增[只读 MCP 交接服务](docs/只读交接与MCP.md)。启动时指定项目、环境和交接修订。Agent 只能调用无参数的 `read_project_handoff`。每次读取都复核版本、来源和期限。资料失效或放不下完整结果时，返回空记录和原因。

```mermaid
flowchart LR
    A["用户确认命令和运行条件"] --> B["交接 tests@1"]
    B --> C["MCP stdio · 一个只读工具"]
    C --> D{"版本、来源、期限、预算"}
    D -->|"都满足"| E["返回整组参考资料"]
    D -->|"有一项失败"| F["空记录与原因"]
```

[用 Python 客户端读取一次](docs/只读交接与MCP.md#2-先准备一份确实存在的交接) · [工具源码](src/paicli/relay/bridge.py) · [stdio 联调](tests/test_relay_bridge.py)。不会自动修改你的客户端配置。接入外部客户端前，请核对允许共享的内容。

### 昨天的临时命令今天还能用吗？

v0.3.0 新增[临时覆盖与只读历史解释](docs/时效与历史解释.md)。通过 `remember --temporary --ttl` 指定这次变更临时生效。到期后，`get` 停止给建议，`explain` 说明当时覆盖的是哪个版本。人确认后，`restore` 再次核对原始来源和期限，创建新修订。旧交接仍需单独确认。

```mermaid
flowchart LR
    A["常规命令 v1"] --> B["临时例外 v2"]
    B -->|"截止日到达"| C["当前建议暂停"]
    C -->|"explain"| D["只读解释"]
    D -->|"人工确认并通过复核"| E["新修订 v3"]
    D -->|"原依据失效"| F["保持暂停"]
    E --> G["重新确认交接"]
```

[在临时目录走完一次恢复](docs/时效与历史解释.md#2-跟着真实命令走一遍) · [看 Python 的时间与来源判断](src/paicli/relay/lifecycle.py) · [回归约束](tests/test_relay_lifecycle.py)

v0.2.0 新增[绑定来源版本的交接](docs/交接与来源版本.md)。把一条命令和它必须遵守的条件一起确认。任何一项改版、过期、删除或失去有效依据，或者总预算容不下整组，`handoff` 就会暂停交付，返回原因。

</details>

RepoRelay 在本机记录项目约定，按项目、用户标签和环境查询。每条建议带有版本和出处。依据发生变化时，助手暂停推荐，提示开发者重新确认。

[快速开始](#快速开始) · [命令手册](docs/使用手册.md) · [架构与设计](docs/设计与选型.md) · [评测与错例](evals/README.md) · [项目来源](#项目来源)

## 快速开始

需要 Git 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。使用独立虚拟环境，建议 Python 3.12。首次同步依赖需要联网。**演示无需 API Key、数据库服务或模型权重。**

```bash
git clone https://github.com/xidianlaoliu/RepoRelay.git
cd RepoRelay
uv sync --frozen --extra dev --python 3.12
uv run --frozen reporelay demo --handoff
```

在仓库根目录再试一次“只知道测试名”的交接。演示把公开 pytest 资料的四条人工摘记放进临时 HOME。下列命令不访问模型服务。

```bash
source .venv/bin/activate
demo_home=$(mktemp -d)
HOME="$demo_home" python examples/pytest_handoff.py "$demo_home/pytest-case"
rr_case() { HOME="$demo_home" reporelay --project "$demo_home/pytest-case" --profile dev --env local "$@"; }

rr_case discover test_parse_from_file --json
rr_case handoff parser --revision 1
rr_case ask '这个测试具体断言了什么？' --handoff parser@1
```

第一步只命中 `custom.pytest.test`，返回候选 `parser@1`。第二步读取通过复核的两条记录，包括没有直接命中的解析器配置。第三步在本地预览模型可见范围。如果要查 pytest 的其他交接，试试 `rr_case discover pytest`。[复现一次旧版本被拒绝的过程](docs/关联交接检索.md)。

[继续用公开原题运行真实问答](docs/交接问答.md)。仅在选择 `--openai` 且安装 `agent` 可选依赖后联网。请先审查问题、目录和可能发送的全部事实。支持 `--session` 与 `clear-session`，不保存对话正文。暂不需要模型时，直接使用 `handoff`。

### 逐问查看候选

在上面的临时示例中，先手工分行，观察哪些键分别命中了哪一问。命令中的双引号保留换行。

```bash
parts=$(python -c 'from examples.pytest_handoff import QUESTION; print(QUESTION.replace(", and ", ",\nand ", 1))')
rr_case discover "$parts" --multi --json
rr_case ask "$parts" --multi --handoff parser@1 --handoff usage@1 --json
```

这里手工指定了两份交接，本机未发出模型请求。真实示例中，词法检索两问都命中了 parser，加入本地 BGE 才找回 usage。模型拆题另用 `split --openai`，只发送问题本身。[查看两种授权范围下的实际行为](docs/多问检索与证据缺口.md)。

### 让一个只含测试名的查询带回解析器依据

沿用上面的临时项目。添加关系会要求重新审核原有的 `parser@1`，建议在逐问演示之后执行。

```bash
rr_case brief test_parse_from_file
rr_case link requires custom.pytest.test@1 custom.pytest.parser@1 --expect 0
rr_case brief test_parse_from_file
rr_case plan --source custom.pytest.test@1
```

第二次 `brief` 可看到补回的记录及其用途。用 `rr_case diagnose --handoff parser@1` 查看旧交接失效原因。它会退出 1，预期为 `graph_changed`。[继续核对和重新确认](docs/依赖图与交接复核.md)。

### 如何读懂 demo 的输出

演示使用临时数据库，模拟一次人工复核。先看搜索为什么漏掉限制，再观察三次交接状态。

```text
tests v1 · ready
  [custom.test.policy v1 · manual] 仅限隔离容器，禁止连接生产库
  [test.command v1 · manual] uv run pytest -q
tests v1 · blocked
  已确认 custom.test.policy@1, test.command@1
  custom.test.policy · version_changed
tests v2 · ready
  [custom.test.policy v2 · manual] 仅限一次性测试库，运行前核对连接目标
  [test.command v1 · manual] uv run pytest -q
```

`brief` 用于搜索资料，可能只命中命令。需要一份完整的交接说明时，用 `compose` 明确确认来源，再用 `handoff` 按名称取回。[可复制的命令示例](docs/使用手册.md#按版本交接)展示如何确认、重新确认和撤销。默认不执行记录里的任何命令。

<details>
<summary>对照旧版的单条记忆查询</summary>

```bash
uv run --frozen reporelay demo
```

演示在临时目录写入两条有冲突的约定。旧命令的重要性设为 0.95。观察三处输出。

```text
1  同样两次写入，上游召回
   订单服务单元测试命令：pytest -q
   订单服务单元测试命令：uv run pytest -q
2  交接后开启新会话，读取当前版本
  历史 [(2, 'current'), (1, 'superseded')]
[test.command v2 · CONTRIBUTING.md] 订单服务单元测试命令：uv run pytest -q
  CI 独立保留 CI 测试命令：pytest -q
3  模拟规范再次变化，暂停旧建议
没有足够的当前证据，请核对项目约定。
  跳过 test.command · source_changed
```

</details>

## 在自己的 Python 项目试一次

在 RepoRelay 仓库根目录运行。下面默认扫描当前项目，修改 target 可以指定其他项目的绝对路径。

```bash
target="$PWD"
uv run --frozen reporelay --project "$target" scan
```

扫描仅提取 `pyproject.toml` 中的 Python 版本、pytest 测试目录和 Ruff 行宽。核对候选后，把输出的 `accept ...` 接在 `uv run --frozen reporelay --project "$target"` 后执行。确认时检查整份文件，后续仅复核对应字段。增加一行注释不影响已确认的 Python 版本。

手动登记研发约定时，分别指定环境。以下命令仍使用上述 target，会在本机写入两条记录。

```bash
uv run --frozen reporelay --project "$target" --env local remember test.command '单元测试用 uv run pytest -q' --expect 0
uv run --frozen reporelay --project "$target" --env ci remember test.command '单元测试用 pytest -q' --expect 0
uv run --frozen reporelay --project "$target" --env local get test.command
uv run --frozen reporelay --project "$target" --env ci brief '怎么跑单元测试' --json
```

`get` 查询确定键，`brief` 查找相关候选。没有指定环境时只查 shared 公共配置。程序不会执行记忆中保存的命令。重复运行示例前，先用 `history` 获取当前版本。

## 怎样防止用错记忆

```mermaid
flowchart LR
    A[人工输入或配置预览] --> B[环境与规范键]
    B --> C[版本校验及幂等回执]
    C --> D[(本地 SQLite)]
    D --> F[按键取最新修订并检查有效性]
    D --> E[批量取各键最新修订并筛选]
    E --> G[BM25 与可选 BGE]
    G --> H[RRF 融合、依赖补全与整包预算]
    H -->|独立事实| I[可选本地模型选键]
    F --> J[有效时给出正文和出处，否则说明原因]
    H --> J
    I --> J
```

| 问题 | 设计取舍 | 源码 |
|---|---|---|
| 多问被同一条命中掩盖 | 保留逐问匹配，逐问提交已读引用。在本机检查空引用和只有共享依据的子问 | [问题与引用](src/paicli/relay/questions.py) · [决策](src/paicli/relay/agent.py) |
| 不知道交接名称 | 已确认的事实按键和修订反查整组，按组去重后重新核对，只限制最终返回的组数 | [关联查找](src/paicli/relay/discovery.py) |
| 新终端如何追问，同时避免沿用旧答案 | 上次引用只能帮助理解问题，每次显式授权。等待模型时不锁数据库，交付前重验，清空会话也升版 | [问答循环](src/paicli/relay/agent.py) · [会话引用](src/paicli/relay/focus.py) |
| 只让客户端读一个已确认的版本 | 使用 MCP 官方 Python SDK，启动时固定范围，按调用复核，禁止任意换键或读取历史 | [只读服务](src/paicli/relay/bridge.py) |
| 旧约定可供解释，当前是否还能用 | 独立记录更新和时间维度。临时覆盖的到期只开放复核，恢复后仍需重新绑定交接 | [生命周期规则](src/paicli/relay/lifecycle.py) |
| 本地和 CI 互相覆盖 | 环境在检索前确定，已知别名归一，缺少必要范围时拒绝写入 | [范围规则](src/paicli/relay/scope.py) |
| 两个终端同时更正同一条约定 | SQLite 事务内比较预期版本，可选操作编号处理请求重试 | [版本账本](src/paicli/relay/store.py) |
| 编辑无关字段导致旧记录误失效 | 配置确认后保存字段指纹，普通手工依据仍按整文件复核 | [配置提取](src/paicli/relay/extract.py) |
| 用户换个问法就找不到记录 | FTS5 BM25 负责词法检索，可选 BGE 表示语义，RRF 融合排名 | [检索器](src/paicli/relay/retrieval.py) |
| 模型给出不存在的命令 | 明确开启 MLX 后仅允许选择本次候选键，程序返回原记录并复核版本 | [模型选择](src/paicli/relay/answer.py) |

## 版本依据

生命周期设计借鉴 [MemFSM，EMNLP 2026 主会](https://aclanthology.org/2026.emnlp-main.260/)对事件更新与时间到期的区分，以及 [APEX-MEM，ACL 2026 主会](https://aclanthology.org/2026.acl-long.749/)对事实、时间和来源的组织。现有确认键与 SQLite 事务足够承载这一层关系。生命周期规则本身不依赖外部模型，也不会自动恢复权限。[设计取舍与边界](docs/时效与历史解释.md#3-从论文读到-python)

## 验证本次改动

v0.8.0 覆盖[关系写入](tests/test_relay_relations.py)、[依赖展开](tests/test_relay_graph.py)、[旧库升级](tests/test_relay_graph_schema.py)、[预览与装配](tests/test_graph_assembly.py)、[推理中改边与真实 MCP 连接](tests/test_graph_delivery.py)、[本机诊断](tests/test_graph_review.py)。

```bash
uv run --frozen --extra dev --inexact python -m pytest -o addopts= -q --tb=short tests/test_relay_graph*.py tests/test_relay_relations.py tests/test_graph_*.py
```

v0.7.0 增加[多问检索](tests/test_discovery_multi.py)、[逐问交付](tests/test_question_coverage.py)与[原文分行及命令行](tests/test_multi_cli.py)检查。测试验证程序边界，效果记录来自一道公开原题与四条人工摘记，未测整体准确率。

v0.6.0 新增[关联查找回归](tests/test_discovery.py)和[命令行联调](tests/test_discover_cli.py)。测试覆盖分区隔离、换版和撤销、共用一条事实的多个组、整组预算及核对中途到期。[公开问题实测](docs/discovery-run.json)同时保留了一次未找齐所有相关组的情况。

v0.5.0 增加交接问答与可清空的跨进程引用。[问答与授权回归](tests/test_relay_agent.py)用受控动作检查程序的约束。[SQLite 并发测试](tests/test_relay_focus.py)验证两个写入者只有一个能按同一版本提交。

v0.4.1 收窄了单键查询。查询一条约定时，SQLite 只返回该键的最新修订。整组交接仍在同一事务内逐项核对，开放检索仍在排序后复查。[为什么保留三条读取路径](docs/设计与选型.md#查一个键为什么不用取全组)

在同步了开发依赖的项目根目录运行以下命令。覆盖单键读取范围、到期边界、证据变化、跨环境隔离、操作重试、并发确认和整组重新绑定。无需模型或外部服务。

```bash
uv run --frozen --extra dev python -m pytest tests/test_multi_cli.py tests/test_discovery_multi.py tests/test_question_coverage.py tests/test_discovery.py tests/test_discover_cli.py tests/test_relay_agent.py tests/test_relay_focus.py tests/test_relay_release.py tests/test_relay_lifecycle.py tests/test_handoff.py tests/test_relay_bridge.py
```

## 历史评测结果

以下保留 v0.1 和 v0.2 的研发记录。场景由项目自行构造，仅用于理解旧版回归，不代表新版线上效果。

**交接回放**　[10 个合成场景](evals/handoff.json)中，3 个允许交付的场景均完整返回，7 个不可交付的场景均未返回正文。新增路径依赖明确指定的来源版本，没有测试自然语言识别或生产准确率。另有一个非操作意图的未计分示例。

在 15 道自编开发题上，固定 BM25 与前三条候选上限，仅改变是否过滤旧版记录。**含旧测试命令的查询从 3/15 降至 0/15。** 前提是同一事实使用了相同的键。

| 检索策略 | 有答案首位命中 /11 | 前三条命中 /11 | 无答案时返回空 /4 |
|---|---:|---:|---:|
| 当前记录 + BM25 | 6 | 6 | 3 |
| 当前记录 + BGE | 9 | 11 | 2 |
| 当前记录 + BM25、BGE、RRF | 8 | 11 | 2 |

英文问题中的 unit 同时命中了价格单位和单元测试，造成融合排序失误。Qwen 在 11 道有答案题中正确选键 6 次。样本很小，仅评估指定合成数据，不代表生产问答准确率。完整分母、错例和模型输出分类见[评测协议](evals/README.md)。

```bash
uv run --frozen python scripts/verify.py
```

这条命令使用临时 HOME 和离线占位配置，运行测试、两种演示、10 题交接回放并逐题对照 15 题词法基线。可选模型的安装步骤见[使用手册](docs/使用手册.md)。

## 项目来源

基于 [PaiCLI-Python](https://gitcode.com/javabetter/PaiCLI-Python) 的 `2e00cf5` 派生，保留上游历史和 [MIT 许可](LICENSE)。原版提供 Agent 执行、工具调度、动态提示、上下文管理、MCP 和运行时。RepoRelay 增加独立交接入口、版本与依据管理、本地检索、受限工具问答和可复现评测，开发中使用 AI 辅助。

[上游说明](UPSTREAM_README.md)中的原始 CLI 在这里名为 `reporelay-upstream`，可能调用模型和外部工具。RepoRelay 保留内部包名 paicli，请勿与上游包安装在同一 Python 环境。默认交接入口不读取 .env，不要求账号。仅适合可信的本机项目，profile 标签不提供身份认证。不要录入真实凭据、生产日志或个人隐私。
