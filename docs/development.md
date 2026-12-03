# 开发与调试

[仓库首页](../README.md) · [插件开发](plugin-development.md) · [平台驱动](../ws/channels/README.md) · [SDK 对照](sdk-parity.md) · [接口面板](../apps/wechat-panel/README.md)

本页包含仓库目录、测试、调用调试和 Python SDK 打包命令。插件侧的构建和模拟测试使用本仓库即可完成。

## 目录结构

```text
lw-plugins/
├── apps/
│   └── wechat-panel/       # Python 应用与操作指南
│       ├── static/         # 面板静态资源与 catalog.json
│       ├── tests/          # 目录生成、面板与宿主联调测试
│       └── tools/          # catalog.json 生成工具
├── docs/                   # 开发、微信业务、群事件和维护文档
└── ws/
    ├── channels/           # 外部平台驱动接入指南
    ├── go/                 # Go SDK、Echo 示例及共用协议测试数据
    ├── python/             # Python SDK、examples/ 和 tests/
    └── rust/               # Rust SDK、监听示例与测试
```

## 安装与本地开发

在仓库根目录执行：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e './ws/python[panel]'
```

SDK 当前版本为 2.4.1，要求 Python 3.9+、`websockets>=12,<16` 和宿主 WS 协议 v2。可编辑安装直接使用 `ws/python/lwplugin/` 下的源码。更新 SDK 后重启正在运行的插件进程。

只安装基础 SDK 可使用 `python -m pip install -e ./ws/python`。

## 运行测试

### Python SDK 与接口面板

```powershell
python -m unittest discover -s ws/python/tests -v
python -m unittest discover -s apps/wechat-panel/tests -v
```

SDK 测试覆盖连接生命周期、事件确认、业务调用和幂等。Go / Python 共用 `ws/go/testdata/sdk-contract.json`，扩展协议时同步更新实现和[协议对照](sdk-parity.md)。面板和目录生成器的测试使用本地模拟数据，维护流程见[面板指南](../apps/wechat-panel/README.md#目录更新与测试)。

### Go SDK

在仓库根目录执行以下命令。

```powershell
cd ws/go
go test -race ./...
go vet ./...
```

Echo 示例的运行步骤见 [Go SDK](../ws/go/README.md)。

### Rust SDK

在仓库根目录执行：

```powershell
cargo test --locked --manifest-path ws/rust/Cargo.toml --all-targets
```

测试使用本机模拟 WS 宿主。引用方式和监听示例见 [Rust SDK](../ws/rust/README.md)。

### 外部平台驱动

外部驱动的宿主端集成测试在 `lw-sdk` 中执行。接入流程和测试命令见 [外部平台驱动指南](../ws/channels/README.md)。

## 调试插件

1. 先运行 `python apps/wechat-panel/wechat_panel.py --demo`，确认 Python 依赖与面板可正常启动。
2. 连接实际宿主时，显式指定其 `plugin-endpoint.json`，并在宿主中允许插件 ID 接入。
3. 查看插件终端中的连接、订阅日志和 traceback；宿主日志可按插件 ID、请求 ID 或 `call_id` 检索。
4. 收不到消息时，检查在线账号、事件名称、过滤条件和宿主 prefilter。
5. 业务调用失败时检查 `status` / `error`。等待超时后查询原回执，保留幂等键。

模拟模式用于检验协议和调用流程，实际账号的可用方法、权限与业务结果由宿主和所连接服务决定。面板启动方式见[面板指南](../apps/wechat-panel/README.md)，事件和调用语义见 [Python SDK](../ws/python/README.md)。

## 构建安装包

```powershell
python -m pip wheel ./ws/python --no-deps --wheel-dir dist
```

生成的 wheel 包含 `lwplugin` 与 MIT 许可证，可在其他 Python 环境中安装。插件示例和面板静态资源在源码仓库中维护，运行面板请使用完整仓库。本项目尚未向 PyPI 发布，请从本仓库或自行构建的 wheel 安装。

## 插件能力与宿主内部封装

插件以宿主 `wechat.methods` 返回的命名方法为准，通过 Go/Python/Rust SDK 的 `Call/call` 提交。宿主校验契约后调用业务路由，不依赖管理页是否使用对应 Rust Client 包装。不能用“主程序没有直接调用”判断插件业务接口可以删除。

维护接口时同时核对宿主方法目录、参数契约、面板目录和插件示例。仅调整 Rust 内部包装不应改变插件方法名、权限或回执语义。新增接口后用本地模拟服务验证提交、查询与错误结果；未连接真实业务服务的测试不代表业务已实测。

## 贡献约定

- 使用中文提交说明，描述具体变更及目的。
- Python SDK 代码、独立示例和对应测试集中在本仓库维护。
- 新增插件时提供用途、运行条件、设置说明和最小验证步骤。
- 调整行为或 API 时同步文档，并执行受影响的测试。
- 文档使用一个一级标题、逐级小节、带语言的代码块及仓库内相对链接。
- 示例路径使用占位符。将端点文件、账号凭据、日志、数据库、本地备份及临时构建文件留在本地。
