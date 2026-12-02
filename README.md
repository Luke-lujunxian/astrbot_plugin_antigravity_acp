<div align="center">
  <img src="logo.png" width="128" alt="AstrBot Antigravity ACP" />

  <h1>AstrBot Antigravity ACP</h1>

  <p>
    <strong>免反代 · 免 API Key · 官方直连</strong><br />
    经由 Google 官方 <code>agy</code> CLI 的原生 ACP（Agent Client Protocol）协议，把 Antigravity / Gemini 接成 AstrBot 原生 Provider。<br />
    支持深度思考、多模态识图与工具调用，自带 429 归因与宿主兼容加固。
  </p>

  <p>
    <a href="CHANGELOG.md#01002026-12-02"><img src="https://img.shields.io/badge/Version-v0.10.0-3c96ca?style=flat-square" alt="Version v0.10.0" /></a>
    <img src="https://img.shields.io/badge/AstrBot-%3E%3D4.29.4%2C%3C4.31-f59e0b?style=flat-square" alt="AstrBot >=4.29.4,<4.31" />
    <img src="https://img.shields.io/badge/Python-3.11%2B-3b82f6?style=flat-square" alt="Python 3.11+" />
    <img src="https://img.shields.io/badge/Platform-Linux%20%7C%20macOS%20%7C%20Windows%20%7C%20Docker-64748b?style=flat-square" alt="Platform" />
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-16a34a?style=flat-square" alt="MIT License" /></a>
  </p>

  <p>
    <a href="#why-acp">为什么用 ACP</a> ·
    <a href="#features">核心特性</a> ·
    <a href="#quick-start">三步上手</a> ·
    <a href="#commands">管理员指令</a> ·
    <a href="#faq">常见问题</a> ·
    <a href="CHANGELOG.md">更新日志</a>
  </p>
</div>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/demo-dark.webp" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/demo-light.webp" />
    <img src="docs/assets/demo-light.webp" width="100%" alt="Antigravity ACP WebUI 动态演示：实时运行监控、单会话受控重建、账号额度与每日热力图、模型原位编辑、工具权限熔断" />
  </picture>
</p>

---

<a id="why-acp"></a>
## 为什么走官方 CLI + ACP，而不做反代？

折腾过反代、抓包提取 OAuth Token 或野生号池的朋友都懂：**账号风控是玄学，哪天睡醒号就没了**。本插件只调用本机官方 `agy` 客户端，走标准 stdio 管道与 ACP 协议通信——零中转、凭据全留官方客户端保管，并对本机高危内置工具默认熔断；**但请注意，走官方 ACP 接入 AstrBot 仍可能触发上游风控，并不等于零封号风险。**

```mermaid
flowchart LR
    U["用户 / QQ / WebChat"] --> H["AstrBot 宿主"]
    H <--> P["Antigravity ACP 插件（会话池 · 防重放 · 权限闸口）"]
    P <-->|"stdio · ACP"| CLI["官方 agy CLI（凭证自持）"]
    CLI <--> G["Google Antigravity"]
    P -.->|"宿主管控审批"| MCP["AstrBot MCP 技能"]
    CLI -.-x|"默认锁定拒绝"| X["终端 / 写文件 / 浏览器"]
```

| ✅ 支持的功能 (Do) | ❌ 坚决不做的事 (Don't) |
| :--- | :--- |
| 调用本机官方 `agy` 客户端，走标准 stdio / ACP 通信 | **不做号池切换与多号轮询**（单实例仅绑定当前登录账号） |
| 桥接 AstrBot 对话上下文、多模态图片与 MCP 技能工具 | **不做提示词破限与客户端伪造**（不改 IDE 指纹，仅定点兼容） |
| 提供零构建原生 WebUI 向导、监控、额度与受控管理 | **不提取、复制或存储 OAuth Token**（登录凭证留存官方运行时） |
| 独立会话隔离沙箱、进程树清理与交付后防重放保护 | **不开放未受控的本机终端、文件写入或浏览器操作** |

> [!WARNING]
> **账号风控与封号风险提示**
> - **官方 ACP ≠ 绝对安全**：[Google 附加服务条款](https://antigravity.google/terms) 与 [官方 FAQ](https://antigravity.google/docs/faq/) 允许经受支持的接口（含第三方 ACP 界面与 headless）运行未修改的官方 Antigravity，凭据须留在官方运行时内，条款禁止绕过限制、将其改作外部推理代理及共享 / 池化 / 转售个人权益。把个人客户端接入 AstrBot / 聊天平台并非典型 IDE 使用场景，**仍存在触发限流、权益收回甚至封号（含连带 Google 账号）的风险**。
> - **使用建议**：**强烈建议仅单人低频自用，避免用于多人公开群聊共享或高频并发，并尽量使用非主力（小号）Google 账号**；相关账号风险由使用者自行承担。账号限制与封号情况反馈可参考或补充至 [Issue #62](https://github.com/sl251/astrbot_plugin_antigravity_acp/issues/62)。

---

<a id="features"></a>
## ✨ 核心特性

- **官方通道直连 & 完整能力**：原生 stdio 直连 `agy acp`，支持思考强度调节（`default` / `low` / `medium` / `high`）、多模态识图（Vision）与 MCP 工具调用；纯聊天走官方默认 Agent，保持常规额度倍率。
- **零构建原生 WebUI 仪表盘**：对齐 AstrBot 4.x 设计风格、部署无需 Node.js；内置实时监控（会话池、复用率、缓存占比、Token 构成与耗时分布）、单会话脱敏诊断与受控重建（0 消耗且不删聊天历史）、官方额度窗口、30/90/365 天本地用量热力图、模型原位编辑与一键复制脱敏诊断报告。
- **默认零信任权限隔离**：内置工具默认全部拒绝，外部工具经 MCP 交由 AstrBot 宿主审批；开启总闸后仅在 Linux CLI `1.5.17` / `1.5.18` 支持按需单次授权读取隔离工作区顶层 `.txt`（或独立开启实验性 `search_web`），终端、写文件与浏览器永久锁定拒绝。
- **防雪崩与宿主兼容加固**：支持 `AstrBot >=4.29.4, <4.31`（含 4.30.0 生产实机验收），具备 429 熔断与候选归因、交付正文/工具后防重放拦截、超时迟到工具结果无工具收尾、上下文防误压缩与斜杠命令防劫持。

---

<a id="quick-start"></a>
## 🚀 三步快速上手

### 1. 安装官方 `agy` 客户端

在运行 AstrBot 的机器上以**同一个系统用户**安装 Google 官方命令行工具 `agy`（参考 [Google 官方文档](https://antigravity.google/docs/getting-started)），安装后在终端确认：

```bash
agy --version
agy acp --help
```

> 插件不会自动下载或更新 CLI；升级 CLI 后在面板点击「重新检测」或发送 `/agy doctor` 即可无消耗复检。Windows 需使用原生 `agy.exe`，不支持 `.cmd` / `.bat` 包装脚本。

### 2. 安装本插件

在 AstrBot WebUI 插件管理页上传 [最新 Release 纯净包](https://github.com/sl251/astrbot_plugin_antigravity_acp/releases/latest) 或 [主分支 ZIP](https://github.com/sl251/astrbot_plugin_antigravity_acp/archive/refs/heads/main.zip)（已自动剔除测试与文档资产），或在 AstrBot 目录下克隆：

```bash
git clone --branch main https://github.com/sl251/astrbot_plugin_antigravity_acp.git data/plugins/astrbot_plugin_antigravity_acp
```

安装完成后重载或重启插件。

### 3. 在 WebUI 完成登录与选模

打开 **AstrBot WebUI → 插件 → Antigravity ACP → 首次设置**（或由管理员私聊发送 `/agy setup`）：

1. **环境检测**：自动探测本机 `agy` 路径、版本与 ACP 握手能力（零额度消耗）。
2. **官方登录**：点击「开始官方登录」并在浏览器完成授权；手动回填时仅粘贴单行授权码（切勿发到公开群聊）。
3. **添加模型**：从账号实际可用目录挑选模型、思考档位与模式（纯聊天建议选 `chat` 避免工具 schema 占上下文），保存并设为全局默认即可开始对话。

#### 装完必看：3 项高频配置

| 场景 | 配置位置 | 说明 |
| :--- | :--- | :--- |
| **国内网络代理** | 插件 `proxy_mode=custom` + `proxy_url` | 仅注入给 `agy` 子进程（如 `http://127.0.0.1:7890`），不影响其他国内模型；Docker 内请填宿主机内网 IP 或 `host.docker.internal`。 |
| **开启工具 / 识图** | 插件 `enable_tools` / `enable_images`<br />+ 宿主模型勾选 `tool_use` / `image` | **双重安全门禁，两处均需开启**并重载；可按实例通过 `agy_tools_mode`（`chat` / `tools` / `inherit`）分流。 |
| **本地附图授权目录** | 插件 `media_roots` | 使用自动附图插件或工具回看本地图时，将宿主落盘目录（Docker 默认 `/AstrBot/data/temp`）加入后重载。 |

---

<a id="commands"></a>
## 💬 管理员聊天指令

需 AstrBot 管理员身份，且插件在当前会话配置中已勾选启用：

| 指令 | 说明 |
| :--- | :--- |
| `/agy setup` · `/agy models` | 获取面板入口与已配置模型实例清单 |
| `/agy use <provider_id>` | 切换当前会话使用的 ACP 模型实例 |
| `/agy doctor` · `/agy status` | 无损环境/握手自检（0 消耗）与加载状态 |
| `/agy cost` | 近 24 小时缓存复用、Token 与会话池摘要（跨重载保留） |
| `/agy quota [refresh]` | 查询官方 CLI 账号额度（加 `refresh` 跳过 60s 缓存与冷却） |
| `/agy usage [30\|90\|365]` | 本地每日用量统计与最近 28 天文本热力图 |
| `/agy help` | 列出全部可用指令 |

---

<a id="faq"></a>
## 🛟 常见问题与排障

- **使用本插件会封号吗？触发 429 等于被封了吗？**<br />
  **存在封号风险，建议用小号自用。** 虽然本插件只调用官方 `agy acp`，但接入聊天机器人并非官方典型 IDE 场景，高频调用或多人群聊共享仍可能触发上游风控导致限流、收回权益甚至封号；账号限制记录与反馈见 [Issue #62](https://github.com/sl251/astrbot_plugin_antigravity_acp/issues/62)。出现 `429` 通常是额度耗尽或规则/频率限流，不等同于封号，可对照下方排查；若遇到明确的账号禁用或违规提示请立即停用。
- **哪些操作不耗额度？**<br />
  面板内的「环境检测」「官方登录」「刷新目录」「`/agy doctor`」及「单会话受控重建」均**不发起模型生成、零消耗**；但 AstrBot 原生提供商列表里的「连通测试」会发一条真实问候消息并消耗少量额度。
- **账号额度数据从哪来？**<br />
  进入监控页时按需刷新（60 秒缓存），剩余额度取自官方 CLI 的 `/usage`；目前 ACP 尚无原生额度接口，该方式在第三方客户端中的支持情况仍待官方确认。
- **触发 429 限流怎么排查？**<br />
  插件已自动过滤 AstrBot 4.29.4 / 4.30 已知失实本地能力声明，并对 Safe Mode 第 4 条规则做等义改写以消除已知伪 429。若开启「使用电脑能力 → 本机环境」后仍频繁 429，可暂切回「不允许任何环境」作临时对照排查（非通用修复）。

<details>
<summary><strong>展开更多具体报错排障（图片目录 / 工具超时 / 历史重写 / 工具看图 / 斜杠劫持 / QQ 私聊指令）</strong></summary>

- **带图消息报 `IMAGE_PATH 图片不在已授权媒体目录内`**：宿主落盘图片默认在 `data/temp`（Docker 为 `/AstrBot/data/temp`），加入 `media_roots` 后重载插件即可；QQ 直传 HTTP 图片不受此限（[#50](https://github.com/sl251/astrbot_plugin_antigravity_acp/issues/50)）。
- **工具耗时久后报 `TOOL_STALE` / `TOOL_TIMEOUT`**：确认版本 ≥ `v0.8.6`。满足同运行与历史前缀校验的迟到结果将重建一次无工具总结，禁止重复执行工具。详见[宿主工具执行超时后的回填](docs/troubleshooting.md#宿主工具执行超时后的回填)。
- **同一会话连续出现 `history_rewrite`**：确认版本 ≥ `v0.8.2` 并检查续聊轮是否 `reused=true`；真实历史编辑仍会触发重建。详见[会话复用与历史重写](docs/troubleshooting.md#会话复用与历史重写)。
- **工具回看图片后回复与图片无关（`TOOL_HISTORY`）**：升级至 `v0.9.0+`，已支持 `assistant / tool / user(图片)` 三段续轮校验与 MCP 图片回传。
- **回复被 `/learn`、`/plan` 等指令块劫持或死循环**：升级至 `v0.9.3+`，已对历史 JSON 包装体转义 `/` 并隔离纯文本命中的注册命令（已知边界见 [`CHANGELOG 0.9.3`](CHANGELOG.md#0932026-11-30)）。
- **QQ 私聊发送 `/agy cost` 被当成普通聊天**：请在该会话实际使用的 AstrBot 配置「可用插件」中勾选 `astrbot_plugin_antigravity_acp` 并保存后再试。

</details>

> 💡 **遇到疑难报错或想参与二开？**<br />
> 在 WebUI「环境与认证 → 高级诊断」点击**复制脱敏诊断报告**（已自动清洗凭据与路径），随 [Bug 模板](.github/ISSUE_TEMPLATE/bug_report.yml) 提交；或者直接把本仓库与诊断报告丢给你的 AI 助手并让它先读 [`AGENTS.md`](AGENTS.md)，它就能按排障索引定位问题，然后烧你的 token 帮我修插件（目移）。

---

## 📚 相关文档与协议

- **开发者与排障文档**：[`AGENTS.md`](AGENTS.md) · [`更新日志 (v0.10.0)`](CHANGELOG.md#01002026-12-02) · [`架构说明`](docs/architecture.md) · [`WebUI 接口`](docs/api.md) · [`排障索引`](docs/troubleshooting.md#故障定位索引) · [`兼容登记`](docs/compatibility.md)
- **灵感来源**：感谢 L 站大佬的 `dsh-antigravity-acp` 插件提供的思路。
- **开源协议**：MIT License，详见 [`LICENSE`](LICENSE) 与 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。
- **免责声明**：本插件仅作为本地官方 `agy` 客户端与 AstrBot 之间的协议适配器，与 Google 官方无关。请遵守 Google Antigravity 官方服务条款使用；因使用本插件或接入聊天平台触发上游风控导致的限流、权益取消或账号封禁等一切风险与后果，均由使用者自行承担。
