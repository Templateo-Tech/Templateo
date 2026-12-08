<p align="center">
  <img src="assets/logo.webp" alt="Templateo" width="420" />
</p>

<h1 align="center">Templateo Engine</h1>

<p align="center">
  <b>开源的真人出镜短视频的 AI 剪辑引擎</b> · 时间线逻辑 / FFmpeg 调度 / AI 剪辑 API / 插件与 Agent 协议<br/>
  Apache-2.0 开源核心，由 <b>上海模力幻动网络科技</b> 开源与维护
</p>

<p align="center">
  <img alt="license" src="https://img.shields.io/badge/license-Apache%202.0-blue" />
  <img alt="python" src="https://img.shields.io/badge/python-3.10%2B-brightgreen" />
  <img alt="ffmpeg" src="https://img.shields.io/badge/ffmpeg-调度内核-orange" />
  <img alt="platform" src="https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20macOS-lightgrey" />
</p>

---

## 版本更新

### v0.1.1

* **EDL 时间线指令**：`storyboard` 支持逐镜剪辑决策（素材、裁剪点、时长、运镜、转场、文案）确定性执行，LLM 只产出决策、FFmpeg 管线负责合成。
* **片段裁剪**：`renderer` 支持视频片段 `src_in` / `src_out` 裁剪点，可从长素材任意区间取段拼接。
* **PenClip 代码动效**：新增 `penclip` 服务——生成 HTML/Canvas/Three.js 动效代码，经 headless 浏览器渲染成帧后合成片段素材（运动排版 / 数据可视化 / 文字动画），按需启用。
* **引擎同步**：LLM 网关双密钥与粘性降级增强、TTS 默认端点/音色配置、安全删除（`fsutil.purge_dir`）替换批量删除、任务懒注册兜底、ASR/文案/评审等服务层修复。

### v0.1.0

* 首个开源版本：时间线逻辑 / FFmpeg 调度 / AI 剪辑 API / 插件与 Agent 协议。

---

## 为什么是 Templateo

短视频代运营 / MCN / 电商商家每天要产出大量**真人出镜**视频（口播、带货、切片）。
剪映解决「人会剪」，Templateo 解决「**让机器按生产流水线剪**」：

* **时间线逻辑**：分镜（Shot）模型 + 转场配方栈 + 版本快照/回滚，可复现、可批量。
* **FFmpeg 调度**：单次编码拼接、时间窗特效、字幕烧录、响度归一，全部滤镜参数可复现。
* **AI 剪辑封装**：LLM 网关（OpenAI 兼容、双网关热备）、ASR、TTS、逐镜文案、B-roll 语义匹配、视觉评审——**BYO Key**，未配置时明确报不可用，不造假结果。
* **插件与 Agent 协议**：外部开发者用 Skill 技能包给 Agent 加能力，或把引擎接进自己的工作流。

> 产品硬规则：**画面只来自上传素材，不合成新影像**。AI 只做文案、分析与结构决策。

## 开源范围（open-core）

| 板块 | 开源（本仓库 Apache-2.0） | 商业版（闭源） |
|---|---|---|
| 核心剪辑与渲染 | ✅ 时间线逻辑 / FFmpeg 调度 / 特效转场 / 字幕 / 工程导出（FCPXML·EDL·剪映草稿） | — |
| AI 剪辑 API 封装 | ✅ LLM 网关 / ASR / TTS / 文案 / B-roll / 评审（BYO Key） | — |
| 插件与 Agent 协议 | ✅ Skill 技能包规范 + Agent 工序协议 + 示例 | — |
| 画质增强 | ✅ color-fx 校色 / PyAutoFlip 重构图 / libvidstab 防抖 | — |
| 账号 / 租户 / 计费 / 管理后台 | — | ✅ |
| 防洗稿合规凭证 / 合规认证 | — | ✅ |
| 内置曲库 / 素材库源站 / 运营位 | — | ✅ |
| Web SaaS 前端（编辑台 / 指挥台） | — | ✅ |

设计原则：**开发者免费用引擎丰富剪辑能力，MCN 技术团队低成本试用与集成，扩大引擎在垂直场景的渗透率**；
商业版在引擎之上提供 SaaS 与企业合规能力。

## 快速开始

```bash
# 1) 安装（建议虚拟环境）
pip install fastapi uvicorn sqlalchemy httpx pydantic imageio-ffmpeg python-multipart

# 2) 可选：Redis 任务队列（不配则进程内执行）与 Postgres
#    export REDIS_URL=redis://127.0.0.1:6379/0
#    export DATABASE_URL=postgresql+psycopg2://user:pass@host/db

# 3) 配置 AI 能力（BYO Key，OpenAI 兼容网关即可）
export LLM_BASE_URL=https://your-gateway/v1
export LLM_API_KEY=sk-...
export LLM_MODEL=your-model
# 可选双网关热备：LLM_BASE_URL_2 / LLM_API_KEY_2 / LLM_MODEL_2

# 4) 启动引擎 API
uvicorn templateo_engine.api:app --host 0.0.0.0 --port 8080

# 5) 跑通第一条时间线（示例）
python examples/render_demo.py
```

健康检查：`GET /health` 会如实报告 ffmpeg / 任务队列 / 画质引擎（color-fx、PyAutoFlip、libvidstab）/ LLM 网关状态。

## 架构一览

```
                     ┌─────────────────────────────────────────┐
  你的系统 / MCN 平台 │            templateo_engine.api          │
  ─────────────────► │  projects · storyboard · render · agent   │
                     └───────────────┬─────────────────────────┘
                                     │
      ┌──────────────────────────────┼───────────────────────────────┐
      │                              │                               │
┌─────▼──────┐  ┌────────────────────▼─────────────┐  ┌──────────────▼─────────┐
│ 时间线逻辑  │  │        AI 剪辑封装（BYO Key）      │  │   插件与 Agent 协议     │
│ storyboard │  │  llm(双网关) · asr · tts · copywrite │  │  skill_loader · agents  │
│ effects    │  │  broll · review · asset_ai          │  │  skills/ 技能包目录     │
│ versions   │  └────────────────────┬──────────────┘  └─────────────────────────┘
└─────┬──────┘                       │
      │              ┌───────────────▼──────────────┐
      └─────────────►│   FFmpeg 调度（渲染内核）      │
                     │ renderer · job_queue · worker │
                     │ quality(color-fx/AutoFlip/    │
                     │         libvidstab) · motion  │
                     │ pr_export · jianying          │
                     └──────────────────────────────┘
```

## 插件与 Agent 协议

* **Skill 技能包**：往 `skills/` 目录放一个包目录（含 `SKILL.md`，front-matter 声明 `id/agents/description`），
  引擎启动即加载，Agent 的系统提示词自动注入该技能知识。
  规范见 [docs/SKILL_SPEC.md](docs/SKILL_SPEC.md)，示例见 [skills/example-punchy-cut](skills/example-punchy-cut)。
* **Agent 工序协议**：`POST /agent/consult` 单 Agent 咨询返回**动作卡**（JSON：`{action, args}`），
  `POST /agent/orchestrate` 跑「会诊 → 分工 → 评审」流水线。
  动作卡与工序契约见 [docs/AGENT_PROTOCOL.md](docs/AGENT_PROTOCOL.md)。
* **接入你自己的工作流**：见 [docs/INTEGRATION.md](docs/INTEGRATION.md)（REST 集成、素材导入、渲染轮询、导出对接 PR/达芬奇/剪映）。

## 画质增强（可选依赖）

| 能力 | 引擎 | 未安装时 |
|---|---|---|
| 自动校色 | [color-fx](https://pypi.org/project/color-fx/)（LUT/胶片风格） | ffmpeg 色阶均衡（如实标注降级） |
| 智能重构图 | [PyAutoFlip](https://pypi.org/project/pyautoflip/)（显著性裁切） | 中心裁切（如实标注降级） |
| 防抖 | FFmpeg + libvidstab 两遍法 | 如实报不可用 |

引擎对所有可选依赖都做**诚实降级**：可用就用，不可用就明确报告，绝不伪造结果。

## 文档

* [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) —— 模块与数据流
* [docs/SKILL_SPEC.md](docs/SKILL_SPEC.md) —— Skill 技能包规范（插件协议）
* [docs/AGENT_PROTOCOL.md](docs/AGENT_PROTOCOL.md) —— Agent 工序与动作卡协议
* [docs/INTEGRATION.md](docs/INTEGRATION.md) —— 集成指南（MCN 技术团队）
* [docs/DEPLOY.md](docs/DEPLOY.md) —— 部署与服务器配置（测试/小规模内测）
* [CONTRIBUTING.md](CONTRIBUTING.md) —— 贡献指南

## 贡献与社区

欢迎提交 Issue / PR：新转场配方、新 Skill 技能包、新导出目标、性能优化都是好切入点。
Skill 包尤其欢迎——**让垂直场景（房产、教育、本地生活、跨境）的团队把自己的剪辑经验固化成技能，回流到引擎**。

```bash
python tools/sync_oss.py           # 从主仓同步开源模块
python tools/sync_oss.py --check   # CI 校验是否已同步
```

## 许可与版权

Licensed under the **Apache License, Version 2.0**（见 [LICENSE](LICENSE)）。

```
Copyright 2026 上海模力幻动网络科技有限公司
(Shanghai Moli Huandong Network Technology Co., Ltd.)
```

第三方组件（FFmpeg、color-fx、PyAutoFlip、FireRedASR、IndexTTS2 等）遵循各自许可证，
详见 [NOTICE](NOTICE)。本仓库不含任何内置 API 密钥。
