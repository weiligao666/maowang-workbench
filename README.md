# 👑 魔王工作台 (Maowang Workbench — 开源纯净桌面版)

完全原创、零第三方商业壳、前后端分离的本地 **AI 长视频创作与多媒体工作流桌面工作台**。

基于纯净开源 **Electron** 桌面壳，统一托管并切换两大自研本地引擎：
1. **🎨 AI 创作画布 (`studio-backend`)**：无限节点 DAG 长视频创作画布、多模态对话 Agent、Gemini / OpenAI 兼容 API（如通义千问 / DeepSeek / OneAPI）配置、Edge-TTS 旁白配音、智能 BGM 混音与本地素材库。
2. **🎬 视频寻源与去水印工作台 (`media-engine`)**：B 站扫码/Cookie 登录与高清下载切片、Excel 批量视频寻源体检工作流、以及基于光流时域修复 + LaMa 语义补全的视频去水印与自动 QA 质检预览。

---

## ✨ 架构与特性

- **100% 纯净开源 Electron 桌面壳**：`contextIsolation: true`、`nodeIntegration: false`，内置双引擎自动拉起、空闲端口自动分配（默认 `8765` / `8848`，冲突自动漂移）、`NO_PROXY` 本地回环防代理穿透、实时后端日志抽屉、退出时自动清理子进程树。
- **双模式运行**：
  - **桌面端模式**：`npm start` 以 Electron 独立窗口运行；
  - **轻量网页模式**：Windows 直接双击 `start-web.cmd`，免装 Electron 直接在浏览器打开双工作台。
- **隐私与密钥安全**：所有 API 密钥、Cookie、下载素材与运行数据均保留在本地目录（`.gitignore` 已默认全部隔离），绝不上传到任何第三方中转服务器。

---

## 🚀 快速开始

### 1. 环境要求
- **Python 3.10+**（建议 3.11 / 3.12）
- **FFmpeg / FFprobe**（加入系统 `PATH`，或在 `.env` 中指定路径）
- **Node.js 18+**（仅桌面端 Electron 运行/打包或 `media_engine.mjs` 需要）

### 2. 安装 Python 依赖
```bash
pip install -r requirements.txt
```

### 3. 配置可选环境变量
复制 `.env.example` 为 `.env`（或直接在 AI 创作画布右上角「设置」弹窗中填写并保存 API Key）：
```bash
cp .env.example .env
```

### 4. 启动方式

**方式 A：Electron 桌面客户端（推荐）**
```bash
npm install
npm start
```

**方式 B：轻量 Web 模式（免装 Electron，Windows 一键启动）**
```bat
start-web.cmd
```
启动后浏览器自动打开：
- AI 创作画布：`http://127.0.0.1:8765/`
- 视频寻源与去水印：`http://127.0.0.1:8848/`

### 5. 打包为 Windows 桌面版（可选）
```bash
npm run dist:win
```

---

## 📁 目录结构

```text
maowang-workbench/
├── package.json                      # Electron 桌面端与 electron-builder 打包配置
├── requirements.txt                  # Python 后端依赖清单
├── .env.example                      # 环境变量模板（不含任何真实密钥）
├── start-web.cmd                     # Windows 免 Electron 一键网页模式启动脚本
├── electron/
│   ├── main.js                       # 原创开源 Electron 主进程（双后端托管、端口防冲突、防代理穿透）
│   ├── preload.js                    # 安全上下文隔离 IPC 桥接
│   ├── shell.html                    # 深色现代化双工作台壳界面与实时日志抽屉
│   └── icon.svg                      # 应用矢量图标
├── studio-backend/                   # AI 长视频无限节点创作画布引擎
│   ├── studio_server.py              # Flask HTTP + SSE 服务（默认 8765）
│   ├── studio_canvas.py              # DAG 节点画布编排与执行引擎
│   ├── studio_api.py                 # Gemini / OpenAI 兼容多模态接口封装
│   ├── studio_settings.py            # 本地持久化配置与密钥掩码管理
│   ├── bgm_engine.py                 # BGM 混音与音频处理
│   ├── voice_catalog.py              # 中文多角色旁白音色目录
│   ├── media_engine.mjs              # Node 媒体分镜桥接脚本
│   ├── imagegen.channels.example.json# 图像/视频通道配置模板
│   └── studio_ui/                    # 前端画布 UI (HTML / CSS / JS)
└── media-engine/                     # 多媒体寻源与智能去水印引擎
    ├── config.default.yaml           # 工作流默认配置
    ├── web/                          # Flask 控制台 (默认 8848)、B站下载与扫码认证
    ├── sourcing_workflow/            # 批量寻源、自动体检与 Excel 同步导出
    └── wm_workflow/                  # 水印检测、时域光流融合、LaMa 语义补全与 QA 质检
```

## 📄 开源协议

本项目基于 [MIT License](LICENSE) 开源，仅用于学习交流与个人合法素材创作处理，请遵守各平台服务条款与版权法规。
