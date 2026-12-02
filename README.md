# 👑 魔王工作台 v2.1 (Maowang Workbench — 100% 开源免安装绿色桌面版)

完全原创、零第三方商业壳、零闭源 `.jsc` 字节码、MIT 开源协议的 Windows **多平台视频解析下载 · 直播监控无损录制 · 离线文案提取 · 寻源去水印 · AI 长视频创作** 一体化桌面工作台。

---

## 📥 免安装绿色版下载（普通用户推荐 · 开箱即用）

**无需安装 Python、无需安装 Node.js、无需配置 FFmpeg、无需下载模型！**

1. 前往 **[Releases 下载页](https://github.com/weiligao666/maowang-workbench/releases)** 下载最新版本的全部 **3 个分卷文件**（总计约 **623 MB**）到同一个文件夹（`MaowangWorkbench-v2.1.0-win-x64-portable.7z.001/.002/.003`）；
2. 使用 **7-Zip / Bandizip / WinRAR** 右键解压 **`.001`**（自动合并全部分卷，推荐解压到 D 盘如 `D:\魔王工作台\`）；
3. 进入解压后的文件夹，直接双击 **`魔王工作台.exe`** 即可使用全部五大功能！

> **绿色整合包已全部内置（100% 合法开源组件，0 私人数据/密钥）**：
> - 纯净开源 **Electron** 桌面客户端（`app.asar` 仅约 50 KB，零第三方闭源组件）
> - 免安装嵌入式 **Python 3.13** + 全量依赖（`Flask` / `yt-dlp` / `sherpa-onnx` / `OpenCV` / `Edge-TTS` / `OpenPyXL`）
> - 开源 **`ffmpeg.exe` / `ffprobe.exe` / `yt-dlp.exe`**
> - 开源 Apache-2.0 **SenseVoice 离线语音识别模型**（228 MB，自动挂载，开箱即提取视频文案与 SRT 字幕）
> - 开源 Apache-2.0 **LaMa AI 视频去水印修复模型**（208 MB，开箱即用 AI 智能去水印）

---

## ✨ 六大内置工作台

| 工作台标签 | 底层开源技术 | 核心功能 |
|---|---|---|
| **📥 多平台解析下载**<br>`collector-engine` (8860) | `yt-dlp` + `ffmpeg` + Flask | 粘贴分享口令/多行链接自动提取 URL（抖音/快手/小红书/B站/YouTube/1000+ 站点）；作品清单勾选、原画/1080P/720P/MP3 切换、并发下载、自定义命名、失败一键重试、本地浏览器 Cookie 支持 |
| **🌐 内置浏览器**<br>Electron 原生 `<webview>` | Chromium + 便携 `user-data/` | 原生地址栏、前进/后退/刷新/快捷主页与自定义书签；登录态持久化在本地 `user-data/`（零写 C 盘）；逛到目标页面可一键发送当前网址到「解析下载 / 直播监控 / 外部插件」，并支持一键同步站点 Cookie 到 `yt-dlp`、直播录制与去水印引擎 |
| **📡 直播监控录制**<br>`collector-engine` (8860) | 原生公开流探测 + `yt-dlp` + `ffmpeg -c copy` | **第一梯队**（B站/抖音/斗鱼/虎牙/TikTok/YouTube/Twitch + `.m3u8/.flv/rtmp` 直链）与 **第二梯队**（快手/小红书/淘宝配合本地 Cookie）；支持后台定时轮询、开播自动无损录制（几乎 0 CPU）、定时分段切片防断电、录完自动无损封装 MP4 并一键送入离线文案提取 |
| **🎙️ 离线文案提取**<br>`collector-engine` (8860) | `sherpa-onnx` (SenseVoice) | 100% 本地离线 CPU 推理（模型常驻内存缓存）：支持单集转写与 **短剧/课程全集目录批量转写**（自动生成每集 `.srt/.txt` 及《全集剧本汇总.txt》），并支持**跨集台词关键词检索 + 一键无损导出高光切片** |
| **🎬 视频寻源与去水印**<br>`media-engine` (8848) | OpenCV + LaMa ONNX + Flask | B 站扫码/Cookie 高清下载与切片、Excel 批量视频寻源与自动体检、光流时域融合 + LaMa 语义补全去水印及自动 QA 质检对比图 |
| **🎨 AI 创作画布**<br>`studio-backend` (8765) | Gemini / OpenAI 兼容 API + Edge-TTS | 无限节点 DAG 长视频创作画布、多模态对话 Agent、中文多角色旁白配音、BGM 智能混音与本地素材库（右上角「设置」填入自己的 API Key 即可生图/生视频） |

---

## 🛡️ 安全与工程亮点

- **100% 合法原创开源**：全部源码公开可审计，彻底摆脱第三方闭源商业壳与破解补丁。
- **纯净 Electron 桌面壳**：`contextIsolation: true`、`nodeIntegration: false`，自动发现内置 Python 与模型、三引擎并行启动与空闲端口漂移、`NO_PROXY` 防代理穿透、实时运行日志抽屉、退出自动清理进程树。
- **零密钥泄露设计**：所有 API Key、Cookie、下载视频均只保留在用户本地目录。

---

<details>
<summary><b>🛠️ 开发者模式：从源码运行与自行打包（普通用户直接用上方绿色版即可，无需看这里）</b></summary>

### 1. 环境准备
- Python 3.10+、FFmpeg / FFprobe、Node.js 18+

### 2. 安装依赖
```bash
git clone https://github.com/weiligao666/maowang-workbench.git
cd maowang-workbench
pip install -r requirements.txt
pip install sherpa-onnx   # 如需本地离线文案提取
```

### 3. 启动方式
- **Electron 桌面端**：`npm install && npm start`
- **轻量网页模式（免 Electron）**：Windows 直接双击 `start-web.cmd`
- **自行构建桌面目录**：`npm run build:win`

</details>

---

## 📁 源码目录结构

```text
maowang-workbench/
├── package.json                      # Electron 桌面端与打包配置
├── requirements.txt                  # Python 依赖清单
├── .env.example                      # 环境变量模板（不含真实密钥）
├── start-web.cmd                     # Windows 免 Electron 一键网页版启动脚本
├── electron/
│   ├── main.js                       # 原创开源 Electron 主进程（三引擎托管与端口防冲突）
│   ├── preload.js                    # 安全上下文隔离 IPC 桥接
│   ├── shell.html                    # 五大工作台深色导航壳 + 实时日志抽屉
│   ├── icon.ico / icon.svg           # 原创紫焰王冠应用图标
├── collector-engine/                 # 100% 原创多平台解析下载、直播监控录制与离线文案引擎 (8860)
│   ├── collector_server.py           # HTTP 服务（含 /api/plugin/* 通用插件路由）
│   ├── live_recorder.py              # 直播探测与 ffmpeg 无损录制
│   └── plugin_loader.py              # 通用外部插件加载器（空插槽，不含任何平台实现）
├── media-engine/                     # 多媒体寻源与智能去水印引擎 (8848)
└── studio-backend/                   # AI 长视频无限节点创作画布引擎 (8765)
```

## 🧩 外部插件（可选 · 空插槽）

解析引擎内置 **平台无关的插件插槽**：把插件目录放进 `plugins/<id>/`（打包后 `resources/plugins/<id>/`），
启动或点击「🔄 热重载插件」即生效；`/api/plugin/list` 为空时前端页签与 Electron 顶栏入口均自动隐藏，公开版默认就是空插槽。

插件通过 `plugin.json` + `provider.py` 暴露 `resolve / episodes / stream / download` 四个可选能力，
引擎负责统一的 HTTP 路由、受控并发下载队列（1~5 路并发、区间选集、随时取消/重试）与 `ffmpeg` 兜底下载（`-c copy` 无损，失败自动退 `-c:v copy -c:a aac`）。

完整契约、示例与最小验证流程见 [docs/PLUGIN_API.md](docs/PLUGIN_API.md)。
本仓不包含、也不再分发任何具体平台的适配实现。

## 📄 开源协议

本项目基于 [MIT License](LICENSE) 开源，仅用于学习交流与个人合法素材创作处理，请遵守各平台服务条款与版权法规。
