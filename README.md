# LW Plugins

LW Tools 的 WebSocket 插件仓库，提供 Go、Python、Rust 插件 SDK 与示例。

## 从这里开始

| 你想做什么 | 入口 |
| --- | --- |
| 编写业务插件 | [开发入门](docs/plugin-development.md) · [Go SDK](ws/go/README.md) · [Python SDK](ws/python/README.md) · [Rust SDK](ws/rust/README.md) |
| 验证 WebSocket 连接和消息回复 | [运行 Python 示例](#运行-python-示例) |
| 调用微信业务接口 | [微信业务调用](docs/wechat-business.md) |
| 运行测试 | [开发与调试](docs/development.md) |

## 项目目录

| 目录 | 内容 |
| --- | --- |
| `ws/` | Go、Python、Rust 插件 SDK 与示例 |
| `docs/` | 跨语言的插件开发、协议对照和仓库维护指南 |

## 运行 Python 示例

以下命令使用 PowerShell，需要 Python 3.9+ 和 Git。Linux / macOS 使用 `source .venv/bin/activate` 激活虚拟环境，其余步骤相同。

```powershell
git clone https://github.com/AnxiangLemon/lw-plugins.git
cd lw-plugins
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ./ws/python
```

### 连接宿主

1. 在支持 WS 协议 v2 的 LW Tools 中打开「插件 → WS 插件」，开启服务。
2. 找到宿主生成的 `config/plugin-endpoint.json`。
3. 指定该文件并启动 Echo。

   ```powershell
   $env:LW_PLUGIN_ENDPOINT_FILE = 'C:\path\to\host-data\config\plugin-endpoint.json'
   python ws/python/examples/echo.py
   ```

4. 在宿主中确认 `demo.echo` 在线。若已停用，先开启允许接入。用另一个账号向宿主在线账号发送文本，确认收到 Echo 回复。

其他入口、环境变量和调用示例见 [Python SDK](ws/python/README.md#可运行示例)。事件、过滤和回执约定见 [插件开发入门](docs/plugin-development.md#事件与发送平台)。

## 常见问题

| 现象 | 检查项 |
| --- | --- |
| `No module named 'lwplugin'` | 在当前虚拟环境中执行 `python -m pip install -e ./ws/python` |
| WS 无法接入 | 服务是否开启、连接文件路径、令牌、协议版本、插件接入权限 |
| 收不到消息 | 账号在线状态、事件订阅、过滤条件、是否被 prefilter 拦截 |
| 接口返回失败或等待超时 | 保存 `call_id`、幂等键和 `error`，查询原调用结果 |

宿主日志在其数据目录的 `logs/` 下；Python traceback 在运行终端中。排障时结合 `plugin_id`、`request_id`、`stage` 和 `hint` 查看具体原因。

## 许可证

本仓库采用 [MIT License](LICENSE)。
