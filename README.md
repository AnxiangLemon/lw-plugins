# LW Plugins

LW Tools 的 WebSocket 插件仓库，提供 Go、Python、Rust 插件 SDK、示例和微信接口面板。

## 从这里开始

| 你想做什么 | 入口 |
| --- | --- |
| 编写业务插件 | [开发入门](docs/plugin-development.md) · [Go SDK](ws/go/README.md) · [Python SDK](ws/python/README.md) · [Rust SDK](ws/rust/README.md) |
| 接入外部平台 | [LW Channels 驱动开发指南](https://github.com/AnxiangLemon/lw-channels/blob/main/docs/driver-development.md) |
| 验证 WebSocket 连接和消息回复 | [运行 Python 示例](#运行-python-示例) |
| 调试微信接口 | [微信接口面板](apps/wechat-panel/README.md) · [微信业务调用](docs/wechat-business.md) |
| 运行测试或维护面板接口目录 | [开发与调试](docs/development.md) · [更新接口目录](apps/wechat-panel/README.md#目录更新与测试) |

## 项目目录

| 目录 | 内容 |
| --- | --- |
| `apps/wechat-panel/` | 微信接口面板及其测试、静态资源和维护脚本 |
| `ws/` | Go、Python、Rust 插件 SDK 与示例 |
| `docs/` | 跨语言的插件开发、协议对照和仓库维护指南 |

## WebSocket 接入角色

| 角色 | 职责 | LW Tools 入口 |
| --- | --- | --- |
| 业务插件 `plugin` | 订阅宿主事件、回复消息、调用已接入的平台能力。Bot Hub 和微信接口面板属于这一类 | 插件 → WS 插件 |
| 外部平台驱动 `channel` | 连接上游平台，向宿主登记账号、上报消息并执行发送请求 | 插件 → 平台驱动 |

两类程序都以独立进程运行，共用宿主的 WebSocket 服务、令牌和 `config/plugin-endpoint.json`，连接后按 `hello.role` 进入各自的会话。微信、Telegram 的内置适配器由宿主加载。外部驱动接入后，已有业务插件可以通过通用消息事件和发送接口与该平台交互。

## 快速体验微信接口面板

以下命令使用 PowerShell，需要 Python 3.9+ 和 Git。

```powershell
git clone https://github.com/AnxiangLemon/lw-plugins.git
cd lw-plugins
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e './ws/python[panel]'
python apps/wechat-panel/wechat_panel.py --demo
```

打开 <http://127.0.0.1:8765> 即可查看模拟消息、填写接口参数并检查调用结果，不需要运行实际宿主。按 `Ctrl+C` 停止。Linux / macOS 使用 `source .venv/bin/activate` 激活虚拟环境，其余步骤相同。

## 运行 Python 示例

在本仓库根目录执行。已按[快速体验](#快速体验微信接口面板)安装 SDK 时，可以直接[连接宿主](#连接宿主)。只运行 Echo 等示例时，安装基础 SDK 即可。

```powershell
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
