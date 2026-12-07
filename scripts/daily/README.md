# macOS 日常续接连接器

这个 MCP 连接器可在 Claude、Codex 和 DSH 之间查找项目、续接对话并查看回执。执行操作前，macOS 确认框会显示请求内容和目标。

在仓库根目录用 Python 3.10 或更高版本安装当前分支：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
```

在桌面客户端的 MCP 设置中添加下面的标准输入输出（stdio）服务，将示例中的仓库和项目路径换成实际的绝对路径。每个 `--project` 对应一个已存在的授权目录，可重复指定。需要让连接器创建项目时，用 `--project-root` 指定允许创建项目的父目录。

```json
{
  "mcpServers": {
    "autoswarm-handoff": {
      "command": "/path/to/AutoSwarm/.venv/bin/python",
      "args": [
        "/path/to/AutoSwarm/scripts/daily/daily_handoff.py",
        "--project",
        "/path/to/project"
      ]
    }
  }
}
```

## 查看续接进度

在发送任务的对话里说「查一下刚才那次续接，告诉我在哪条对话运行、现在到哪一步了」。连接器会用 `handoff_status` 查询原回执。`destination` 和 `title` 标明执行位置与标题。`pending` 表示正在准备发送，`submitted` 表示 Codex 已接下这一轮，`needs_approval` 表示需要用户处理，`completed` 和 `failed` 是本轮的最终结果。

ChatGPT 的项目侧栏可按最近更新排序。附属对话从父对话下打开，独立分支按自己的标题查找。

在 Codex `0.174.0-alpha.17` 上，用两条测试对话比较了两种连接方式。两次都是较早的对话接到任务后，在重新读取的最近活动列表里排到了第一位。

| 连接方式 | 观察端在运行期间能看到什么 |
| --- | --- |
| 发送端和观察端各用独立的 Codex 服务，共用对话目录（日常连接器当前方式） | 查询能读到新的顺序。观察端读到 `notLoaded`，没有收到运行状态通知。 |
| 两个客户端连接同一个 Codex 服务 | 观察端收到 `active`，任务结束时又收到 `idle`。 |

以上验证的是原生协议。桌面侧栏的刷新由 App 控制，共享服务还需要桌面提供可连接的入口。

## 测试

从仓库根目录运行模拟确认框测试：

```sh
.venv/bin/python scripts/daily/test_daily_consent.py
```
