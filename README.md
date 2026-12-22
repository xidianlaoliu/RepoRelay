# RepoRelay · 研发交接记忆助手

[![Python](https://img.shields.io/badge/Python-3.11%2B-2563eb)](pyproject.toml)
[![Release](https://img.shields.io/badge/release-v0.1.0-0f766e)](https://github.com/xidianlaoliu/RepoRelay/releases/tag/v0.1.0)
[![Offline](https://img.shields.io/badge/demo-offline-475569)](#快速开始)
[![Tests](https://img.shields.io/badge/local_tests-142_passed-16803c)](scripts/verify.py)

**本地测试改成了 `uv run pytest -q`，CI 仍用 `pytest -q`。下次打开终端，助手应该推荐哪一条？**

RepoRelay 在本机记录项目约定，按项目、用户标签和环境查询。每条建议带有版本和出处。依据发生变化时，助手暂停推荐，提示开发者重新确认。

[快速开始](#快速开始) · [命令手册](docs/使用手册.md) · [架构与设计](docs/设计与选型.md) · [评测与错例](evals/README.md) · [项目来源](#项目来源)

## 快速开始

需要 Git 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。使用独立虚拟环境，建议 Python 3.12。首次同步依赖需要联网。**演示无需 API Key、数据库服务或模型权重。**

```bash
git clone https://github.com/xidianlaoliu/RepoRelay.git
cd RepoRelay
uv sync --frozen --extra dev --python 3.12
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

## 在自己的 Python 项目试一次

在激活虚拟环境后，从目标项目根目录运行 `reporelay scan`。也可在本仓库直接试用。

```bash
uv run --frozen reporelay scan
```

扫描仅提取 `pyproject.toml` 中的 Python 版本、pytest 测试目录和 Ruff 行宽。核对候选后，把输出的 `accept ...` 接在 `uv run --frozen reporelay` 后执行。确认时检查整份文件，后续仅复核对应字段。增加一行注释不影响已确认的 Python 版本。

手动登记研发约定时，分别指定环境。下面是一组首次使用的命令，会在本机写入两条记录。

```bash
uv run --frozen reporelay --env local remember test.command '单元测试用 uv run pytest -q' --expect 0
uv run --frozen reporelay --env ci remember test.command '单元测试用 pytest -q' --expect 0
uv run --frozen reporelay --env local get test.command
uv run --frozen reporelay --env ci brief '怎么跑单元测试' --json
```

`get` 查询确定键，`brief` 查找相关候选。没有指定环境时只查 shared 公共配置。程序不会执行记忆中保存的命令。重复运行示例前，先用 `history` 获取当前版本。

## 怎样防止用错记忆

```mermaid
flowchart LR
    A[人工输入或配置预览] --> B[环境与规范键]
    B --> C[版本校验及幂等回执]
    C --> D[(本地 SQLite)]
    D --> E[排除旧版本、到期与失效证据]
    E --> F[按键精确查找]
    E --> G[BM25 与可选 BGE]
    G --> H[RRF 融合与完整条目预算]
    H --> I[可选本地模型选键]
    F --> J[显示值、版本和出处]
    H --> J
    I --> J
```

| 问题 | 设计取舍 | 源码 |
|---|---|---|
| 本地和 CI 互相覆盖 | 环境在检索前确定，已知别名归一，缺少必要范围时拒绝写入 | [范围规则](src/paicli/relay/scope.py) |
| 两个终端同时更正同一条约定 | SQLite 事务内比较预期版本，可选操作编号处理请求重试 | [版本账本](src/paicli/relay/store.py) |
| 编辑无关字段导致旧记录误失效 | 配置确认后保存字段指纹，普通手工依据仍按整文件复核 | [配置提取](src/paicli/relay/extract.py) |
| 用户换个问法就找不到记录 | FTS5 BM25 负责词法检索，可选 BGE 表示语义，RRF 融合排名 | [检索器](src/paicli/relay/retrieval.py) |
| 模型给出不存在的命令 | 明确开启 MLX 后仅允许选择本次候选键，程序返回原记录并复核版本 | [模型选择](src/paicli/relay/answer.py) |

## 评测结果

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

这条命令使用临时 HOME 和离线占位配置，运行测试、演示并逐题对照词法基线。可选模型的安装步骤见[使用手册](docs/使用手册.md)。

## 项目来源

基于 [PaiCLI-Python](https://gitcode.com/javabetter/PaiCLI-Python) 的 `2e00cf5` 派生，保留上游历史和 [MIT 许可](LICENSE)。原版提供 Agent 执行、工具调度、动态提示、上下文管理、MCP 和运行时。RepoRelay 增加独立交接入口、版本与依据管理、本地检索和可复现评测，开发中使用 AI 辅助。

[上游说明](UPSTREAM_README.md)中的原始 CLI 在这里名为 `reporelay-upstream`，可能调用模型和外部工具。RepoRelay 保留内部包名 paicli，请勿与上游包安装在同一 Python 环境。默认交接入口不读取 .env，不要求账号。仅适合可信的本机项目，profile 标签不提供身份认证。不要录入真实凭据、生产日志或个人隐私。
