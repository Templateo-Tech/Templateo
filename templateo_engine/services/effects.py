"""Creative system — 转场配方栈 × 五维模式矩阵.

设计目标（这是「可创作」而不是「三种转场」的核心）
--------------------------------------------------
1. **配方栈（Recipe stack）**：一个转场 = 基础 xfade 类型 + 时长 + 若干叠加层。
   叠加层是时间窗特效（白闪、冲击推近、掌机震动、RGB 错位、模糊冲击…），
   全部由 ffmpeg 滤镜实现，所以叫「纯系统转场」——不依赖任何 AI，结果可复现。

2. **五维模式矩阵（Mode matrix）**：一部片子的风格 = 节奏 × 运镜 × 转场 × 调色 × 字幕
   每维是一个可选「模式」，任意组合成一套风格；组合结果可以另存为「风格配方」。

3. **诚实映射**：每一项都对应一条真实 ffmpeg 滤镜/表达式，没有假的 UI 选项。

灵感与分类参考了 video-shotcraft（Apache-2.0）的镜头/转场分类法，
但这里落地的是 ffmpeg 滤镜图，不是 Remotion 组件。见官网「开源鸣谢」。
"""
from __future__ import annotations

from pathlib import Path

# --------------------------------------------------------------------------- #
# 1. 基础转场（id -> xfade transition 名）。"cut" = 硬切，不占用时长。
# --------------------------------------------------------------------------- #
TRANSITIONS: list[dict] = [
    # 基础 / 系统默认
    {"id": "cut", "xfade": None, "label": "硬切", "cat": "基础", "desc": "零时长直切，节奏最硬"},
    {"id": "fade", "xfade": "fade", "label": "交叉淡化", "cat": "基础", "desc": "最通用的柔和过渡"},
    {"id": "fadeblack", "xfade": "fadeblack", "label": "黑场过渡", "cat": "基础", "desc": "经黑场再起，段落感强"},
    {"id": "fadewhite", "xfade": "fadewhite", "label": "白场过渡", "cat": "基础", "desc": "过曝白场，明亮轻快"},
    {"id": "dissolve", "xfade": "dissolve", "label": "溶解", "cat": "基础", "desc": "噪点溶解，胶片感"},
    {"id": "fadegrays", "xfade": "fadegrays", "label": "灰度过渡", "cat": "基础", "desc": "经灰场过渡，克制"},
    {"id": "fadefast", "xfade": "fadefast", "label": "快速淡化", "cat": "基础", "desc": "短促淡入，卡点可用"},
    {"id": "fadeslow", "xfade": "fadeslow", "label": "缓速淡化", "cat": "基础", "desc": "长淡，抒情段落"},
    # 擦除
    {"id": "wipeleft", "xfade": "wipeleft", "label": "左擦除", "cat": "擦除", "desc": "自右向左揭示"},
    {"id": "wiperight", "xfade": "wiperight", "label": "右擦除", "cat": "擦除", "desc": "自左向右揭示"},
    {"id": "wipeup", "xfade": "wipeup", "label": "上擦除", "cat": "擦除", "desc": "自下向上揭示"},
    {"id": "wipedown", "xfade": "wipedown", "label": "下擦除", "cat": "擦除", "desc": "自上向下揭示"},
    {"id": "wipetl", "xfade": "wipetl", "label": "左上擦除", "cat": "擦除", "desc": "对角擦除"},
    {"id": "wipetr", "xfade": "wipetr", "label": "右上擦除", "cat": "擦除", "desc": "对角擦除"},
    {"id": "wipebl", "xfade": "wipebl", "label": "左下擦除", "cat": "擦除", "desc": "对角擦除"},
    {"id": "wipebr", "xfade": "wipebr", "label": "右下擦除", "cat": "擦除", "desc": "对角擦除"},
    # 滑动 / 推
    {"id": "slideleft", "xfade": "slideleft", "label": "左推入", "cat": "滑动", "desc": "画面整体左移，空间连贯"},
    {"id": "slideright", "xfade": "slideright", "label": "右推入", "cat": "滑动", "desc": "画面整体右移"},
    {"id": "slideup", "xfade": "slideup", "label": "上推入", "cat": "滑动", "desc": "画面整体上移"},
    {"id": "slidedown", "xfade": "slidedown", "label": "下推入", "cat": "滑动", "desc": "画面整体下移"},
    {"id": "coverleft", "xfade": "coverleft", "label": "左覆盖", "cat": "滑动", "desc": "新画面上盖"},
    {"id": "coverright", "xfade": "coverright", "label": "右覆盖", "cat": "滑动", "desc": "新画面上盖"},
    {"id": "revealleft", "xfade": "revealleft", "label": "左揭示", "cat": "滑动", "desc": "旧画面退出"},
    {"id": "revealright", "xfade": "revealright", "label": "右揭示", "cat": "滑动", "desc": "旧画面退出"},
    {"id": "smoothleft", "xfade": "smoothleft", "label": "平滑左移", "cat": "滑动", "desc": "带缓动的位移"},
    {"id": "smoothright", "xfade": "smoothright", "label": "平滑右移", "cat": "滑动", "desc": "带缓动的位移"},
    {"id": "smoothup", "xfade": "smoothup", "label": "平滑上移", "cat": "滑动", "desc": "带缓动的位移"},
    {"id": "smoothdown", "xfade": "smoothdown", "label": "平滑下移", "cat": "滑动", "desc": "带缓动的位移"},
    # 遮罩 / 形状
    {"id": "circlecrop", "xfade": "circlecrop", "label": "圆形裁切", "cat": "遮罩", "desc": "圆形收缩切换"},
    {"id": "circleopen", "xfade": "circleopen", "label": "圆形展开", "cat": "遮罩", "desc": "圆形从中心扩散"},
    {"id": "circleclose", "xfade": "circleclose", "label": "圆形收拢", "cat": "遮罩", "desc": "圆形向中心收"},
    {"id": "rectcrop", "xfade": "rectcrop", "label": "矩形裁切", "cat": "遮罩", "desc": "矩形窗户式"},
    {"id": "horzopen", "xfade": "horzopen", "label": "横向展开", "cat": "遮罩", "desc": "横向开窗"},
    {"id": "horzclose", "xfade": "horzclose", "label": "横向收拢", "cat": "遮罩", "desc": "横向收窗"},
    {"id": "vertopen", "xfade": "vertopen", "label": "纵向展开", "cat": "遮罩", "desc": "纵向开窗"},
    {"id": "vertclose", "xfade": "vertclose", "label": "纵向收拢", "cat": "遮罩", "desc": "纵向收窗"},
    {"id": "radial", "xfade": "radial", "label": "径向扫过", "cat": "遮罩", "desc": "雷达式扫过"},
    # 形变
    {"id": "squeezeh", "xfade": "squeezeh", "label": "横向挤压", "cat": "形变", "desc": "横向挤压切换"},
    {"id": "squeezev", "xfade": "squeezev", "label": "纵向挤压", "cat": "形变", "desc": "纵向挤压切换"},
    {"id": "zoomin", "xfade": "zoomin", "label": "推近融合", "cat": "形变", "desc": "推进穿过，能量足"},
    {"id": "distance", "xfade": "distance", "label": "距离融合", "cat": "形变", "desc": "远近交替"},
    # 切片 / 风格化
    {"id": "hlslice", "xfade": "hlslice", "label": "横向切片", "cat": "切片", "desc": "条状切片位移"},
    {"id": "hrslice", "xfade": "hrslice", "label": "横向反向切片", "cat": "切片", "desc": "条状切片位移"},
    {"id": "vuslice", "xfade": "vuslice", "label": "纵向切片", "cat": "切片", "desc": "竖条切片位移"},
    {"id": "vdslice", "xfade": "vdslice", "label": "纵向反向切片", "cat": "切片", "desc": "竖条切片位移"},
    {"id": "pixelize", "xfade": "pixelize", "label": "像素化", "cat": "风格化", "desc": "像素块过渡，数码感"},
    {"id": "hblur", "xfade": "hblur", "label": "运动模糊", "cat": "风格化", "desc": "横向拖影"},
    {"id": "diagtl", "xfade": "diagtl", "label": "左上对角", "cat": "风格化", "desc": "对角擦除"},
    {"id": "diagtr", "xfade": "diagtr", "label": "右上对角", "cat": "风格化", "desc": "对角擦除"},
    {"id": "diagbl", "xfade": "diagbl", "label": "左下对角", "cat": "风格化", "desc": "对角擦除"},
    {"id": "diagbr", "xfade": "diagbr", "label": "右下对角", "cat": "风格化", "desc": "对角擦除"},
]
TRANSITION_MAP = {t["id"]: t for t in TRANSITIONS}
XFADE = {t["id"]: t["xfade"] for t in TRANSITIONS}
TRANSITION_LABEL = {t["id"]: t["label"] for t in TRANSITIONS}
TRANSITION_CATEGORIES: list[str] = []
for _t in TRANSITIONS:
    if _t["cat"] not in TRANSITION_CATEGORIES:
        TRANSITION_CATEGORIES.append(_t["cat"])

# --------------------------------------------------------------------------- #
# 2. 叠加层（配方栈的「层」）
#    scope="transition" 绑在衔接点；scope="film" 全片生效
# --------------------------------------------------------------------------- #
MODIFIERS: list[dict] = [
    # —— 衔接点叠加层 ——
    {"id": "whiteflash", "label": "白闪脉冲", "scope": "transition", "impl": "flash",
     "color": "white", "dur": 0.22, "desc": "衔接点闪白，卡点/转场强化"},
    {"id": "blackflash", "label": "黑闪", "scope": "transition", "impl": "flash",
     "color": "black", "dur": 0.16, "desc": "衔接点压黑，硬朗利落"},
    {"id": "doubleflash", "label": "双闪", "scope": "transition", "impl": "strobe",
     "color": "white", "dur": 0.30, "desc": "两次短闪，预告片气质"},
    {"id": "zoom_punch", "label": "冲击推近", "scope": "transition", "impl": "zoom_punch",
     "dur": 0.34, "power": 0.075, "desc": "瞬间放大回弹，能量感"},
    {"id": "shake_hit", "label": "掌机震动", "scope": "transition", "impl": "shake",
     "dur": 0.30, "power": 10, "desc": "衔接点轻震，手持拍摄感"},
    {"id": "rgb_burst", "label": "数码撕裂", "scope": "transition", "impl": "rgb",
     "dur": 0.22, "desc": "饱和度尖峰＋噪点爆发＋横向抖动，科技/故障风"},
    {"id": "blur_punch", "label": "模糊冲击", "scope": "transition", "impl": "blur",
     "dur": 0.24, "power": 14, "desc": "短暂失焦再合焦"},
    {"id": "spin_tick", "label": "微旋转", "scope": "transition", "impl": "rotate",
     "dur": 0.30, "power": 1.6, "desc": "极轻微旋转，打破呆板"},
    # —— 全片叠加层 ——
    {"id": "grain", "label": "胶片颗粒", "scope": "film", "desc": "全片细噪点，去数码感"},
    {"id": "vignette", "label": "暗角", "scope": "film", "desc": "边缘压暗，视线集中"},
    {"id": "rgb_shift", "label": "全片色差", "scope": "film", "desc": "轻微 RGB 偏移，科技风"},
    {"id": "soft_focus", "label": "柔焦", "scope": "film", "desc": "轻微高斯模糊，梦幻"},
    {"id": "contrast", "label": "对比增强", "scope": "film", "desc": "黑位与通透度提升"},
    {"id": "handheld", "label": "手持呼吸", "scope": "film", "desc": "全片极轻微位移，纪实感"},
    {"id": "letterbox", "label": "电影遮幅", "scope": "film", "desc": "上下加黑边，宽银幕"},
    {"id": "sharpen", "label": "锐化", "scope": "film", "desc": "细节更硬，适合产品展示"},
    {"id": "progress_bar", "label": "进度条", "scope": "film", "desc": "顶部细进度条，教程/长视频可读性"},
    {"id": "corner_badge", "label": "角标文字", "scope": "film", "desc": "右上角品牌/栏目角标（用项目标题）"},
]
MODIFIER_MAP = {m["id"]: m for m in MODIFIERS}
MODIFIER_IDS = set(MODIFIER_MAP)
TRANSITION_MODIFIERS = {m["id"] for m in MODIFIERS if m["scope"] == "transition"}
FILM_MODIFIERS = {m["id"] for m in MODIFIERS if m["scope"] == "film"}

# --------------------------------------------------------------------------- #
# 3. 五维模式矩阵
# --------------------------------------------------------------------------- #
MODES: dict[str, dict] = {
    "rhythm": {
        "label": "节奏", "desc": "决定镜头时长曲线与转场快慢",
        "options": [
            {"id": "steady", "label": "均匀稳定", "desc": "每个镜头等长，最稳",
             "durations": [3.0], "transition_scale": 1.0},
            {"id": "hook_first", "label": "前三秒钩子", "desc": "开头短切，之后放缓",
             "durations": [1.6, 2.0], "transition_scale": 0.8},
            {"id": "accelerando", "label": "渐快推进", "desc": "越到后面切得越快",
             "durations": [3.6, 3.2, 2.8, 2.4, 2.0, 1.7], "transition_scale": 0.9},
            {"id": "beat_drop", "label": "卡点点缀", "desc": "长短交替，卡点处短切",
             "durations": [2.2, 1.5, 2.6, 1.4], "transition_scale": 0.7},
            {"id": "slow_burn", "label": "慢燃叙事", "desc": "长镜头，情绪铺陈",
             "durations": [4.5, 4.0], "transition_scale": 1.5},
            {"id": "one_shot", "label": "一镜到底感", "desc": "单镜头长停留，靠转场叙事",
             "durations": [6.0], "transition_scale": 1.8},
            {"id": "beat_sync", "label": "卡点对齐", "desc": "按 BGM 节拍点分配镜头时长（需先做节拍检测）",
             "durations": [], "transition_scale": 0.4, "beat_sync": True,
             "beats_per_shot": 2},
        ],
    },
    "camera": {
        "label": "运镜", "desc": "决定每个镜头的运动方式",
        "options": [
            {"id": "static", "label": "静止", "desc": "不做运动，纯剪辑", "sequence": ["static"]},
            {"id": "slow_push", "label": "缓推", "desc": "全部缓慢推近，凝重",
             "sequence": ["zoom_in"]},
            {"id": "slow_pull", "label": "缓拉", "desc": "全部缓慢拉远，收束感",
             "sequence": ["zoom_out"]},
            {"id": "kenburns", "label": "Ken Burns", "desc": "推拉交替，图片素材首选",
             "sequence": ["zoom_in", "zoom_out", "zoom_in", "pan_right"]},
            {"id": "pan_mix", "label": "横移交切", "desc": "左右横移交替，空间连续",
             "sequence": ["pan_left", "pan_right"]},
            {"id": "punch_cycle", "label": "推近起手", "desc": "奇数推近偶数静止，强调重点",
             "sequence": ["zoom_in", "static"]},
        ],
    },
    "transition": {
        "label": "转场模式", "desc": "决定所有衔接点用什么转场（纯系统生成）",
        "options": [
            {"id": "cut_system", "label": "硬切为主", "desc": "零时长直切，节奏优先",
             "sequence": ["cut"], "modifiers": []},
            {"id": "soft", "label": "柔和淡化", "desc": "淡化/溶解交替，叙事稳",
             "sequence": ["fade", "dissolve", "fadeblack"], "modifiers": []},
            {"id": "dynamic", "label": "动态推滑", "desc": "推入/覆盖/挤压，能量足",
             "sequence": ["slideleft", "slideright", "squeezeh", "smoothup"],
             "modifiers": ["zoom_punch"]},
            {"id": "tech", "label": "科技数码", "desc": "像素化 + 切片 + RGB 错位",
             "sequence": ["pixelize", "hlslice", "vuslice", "zoomin"],
             "modifiers": ["rgb_burst"]},
            {"id": "cinematic", "label": "电影段落", "desc": "黑场 + 圆形，章节感",
             "sequence": ["fadeblack", "circlecrop", "fadegrays"],
             "modifiers": ["blackflash"]},
            {"id": "impact", "label": "冲击卡点", "desc": "硬切 + 冲击推近 + 白闪",
             "sequence": ["cut", "zoomin", "squeezev"],
             "modifiers": ["zoom_punch", "whiteflash"]},
            {"id": "vintage", "label": "胶片叠化", "desc": "溶解 + 灰度 + 颗粒感",
             "sequence": ["dissolve", "fadegrays", "fadeslow"],
             "modifiers": ["blur_punch"]},
        ],
    },
    "grade": {
        "label": "调色", "desc": "全片影调，叠在画面上",
        "options": [
            {"id": "none", "label": "不调色", "desc": "保留原始色彩", "chain": []},
            {"id": "mono", "label": "黑白", "desc": "去色 + 提升对比，高级克制",
             "chain": ["hue=s=0", "eq=contrast=1.08:brightness=0.01"]},
            {"id": "film", "label": "胶片", "desc": "低对比暖调 + 颗粒",
             "chain": ["curves=preset=vintage", "noise=alls=6:allf=t+u"]},
            {"id": "cool", "label": "冷调科技", "desc": "偏蓝冷调，数码产品",
             "chain": ["colorbalance=rs=-0.06:bs=0.08:gm=0.02",
                       "eq=contrast=1.10:saturation=0.96"]},
            {"id": "warm", "label": "暖调人像", "desc": "暖肤色，口播/生活",
             "chain": ["colorbalance=rs=0.07:gs=0.02:bs=-0.05",
                       "eq=saturation=1.06:contrast=1.02"]},
            {"id": "high_key", "label": "高调干净", "desc": "提亮降对比，电商白净",
             "chain": ["eq=brightness=0.06:contrast=0.96:saturation=1.04"]},
            {"id": "noir", "label": "暗黑硬朗", "desc": "压暗拉对比，力量感",
             "chain": ["eq=brightness=-0.04:contrast=1.22:saturation=0.88",
                       "vignette=PI/4.6"]},
        ],
    },
    "subtitle": {
        "label": "字幕模式", "desc": "字幕样式预设（内容来自 AI 识别或文稿）",
        "options": [
            {"id": "off", "label": "不加字幕", "desc": "不烧录", "preset": None},
            {"id": "clean", "label": "简洁白字", "desc": "通用短视频", "preset": "clean"},
            {"id": "impact", "label": "大字冲击", "desc": "口播卡点", "preset": "impact"},
            {"id": "boxed", "label": "黑底字幕条", "desc": "画面复杂时保证可读", "preset": "boxed"},
            {"id": "cinema", "label": "电影字幕", "desc": "小字贴底", "preset": "cinema"},
            {"id": "mono", "label": "等宽标注", "desc": "参数/科技感", "preset": "mono"},
        ],
    },
}

MODE_IDS = list(MODES.keys())


def mode_option(mode: str, option_id: str | None) -> dict:
    opts = MODES.get(mode, {}).get("options", [])
    for o in opts:
        if o["id"] == option_id:
            return o
    return opts[0] if opts else {}


def has_option(mode: str, option_id: str | None) -> bool:
    return any(o["id"] == option_id for o in MODES.get(mode, {}).get("options", []))


# --------------------------------------------------------------------------- #
# 4. 风格配方（矩阵组合的预设，一键铺满全片）
# --------------------------------------------------------------------------- #
RECIPES: list[dict] = [
    {"id": "ecom_hot", "label": "电商爆款", "desc": "短切 + 冲击推近 + 大字幕，转化导向",
     "style": {"rhythm": "beat_drop", "camera": "punch_cycle", "transition": "impact",
               "grade": "high_key", "subtitle": "impact"}},
    {"id": "tech_launch", "label": "科技发布", "desc": "像素切片 + 冷调 + 等宽字幕",
     "style": {"rhythm": "hook_first", "camera": "slow_push", "transition": "tech",
               "grade": "cool", "subtitle": "mono"}},
    {"id": "cinema_story", "label": "电影叙事", "desc": "黑场段落 + 胶片 + 电影字幕",
     "style": {"rhythm": "slow_burn", "camera": "kenburns", "transition": "cinematic",
               "grade": "film", "subtitle": "cinema"}},
    {"id": "talking_head", "label": "口播干货", "desc": "稳定节奏 + 缓推 + 黑底字幕",
     "style": {"rhythm": "steady", "camera": "slow_push", "transition": "soft",
               "grade": "warm", "subtitle": "boxed"}},
    {"id": "vlog_light", "label": "Vlog 轻快", "desc": "渐快 + 横移 + 白字",
     "style": {"rhythm": "accelerando", "camera": "pan_mix", "transition": "dynamic",
               "grade": "warm", "subtitle": "clean"}},
    {"id": "premium_quiet", "label": "高端克制", "desc": "长镜 + 淡化 + 黑白",
     "style": {"rhythm": "one_shot", "camera": "static", "transition": "soft",
               "grade": "mono", "subtitle": "cinema"}},
    {"id": "trailer", "label": "预告片", "desc": "卡点硬切 + 双闪 + 暗黑",
     "style": {"rhythm": "beat_drop", "camera": "punch_cycle", "transition": "impact",
               "grade": "noir", "subtitle": "impact"}},
    {"id": "docu", "label": "纪录写实", "desc": "均匀 + 手持 + 胶片",
     "style": {"rhythm": "steady", "camera": "kenburns", "transition": "vintage",
               "grade": "film", "subtitle": "cinema"}},
]

# 每个配方额外挂的全片叠加层
RECIPE_FILM_MODIFIERS = {
    "ecom_hot": ["sharpen"],
    "tech_launch": ["rgb_shift"],
    "cinema_story": ["grain", "letterbox"],
    "docu": ["handheld", "grain"],
    "trailer": ["vignette", "contrast"],
}

DEFAULT_STYLE = {
    "recipe": None,
    "rhythm": "steady",
    "camera": "kenburns",
    "transition": "soft",
    "grade": "none",
    "subtitle": "clean",
    "film_modifiers": [],
    "transition_duration": None,   # None = 跟随模式
    "beats_per_shot": 2,           # 卡点模式下每颗镜头跨几个节拍
}


def normalize_style(raw: dict | None) -> dict:
    raw = raw or {}
    st = dict(DEFAULT_STYLE)
    for k in MODE_IDS:
        if raw.get(k) and has_option(k, raw[k]):
            st[k] = raw[k]
        # 不存在的选项 id 直接丢弃（回退默认），不再写进 style 造成前后不一致
    fm = [m for m in (raw.get("film_modifiers") or []) if m in FILM_MODIFIERS]
    st["film_modifiers"] = fm
    if raw.get("recipe"):
        st["recipe"] = raw["recipe"]
    if raw.get("transition_duration") is not None:
        try:
            st["transition_duration"] = max(0.0, min(2.5, float(raw["transition_duration"])))
        except (TypeError, ValueError):
            pass
    if raw.get("beats_per_shot") is not None:
        try:
            st["beats_per_shot"] = max(1, min(8, int(raw["beats_per_shot"])))
        except (TypeError, ValueError):
            pass
    return st


def style_from_recipe(recipe_id: str) -> dict | None:
    r = next((x for x in RECIPES if x["id"] == recipe_id), None)
    if not r:
        return None
    st = normalize_style({**r["style"], "recipe": recipe_id})
    st["film_modifiers"] = list(RECIPE_FILM_MODIFIERS.get(recipe_id, []))
    return st


# --------------------------------------------------------------------------- #
# 5. 转场配方栈：规范化
# --------------------------------------------------------------------------- #
DEFAULT_TRANSITION_DURATION = 0.4

# 镜头时长硬边界：过短会产出空片段、过长拖死渲染任务
SHOT_DURATION_MIN = 0.3
SHOT_DURATION_MAX = 120.0

_FONT_CANDIDATES = [
    "C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/msyhl.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
]
_FONT_CACHE: str | None = None


def _find_font() -> str | None:
    global _FONT_CACHE
    if _FONT_CACHE is not None:
        return _FONT_CACHE or None
    for f in _FONT_CANDIDATES:
        if Path(f).exists():
            _FONT_CACHE = f
            return f
    _FONT_CACHE = ""
    return None


def shot_duration(raw) -> float:
    """镜头时长清洗：非法值回退 3s，整体限制在 [0.3, 120]。"""
    try:
        d = float(raw if raw is not None else 3.0)
    except (TypeError, ValueError):
        d = 3.0
    if d != d:  # NaN
        d = 3.0
    return max(SHOT_DURATION_MIN, min(SHOT_DURATION_MAX, d))


def normalize_transition(raw) -> dict:
    """接受三种写法，统一成完整配方栈：

    * 旧版字符串    "fade"
    * 半结构化      {"type": "wipeleft", "duration": 0.5}
    * 完整配方栈    {"type": "wipeleft", "duration": 0.5,
                     "modifiers": ["whiteflash", "zoom_punch"]}
    """
    if isinstance(raw, str):
        tid = raw if raw in XFADE else "fade"
        return {"type": tid, "duration": DEFAULT_TRANSITION_DURATION,
                "modifiers": []}
    if isinstance(raw, dict):
        tid = raw.get("type") or raw.get("id") or "fade"
        if tid in ("none", ""):
            tid = "cut"
        if tid not in XFADE:
            tid = "fade"
        dur = raw.get("duration")
        if dur is None:
            dur = DEFAULT_TRANSITION_DURATION
        try:
            dur = max(0.0, min(2.5, float(dur)))
        except (TypeError, ValueError):
            dur = DEFAULT_TRANSITION_DURATION
        if tid == "cut":
            dur = 0.0
        mods = [m for m in (raw.get("modifiers") or raw.get("addons") or [])
                if m in TRANSITION_MODIFIERS]
        return {"type": tid, "duration": dur, "modifiers": mods}
    return {"type": "fade", "duration": DEFAULT_TRANSITION_DURATION,
            "modifiers": []}


def transition_label(spec: dict) -> str:
    base = TRANSITION_LABEL.get(spec.get("type"), spec.get("type"))
    mods = [MODIFIER_MAP[m]["label"] for m in spec.get("modifiers", []) if m in MODIFIER_MAP]
    return base + ("＋" + "＋".join(mods) if mods else "")


# --------------------------------------------------------------------------- #
# 6. 渲染计划：全片叠加层 + 衔接点时间窗特效
# --------------------------------------------------------------------------- #
def film_modifiers(shots: list[dict], style: dict | None = None) -> list[str]:
    """全片叠加层 = 风格里挂的 + 各镜头显式要求的（去重保序）。"""
    style = normalize_style(style)
    out: list[str] = list(style.get("film_modifiers") or [])
    for s in shots:
        spec = normalize_transition(s.get("transition"))
        for m in spec["modifiers"]:
            if m in FILM_MODIFIERS and m not in out:
                out.append(m)
    return out


def boundary_events(shots: list[dict], style: dict | None = None) -> list[dict]:
    """算出所有衔接点的**绝对时间**与要叠加的特效层。

    时间轴规则与渲染器 `_stitch_one_pass` 严格一致：
    镜头 i 的转场与镜头 i-1 尾部重叠 eff_td 秒（eff_td 是按前后镜头余量
    截断后的有效时长；截断到无法重叠时按硬切处理、时长不重叠），
    因此累计时长要扣掉重叠部分，特效打点放在转场中点。
    """
    style = normalize_style(style)
    events: list[dict] = []
    cursor = 0.0  # 与拼接器 run_len 同步推进
    for i, s in enumerate(shots):
        spec = normalize_transition(s.get("transition"))
        dur = shot_duration(s.get("duration"))
        if i > 0:
            td = spec["duration"]
            if td > 0.01:
                # 与 _stitch_one_pass 相同的截断公式
                td = min(td, max(0.05, cursor - 0.08), max(0.05, dur - 0.08))
            offset = cursor - td
            eff_td = td if (td > 0.01 and offset > 0.02) else 0.0
            t = max(0.0, cursor - eff_td / 2)  # 特效打点放在转场中点
            for m in spec["modifiers"]:
                mod = MODIFIER_MAP.get(m)
                if mod and mod.get("scope") == "transition":
                    events.append({
                        "t": round(t, 3),
                        "modifier": m,
                        "impl": mod["impl"],
                        "color": mod.get("color"),
                        "dur": float(mod.get("dur") or 0.22),
                        "power": mod.get("power"),
                    })
            cursor -= eff_td
        cursor += dur
    return events


def grade_chain(style: dict | None) -> list[str]:
    style = normalize_style(style)
    opt = mode_option("grade", style["grade"])
    return list(opt.get("chain") or [])


def film_filter_chain(modifiers: list[str], width: int = 0, height: int = 0,
                      total: float = 0.0, badge_text: str = "") -> list[str]:
    """全片（整段视频）滤镜链。width/height 传成片尺寸时可让手持呼吸不改输出尺寸。"""
    chain: list[str] = []
    for m in modifiers:
        if m == "grain":
            chain.append("noise=alls=7:allf=t+u")
        elif m == "vignette":
            chain.append("vignette=PI/5")
        elif m == "rgb_shift":
            chain.append("rgbashift=rh=2:bh=-2")
        elif m == "soft_focus":
            chain.append("gblur=sigma=0.9")
        elif m == "contrast":
            chain.append("eq=contrast=1.07:saturation=1.02")
        elif m == "progress_bar":
            if total > 0.5:
                # 时间表达式宽度：t/total 进度；两端各留 2px 边距
                chain.append(
                    f"drawbox=x=2:y=2:w='(iw-4)*min(t/{total:.2f},1)':"
                    f"h=6:color=white@0.72:t=fill")
        elif m == "corner_badge":
            txt = (badge_text or "").strip()[:16]
            if txt:
                # drawtext 需要字体：优先系统中文字体，找不到就跳过（探测降级兜底）
                font = (_find_font() or "")
                if font:
                    safe = txt.replace("\\", "").replace(":", "：").replace("'", "")
                    chain.append(
                        f"drawtext=fontfile='{font}':text='{safe}':"
                        f"x=w-tw-18:y=18:fontsize=26:fontcolor=white@0.82:"
                        f"shadowcolor=black@0.45:shadowx=2:shadowy=2")
        elif m == "handheld":
            if width and height:
                # 偶数尺寸：libx264 yuv420p 要求宽高可被 2 整除
                sw = int(width * 1.03) // 2 * 2
                sh = int(height * 1.03) // 2 * 2
                chain.append(f"scale={sw}:{sh}")
                chain.append(
                    f"crop={width}:{height}:"
                    f"x='(iw-ow)/2+6*sin(t*1.7)':y='(ih-oh)/2+6*cos(t*1.3)'")
            else:
                chain.append("crop=iw-12:ih-12:'6+4*sin(t*1.7)':'6+4*cos(t*1.3)'")
        elif m == "letterbox":
            chain.append("drawbox=x=0:y=0:w=iw:h=ih*0.055:color=black:t=fill")
            chain.append("drawbox=x=0:y=ih*0.945:w=iw:h=ih*0.055:color=black:t=fill")
        elif m == "sharpen":
            chain.append("unsharp=5:5:0.8:5:5:0.0")
    return chain


def event_filter_chain(event: dict, width: int, height: int) -> list[str]:
    """把单个衔接点特效编译成「时间窗」滤镜（fade / crop / scale / boxblur…）。"""
    t = float(event["t"])
    d = float(event.get("dur") or 0.22)
    half = d / 2
    start = max(0.0, t - half)
    end = t + half
    win = f"between(t,{start:.3f},{end:.3f})"
    impl = event.get("impl")
    out: list[str] = []

    if impl == "flash":
        color = event.get("color") or "white"
        d_out = min(0.12, half)
        d_in = min(0.14, half)
        st_out = max(0.0, start - 0.02)
        # fade 是状态型滤镜：t=out 完成后会**永久**停在 color，t=in 会把 st 之前全部压成 color。
        # 必须用 enable 严格限定时间窗（窗口外原样通过），否则整段视频被压成单色（黑屏 bug）。
        # 两个窗首尾相接：out 窗 [st_out, t] 压色，in 窗 [t, t+d_in] 还原。
        out.append(
            f"fade=t=out:st={st_out:.3f}:d={d_out:.3f}:color={color}"
            f":enable='between(t,{st_out:.3f},{t:.3f})'")
        out.append(
            f"fade=t=in:st={t:.3f}:d={d_in:.3f}:color={color}"
            f":enable='between(t,{t:.3f},{t + d_in:.3f})'")
    elif impl == "strobe":
        color = event.get("color") or "white"
        for k in range(2):
            s = start + k * (d / 2)
            mid = s + d / 8
            out.append(
                f"fade=t=out:st={s:.3f}:d={d / 8:.3f}:color={color}"
                f":enable='between(t,{s:.3f},{mid:.3f})'")
            out.append(
                f"fade=t=in:st={mid:.3f}:d={d / 8:.3f}:color={color}"
                f":enable='between(t,{mid:.3f},{mid + d / 8:.3f})'")
    elif impl == "zoom_punch":
        p = float(event.get("power") or 0.075)
        # scale 支持 eval=frame，用 t 做包络；随后 crop 回原尺寸
        env = f"(1+{p:.4f}*sin(PI*clip((t-{start:.3f})/{d:.3f},0,1)))"
        out.append(f"scale=w='trunc(iw*{env}/2)*2':h='trunc(ih*{env}/2)*2':eval=frame")
        out.append(f"crop={width}:{height}")
    elif impl == "shake":
        p = float(event.get("power") or 10)
        # 平滑包络 sin(PI*τ)：窗口两端从 0 渐入渐出，避免瞬时跳变（不自然）
        env = f"sin(PI*clip((t-{start:.3f})/{d:.3f},0,1))"
        out.append(
            f"crop={width}:{height}:"
            f"x='(iw-ow)/2+{p}*{env}*sin(t*137)':"
            f"y='(ih-oh)/2+{p}*{env}*cos(t*151)'"
        )
    elif impl == "rotate":
        p = float(event.get("power") or 1.6)
        env = f"sin(PI*clip((t-{start:.3f})/{d:.3f},0,1))"
        out.append(
            f"rotate='{p}*PI/180*{env}':"
            f"fillcolor=black:ow=iw:oh=ih"
        )
    elif impl == "rgb":
        # rgbashift / chromashift 不支持时间表达式，所以「数码撕裂」用
        # 饱和度尖峰 + 噪点爆发 + 横向抖动实现（都是 timeline 安全的滤镜）
        env = f"sin(PI*clip((t-{start:.3f})/{d:.3f},0,1))"
        out.append(f"eq=saturation='1+0.9*{env}':contrast='1+0.12*{env}'")
        out.append(f"noise=alls=26:allf=t+u:enable='{win}'")
        out.append(
            f"crop={width}:{height}:"
            f"x='(iw-ow)/2+5*{env}*sin(t*211)':y='(ih-oh)/2'"
        )
    elif impl == "blur":
        p = float(event.get("power") or 8)
        out.append(f"gblur=sigma={p / 2:.2f}:enable='{win}'")
    return out
