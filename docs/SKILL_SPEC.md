# Skill 技能包规范（插件协议 v1）

Skill 是给 Agent「加能力」的最小插件单元：一个目录 + 一份 `SKILL.md`。
引擎启动时扫描 `skills/`（可用 `TEMPLATEO_SKILLS_DIR` 覆盖），把技能知识注入对应 Agent 的系统提示词。

## 目录结构

```
skills/
└── example-punchy-cut/
    ├── SKILL.md          # 必需：技能声明与知识正文
    └── …                 # 可选：参考脚本、参数表、样例
```

## SKILL.md 格式

```markdown
---
id: punchy-cut
name: 快节奏带货剪辑
agents: [aria, kai]        # 哪些 Agent 加载此技能（aria 导演 / milo 素材 / kai 剪辑 / vera 评审）
description: 前3秒钩子 + 高频切换的带货节奏打法
version: 1.0.0
author: your-name
---

（正文：写给 Agent 看的操作知识——步骤、参数、禁忌、检查清单）
```

### 字段约束

| 字段 | 必需 | 说明 |
|---|---|---|
| id | ✅ | 唯一，`[a-z0-9-]`，≤ 40 字符 |
| name | ✅ | 展示名，≤ 40 字符 |
| agents | ✅ | 数组，取值 `aria / milo / kai / vera`（可多选） |
| description | ✅ | 一句话，≤ 120 字符，会进 Agent 提示词 |
| version / author | 可选 | 元信息 |

### 正文写作建议

* **面向 Agent 而不是面向人**：写「怎么做」的可执行知识（步骤、参数、检查项）。
* **给反例**：明确「不要做什么」，Agent 对禁忌的遵循度往往高于偏好。
* **给阈值**：「首镜 ≤ 2.5s」「转场 ≤ 0.5s」比「节奏快」有效得多。
* **保持 ≤ 300 行**：超长技能会被截断；长参考资料拆成同目录附件并在正文引用。

## 加载与生效

```python
from templateo_engine.services import skill_loader
skill_loader.load_packs(force=True)      # 重新扫描
skill_loader.all_packs()                  # 列出全部技能包
skill_loader.knowledge_for_agent("kai")   # kai 的注入文本
```

Agent 咨询/编排时自动携带其技能知识；`GET /skills` 可查看已加载列表。

## 分发

技能包可独立仓库维护，通过 PR 合入本仓库 `skills/`，或部署时挂载到
`TEMPLATEO_SKILLS_DIR`。**许可证建议 Apache-2.0**，与引擎保持一致。
