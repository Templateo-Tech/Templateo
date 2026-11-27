"""行业技能包（skills/ 目录）加载 —— 让 Agent 团队用上用户装的 Skill 知识。

skills/ 下每个子目录是一个技能包（SKILL.md + references/…），格式：
    ---\\n name: xxx \\n description: xxx \\n--- \\n 正文（方法论/框架/清单）

设计
----
* 按角色分工把技能知识注入各 Agent 的 system prompt（剪辑技能给 Kai、
  剧本/钩子给 Aria、质检/爆款分析给 Vera），Agent 的输出就带上行业方法论；
* 正文有截断预算（DeepSeek 上下文很大，但咨询延迟/成本要控制），
  硬上限按包 ~4.5k 字、按角色 ~11k 字；
* 目录扫描 + mtime 缓存：新放技能包进来，重启即生效（或 60s 内自动识别）。
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

# 技能包目录：默认 <仓库根>/skills，可用 TEMPLATEO_SKILLS_DIR 覆盖（部署时外挂技能）
SKILLS_DIR = Path(os.getenv("TEMPLATEO_SKILLS_DIR")
                  or (Path(__file__).resolve().parent.parent.parent / "skills"))

# 技能包 → 归属 Agent（按 slug 关键字；未匹配的默认给 Aria 做创意参考）
ASSIGNMENTS: list[tuple[str, str]] = [
    ("script-master", "aria"),
    ("short-video-script-storyboard", "aria"),
    ("bozo", "aria"),
    ("short-video-lead-generation", "aria"),
    ("china-video", "kai"),
    ("video-auto-editor", "kai"),
    ("lingyi", "vera"),
    ("virallens", "vera"),
]

_PACK_BODY_LIMIT = 4500
_AGENT_KNOWLEDGE_LIMIT = 11000
_CACHE_TTL = 60.0
_cache: dict = {"at": 0.0, "packs": []}


def _parse_pack(pack_dir: Path) -> dict | None:
    skill_md = pack_dir / "SKILL.md"
    if not skill_md.exists():
        return None
    text = skill_md.read_text(encoding="utf-8", errors="ignore")
    name = pack_dir.name
    desc = ""
    pack_id = pack_dir.name
    agents_field: list[str] = []
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.S)
    body = text
    if m:
        front, body = m.group(1), text[m.end():]
        nm = re.search(r"^name:\s*(.+)$", front, re.M)
        dm = re.search(r"^description:\s*(.+)$", front, re.M)
        im = re.search(r"^id:\s*([A-Za-z0-9_\-]+)\s*$", front, re.M)
        am = re.search(r"^agents:\s*\[?([A-Za-z0-9_,\s]+)\]?\s*$", front, re.M)
        if nm:
            name = nm.group(1).strip().strip('"\'')
        if dm:
            desc = dm.group(1).strip().strip('"\'')
        if im:
            pack_id = im.group(1).strip()
        if am:
            agents_field = [a.strip().lower() for a in am.group(1).split(",") if a.strip()]
    # 正文按标题保留结构地截断
    body = body.strip()
    if len(body) > _PACK_BODY_LIMIT:
        head, rest = body[:_PACK_BODY_LIMIT], body[_PACK_BODY_LIMIT:]
        cut = head.rfind("\n#")
        if cut > _PACK_BODY_LIMIT * 0.5:
            head = head[:cut]
        body = head + "\n…（后文略）"
    agent = "aria"
    for key, aid in ASSIGNMENTS:
        if key in pack_dir.name:
            agent = aid
            break
    # front-matter 显式 agents 字段优先（插件协议 v1）
    agents = [a for a in agents_field if a in ("aria", "milo", "kai", "vera")] or [agent]
    return {"id": pack_id, "name": name, "desc": desc[:160],
            "agent": agents[0], "agents": agents, "body": body}


def load_packs(force: bool = False) -> list[dict]:
    """扫描技能包（带 60s mtime 缓存）。"""
    now = time.time()
    if not force and _cache["packs"] and now - _cache["at"] < _CACHE_TTL:
        return _cache["packs"]
    packs: list[dict] = []
    try:
        for d in sorted(SKILLS_DIR.iterdir()):
            if d.is_dir():
                p = _parse_pack(d)
                if p:
                    packs.append(p)
    except OSError:
        pass
    _cache.update({"at": now, "packs": packs})
    return packs


def knowledge_for_agent(agent_id: str) -> str:
    """拼出该角色的技能知识注入文本（带预算截断）。"""
    chunks: list[str] = []
    used = 0
    for p in load_packs():
        if agent_id not in p.get("agents", [p["agent"]]):
            continue
        block = (f"### 技能包《{p['name']}》\n"
                 f"用途：{p['desc']}\n\n{p['body']}")
        if used + len(block) > _AGENT_KNOWLEDGE_LIMIT:
            remain = _AGENT_KNOWLEDGE_LIMIT - used
            if remain > 400:
                chunks.append(block[:remain] + "\n…（预算截断）")
            break
        chunks.append(block)
        used += len(block)
    return "\n\n".join(chunks)


def packs_for_agent(agent_id: str) -> list[dict]:
    """轻量清单（给前端展示），不含正文。"""
    return [{"id": p["id"], "name": p["name"], "desc": p["desc"]}
            for p in load_packs() if agent_id in p.get("agents", [p["agent"]])]


def all_packs() -> list[dict]:
    return [{"id": p["id"], "name": p["name"], "desc": p["desc"],
             "agent": p["agent"], "agents": p.get("agents", [p["agent"]])}
            for p in load_packs()]
