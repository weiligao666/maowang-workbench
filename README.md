# 👑 魔王工作台 v2.0 (Maowang Workbench — 100% 原创开源纯净桌面版)

完全原创、零第三方商业壳、零闭源 `.jsc` 字节码、MIT 开源协议的本地 **多平台视频解析下载 · 离线文案提取 · 寻源去水印 · AI 长视频创作** 一体化桌面工作台。

基于纯净开源 **Electron** 桌面壳，统一托管并无缝切换 **四大自研工作台**：

| 工作台标签 | 底层开源技术 | 核心功能 |
|---|---|---|
| **📥 多平台解析下载**<br>`collector-engine` (8860) | `yt-dlp` + `ffmpeg` + Flask | 粘贴分享口令/多行链接自动提取 URL；一键解析作品清单并表格勾选；多画质（原画/1080P/720P/MP3）、并发下载、自定义命名、失败一键重试、本地浏览器 Cookie 支持 |
| **🎙️ 离线文案提取**<br>`collector-engine` (8860) | `sherpa-onnx` (SenseVoice) / `faster-whisper` | 100% 本地离线 CPU 推理，支持直接从已下载列表送入或浏览本地音视频；自动 16kHz 分片防长视频截断；一键输出并保存带标点 **`.txt` 文案** 与时间轴 **`.srt` 字幕** |
| **🎬 视频寻源与去水印**<br>`media-engine` (8848) | OpenCV + LaMa ONNX + Flask | B 站扫码/Cookie 高清下载与切片、Excel 批量视频寻源与自动体检、光流时域融合 + LaMa 语义补全去水印及自动 QA 质检对比图 |
| **🎨 AI 创作画布**<br>`studio-backend` (8765) | Gemini / OpenAI 兼容 API + Edge-TTS | 无限节点 DAG 长视频创作画布、多模态对话 Agent、中文多角色旁白配音、BGM 智能混音与本地素材库 |

---

## ✨ 安全与工程亮点

- **100% 合法原创开源**：彻底摆脱第三方商业付费软件壳与任何闭源字节码，全部代码可读、可审、可二次开发。
- **纯净 Electron 桌面壳**：`contextIsolation: true`、`nodeIntegration: false`，自动发现 Python、三引擎并行启动与空闲端口漂移、`NO_PROXY` 防代理穿透、实时运行日志抽屉、退出自动清理进程树。
- **双模式运行**：支持 `npm start` 启动桌面客户端，也支持 Windows 双击 `start-web.cmd` 免装 Electron 直接浏览器运行。
- **零密钥泄露设计**：所有 API Key、Cookie、下载视频、离线模型文件全部保存在本地并由 `.gitignore` 默认屏蔽。

---

## 🚀 快速开始

### 1. 环境准备
- **Python 3.10+**
- **FFmpeg / FFprobe**（加入系统 `PATH` 或在 `.env` 配置）
- **Node.js 18+**（运行 Electron 桌面端或 `media_engine.mjs`）

### 2. 安装 Python 依赖
```bash
pip install -r requirements.txt

# 如需开启本地离线视频文案提取，二选一安装：
pip install sherpa-onnx          # 推荐，搭配开源 Apache-2.0 SenseVoice 模型
# 或 pip install faster-whisper
```

### 3. 启动工作台
**方式 A：Electron 桌面客户端（推荐）**
```bash
npm install
npm start
```

**方式 B：轻量 Web 模式（Windows 免装 Electron）**
```bat
start-web.cmd
```

### 4. 打包 Windows 绿色桌面版（可选）
```bash
npm run dist:win
```

---

## 📁 目录结构

```text
maowang-workbench/
├── package.json                      # Electron 桌面端与 electron-builder 打包配置
├── requirements.txt                  # Python 依赖清单
├── .env.example                      # 环境变量模板（不含真实密钥）
├── start-web.cmd                     # Windows 免 Electron 一键三引擎启动脚本
├── electron/
│   ├── main.js                       # 原创开源 Electron 主进程（三引擎托管与端口防冲突）
│   ├── preload.js                    # 安全上下文隔离 IPC 桥接
│   ├── shell.html                    # 四大工作台深色导航壳 + 实时日志抽屉
│   └── icon.svg                      # 应用矢量图标
├── collector-engine/                 # 100% 原创多平台解析下载 & 离线文案提取引擎 (8860)
│   ├── collector_server.py           # yt-dlp 口令解析/并发下载 + SenseVoice/Whisper 离线 ASR
│   └── ui/index.html                 # 现代化深色双视图前端（下载控制台 + 离线文案提取）
├── media-engine/                     # 多媒体寻源与智能去水印引擎 (8848)
│   ├── config.default.yaml
│   ├── web/                          # B站高清下载、扫码认证与去水印控制台
│   ├── sourcing_workflow/            # Excel 批量寻源、自动体检与切片导出
│   └── wm_workflow/                  # 水印检测、时域光流融合、LaMa 修复与 QA 质检
└── studio-backend/                   # AI 长视频无限节点创作画布引擎 (8765)
    ├── studio_server.py              # Flask HTTP + SSE 服务
    ├── studio_canvas.py              # DAG 节点画布编排与执行
    ├── studio_api.py                 # Gemini / OpenAI 兼容多模态接口
    ├── studio_settings.py            # 本地持久化设置与密钥掩码
    ├── bgm_engine.py                 # BGM 混音与音频处理
    ├── voice_catalog.py              # 中文旁白音色目录
    ├── media_engine.mjs              # Node 媒体分镜桥接脚本
    ├── imagegen.channels.example.json# 图像/视频通道配置模板
    └── studio_ui/                    # 前端画布界面
```

## 📄 开源协议

本项目基于 [MIT License](LICENSE) 开源，仅用于学习交流与个人合法素材创作处理，请遵守各平台服务条款与版权法规。
