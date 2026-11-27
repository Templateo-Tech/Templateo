# 集成指南（MCN / 开发者）

目标：把 Templateo Engine 接进你已有的生产系统（内容中台、商家后台、剪辑工作流）。

## 模式一：REST 集成（推荐起步）

```
你的系统                         Templateo Engine
─────────                       ────────────────
① POST /projects                创建项目（带 tenant_id 透传你的业务 ID）
② POST /projects/{id}/assets/import   导入素材（服务器本地/共享存储路径）
③ PUT  /projects/{id}/storyboard      写入你的时间线（或 POST 用规则生成）
④ POST /projects/{id}/render          提交渲染（返回 job_id）
⑤ GET  /render/{job_id}               轮询进度（status=done 取 output_url）
⑥ 下载 /renders/{name}.mp4            交付到你的分发渠道
```

要点：
* `tenant_id` 只是引擎里的透传标识（方便多业务隔离查询），**鉴权在你这层做**。
* 素材导入用「路径导入」而不是重复上传：素材本来就在你的对象存储/共享盘上时，
  挂载到引擎机器后直接 `import`，秒级登记。
* 轮询建议 1.5s 起步 + 退避；`job.log` 里有失败原因（诚实报告，不吞错误）。

## 模式二：Agent 动作卡（AI 编排）

把你的「剪辑 SOP」写成 Skill 技能包（docs/SKILL_SPEC.md），
`POST /agent/orchestrate` 跑流水线拿到**动作卡**，在你的系统里
「预览 → 审批 → 应用」，或直接把动作卡转成 `PUT /storyboard` 的字段变更。
详见 docs/AGENT_PROTOCOL.md。

## 模式三：纯库调用（不走 HTTP）

```python
from templateo_engine.services import renderer, storyboard, quality

board = storyboard.rule_storyboard(project, visual, audios, None)
result = renderer.render(board, asset_paths, "out_001", transitions=True)
quality.stabilize("in.mp4", "stable.mp4")     # libvidstab
```

适合：批处理脚本、Airflow/定时任务、自研调度器复用渲染内核。

## 与 NLE 互操作

* `pr_export.export()` → FCPXML + EDL + 干净分镜片段 → Premiere / DaVinci Resolve
* `jianying.export()` → 剪映草稿（底片 + 文本轨 + BGM 轨）→ 剪映精修
* 字幕随包出 SRT/ASS；时间戳 JSON 可锚定动效卡

## 常见问题

* **渲染慢**：见 docs/DEPLOY.md（SSD / Worker 分机 / 并发上限 `GROUP_LIMITS`）。
* **要自己的转场/特效**：`services/effects.py` 的滤镜链是声明式的，
  新增 XFADE 项或事件实现即可；欢迎 PR 回引擎。
* **合规/水印**：开源核心在成片元数据写入 AIGC 标识；防洗稿合规凭证等企业能力在商业版。
