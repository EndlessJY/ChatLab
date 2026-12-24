<div align="center">
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="./public/images/banner-light.png">
    <img src="./public/images/banner.png" alt="ChatLab+" title="ChatLab+" width="680" />
  </picture>

**本地优先的聊天记录深度分析与年度记忆画册桌面端**

基于 [ChatLab](https://github.com/ChatLab/ChatLab)（AGPL-3.0）二次开发增强 · 深度整合 macOS 微信 4.x 免手工导出直连、富媒体解码、多格式批量导出与端到端加密年度画册分享

[下载最新版本 (Releases)](../../releases) · [构建状态 (Actions)](../../actions) · [简体中文](./README.zh-CN.md)

</div>

---

## 核心增强特性（相比原版 ChatLab）

- **macOS 微信 4.x 免手工导出直连与增量同步（开箱即用）**
  - 应用包内已直接集成独立自包含的 `chatlab-wechat-engine` 引擎，**全新 Mac 安装即用，无需手动安装 Python / `uv` 或额外拉取外置仓库**。
  - 支持 LLDB 自动捕获本机微信 4.x 数据库口令与 macOS 钥匙串（Keychain）托管，SQLCipher 4 增量解密缓存，仅筛选私聊与群聊（自动过滤公众号/订阅号/系统杂项），一键增量同步入库。
- **完整富媒体解码与全文检索**
  - 原生解码微信 4.x `.dat` V2 高清原图、`wxgf` 动静图转码、GIF 原速播放、微信原版小表情、双方真实头像、SILK 语音解码与本地 Whisper 语音转写。
  - 内置独立 FTS5 全文检索引擎，支持按日期、发送人、消息类型组合秒查。
- **分步式多格式批量导出中心**
  - 选择单个或多个会话 → 选择时间范围（支持全部时间）与格式 → 批量导出 **HTML / Markdown / JSON / CSV / TXT / PDF / ChatLab JSONL**。
- **AI 深度精读与年度记忆画册（端到端加密分享）**
  - 完整打通 ChatLab 7 大统计 Tab 同源数据口径（总览 / 关系 / 旅程 / 类型 / 时间 / 话题 / 语言）与中文 `jieba` 分词词云。
  - 支持 AI 分段精读、桌面端可视化审阅与手写彩蛋编辑器、自定义人物昵称、7 套高定美学主题及自定义 Cloudflare Worker 端到端加密（AES-256-GCM，密钥仅留 URL `#k=` 片段，服务器零知识）分享画册。
- **可配置全局时区（默认 `Asia/Shanghai`）**
  - 彻底修复非东八区系统环境下热力图、24 小时活跃分布与日期切分错位的问题。
- **保留原版全部多平台能力**
  - 完整兼容 WhatsApp、LINE、QQ、Discord、Instagram、Telegram、iMessage、Google Chat 文件导入、SQL 引擎、多 Worker 分析与 AI Agent 工具链。

---

## 安装与快速开始（macOS Apple Silicon）

### 方式一：直接下载安装包（推荐）

1. 前往本仓库 [Releases](../../releases)（或 [Actions Artifacts](../../actions)）下载最新的 `ChatLab+-<version>-mac-arm64.dmg`。
2. 双击打开 DMG，将 `ChatLab+.app` 拖入「应用程序（`/Applications`）」（与应用商店或原版 `ChatLab.app` 独立并存，互不覆盖）。
3. 首次打开若 macOS 提示“无法验证开发者”，右键点击应用选择「打开」，或在终端执行一次去隔离属性：

```bash
xattr -dr com.apple.quarantine /Applications/ChatLab+.app
```

4. 打开 `ChatLab+` → 首页「微信导入」Tab → 点击「连接本机微信」按引导捕获或输入本机微信 4.x 密钥 → 勾选好友或群聊即可一键同步。

> **可选能力说明**：
> - 自动捕获密钥依赖 macOS 命令行工具（`xcode-select --install` 提供 `lldb`）；
> - `wxgf` 图片/动图转码依赖本机 `ffmpeg`（`brew install ffmpeg`）；
> - 本地语音转文字（V2T）可在 AI 设置中配置外部支持 `mlx-whisper` 的 Python 环境或 `whisper-cli`。

---

## 端到端加密分享 Worker 部署（可选）

画册端到端加密分享的 Cloudflare Worker 源码已内置在 [`apps/share-worker`](./apps/share-worker) 中，支持零成本私有化部署：

```bash
cd apps/share-worker
cp wrangler.jsonc.example wrangler.local.jsonc
# 1. 在 wrangler.local.jsonc 中填入你的 Cloudflare KV Namespace ID 与自定义域名
# 2. 写入管理 Token（仅用于上传/销毁密文）：
npx wrangler secret put ADMIN_TOKEN -c wrangler.local.jsonc
# 3. 压缩播放器并部署：
python3 minify_player.py && npx wrangler deploy -c wrangler.local.jsonc
```

部署完成后，在 `ChatLab+` 桌面端「年度记忆画册工作台 → E2EE 加密发布」填入你的 Worker 域名与管理 Token 即可使用。所有聊天数据均在本机压缩并使用 AES-256-GCM 加密，密钥仅存在于分享链接 `#k=` 片段中，服务端无法解密任何内容。

---

## 本地开发与打包

### 环境要求

- macOS Apple Silicon（arm64）
- Node.js `>= 24 < 25`
- pnpm `>= 11 < 12`
- Python `>= 3.12` 与 [`uv`](https://docs.astral.sh/uv/)（用于打包内置 `chatlab-wechat-engine`）
- Rust 工具链（用于编译 `@openchatlab/parser-native`）

### 常用命令

```bash
# 安装依赖
pnpm install

# 编译内置微信读取引擎（输出到 apps/desktop/native/wechat-engine）
pnpm --filter @openchatlab/desktop run ensure-wechat-engine

# 启动桌面端开发模式
pnpm run dev:desktop

# 全量类型检查与单元测试
pnpm run type-check:all
pnpm test

# 一键打包并安装到本地 /Applications/ChatLab+.app
pnpm --filter @openchatlab/desktop run install:mac
```

---

## 目录结构（新增与扩展模块）

- [`packages/wechat-engine`](./packages/wechat-engine)：内置 macOS 微信 4.x 解密与富媒体 Sidecar 引擎及 PyInstaller 自包含构建脚本。
- [`packages/node-runtime/src/wechat-bridge`](./packages/node-runtime/src/wechat-bridge)：Sidecar 生命周期管理、增量同步、媒体/头像解析、FTS5 检索、7 格式导出、同源年度画册构建与 E2EE 分享。
- [`packages/core/src/timezone.ts`](./packages/core/src/timezone.ts)：全局可配置时区 SQL 与日期换算工具。
- [`src/components/wechat`](./src/components/wechat)：微信直连同步页、富媒体渲染、FTS5 搜索面板、批量导出中心与年度画册工作台 UI。
- [`apps/share-worker`](./apps/share-worker)：零知识端到端加密年度记忆画册 Cloudflare Worker 播放器。
- [`.github/workflows/build-chatlab-plus.yml`](./.github/workflows/build-chatlab-plus.yml)：GitHub Actions macOS arm64 全自动编译、原生校验、签名与 DMG/ZIP 打包流水线。

---

## 开源协议与致谢

本项目基于 [ChatLab/ChatLab](https://github.com/ChatLab/ChatLab) 进行二次开发，遵循原项目 **GNU AGPL-3.0** 开源协议（详见 [`LICENSE`](./LICENSE)）。所有本地数据仅留在用户设备，严禁将本工具用于未授权访问他人聊天记录。
