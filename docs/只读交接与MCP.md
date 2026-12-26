# 把一份交接交给 Agent，为什么工具故意不接收参数？

**v0.8 补充**　服务端交付前会复核本组依赖和互斥关系。诊断仅在本机执行。MCP 保证的是返回包完整，接收端仍可能压缩或截断工具消息。关键条件必须在实际使用时重查，不能只依赖客户端保存的聊天历史。[复核演示](依赖图与交接复核.md)

[项目首页](../README.md) · [命令手册](使用手册.md) · [只读服务源码](../src/paicli/relay/bridge.py) · [真实协议回归](../tests/test_relay_bridge.py)

v0.4.0 提供单独的本机 MCP 服务。操作人指定项目、标签、环境和一份已确认的交接版本。兼容的客户端通过标准输入输出调用 `read_project_handoff`。这项工具只读整份有效交接，**不提供任意搜索、历史读取、写入、恢复或命令执行**。

## 1. 具体解决什么问题

测试命令由团队维护，运行限制由平台同事维护。接手人说“按约定把测试说明列出来”，助手可能只想起命令。即使两份材料都找到了，模型仍可能混入本地开发和 CI 的不同版本。

解决这个问题有两个决策。先由人明确授权哪份交接对这个客户端可见。之后每次工具请求重新检查来源。让模型决定何时需要这份材料，避免让它决定这次允许访问什么。

```mermaid
flowchart TD
    Host["操作人指定 CI 和 tests@1"] --> S["本机 stdio 服务"]
    Agent["MCP 客户端"] -->|"read_project_handoff 空参数"| S
    S --> T{"同一读事务中的交接修订相符吗？"}
    T -->|"否"| Stop["拒绝，records 为空"]
    T -->|"是"| V{"所有来源仍为指定修订且有效吗？"}
    V -->|"否"| Stop
    V -->|"是"| B{"完整 JSON 能放进字符预算吗？"}
    B -->|"否"| Stop
    B -->|"是"| Data["返回整组参考资料，标为不可信输入"]
```

## 2. 先准备一份确实存在的交接

以下命令假设已完成[安装](../README.md#快速开始)，当前 shell 已激活虚拟环境。练习用临时 HOME，不会改写平时的数据库。指定的是交接的修订号，不能把任一来源的修订号当成交接版本。

```bash
work=$(mktemp -d)
example_relay() { HOME="$work" reporelay --project "$work" --profile dev --env ci "$@"; }
example_relay remember test.command 'uv run pytest -q' --expect 0
example_relay remember custom.test.policy '只允许使用隔离环境' --expect 0
example_relay compose tests --source test.command@1 --source custom.test.policy@1 --expect 0
example_relay handoff tests --json
```

此时本地交接应为 `ready`，`revision` 为 1。只有已获准传给客户端的文字才应放入这组资料。

### 直接从 Python 验证连接

仍在同一终端中运行。下面的 Python 代码启动真实的 MCP 子进程并读取一次，随后关闭连接。它不加载模型，也不会运行保存的命令。

```bash
HOME="$work" python - "$work" <<'PY'
import asyncio
import json
import sys
from paicli.mcp import McpClientManager, McpServerSpec

async def main():
    root = sys.argv[1]
    client = McpClientManager(root)
    spec = McpServerSpec(
        name="relay",
        command=sys.executable,
        args=["-B", "-m", "paicli.relay", "--project", root, "--profile", "dev",
              "--env", "ci", "serve", "--handoff", "tests@1"],
        env={"HOME": root},
    )
    result = await client.call_server_tool(spec, "read_project_handoff", {})
    packet = json.loads(result.content)
    print(packet)
    if result.is_error or packet.get("status") != "ready":
        raise SystemExit(1)

asyncio.run(main())
PY
```

接下来若同事更新了限制，命令本身不变，原工具仍然会停止交付。在同一终端运行 `example_relay remember custom.test.policy '使用一次性测试库' --expect 1`，再次读取时原因是 `version_changed`。人检查后可用 `example_relay compose tests --source test.command@1 --source custom.test.policy@2 --expect 1` 重新绑定。仍请求 tests@1 的客户端会得到 `handoff_changed`。确认要把新交接分享给它之后，才在客户端配置里改为 tests@2。

### 在一个受信任的 MCP 客户端中使用

先在实际项目和实际用户目录下准备要分享的交接，确认环境与交接版本。前面的临时 HOME 示例和实际项目互不相通。把下面的两个路径换成客户端能执行的绝对路径，在客户端启用这一个 stdio 服务器即可。若已有配置，只合并一个服务器条目。

```json
{
  "mcpServers": {
    "relay": {
      "type": "stdio",
      "command": "/absolute/path/to/RepoRelay/.venv/bin/reporelay",
      "args": [
        "--project", "/absolute/path/to/project",
        "--profile", "dev", "--env", "ci",
        "serve", "--handoff", "tests@1", "--budget", "1200"
      ]
    }
  }
}
```

PaiCLI-Python 从[用户或项目的 MCP 配置](../src/paicli/mcp/config.py#L25)读取服务器。工具在 PaiCLI 注册后的名称是 `mcp__relay__read_project_handoff`。在 MCP 协议层名称仍是 `read_project_handoff`。只需要传空对象 `{}`。手工在普通终端启动 serve 时，它会等待协议输入。不要直接往标准输入粘贴自然语言。

**接入前请核对**　MCP 客户端可能把工具结果发给外部模型，也可能把服务器启动参数与本机环境一起交给子进程。只连接受信任的客户端和程序。不要把口令放进约定、操作编号或配置示例。不要随意启用陌生仓库提供的服务配置。使用云模型前，请确认这份交接可以离开本机。

## 3. 为什么采用这套架构？

| 问题 | 借鉴的机制 | 在这里怎么实现 |
|---|---|---|
| 记忆怎样影响行动 | [ACL 2026 Mem2ActBench 第 5–6 页](https://aclanthology.org/2026.acl-long.370.pdf#page=5)区分历史信息与工具参数 | 读取范围是操作人已经确定的条件，把它从模型参数中移出。这一入口专注于正确交付，不能拿来证明模型的参数补全能力 |
| 读者能看到什么 | [EMNLP 2026 记忆安全综述第 8 页](https://aclanthology.org/2026.emnlp-main.2296.pdf#page=8)讨论来源追溯、权限范围和遗忘 | 交接修订不符，先停止，连新绑定的来源集合也不交给原客户端。资料变更后，旧连接没有权力自动跟进 |
| 工具资料能否自己授予权限 | [ACL 2026 VIGIL](https://aclanthology.org/2026.acl-long.443/)将验证放在实际提交之前 | 服务只提供参考数据。用户批准哪件事、最终是否允许有副作用的操作，由受信任的应用单独检查。未部署论文的完整系统 |
| 为什么直接使用 Python SDK | [MCP 官方工具规范](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)和[官方 Python SDK 1.28.1 的工具分派](https://github.com/modelcontextprotocol/python-sdk/blob/v1.28.1/src/mcp/server/lowlevel/server.py#L498) | SDK 处理初始化、序列化、协议响应与进程流。项目专注于绑定、事务和失败原因。使用已有依赖，未新增后台服务 |

现有的 `reporelay-upstream mcp serve` 对应上游的通用工具服务。这里显式建立一个单工具服务，不复用整套文件和命令工具注册表，不监听 HTTP 端口，不修改任何客户配置。

## 4. 沿源码查一次请求

1. [命令行入口](../src/paicli/relay/cli.py#L223) 接收启动配置。[Binding.parse](../src/paicli/relay/handoff.py#L239) 只接受明确版本，拒绝通配符。预算限定为 256–6000 个字符。
2. [账本连接](../src/paicli/relay/store.py#L91) 用 SQLite URI 模式 `mode=ro` 并启用 `query_only`。该路径不进行建库和迁移。仅把工具标成 readOnlyHint 无法保证数据库不被写入。
3. [build_server](../src/paicli/relay/bridge.py#L52) 只列一个工具，声明不接收额外字段。实际处理也检查工具名和空对象。空对象约束独立验证，拒绝时不回显外来键名。
4. [resolve](../src/paicli/relay/handoff.py#L163) 在同一事务里先校验交接修订，再检查所有来源的头版本、期限和依据指纹。复用已存在的整组校验，不创建一份容易变旧的副本。
5. [封装正文](../src/paicli/relay/bridge.py#L27) 将整份工具文本序列化为单个 JSON 文本块，标记为 `untrusted-data`、`reference_only`。尖括号转义，避免伪造外层标签。超过预算就拒绝，不能把限制裁掉。该预算按 Python 字符计算，不包含最外层 JSON-RPC 封包，不能当作模型 Token 预算。

## 5. 收到错误时保留哪些信息？

| 工具返回 | 对应处理 |
|---|---|
| isError 为 false，status 为 ready | 返回指定交接的全部记录。只表示读取时可交付，不代表已授权执行或命令一定正确 |
| invalid_request | 检查工具名和请求参数，只允许空对象 |
| missing | 该范围没有指定交接或已撤销，回到本地确认 |
| handoff_changed | 交接本身已重新确认。先由操作人查看新交接，不能由模型修改启动参数 |
| version_changed、expired、deleted、source_changed、source_missing | 某项来源已变化或不可用。按本地 handoff 的详细原因逐条复核 |
| sources_invalid | 多种来源错误同时发生。旧客户端只收到概括原因 |
| budget | 整组或外层标记装不下。由人调预算或重新组织交接，不能绕过限制只取命令 |
| unavailable | 数据库或本地读取异常。检查目录、数据库是否已建立及访问权限。服务端不把内部异常和本机路径作为工具正文返回 |

这些业务拒绝的 `records` 均为空，协议或进程已断开时则可能根本没有结果。不要把两者混作一次成功。读取依据的同一事务确保本地数据库快照一致。已经发给客户端的内容无法由本服务撤回，客户端收到的数据也可能在下一刻过期。它不提供远程用户认证或完整防投毒保证。

[回归路径](../tests/test_relay_bridge.py#L49) 用临时账本和真实 SDK 子进程检查同一连接中状态变化、额外参数拒绝、旧绑定失效和新的 PaiCLI 客户端重连。它不调用语言模型，不能外推成模型表现或第三方客户端兼容率。
