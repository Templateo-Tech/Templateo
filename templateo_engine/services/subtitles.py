"""Subtitle engine — segment hygiene, SRT export, ASS burn-in with style presets.

三种字幕来源，界面上必须区分清楚：
  * ``asr``    — FireRedASR 真实识别（时间轴来自 ffmpeg 静音切分，见 services/asr.py）
  * ``script`` — 已有文稿，按字长比例分配时间（诚实标注为「按稿分配」）
  * ``manual`` — 用户手工逐条编辑

样式走「预设 + 覆盖」：预设给一套安全默认，用户/前端可在 style 里覆盖任意字段。
"""
from __future__ import annotations

import re

_CJK = re.compile(r"[\u4e00-\u9fff]")
_SENT_SPLIT = re.compile(r"(?<=[。！？!?；;…\.])")
_BREAK_OK = "，,、。！？!?；;：:…—）)》」』】 "


# --------------------------------------------------------------------------- #
# style presets
# --------------------------------------------------------------------------- #
STYLE_PRESETS: list[dict] = [
    {
        "id": "clean", "label": "简洁白字",
        "desc": "细描边白字，短视频通用，不抢画面",
        "style": {"font": "Source Han Sans SC", "font_size_pct": 4.2, "color": "#FFFFFF",
                  "outline": 2, "outline_color": "#000000", "shadow": 0,
                  "position": "bottom", "margin_pct": 9, "bold": True,
                  "max_chars": 14, "fade": 120, "box": False},
    },
    {
        "id": "impact", "label": "大字冲击",
        "desc": "超大字重 + 厚描边，口播卡点",
        "style": {"font": "Source Han Sans SC Heavy", "font_size_pct": 6.4, "color": "#FFFFFF",
                  "outline": 4, "outline_color": "#000000", "shadow": 1,
                  "position": "middle", "margin_pct": 6, "bold": True,
                  "max_chars": 9, "fade": 80, "box": False},
    },
    {
        "id": "boxed", "label": "黑底字幕条",
        "desc": "实心底衬条，任何画面都读得清",
        "style": {"font": "Source Han Sans SC", "font_size_pct": 4.0, "color": "#FFFFFF",
                  "outline": 0, "outline_color": "#000000", "shadow": 0,
                  "position": "bottom", "margin_pct": 8, "bold": True,
                  "max_chars": 13, "fade": 100, "box": True, "box_color": "#000000",
                  "box_alpha": 0.62},
    },
    {
        "id": "cinema", "label": "电影字幕",
        "desc": "小字、无描边、贴底，纪录片感",
        "style": {"font": "Source Han Serif SC", "font_size_pct": 3.4, "color": "#F2F2F2",
                  "outline": 1, "outline_color": "#000000", "shadow": 0,
                  "position": "bottom", "margin_pct": 6.5, "bold": False,
                  "max_chars": 18, "fade": 160, "box": False},
    },
    {
        "id": "top", "label": "顶部提示条",
        "desc": "放画面上方，给底部留出产品/动作",
        "style": {"font": "Source Han Sans SC", "font_size_pct": 3.8, "color": "#FFFFFF",
                  "outline": 2, "outline_color": "#000000", "shadow": 0,
                  "position": "top", "margin_pct": 8, "bold": True,
                  "max_chars": 16, "fade": 120, "box": False},
    },
    {
        "id": "mono", "label": "等宽标注",
        "desc": "等宽字体 + 大写，科技/参数感",
        "style": {"font": "Cascadia Mono", "font_size_pct": 3.6, "color": "#FFFFFF",
                  "outline": 2, "outline_color": "#000000", "shadow": 0,
                  "position": "bottom", "margin_pct": 8, "bold": False,
                  "max_chars": 20, "fade": 90, "box": False, "uppercase": True},
    },
    {
        "id": "karaoke", "label": "卡拉OK逐字",
        "desc": "按真实音节对齐逐字高亮，需先做 AI 识别（逐字时间来自音频）",
        "style": {"font": "Source Han Sans SC", "font_size_pct": 5.2, "color": "#FFFFFF",
                  "outline": 3, "outline_color": "#000000", "shadow": 1,
                  "position": "bottom", "margin_pct": 10, "bold": True,
                  "max_chars": 11, "fade": 80, "box": False,
                  "karaoke": True, "karaoke_unsung_alpha": 0x78},
    },
]
STYLE_PRESET_MAP = {p["id"]: p for p in STYLE_PRESETS}
DEFAULT_STYLE_ID = "clean"


def resolve_style(raw: dict | str | None, height: int) -> dict:
    """把预设 id / 部分覆盖字段合成完整样式。"""
    raw = raw or {}
    if isinstance(raw, str):
        raw = {"preset": raw}
    preset_id = raw.get("preset") or DEFAULT_STYLE_ID
    base = dict(STYLE_PRESET_MAP.get(preset_id, STYLE_PRESET_MAP[DEFAULT_STYLE_ID])["style"])
    base["preset"] = preset_id if preset_id in STYLE_PRESET_MAP else DEFAULT_STYLE_ID

    pct = raw.get("font_size_pct")
    if raw.get("font_size"):
        base["font_size"] = int(raw["font_size"])
    elif pct:
        base["font_size"] = max(16, int(height * float(pct) / 100))
    else:
        base["font_size"] = max(16, int(height * float(base.get("font_size_pct", 4.2)) / 100))

    for k in ("font", "color", "outline_color", "position", "max_chars",
              "uppercase", "box", "box_color", "box_alpha", "line_spacing",
              "karaoke", "karaoke_unsung_alpha"):
        if raw.get(k) is not None:
            base[k] = raw[k]
    for k in ("outline", "shadow"):
        if raw.get(k) is not None:
            base[k] = int(raw[k])
    if raw.get("bold") is not None:
        base["bold"] = bool(raw["bold"])
    if raw.get("margin_v") is not None:
        base["margin_v"] = int(raw["margin_v"])
    elif raw.get("margin_pct") is not None:
        base["margin_v"] = int(height * float(raw["margin_pct"]) / 100)
    else:
        base["margin_v"] = int(height * float(base.get("margin_pct", 8)) / 100)
    if raw.get("fade") is not None:
        base["fade"] = int(raw["fade"])
    base["width"] = int(raw.get("width") or 0)
    return base


# --------------------------------------------------------------------------- #
# timing helpers
# --------------------------------------------------------------------------- #
def _ts_srt(t: float) -> str:
    ms = int(round(max(0.0, t) * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _ts_ass(t: float) -> str:
    cs = int(round(max(0.0, t) * 100))
    h, cs = divmod(cs, 360_000)
    m, cs = divmod(cs, 6_000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def split_sentences(text: str) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    parts = [p.strip() for p in _SENT_SPLIT.split(text) if p and p.strip()]
    if len(parts) <= 1:
        parts = [p.strip() for p in re.split(r"[，,、]\s*", text) if p.strip()]
    return parts or [text]


def allocate_timing(pieces: list[str], total: float, min_dur: float = 0.6) -> list[dict]:
    """按「字长比例」把 total 秒分配给 pieces。这是**估算**，不是识别时间戳。"""
    pieces = [p for p in pieces if p]
    if not pieces or total <= 0:
        return []
    weights = [max(1, len(_CJK.findall(p)) or len(p)) for p in pieces]
    ssum = sum(weights)
    segs: list[dict] = []
    cursor = 0.0
    for i, (p, w) in enumerate(zip(pieces, weights)):
        share = total * (w / ssum)
        dur = max(min_dur, share)
        start = cursor
        end = min(total, cursor + dur)
        if i == len(pieces) - 1:
            end = total
        segs.append({"start": round(start, 3), "end": round(end, 3),
                     "text": p, "precision": "estimated"})
        cursor = end
        if cursor >= total:
            break
    return segs


def normalize_segments(segs: list[dict], total: float | None = None,
                       min_dur: float = 0.35) -> list[dict]:
    """排序、去空、修重叠、卡最短时长。"""
    clean: list[dict] = []
    for s in segs or []:
        try:
            st = max(0.0, float(s.get("start", 0)))
            en = float(s.get("end", 0))
        except (TypeError, ValueError):
            continue
        text = (s.get("text") or "").strip()
        if not text:
            continue
        if total:
            st = min(st, total)
            en = min(max(en, st + 0.1), total)
        if en <= st:
            en = st + min_dur
        clean.append({"start": round(st, 3), "end": round(en, 3), "text": text,
                      "precision": s.get("precision") or "manual",
                      "chars": s.get("chars") or None,
                      "char_precision": s.get("char_precision") or None})
    clean.sort(key=lambda x: x["start"])
    for i in range(1, len(clean)):
        if clean[i]["start"] < clean[i - 1]["end"]:
            clean[i]["start"] = round(clean[i - 1]["end"] + 0.01, 3)
        if clean[i]["end"] <= clean[i]["start"]:
            clean[i]["end"] = round(clean[i]["start"] + min_dur, 3)
    return clean


def wrap_text(text: str, max_chars: int) -> str:
    """中文按字数断行，拉丁按空格断行，避免 ASS 自动换行到画面外。"""
    text = (text or "").replace("\r", "").strip()
    if not text or max_chars <= 0:
        return text
    lines: list[str] = []
    for para in text.split("\n"):
        buf = ""
        for ch in para:
            buf += ch
            if len(buf) >= max_chars and ch in _BREAK_OK:
                lines.append(buf.strip())
                buf = ""
            elif len(buf) >= max_chars + 6:   # 一直没有可断点，硬断
                lines.append(buf.strip())
                buf = ""
        if buf.strip():
            lines.append(buf.strip())
    return "\\N".join(lines[:3])   # 最多 3 行


# --------------------------------------------------------------------------- #
# exporters
# --------------------------------------------------------------------------- #
def to_srt(segs: list[dict], max_chars: int = 0) -> str:
    lines = []
    for i, s in enumerate(segs, 1):
        text = wrap_text(s["text"], max_chars).replace("\\N", "\n") if max_chars else s["text"]
        lines.append(str(i))
        lines.append(f"{_ts_srt(s['start'])} --> {_ts_srt(s['end'])}")
        lines.append(text)
        lines.append("")
    return "\n".join(lines)


def _ass_color(hexrgb: str, alpha: int = 0) -> str:
    h = (hexrgb or "#FFFFFF").lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H{alpha:02X}{b}{g}{r}".upper()


POSITION_ALIGN = {"bottom": 2, "middle": 5, "top": 8}


def _karaoke_text(seg: dict, max_chars: int) -> str:
    """把逐字时间编译成 ASS 卡拉OK标签（\\kf 逐字扫色）。"""
    chars = seg.get("chars") or []
    if not chars:
        return ""
    parts: list[str] = []
    line_len = 0
    for ch in chars:
        try:
            dur = max(1, int(round((float(ch["e"]) - float(ch["s"])) * 100)))
        except (KeyError, TypeError, ValueError):
            dur = 10
        c = str(ch.get("c") or "")
        if c in ("{", "}"):
            c = "\\" + c
        if line_len >= max_chars and c not in ("，", "。", "、", "）"):
            parts.append("\\N")
            line_len = 0
        parts.append(f"{{\\kf{dur}}}{c}")
        line_len += 1
    return "".join(parts)


def to_ass(segs: list[dict], width: int, height: int, style: dict | None = None) -> str:
    st = resolve_style(style, height)
    size = int(st["font_size"])
    color = _ass_color(st.get("color") or "#FFFFFF")
    outline_color = _ass_color(st.get("outline_color") or "#000000")
    bold = -1 if st.get("bold", True) else 0
    align = POSITION_ALIGN.get(st.get("position") or "bottom", 2)
    margin_v = int(st.get("margin_v") or height * 0.08)
    outline_w = int(st.get("outline") or 0)
    shadow = int(st.get("shadow") or 0)
    font = st.get("font") or "Source Han Sans SC"
    max_chars = int(st.get("max_chars") or 14)
    fade = int(st.get("fade") or 0)
    box = bool(st.get("box"))
    border_style = 3 if box else 1
    karaoke = bool(st.get("karaoke"))
    if karaoke:
        # 未唱到的字用半透明同色，唱到的用主色（ASS 的 Primary=已唱）
        secondary = _ass_color(st.get("color") or "#FFFFFF",
                               int(st.get("karaoke_unsung_alpha") or 0x78))
    else:
        secondary = "&H000000FF"
    back_color = _ass_color(st.get("box_color") or "#000000")
    # ASS 的 alpha 是「透明度」，0 = 不透明
    box_alpha = int(round((1.0 - float(st.get("box_alpha", 0.62))) * 255))
    back_color = _ass_color(st.get("box_color") or "#000000", box_alpha)
    side_margin = max(24, int(width * 0.06))

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 2
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font},{size},{color},{secondary},{outline_color},{back_color},{bold},0,0,0,100,100,0,0,{border_style},{outline_w},{shadow},{align},{side_margin},{side_margin},{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    body = []
    for s in segs:
        text = s["text"]
        if st.get("uppercase"):
            text = text.upper()
        if karaoke and s.get("chars"):
            text = _karaoke_text(s, max_chars)
        else:
            text = wrap_text(text, max_chars).replace("{", "\\{").replace("}", "\\}")
        tags = ""
        if fade > 0:
            tags += f"\\fad({fade},{fade})"
        if tags:
            text = "{" + tags + "}" + text
        body.append(
            f"Dialogue: 0,{_ts_ass(s['start'])},{_ts_ass(s['end'])},Default,,0,0,0,,{text}"
        )
    return header + "\n".join(body) + "\n"


def write_files(segs: list[dict], out_dir, stem: str,
                width: int, height: int, style: dict | None = None,
                want_srt: bool = True, want_ass: bool = True) -> dict:
    from pathlib import Path

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    st = resolve_style(style, height)
    paths = {}
    if want_srt:
        p = out_dir / f"{stem}.srt"
        p.write_text(to_srt(segs, int(st.get("max_chars") or 0)), encoding="utf-8")
        paths["srt"] = str(p)
    if want_ass:
        p = out_dir / f"{stem}.ass"
        p.write_text(to_ass(segs, width, height, st), encoding="utf-8")
        paths["ass"] = str(p)
    return paths
