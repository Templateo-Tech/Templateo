# Agent 工序协议（v1）

Agent 层是「策划-执行-质检」的角色化 LLM 工序。每个 Agent 是一个角色提示词 +
一组**技能（动作卡）**。外部系统通过 REST 与之交互，也可以用 Skill 技能包扩展其知识。

## 角色

| id | 角色 | 职责 |
|---|---|---|
| aria | 导演/编导 | 需求会诊、脚本结构、节奏意图 |
| milo | 素材导演 | 素材分配、B-roll 匹配、叙事重排 |
| kai | 剪辑师 | 参数执行：风格/节奏/转场/字幕/文案 |
| vera | 评审 | 成片质检：P0/P1/P2 意见 + VERDICT |

## 动作卡（Action Card）

Agent 的输出 = 自然语言回复 + **动作卡列表**。动作卡是可直接改片的结构化指令：

```json
{
  "reply": "我把首镜压到 2.2s 并换成了对比式钩子……",
  "actions": [
    {"skill": "set_rhythm",   "args": {"beatsPerShot": 2},                    "label": "节奏对齐 2 拍一镜"},
    {"skill": "set_transition", "args": {"type": "fade", "duration": 0.4},   "label": "衔接改为 fade"},
    {"skill": "write_copy",   "args": {"tone": "对比种草"},                   "label": "逐镜文案"}
  ]
}
```

### 内置技能（skill 字段取值）

| skill | args（示例） | 作用 |
|---|---|---|
| apply_style | `{"recipe": "cinematic"}` 或 `{"style": {...}}` | 套用风格配方（改时长/运镜/转场） |
| set_rhythm | `{"beatsPerShot": 2}` | 节奏意图（BGM 拍点对齐） |
| set_transition | `{"type": "fade", "duration": 0.4, "modifiers": []}` | 转场配方栈 |
| set_subtitle | `{"enabled": true, "source": "script"}` | 字幕配置 |
| write_copy | `{"tone": "…", "per_shot": true}` | 逐镜屏幕文案 + 字幕段 |
| match_assets | `{"narrative": "…"}` | B-roll 语义匹配与叙事重排 |
| qc_review | `{"strict": true}` | 质检复核 |

实现以 `templateo_engine/services/agents.py` 的 SKILLS 注册表为准；
集成方在收到 actions 后自行决定「执行 / 拟态预览 / 审批后执行」。

## REST

### 单 Agent 咨询

`POST /agent/consult`

```json
{"agent_id": "kai", "message": "首镜太拖了，帮我压节奏", "context": {"project_id": "prj_…"}}
```

返回：`{"reply": "…", "actions": [ … ]}`

### 多 Agent 流水线

`POST /agent/orchestrate`

```json
{"message": "给产品做个带货视频", "context": {...}, "phase": "full"}
```

`phase`：
* `brainstorm` —— 只跑会诊，输出 **QUESTIONS** 引导问题卡（每题 2~4 个可选项），
  用于在不确定点收集用户补充；
* `full` —— 完整流水线：会诊 → Aria → Milo → Kai → Vera 评审（VERDICT: pass/rework，
  返工至多 2 轮）→ 终审。

流式版（SSE）见 `agents.orchestrate_stream()`，事件类型：
`stage_start / stage_done(带 questions) / reply / verdict / final`。

## 编写你自己的工序

1. 不改引擎代码的前提下：新增 **Skill 技能包**注入领域知识（推荐）。
2. 需要新动作：在 `agents.py` 的 SKILLS 注册表加条目并在你的集成层实现执行器；
   或者直接消费动作卡在外部执行（引擎只负责"出卡"）。
