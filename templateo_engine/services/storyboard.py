"""Storyboard generation, provider routing, chat-command parsing, style planning.

四项职责：
  1. 产出可编辑的分镜 JSON（只用用户上传的素材，绝不生成画面）；
  2. 按镜头意图 + provider 在线状态给出真实执行计划；
  3. 把自然语言指令解析成具体的分镜变更（真的改库，不是回一段假话）；
  4. 把「五维模式矩阵」铺到真实镜头上（时长/运镜/转场配方栈/调色/字幕）。
"""
from __future__ import annotations

import re

from templateo_engine.config import STRICT_UPLOAD_ONLY
from templateo_engine.services import effects

MOTIONS = ["zoom_in", "zoom_out", "pan_left", "pan_right", "static"]
MOTION_CN = {"zoom_in": "推近", "zoom_out": "拉远", "pan_left": "左移",
             "pan_right": "右移", "static": "静止"}
RATIOS = {"9:16": (1080, 1920), "16:9": (1920, 1080), "1:1": (1080, 1080),
          "4:3": (1440, 1080), "3:4": (1080, 1440)}


# --------------------------------------------------------------------------- #
# Rule-based storyboard
# --------------------------------------------------------------------------- #
# ---- 分镜多样性：单调的「3s + zoom_in + fade」是成片「差点意思」的主因 ----
_MOTION_CYCLE = ["zoom_in", "pan_right", "zoom_out", "pan_left", "zoom_in",
                 "static", "pan_right", "zoom_out"]
_TRANS_CYCLE = [
    ("cut", 0.0), ("fade", 0.5), ("wipeleft", 0.4), ("dissolve", 0.5),
    ("slideup", 0.4), ("fadegrays", 0.5), ("circleopen", 0.5), ("fadeblack", 0.4),
]
# 时长节奏：前 2 镜偏短（3 秒留人钩子），中段起伏，避免均匀呆板
_DUR_CYCLE = [2.2, 2.6, 3.4, 4.2, 2.8, 3.8, 3.2, 2.4]


def _beat_shot_durations(music_path, n: int) -> list[float] | None:
    """有音乐时按节拍网格分镜（2 拍一镜，卡点剪辑）。失败返回 None。"""
    try:
        from templateo_engine.services import analyze
        res = analyze.detect_beats(music_path)
        beats = [float(b) for b in (res.get("beats") or [])]
        if len(beats) < 4:
            return None
        out: list[float] = []
        k = 0
        while len(out) < n and k + 1 < len(beats):
            # 2 拍一镜；网格空档太大时退回 1 拍
            step = 2 if (beats[min(k + 2, len(beats) - 1)] - beats[k]) < 5.0 else 1
            end = beats[min(k + step, len(beats) - 1)]
            d = max(1.2, min(4.5, end - beats[k]))
            out.append(round(d, 2))
            k += step
        return out if len(out) >= max(2, n - 2) else None
    except Exception:  # noqa: BLE001 — 节拍失败不阻塞出分镜
        return None


def _shot_plan(n: int, music_path=None) -> list[dict]:
    """每个镜头的 时长/运镜/转场 组合（节拍优先，其次节奏循环）。"""
    durs = _beat_shot_durations(music_path, n)
    plan = []
    for i in range(n):
        d = durs[i] if durs and i < len(durs) else _DUR_CYCLE[i % len(_DUR_CYCLE)]
        t_type, t_dur = _TRANS_CYCLE[i % len(_TRANS_CYCLE)]
        plan.append({
            "duration": float(d),
            "motion": _MOTION_CYCLE[i % len(_MOTION_CYCLE)],
            "transition": effects.normalize_transition(
                {"type": t_type, "duration": t_dur} if t_dur else "cut"),
        })
    return plan


def rule_storyboard(project, images: list, audios: list, music=None,
                    style: dict | None = None) -> dict:
    ratio = project.ratio or "9:16"
    w, h = RATIOS.get(ratio, (1080, 1920))
    st = effects.normalize_style(style)

    if not images:
        return {
            "title": project.title, "logline": project.brief,
            "ratio": ratio, "width": w, "height": h, "fps": project.fps,
            "music": {"asset_id": None, "volume": 0.18},
            "subtitles": {"enabled": False, "source": "script", "style": {}, "segments": []},
            "style": st, "shots": [], "source": "rule", "route_summary": [],
            "notice": "尚未上传画面素材，无法生成分镜。",
        }

    music_path = None
    if music is not None:
        try:
            from templateo_engine.storage import path_of
            music_path = path_of(music.stored_name)
        except Exception:  # noqa: BLE001
            music_path = None
    plan = _shot_plan(len(images), music_path)

    shots = []
    for i, asset in enumerate(images):
        p = plan[i]
        shots.append({
            "id": f"sh_{i+1}",
            "type": "broll",
            "asset_id": asset.id,
            "duration": p["duration"],
            "motion": p["motion"],
            "transition": p["transition"],
            "text": "",
        })

    board = {
        "title": project.title,
        "logline": project.brief,
        "ratio": ratio, "width": w, "height": h, "fps": project.fps,
        "music": {"asset_id": music.id if music else None, "volume": 0.18},
        "subtitles": {"enabled": False, "source": "script",
                      "style": {"preset": (effects.mode_option("subtitle", st["subtitle"]).get("preset")
                                           or "clean")},
                      "segments": []},
        "style": st,
        "shots": shots,
        "source": "rule",
        "route_summary": [],
    }
    return apply_style(board, st)["board"] if style else board


# --------------------------------------------------------------------------- #
# Routing layer
# --------------------------------------------------------------------------- #
ROUTE_TABLE = {
    "dialogue": ("seedance", "Seedance 原生音画（口播/对白镜头）"),
    "product": ("seedance", "Seedance 运镜（产品展示）"),
    "broll": ("local_edit", "本地剪辑合成（上传素材推拉运镜）"),
    "style": ("runway", "Runway 风格化精修"),
    "narrative": ("kling", "可灵/Seedance 长叙事续写"),
}


def route(storyboard: dict, provider_status: dict) -> list[dict]:
    configured = {
        "seedance": provider_status.get("seedance", {}).get("configured", False),
        "kling": provider_status.get("kling", {}).get("configured", False),
        "runway": provider_status.get("runway", {}).get("configured", False),
        "local_edit": True,
    }
    plan = []
    for shot in storyboard.get("shots", []):
        provider, label = ROUTE_TABLE.get(shot.get("type", "broll"), ROUTE_TABLE["broll"])
        if STRICT_UPLOAD_ONLY and provider == "seedance" and not shot.get("asset_id"):
            provider, label = "local_edit", "本地剪辑合成（缺少上传首帧）"
        available = configured.get(provider, False)
        chosen = provider if available else "local_edit"
        plan.append({
            "shot_id": shot.get("id"),
            "intent": shot.get("type"),
            "preferred": provider,
            "preferred_label": label,
            "available": available,
            "chosen": chosen,
            "chosen_label": "本地剪辑合成" if chosen == "local_edit" else label,
            "fallback_reason": None if available else f"{label} 未配置 Key，回退本地剪辑合成",
        })
    return plan


# --------------------------------------------------------------------------- #
# 五维模式矩阵 → 真实镜头
# --------------------------------------------------------------------------- #
def _pick(seq: list, i: int):
    return seq[i % len(seq)] if seq else None


def _beat_durations(board: dict, beats_per_shot: int = 2) -> list[float]:
    """从节拍网格推出每颗镜头的时长（卡点对齐）。"""
    beats = [float(b) for b in (board.get("beats") or []) if b is not None]
    n = max(1, int(beats_per_shot or 2))
    if len(beats) < n + 1:
        return []
    out: list[float] = []
    i = 0
    while i + n < len(beats) and len(out) < 400:
        dur = beats[i + n] - beats[i]
        out.append(round(max(0.5, min(12.0, dur)), 3))
        i += n
    return out


def apply_style(board: dict, style: dict | None, *, retime: bool = True,
                re_transition: bool = True, re_motion: bool = True) -> dict:
    """把风格矩阵铺到每一颗镜头上，返回 {board, summary}。"""
    st = effects.normalize_style(style)
    shots = board.get("shots") or []

    rhythm = effects.mode_option("rhythm", st["rhythm"])
    camera = effects.mode_option("camera", st["camera"])
    trans = effects.mode_option("transition", st["transition"])
    sub_mode = effects.mode_option("subtitle", st["subtitle"])

    durations = rhythm.get("durations") or [3.0]
    beat_note = ""
    if rhythm.get("beat_sync"):
        beat_durs = _beat_durations(board, int(st.get("beats_per_shot")
                                               or rhythm.get("beats_per_shot") or 2))
        if beat_durs:
            durations = beat_durs
            beat_note = f"（卡点：{board.get('beat_meta', {}).get('bpm') or '?'} BPM）"
        else:
            durations = [2.0, 1.5, 2.5]
            beat_note = "（无节拍数据，已回退均匀节奏）"
    t_scale = float(rhythm.get("transition_scale") or 1.0)
    motions = camera.get("sequence") or ["static"]
    t_seq = trans.get("sequence") or ["fade"]
    t_mods = list(trans.get("modifiers") or [])

    base_dur = st.get("transition_duration")
    for i, s in enumerate(shots):
        if retime:
            s["duration"] = round(float(_pick(durations, i) or 3.0), 2)
        if re_motion:
            s["motion"] = _pick(motions, i) or "static"
        if re_transition:
            tid = _pick(t_seq, i) or "fade"
            if i == 0:
                tid = _pick(t_seq, 0) or "fade"
            dur = base_dur if base_dur is not None else round(
                effects.DEFAULT_TRANSITION_DURATION * t_scale, 2)
            s["transition"] = effects.normalize_transition(
                {"type": tid, "duration": dur, "modifiers": t_mods})

    # 字幕模式 → 样式预设
    if sub_mode.get("preset"):
        subs = dict(board.get("subtitles") or {})
        style_inner = dict(subs.get("style") or {})
        style_inner["preset"] = sub_mode["preset"]
        subs["style"] = style_inner
        board["subtitles"] = subs
    elif st["subtitle"] == "off":
        subs = dict(board.get("subtitles") or {})
        subs["enabled"] = False
        board["subtitles"] = subs

    st["film_modifiers"] = effects.film_modifiers(shots, st)
    board["style"] = st

    summary = (
        f"节奏「{rhythm.get('label')}」{beat_note}· 运镜「{camera.get('label')}」· "
        f"转场「{trans.get('label')}」· 调色「{effects.mode_option('grade', st['grade']).get('label')}」· "
        f"字幕「{sub_mode.get('label')}」"
    )
    return {"board": board, "summary": summary, "style": st}


def set_transition(board: dict, spec: dict, index: int | None = None) -> dict:
    """给单个/全部镜头换转场配方栈。"""
    spec = effects.normalize_transition(spec)
    shots = board.get("shots") or []
    if index is None:
        for s in shots:
            s["transition"] = dict(spec)
    elif 0 <= index < len(shots):
        shots[index]["transition"] = dict(spec)
    board["shots"] = shots
    return board


# --------------------------------------------------------------------------- #
# 自然语言指令解析
# --------------------------------------------------------------------------- #
_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _num(token: str) -> int | None:
    token = token.strip()
    if token.isdigit():
        return int(token)
    return _CN_NUM.get(token)


_RECIPE_WORDS = {
    "电商": "ecom_hot", "爆款": "ecom_hot", "科技": "tech_launch", "发布": "tech_launch",
    "电影": "cinema_story", "叙事": "cinema_story", "口播": "talking_head",
    "干货": "talking_head", "vlog": "vlog_light", "轻快": "vlog_light",
    "高端": "premium_quiet", "克制": "premium_quiet", "预告": "trailer",
    "纪录": "docu", "写实": "docu",
}
_RHYTHM_WORDS = {"均匀": "steady", "稳定": "steady", "钩子": "hook_first",
                 "渐快": "accelerando", "卡点": "beat_drop", "慢": "slow_burn",
                 "长镜": "one_shot", "一镜": "one_shot"}
_CAMERA_WORDS = {"静止": "static", "不动": "static", "缓推": "slow_push",
                 "推近": "slow_push", "缓拉": "slow_pull", "拉远": "slow_pull",
                 "ken": "kenburns", "推拉": "kenburns", "横移": "pan_mix",
                 "左右": "pan_mix"}
_TRANS_WORDS = {"硬切": "cut_system", "直切": "cut_system", "淡化": "soft",
                "柔和": "soft", "推滑": "dynamic", "动态": "dynamic",
                "数码": "tech", "像素": "tech", "黑场": "cinematic",
                "冲击": "impact", "卡点转场": "impact", "胶片": "vintage"}
_GRADE_WORDS = {"黑白": "mono", "灰色": "mono", "胶片": "film", "冷": "cool",
                "蓝": "cool", "暖": "warm", "提亮": "high_key", "干净": "high_key",
                "暗黑": "noir", "硬朗": "noir", "不调色": "none", "原色": "none"}
_SUB_WORDS = {"大字": "impact", "冲击字幕": "impact", "黑底": "boxed",
              "字幕条": "boxed", "电影字幕": "cinema", "等宽": "mono",
              "不要字幕": "off", "不要加字幕": "off", "白字": "clean"}

_MOD_WORDS = {
    "白闪": "whiteflash", "闪白": "whiteflash", "黑闪": "blackflash",
    "双闪": "doubleflash", "冲击": "zoom_punch", "推近一点": "zoom_punch",
    "震动": "shake_hit", "抖动": "shake_hit", "rgb": "rgb_burst",
    "错位": "rgb_burst", "模糊": "blur_punch", "旋转": "spin_tick",
    "颗粒": "grain", "暗角": "vignette", "黑边": "letterbox",
    "遮幅": "letterbox", "锐化": "sharpen", "手持": "handheld",
}


def parse_command(text: str) -> tuple[list[dict], str]:
    """返回 (ops, reply)。ops 由调用方真正写库。"""
    t = text.strip()
    low = t.lower()
    ops: list[dict] = []

    # 画幅
    if re.search(r"竖屏|9[:：]16|竖版", t):
        ops.append({"op": "set_ratio", "ratio": "9:16"})
    if re.search(r"横屏|16[:：]9|横版", t):
        ops.append({"op": "set_ratio", "ratio": "16:9"})
    if re.search(r"方形|1[:：]1", t):
        ops.append({"op": "set_ratio", "ratio": "1:1"})

    # 单个镜头的指令会在这之后单独处理；带「第N个镜头」时不要去改全片模式
    per_shot = bool(re.search(r"第\s*[0-9一二三四五六七八九十]+\s*(?:个)?\s*镜头", t))
    global_hint = bool(re.search(r"全部|所有|整体|统一|全片|风格|模式", t))

    # 风格配方 / 模式矩阵
    if re.search(r"风格|配方|套用|模板风格", t):
        for word, rid in _RECIPE_WORDS.items():
            if word in low:
                ops.append({"op": "apply_recipe", "recipe": rid})
                break

    # 每个维度都需要「维度关键词」或「全片性关键词」，否则就是单镜头指令
    dim_specs = [
        ("rhythm", _RHYTHM_WORDS, r"节奏|快慢|剪辑节奏"),
        ("camera", _CAMERA_WORDS, r"运镜|镜头运动"),
        ("transition", _TRANS_WORDS, r"转场"),
        ("grade", _GRADE_WORDS, r"调色|影调|色调|颜色|滤镜"),
        ("subtitle", _SUB_WORDS, r"字幕"),
    ]
    if not (per_shot and not global_hint):
        for mode, words, kw in dim_specs:
            if not (global_hint or re.search(kw, t)):
                continue
            for word, oid in words.items():
                if word in low:
                    ops.append({"op": "set_mode", "mode": mode, "option": oid})
                    break

    # 转场叠加层
    if re.search(r"叠加|特效|加个|加上|来点", t):
        for word, mid in _MOD_WORDS.items():
            if word in low:
                ops.append({"op": "add_modifier", "modifier": mid})
    if re.search(r"(取消|去掉|不要).*(转场)", t):
        ops.append({"op": "set_transition_all", "transition": "cut"})

    # 镜头增删
    if re.search(r"(加|添加|新增|再来).*(镜头|画面|素材)", t):
        m = re.search(r"(\d+(?:\.\d+)?)\s*秒", t)
        ops.append({"op": "add_shot", "duration": float(m.group(1)) if m else 3.0})
    m = re.search(r"(?:删除|去掉|移除)\s*第\s*([0-9一二三四五六七八九十]+)\s*(?:个)?\s*镜头", t)
    if m:
        idx = _num(m.group(1))
        if idx:
            ops.append({"op": "remove_shot", "index": idx - 1})

    # 单镜头运镜
    motion_map = {"推近": "zoom_in", "推进": "zoom_in", "放大": "zoom_in",
                  "拉远": "zoom_out", "缩小": "zoom_out",
                  "左移": "pan_left", "向左": "pan_left",
                  "右移": "pan_right", "向右": "pan_right",
                  "静止": "static", "不动": "static"}
    m = re.search(r"第\s*([0-9一二三四五六七八九十]+)\s*(?:个)?\s*镜头\s*(?:改成|换成|用)?\s*"
                  r"(推近|推进|放大|拉远|缩小|左移|向左|右移|向右|静止|不动)", t)
    if m:
        idx = _num(m.group(1))
        if idx:
            ops.append({"op": "set_motion", "index": idx - 1, "motion": motion_map[m.group(2)]})

    # 单镜头时长
    m = re.search(r"第\s*([0-9一二三四五六七八九十]+)\s*(?:个)?\s*镜头\s*(\d+(?:\.\d+)?)\s*秒", t)
    if m:
        idx = _num(m.group(1))
        if idx:
            ops.append({"op": "set_duration", "index": idx - 1, "duration": float(m.group(2))})

    # 配乐音量
    m = re.search(r"(?:配乐|音乐|音量).*?(\d{1,3})\s*%", t)
    if m:
        ops.append({"op": "set_music_volume", "volume": max(0.0, min(1.0, int(m.group(1)) / 100))})

    # 字幕
    if re.search(r"(识别|生成|添加|做).{0,4}字幕", t):
        ops.append({"op": "open_subtitles"})

    # 渲染
    if re.search(r"渲染|出片|生成视频|导出成片|开剪|开始剪", t):
        ops.append({"op": "render"})

    if not ops:
        return [], (
            "我可以真的改片。试试：\n"
            "· 风格：「套用电商爆款风格」「换成电影叙事」\n"
            "· 模式：「节奏改成卡点」「全部缓推」「调色改黑白」「字幕用大字」\n"
            "· 叠加：「加个白闪」「来点颗粒和暗角」\n"
            "· 镜头：「第2个镜头推近」「第1个镜头改成4秒」「删除第3个镜头」\n"
            "· 其它：「换成竖屏」「配乐音量 20%」「识别字幕」「渲染出片」"
        )

    labels: list[str] = []
    for o in ops:
        k = o["op"]
        if k == "set_ratio":
            labels.append(f"画幅 → {o['ratio']}")
        elif k == "apply_recipe":
            r = next((x for x in effects.RECIPES if x["id"] == o["recipe"]), None)
            labels.append(f"风格配方 → {r['label'] if r else o['recipe']}")
        elif k == "set_mode":
            opt = effects.mode_option(o["mode"], o["option"])
            labels.append(f"{effects.MODES[o['mode']]['label']} → {opt.get('label')}")
        elif k == "add_modifier":
            mod = effects.MODIFIER_MAP.get(o["modifier"])
            labels.append(f"叠加 {mod['label'] if mod else o['modifier']}")
        elif k == "add_shot":
            labels.append(f"新增镜头（{o['duration']}s）")
        elif k == "remove_shot":
            labels.append(f"删除第 {o['index'] + 1} 个镜头")
        elif k == "set_motion":
            labels.append(f"第 {o['index'] + 1} 个镜头 → {MOTION_CN.get(o['motion'], o['motion'])}")
        elif k == "set_duration":
            labels.append(f"第 {o['index'] + 1} 个镜头 → {o['duration']}s")
        elif k == "set_transition_all":
            labels.append("全部转场 → 硬切")
        elif k == "set_music_volume":
            labels.append(f"配乐音量 → {int(o['volume'] * 100)}%")
        elif k == "open_subtitles":
            labels.append("打开字幕面板")
        elif k == "render":
            labels.append("开始真实渲染")
    return ops, "已执行：" + "；".join(labels) + "。"


def apply_preset(board: dict, preset_id: str) -> tuple[dict, str]:
    """兼容旧接口：现在指向风格配方。"""
    st = effects.style_from_recipe(preset_id)
    if not st:
        return board, "未知配方"
    res = apply_style(board, st)
    return res["board"], f"已套用配方：{res['summary']}"
