# 部署与服务器配置

> 场景：短期测试 / 小规模内测（5~30 人，每天几十条片）。生产高并发需另行压测扩容。

## 一、最小单机（推荐起步）

一个云服务器跑全部：引擎 API + Worker + 静态托管 + SQLite。

| 资源 | 测试期（5人内） | 小规模内测（30人内） | 说明 |
|---|---|---|---|
| CPU | 4 核 | 8 核 | **渲染是 CPU 密集**（ffmpeg），瓶颈在这里 |
| 内存 | 8 GB | 16 GB | ASR/本地 TTS 模型会额外吃 2~6 GB |
| 磁盘 | 100 GB SSD | 200~500 GB SSD | 素材+成片+中间产物；**必须 SSD**，机械盘渲染慢 3~5 倍 |
| 带宽 | 5 Mbps | 10~20 Mbps | 上传素材/下载成片吃上行；按量计费可先小后大 |
| 系统 | Ubuntu 22.04 LTS / Debian 12 | 同左 | Windows 亦可跑（开发即 Windows），服务器建议 Linux |

**云规格参考**（按量付费，价格随地域波动，以官网为准）：

* 阿里云 `ecs.c7.xlarge`（4C8G）~ 腾讯云 `S5.MEDIUM8` —— 测试期够用
* 内测升 `ecs.c7.2xlarge`（8C16G）
* 需要本地 ASR/TTS 再加 GPU：**1× T4（16G）** 起步（阿里云 GN6i / 腾讯云 GN7 按量），
  没有 GPU 也能测：ASR 用 HTTP 引擎或关掉，TTS 走云端 API，LLM 本来就是云端 API

## 二、拆分形态（内测后期，体验更稳）

```
                    ┌─ Nginx（TLS + 静态 + /api 反代 + /media 鉴权）
用户 ──► 公网入口 ──┤
                    ├─ 引擎 API（uvicorn × 2 进程）        4C8G
                    ├─ Worker（python -m templateo_engine.worker） 8C16G × 1~2
                    ├─ Postgres（可选，也可继续 SQLite）     2C4G
                    └─ Redis（任务队列）                     512MB 足够
```

要点：
* **渲染压到 Worker 机器**，API 机只入队不跑 ffmpeg —— 面板永不卡。
* `REDIS_URL` 配上后 API 自动只入队（代码零改动）；没配就进程内跑，测试期完全可用。
* 素材/成片建议上 OSS（阿里云 OSS / 腾讯 COS）+ CDN，服务器只留工作目录。

## 三、环境变量清单

```bash
# 数据与队列
export DATABASE_URL=sqlite:///./data/engine.db          # 或 postgresql+psycopg2://user:pass@host/db
export REDIS_URL=redis://127.0.0.1:6379/0                # 可选
export TEMPLATEO_DATA_DIR=/data/templateo                # 素材/成片目录（挂大容量盘）

# AI（BYO Key，OpenAI 兼容网关）
export LLM_BASE_URL=https://your-gateway/v1
export LLM_API_KEY=sk-...
export LLM_MODEL=deepseek-v4-pro
export LLM_BASE_URL_2=https://backup-gateway/v1          # 可选：双网关热备
export LLM_API_KEY_2=sk-...
export LLM_MODEL_2=deepseek-v4-flash

# 可选能力（不配则对应能力明确报不可用/降级）
export ASR_ENGINE=http                                   # firered | http | none
export ASR_HTTP_URL=http://127.0.0.1:9880/asr
export SEED_AUDIO_APPID=...                              # 云端 TTS
export SEED_AUDIO_TOKEN=...
export TEMPLATEO_SKILLS_DIR=/data/skills                 # 外挂技能包目录
```

## 四、启动

```bash
pip install fastapi uvicorn sqlalchemy httpx pydantic imageio-ffmpeg python-multipart
pip install psycopg2-binary redis                        # 用 Postgres/Redis 才需要

# API（内测建议 2 个 worker 进程）
uvicorn templateo_engine.api:app --host 127.0.0.1 --port 8080 --workers 2

# 任务 Worker（配了 Redis 才需要；建议与 API 分机）
python -m templateo_engine.worker --groups render,workflow,export,enhance
```

Nginx 要点：`client_max_body_size 200m;`（素材上传）；`/media` 与 `/renders` 一定要套鉴权
（引擎本身不做账号体系，见 INTEGRATION.md）。

## 五、Linux 部署注意（Windows 开发差异）

* **中文字体**：`apt install fonts-noto-cjk`（drawtext 花字/角标需要；引擎会自动探测字体）。
* **libvidstab 防抖**：imageio-ffmpeg 自带构建带 vidstab；若用系统 ffmpeg 需
  `apt install ffmpeg`（Ubuntu 官方构建含 libvidstab）并让 `FFMPEG` 在 PATH 上。
* **color-fx / PyAutoFlip**：`pip install color-fx pyautoflip`；PyAutoFlip 首次运行
  下载 InsightFace 权重（~150MB）到 `~/.insightface/models/buffalo_s/`，内网服务器
  可提前拷入。
* **文件句柄**：`ulimit -n 65535`（并发渲染时 ffmpeg 多进程）。

## 六、容量速算（内测估算）

* 一条 30s/1080p 成片 ≈ 10~20MB；一天 50 条 ≈ 1GB/天 + 中间产物 ×3~5 → **每天预留 5~10GB**。
* 渲染耗时参考：30s/1080p/25fps 带转场特效 ≈ 20~60s（8 核）；批量提交时 Worker 队列自然排队。
* LLM 调用走云端，**不吃本机 CPU**；一次完整编排（会诊→分工→评审）≈ 10~20 次调用。

## 七、安全

* 引擎 API 无内置鉴权（开源核心不包含账号体系）——**只监听内网**，公网暴露必须套
  网关鉴权（Nginx basic auth / 你自己的 JWT 网关）。
* 密钥只走环境变量；`.env` 文件加进 `.gitignore`。
* 素材目录不要直接暴露静态服务；统一走 `/media` 并加访问控制。
