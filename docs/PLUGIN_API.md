# 外部插件 API（PLUGIN_API v1）

魔王工作台的解析引擎内置 **通用插件插槽**：公开仓只提供加载器与 HTTP 契约，**不包含任何具体平台的实现**。
需要接入额外站点时，把插件放进 `plugins/<id>/`（或打包后 `resources/plugins/<id>/`），重启引擎即可；
`/api/plugin/list` 返回空数组时，前端「🧩 平台插件」页签会自动隐藏。

---

## 1. 目录与发现顺序

引擎按以下顺序扫描，命中即加载（同名 id 以先加载者为准）：

1. 环境变量 `MAOWANG_PLUGIN_DIR` 指向的目录
2. `<引擎上级目录>/plugins`（打包后即 `resources/plugins`）
3. `<引擎上级目录>/private/plugins`
4. `<python 可执行文件目录>/plugins`
5. `<当前工作目录>/plugins`

每个子目录必须含 `plugin.json`，否则跳过。

```
plugins/
└── myplatform/
    ├── plugin.json
    └── provider.py
```

---

## 2. plugin.json

```json
{
  "id": "myplatform",
  "name": "我的平台",
  "version": "0.1.0",
  "entry": "provider.py",
  "enabled": true,
  "capabilities": ["resolve", "episodes", "stream"]
}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` | ✅ | 唯一标识，仅用于 API 路由与前端下拉 |
| `name` | | 展示名，默认同 `id` |
| `version` | | 展示用版本号 |
| `entry` | | 入口文件或含 `__init__.py` 的子目录，必须位于插件目录内（越界会被拒绝） |
| `enabled` | | `false` 时不加载 |
| `capabilities` | | 声明支持的能力，仅用于展示；真实能力以 `handlers` 为准 |

---

## 3. provider.py

两种写法任选其一。

### 写法 A：`PROVIDER` 字典（推荐）

```python
def resolve(text: str) -> dict:
    """分享口令/链接 → 元数据"""
    return {"drama_id": "123", "title": "示例剧集", "episodes": [...]}

def episodes(drama_id: str) -> list[dict]:
    return [{"index": 1, "title": "第01集", "vid": "v1", "duration": 0}]

def stream(vid: str) -> dict:
    return {"url": "https://example.com/a.mp4", "headers": {"Referer": "..."}, "kind": "mp4"}

PROVIDER = {
    "id": "myplatform",
    "name": "我的平台",
    "version": "0.1.0",
    "api_version": 1,
    "handlers": {
        "resolve": resolve,
        "episodes": episodes,
        "stream": stream,
    },
}
```

### 写法 B：`register(registry)`

```python
def register(registry):
    registry.register({
        "id": "myplatform",
        "name": "我的平台",
        "handlers": {"resolve": lambda text: {...}},
    })
```

---

## 4. handler 契约

| handler | 签名 | 返回 | 说明 |
|---|---|---|---|
| `resolve` | `(text: str) -> dict` | `{drama_id?, title?, author?, desc?, episodes?}` | `text` 是用户粘贴的原始文案，插件自行提取链接 |
| `episodes` | `(drama_id: str) -> list` | `[{index, title, vid, duration}]` | 返回空列表表示暂无分集 |
| `stream` | `(vid: str) -> dict` | `{url, headers?, kind?}` | `url` 必须是 `http(s)`；返回的 `key` 字段不会回传给前端 |
| `download` | `(payload: dict) -> dict` | `{job_id?, out_path?}` | **可选**。不实现时，引擎用 `ffmpeg` 兜底下载 |

`payload` 字段：`provider`、`vid`、`title`、`index`、`url`（可空）。

异常约定：抛出任何异常都会被捕获并以 HTTP 500 + `{ok:false, error}` 返回，不会影响引擎其他功能。

---

## 5. HTTP 接口

```
GET  /api/plugin/list                       # 插件清单 + 扫描目录 + 加载错误
POST /api/plugin/reload                     # 从磁盘动态热重载全部插件（改完 provider.py 免重启）
POST /api/plugin/resolve       {provider, input}
POST /api/plugin/episodes      {provider, drama_id}
POST /api/plugin/stream        {provider, vid}
POST /api/plugin/download      {provider, vid?, title, drama_title?, index, url?, parallel?}
POST /api/plugin/download-batch {provider, drama_title?, parallel?, items:[{vid?, title, index, url?}]}
POST /api/plugin/job/<job_id>/cancel        # 取消排队或立即终止正在运行的 ffmpeg 任务
POST /api/plugin/job/<job_id>/retry         # 重新入队失败/取消的单集任务
POST /api/plugin/jobs/cancel-all            # 一键取消全部排队与运行中任务
POST /api/plugin/jobs/clear                 # 清空已完成/已取消/失败的历史记录
GET  /api/plugin/job/<job_id>               # 单任务：status/size/out_time/logs
GET  /api/plugin/jobs                       # 队列统计(active_count/queued_count/max_workers) + 最近 80 个任务
```

`download` / `download-batch` 的受控并发兜底实现（无自定义 `download` handler 时）：

1. 任务先进入受控并发队列（`status=queued`，默认 `3` 路并发，可在 `1~5` 路动态切换，杜绝 80 集同时拉起 80 个 `ffmpeg`）；
2. 轮到该分集执行时：若分集自身已带 `http(s)` 直链 `url` 则直接使用，否则在工作线程内实时调用 `stream(vid)`（避免批量排队导致时效签名 URL 过期）；
3. 先写入 `<下载目录>/<插件名>/<剧名>/第NN集.part.mp4`（`-c copy -movflags +faststart`），成功后原子重命名为 `.mp4`（且自动去除重复的 `第NN集` 前缀）；
4. 第一轮失败自动退到 `-c:v copy -c:a aac`（兼容 mp3/opus 音轨的 m3u8）；中途取消会自动清理 `.part.mp4` 残片。

---

## 6. 安全边界

- 插件以引擎进程权限运行，等同本机代码，**只放可信插件**；
- 加载器只读本地磁盘，不联网、不自动下载、不做代码签名验证；
- `entry` 做了目录穿越校验；
- 单个插件加载失败只记录在 `errors`，不影响其他插件与主服务。

---

## 7. 最小验证流程

```powershell
# 1. 放好插件
mkdir resources\plugins\myplatform

# 2. 启动引擎（开发态）
python collector-engine\collector_server.py --port 8860

# 3. 看清单
curl http://127.0.0.1:8860/api/plugin/list

# 4. 走一遍
curl -X POST http://127.0.0.1:8860/api/plugin/resolve -H "Content-Type: application/json" -d "{\"provider\":\"myplatform\",\"input\":\"<分享口令>\"}"
```
