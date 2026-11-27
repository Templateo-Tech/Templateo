# 架构说明（Templateo Engine）

## 分层

```
templateo_engine/
├── api.py            引擎 REST API（项目/分镜/渲染/素材/Agent/版本）
├── config.py         环境变量配置（无内置密钥，BYO Key）
├── database.py       SQLAlchemy 引擎与会话（SQLite 默认 / Postgres 可选）
├── models.py         引擎数据模型（项目/素材/任务/版本/数据回填）
├── storage.py        媒体落盘与魔数校验
├── worker.py         独立任务 Worker 进程（Redis 模式下消费队列）
└── services/
    ├── storyboard / effects / versions     时间线逻辑
    ├── ffmpeg / renderer / subtitles       FFmpeg 调度与渲染
    ├── job_queue / task_limiter / tasks    任务调度（Redis 可选，进程内兜底）
    ├── llm / providers / asr / tts_providers   AI 剪辑封装（BYO Key）
    ├── copywrite / broll / review / asset_ai   文案与理解能力
    ├── agents / skill_loader               插件与 Agent 协议
    └── quality / motion_cards / rhythmmap  画质增强 / 动效卡 / 节奏地图
```

## 渲染数据流

1. **素材入库**：`/projects/{pid}/assets/import` 登记本地媒体 → `Asset`。
2. **时间线**：`POST /storyboard`（规则化生成）或 `PUT /storyboard`（外部编辑）。
   分镜 = `{id, asset_id, duration, motion, transition{type,duration,modifiers}, text}`。
3. **任务入队**：`POST /render` → `job_queue.enqueue("render", "render.job", …)`。
   配置 `REDIS_URL` 后 API 只入队，`python -m templateo_engine.worker` 消费；
   未配置则进程内信号量限流执行。
4. **渲染**：逐镜裁切/运镜 → 单次编码 xfade 拼接 → 调色/特效链（时间窗 enable，
   避免状态型滤镜污染整段）→ 字幕烧录 → 音频响度归一 → AIGC 元数据标识。
5. **交付**：`/renders/{name}.mp4` + `GET /render/{job_id}` 轮询进度。

## 关键工程约定

* **单次编码**：多段拼接/转场尽量合并进一条 filter_complex，减少代际损失。
* **时间窗特效**：fade 等状态型滤镜必须带 `enable='between(t, …)'`，否则整段被压成单色。
* **Windows 路径**：滤镜参数里的盘符冒号必须「引号内转义」（`'C\:/…'`）或使用纯文件名。
* **诚实降级**：任何可选引擎（color-fx / PyAutoFlip / libvidstab / ASR / TTS）缺失时，
  返回结构化 `unavailable/降级` 结果并注明，绝不伪造。
* **版本安全**：改时间线前 `versions.snapshot()`，可回滚任意历史版本。

## 时间线数据模型（Storyboard）

```json
{
  "title": "…", "ratio": "9:16", "width": 1080, "height": 1920, "fps": 25,
  "style": {"recipe": "cinematic", "grade": "warm", "film": ["grain"]},
  "music": {"asset_id": "ast_…", "volume": 0.18},
  "subtitles": {"enabled": true, "source": "asr", "segments": [{"start": 0, "end": 1.2, "text": "…"}]},
  "shots": [
    {"id": "sh_1", "asset_id": "ast_…", "duration": 2.2, "motion": "zoom_in",
     "transition": {"type": "fade", "duration": 0.4, "modifiers": ["whiteflash"]},
     "text": "屏幕文案"}
  ]
}
```

## 任务队列

| 分组 | 并发 | 任务 |
|---|---|---|
| render | 2 | render.job |
| workflow | 2 | auto_shots / rough_cut / qc |
| export | 1 | pr |
| asr | 1 | （商业版） |
| enhance | 1 | enhance.run |

`python -m templateo_engine.worker --groups render,workflow` 只消费指定分组。
