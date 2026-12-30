# Agent 工作入口

官方 `agy acp` 通过 stdio 接入 AstrBot `agy_acp` Provider。宿主范围为 `>=4.29.4,<4.31`，Python 3.11+。以 [metadata.yaml](metadata.yaml) 和任务基线源码确定当前版本与契约。

当前文档基线为 v0.16.1，见[版本变更](CHANGELOG.md#01612026-12-29)。作为历史验收，v0.15.0 的候选代码在 AstrBot 4.30.0 Linux 容器内使用官方 CLI 1.5.29 验证了图片追问、会话重建和模型目录调度。详情见[长对话与会话诊断验收](docs/testing.md#v0150-长对话与会话诊断验收)。早期工具交接与跨平台证据见[宿主工具与额度回归](docs/testing.md#v0130-宿主工具与额度回归)和[兼容登记](docs/compatibility.md)。

## 必须保持的边界

- 只走官方 CLI，禁止反代、客户端伪造、号池和破限。保持每会话的 CLI 配置、数据和工作目录隔离。认证由官方 CLI 管理，文件桥只核验元数据和建立单文件链接。禁止读取、复制、记录 OAuth 内容，或在日志、报告、聊天中暴露授权材料、代理凭据、原始提示词或敏感工具数据。
- CLI 安装和更新由用户按 Google 官方文档操作。设置页提供文档链接，禁止内置下载并直接执行的安装命令。
- CLI 子进程按 `probe`、`login`、`session`、`quota` 的用途只放行所需的运行路径、用户/配置及临时目录、本地化、代理与 CA 等环境变量，禁止回退到全量继承 `os.environ`。认证代理 URL 可含凭据，禁止记录或打印。Windows 保留系统与用户配置目录，键名匹配忽略大小写，传入时统一大写。登录、会话和额度查询另保留 macOS 的 `__CF_USER_TEXT_ENCODING` 或 Linux 的桌面认证定位变量（XDG runtime 目录、D-Bus 地址与图形会话定位），版本与帮助探测不显式传入这些变量。清单以 [process.py](agy_provider/process.py) 的 `build_child_env()` 为准。
- 内置工具默认拒绝。普通模式（`ToolBroker`）与上游 v0.16.1 一致，仅按[登记策略](docs/api.md#工具策略)开放受限 `read_file` 和实验性 `search_web`，保持 Linux 版本、私有工作区顶层文本与搜索事后中止约束；终端、写入和浏览器默认拒绝，仅在实验性完整 Agent 模式下对核验通过的管理员会话放行。两种模式均只给活跃 prompt 中已观察且匹配的调用唯一有效的 `allow_once`，禁止 `allow_always`、跨会话、过期、终态后、重复和未观察的请求。MCP 仍经宿主审批，执行校验原始 schema，模型适配不得收窄它。
- 完整 Agent 实验开关 `experimental_native_agent` 默认关闭，开启后是与普通策略互斥的独立模式。须同时满足：`experimental_native_agent` 与 `enable_tools` 均为真、实例与请求 `agy_tools_mode` 均不为 `chat`（请求级只能收窄不能扩大）、`tool_choice != "none"`、可选 `admin_builtin_sessions` 精确三段非空 UMO 匹配（空列表不限会话含群聊，禁空白/重复/`*`）、活跃原生 runner 核验真实管理员消息（`_replay_scope["active"] is True`、`event.is_admin() is True`、`permissions.is_admin` / `_api_key_allow_admin_role` 允许、`unified_msg_origin == session_id`、`event_kind == "message"`，忽略 kwargs `is_admin=True`，排除后台唤醒和直接调用 Provider）。未命中时保持 fail-closed 沿用普通策略，并记录 `reason=`（`invalid_umo` / `outside_admin_builtin_sessions` / `sender_not_verified`）。命中后由独立 `NativeAgentBroker` 全量放行 CLI 原生工具，不限于 `BUILTIN_SPECS` 的 29 个已登记工具（未登记新工具按 `pre_permission` 处理，仅 `BUILTIN_SPECS` 标记 `post_observation` 的工具可免事前审批）；宿主 MCP 仍须核对当轮 `ToolSnapshot`、参数摘要并经宿主审批，宿主与原生工具 ID 混用仍抛 `TOOL_PROTOCOL`（`no_retry`/`no_fallback`）。拒绝账本 `native_denied_ids` 跨轮保留且不可翻案（含乱序先到的权限请求）；原生工具帧序、参数变更、提前输出/完成、拒绝后推进、重复授权/拒绝、未知更新、终态后迟到通知及异常名称/ID 均宽松容错、只记脱敏审计警告而不中止整轮正文（结算按 `(tool, rule)` 去重排序输出 `AGY 原生工具审计 tool=<名> rule=<规则>`，实际拒绝保留 `AGY 原生工具拒绝 tool=<名> rule=<规则>`，固定白名单外记为 `unregistered`）。`authorize_permission` 在调用已观测、`decision is None`、未终态、请求 `status` 为 `pending`/`in_progress` 且双方名称一致或一方缺失时通过，`transport.py` 仍只选唯一有效 `allow_once`；`record_permission_grant` 以权限帧 `rawInput`（优先）/`args` 冻结最终参数摘要并计一次使用。与宿主 MCP 共享 `tool_max_calls`，放宽后更依赖 CLI 自身执行边界，参数执行一致性与未请求权限的子代理动作可能只能事后审计不能阻止；原生工具推进后失败须锁定 `no_retry`/`no_fallback`。切换开关加载值、模式或管理员须重建并更换临时目录，绝不写入/恢复 `experimental_session_resume` 检查点且发包前严格撤销旧绑定。继续使用默认 Agent 与 `workspace/AGENTS.md`，禁止改为 custom `--agent`（避免 4 倍计费）。CLI 具系统权限，群聊历史可能含注入，建议仅在可信管理员会话与隔离环境中使用。
- 仅实验模式下，事前审批工具超出 `tool_max_calls` 时不再授权本次及本轮后续原生权限请求并记入拒绝账本，不重复占用执行预算，让模型在同轮解释；空正文结束且存在待说明的拒绝/超限时交付本地说明（`TOOL_BUDGET` / `TOOL_PERMISSION`，区分是否可能已执行，无拒绝则返回 `None` 沿用原 `EMPTY` 逻辑）。`MAX_SESSION_CALLS` 账本满后新调用不登记不授权、已登记调用继续推进，空正文返回 `TOOL_BUDGET`。事后观测超限须取消当前 prompt，保留已有正文并提示请求可能已发出。本地说明均交付正常 assistant 终态，禁止 retry/fallback。除宿主与原生工具 ID 混用（`TOOL_PROTOCOL`）及事后观测超限外，原生工具帧序、参数、拒绝后推进及 ID 重放仅记审计告警，不中止整轮。
- WebUI 工具策略由 `onboarding.py::policy()` / `save_policy()` 实时读取 `current_settings()`（禁止读取过期实例快照），区分 `enable_tools` / `experimental_native_agent` 的已保存值与已加载值并联动 `reload_required`。设置页「完整 AGY Agent 模式」卡片保持精简（仅「实验性功能」与开关），已加载开启或编辑该开关时锁定普通策略控件，普通列表只展示分组、工具名与开关。
- 宿主 MCP 同时支持直调 `mcp_astrbot_<wire_name>` 和懒加载 `call_mcp_tool`。直调通知可用已登记的裸 wire 名，权限请求仍须显式标识 MCP。两种调用都须核对当前工具清单、已观察的调用和参数。同轮收窄后拒绝已移除的工具。CLI 转发的空参数只在 MCP 执行入口按空对象校验。`eager_mcp_tools` 仅影响工具声明的提前加载标记。见[MCP 权限与 schema](docs/architecture.md#mcp-的两层权限与两份-schema)。
- 已输出正文、内置工具已记为使用、交接工具或进入工具结果续轮后失败，必须保留 `no_retry` 和 `no_fallback`。仅思考/进度、未交接且未执行工具的失败才可保留显式 fallback 资格，不得仅凭无正文推断无副作用。校验通过后把已完成的结果用于[一次无工具生成](docs/architecture.md#无工具收尾与超时恢复)，允许总结，禁止重复执行工具或自动重放原请求。
- 只定点处理已知失实宿主能力声明与 Safe Mode 规则。保留其余人格和历史，禁止通用净化重试。监控只暴露脱敏统计，只读接口不触发生成。监控与验收中缺失 usage、退出码及未观测计数均填未知，不得填成 0 或成功。
- 插件运行日志统一使用 `from astrbot.api import logger`。独立预检与 MCP relay 须能在 AstrBot 宿主外启动。改动日志或入口导入时，运行[日志与分发定向检查](docs/testing.md#定向回归)。
- 保持[三层单向架构边界](docs/architecture.md#核心模块分层与依赖边界)：纯逻辑叶模块（`tool_schema`、`tool_snapshot`、`session_policy`、`session_resume`、`messages`、`schema_formats`、`schema_regex`、`errors`、`notices`、`telemetry`、`config`、`builtin_tools`、`context_usage`）零 `astrbot` 与运行时依赖；核心运行时层（`tools`、`native_agent`、`transport`、`tool_turn`、`turn_runner`、`sessions`）不反向依赖宿主适配或 WebUI 模块（`astrbot` 依赖仅限 `logger`）；工具权限与观察账本归 `ToolBroker` 或 `NativeAgentBroker`，共享实例注册表与同步监控投影归 `host_registry.py`，`LLMResponse` 构造与宿主防重放守卫收敛于 `provider.py`。修改模块导入或权限状态归属后运行[架构边界定向检查](docs/testing.md#定向回归)。
- 实验性 `experimental_session_resume` 默认关闭；`session_resume` 只管理持久绑定、锁/租约及认证代次，`Runtime` / `Session` 持有活跃状态与待保存检查点。仅干净交付且正常回收/停机才可保存；发包前严格撤销旧绑定，失败拒绝发送；撤销水位禁止旧检查点覆写新轮。恢复必须按当前绑定与策略复核并新建工具桥，禁止反序列化旧授权账本。CLI 轨迹可能持久化私人对话/工具数据，不能沿用监控库的无正文保证。维护者改动时运行 [恢复边界测试](tests/test_session_resume.py)，完整契约见[架构](docs/architecture.md#实验性跨重启恢复)。
- 修改宿主兼容层须核对声明版本的真实 runner 行为，不能只依赖异常属性；4.30 流式终态早关只在最终交付点推进，不得将工具交接或中途关闭当作干净终态。

## 开发与交付

- 开工前确认基线和 `git status --short --branch`，保护已有改动。任务只改相关模块，文档专项仅改文档。若安排多 Agent 并行，使用独立分支或 worktree，并明确文件归属、接口依赖和集成顺序。
- 使用[测试与交付规范](docs/testing.md)，分别记录离线、CI、真实 CLI、宿主和生产证据。维护者补做实机后同步验收摘要。文档专项做一致性与链接检查即可。

## 发版

- 维护者确认验收后，同步 `metadata.yaml`、`agy_provider/_version.py` 和 `CHANGELOG.md` 的版本，提交并推送到 `main`。等目标提交的 CI 全绿，再给该提交打 `vX.Y.Z` tag 并单独推送。
- [发布工作流](.github/workflows/release.yml) 在 tag 上复用完整测试矩阵，校验版本与变更记录，打包并发布 GitHub Release。`vX.Y.Z-beta.1`、`vX.Y.Z-rc.1` 等作为预发布，只有正式版设为 Latest。
- 禁止覆盖已有 Release，禁止删除、移动、重打或强推历史 tag。操作步骤、失败处理和市场兼容性见[发版流程](docs/release.md)。

## 按任务阅读

| 要做什么 | 首读 |
| --- | --- |
| 安装、配置、用户操作 | [README](README.md) |
| 会话、工具桥、认证、存储 | [架构](docs/architecture.md) |
| 模块分层、依赖方向与状态所有权 | [架构边界](docs/architecture.md#核心模块分层与依赖边界) |
| 模型管理、工具权限、额度、用量 API | [接口](docs/api.md) |
| WebUI 入口与前端模块 | [设置页前端模块](docs/architecture.md#设置页前端模块) |
| 单会话诊断与受控重建 | [管理接口](docs/api.md#当前会话与受控重建)、[退役机制](docs/architecture.md#单会话受控退役) |
| 从症状或错误码定位源码、测试和操作 | [排障索引](docs/troubleshooting.md#故障定位索引) |
| 找测试命令或验收口径 | [测试与交付](docs/testing.md) |
| 调整宿主兼容补丁 | [兼容登记](docs/compatibility.md) |
| 查关闭项、验收证据或旧方案 | [计划状态](docs/plan-status.md) |
