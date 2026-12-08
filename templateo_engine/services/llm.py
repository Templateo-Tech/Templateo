"""文案生成 / 仿写（LLM）—— 把「有想法」变成「能拍的稿子」。

设计原则
--------
* 走 OpenAI 兼容的 ``/chat/completions``：OpenAI、通义、豆包方舟、硅基流动、
  本地 vLLM/Ollama 都能接，管理员后台配 base_url + key + model 即可。
* 未配置时**明确不可用**，不返回假稿子（和其他 provider 一致）。
* 产出结构化 JSON，便于直接写回分镜/字幕，而不是一段没法用的散文。
* 仿写用的是「参考文案 → 语感/句式/节奏」的 few-shot 思路
  （FireRed-OpenStoryline 的 script_template_label 做的是同一件事）。

产出的稿子最终会：按句切成字幕段 → 按分镜总时长分配时间（诚实标注估算），
或者直接作为口播稿交给 TTS。
"""
from __future__ import annotations

import json
import re
import ssl
import threading
import time

import httpx
from sqlalchemy.orm import Session

from templateo_engine.config import (
    LLM_BASE_URL,
    LLM_API_KEY,
    LLM_MODEL,
    LLM_FALLBACK_MODEL,
    LLM_TEMPERATURE,
    LLM_MAX_TOKENS,
    LLM_TIMEOUT,
    LLM_BASE_URL_2,
    LLM_API_KEY_2,
    LLM_MODEL_2,
    LLM_FAILOVER_AFTER,
    LLM_API_KEY_GEMINI,
    LLM_MODEL_GEMINI,
)
from templateo_engine.models import Setting

DEFAULTS = {
    "llm_base_url": LLM_BASE_URL,
    "llm_api_key": LLM_API_KEY,
    "llm_model": LLM_MODEL,
    "llm_fallback_model": LLM_FALLBACK_MODEL,
    "llm_base_url_2": LLM_BASE_URL_2,
    "llm_api_key_2": LLM_API_KEY_2,
    "llm_model_2": LLM_MODEL_2,
    "llm_api_key_gemini": LLM_API_KEY_GEMINI,
    "llm_model_gemini": LLM_MODEL_GEMINI,
    "llm_temperature": str(LLM_TEMPERATURE),
    "llm_max_tokens": str(LLM_MAX_TOKENS),
}

# 主模型在网关「无可用渠道」时的粘性降级表：进程内记住，避免每次都吃一次 503。
# （网关按令牌分组路由模型，主模型未开通时自动落到兜底模型，体验无缝。）
_STICKY_FALLBACK: dict[str, str] = {}
_STICKY_LOCK = threading.Lock()

# --- 双网关热备（P0）---------------------------------------------------------
# 网关按「连续失败次数」熔断：主网关连续失败 N 次切备网关，备网关成功后
# 计数清零；备网关也连续失败则回主网关（两边都不稳时至少轮流试）。
_GW_FAILS: dict[str, int] = {}      # gateway_id -> 连续失败次数
_GW_ACTIVE: str = "primary"          # 当前主用网关
_GW_LOCK = threading.Lock()
_FAILOVER_AFTER = max(1, int(LLM_FAILOVER_AFTER))


def effective_model(model: str) -> str:
    """返回当前实际生效的模型（考虑粘性降级记录）。"""
    with _STICKY_LOCK:
        return _STICKY_FALLBACK.get(model, model)


def mark_fallback(primary: str, fallback: str) -> None:
    """记录主模型无渠道，后续直接用兜底模型。"""
    with _STICKY_LOCK:
        _STICKY_FALLBACK[primary] = fallback


# --------------------------------------------------------------------------- #
# 双网关热备
# --------------------------------------------------------------------------- #
def gateways(c: dict) -> list[dict]:
    """返回已配置的网关列表（primary 在前，backup 在后）。"""
    out = []
    if c.get("llm_base_url") and c.get("llm_api_key"):
        out.append({"id": "primary", "base_url": c["llm_base_url"],
                    "api_key": c["llm_api_key"], "model": c.get("llm_model") or "",
                    "fallback_model": c.get("llm_fallback_model") or ""})
    if c.get("llm_base_url_2") and c.get("llm_api_key_2"):
        out.append({"id": "backup", "base_url": c["llm_base_url_2"],
                    "api_key": c["llm_api_key_2"], "model": c.get("llm_model_2") or "",
                    "fallback_model": c.get("llm_fallback_model") or ""})
    return out


def _ordered_gateways(c: dict) -> list[dict]:
    """当前主用网关排前；无备网关时就是单网关。"""
    gws = gateways(c)
    if len(gws) <= 1:
        return gws
    with _GW_LOCK:
        active = _GW_ACTIVE
    if gws[0]["id"] != active:
        gws.reverse()
    return gws


def _gw_success(gw_id: str) -> None:
    global _GW_ACTIVE
    with _GW_LOCK:
        _GW_FAILS[gw_id] = 0
        _GW_ACTIVE = gw_id


def _gw_failure(gw_id: str) -> str | None:
    """记一次失败；达到阈值返回应切换到的网关 id，否则 None。"""
    global _GW_ACTIVE
    with _GW_LOCK:
        _GW_FAILS[gw_id] = _GW_FAILS.get(gw_id, 0) + 1
        if _GW_FAILS[gw_id] < _FAILOVER_AFTER:
            return None
        _GW_FAILS[gw_id] = 0
        for other in ("backup", "primary"):
            if other != gw_id:
                _GW_ACTIVE = other
                return other
    return None


def gateway_state() -> dict:
    """状态上报：当前主用网关与连续失败计数（不含密钥）。"""
    with _GW_LOCK:
        return {"active": _GW_ACTIVE,
                "fails": dict(_GW_FAILS),
                "failover_after": _FAILOVER_AFTER}


def cfg(db: Session) -> dict:
    rows = {s.key: s.value for s in db.query(Setting).all()}
    return {k: (rows.get(k) or v) for k, v in DEFAULTS.items()}


def gateway_client(timeout=None, **kw) -> httpx.Client:
    """LLM 网关专用 httpx 客户端。

    某些网关边缘（WAF）会**静默丢弃 python 默认的 TLS 1.3 ClientHello**
    （curl/浏览器正常、python 握手超时）。强制 TLS 1.2 后握手稳定。
    """
    ctx = ssl.create_default_context()
    try:
        ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    except Exception:  # noqa: BLE001 — 极老环境无 TLSVersion 枚举
        pass
    return httpx.Client(verify=ctx, timeout=timeout, **kw)


def status(db: Session) -> dict:
    c = cfg(db)
    gws = gateways(c)
    configured = bool(gws and gws[0].get("model"))
    out = {
        "configured": configured,
        "base_url": c.get("llm_base_url"),
        "model": c.get("llm_model"),
        "temperature": c.get("llm_temperature"),
        "gateways": [{"id": g["id"], "base_url": g["base_url"], "model": g["model"]}
                     for g in gws],
        "gateway_state": gateway_state(),
        "gemini": {"configured": bool(c.get("llm_api_key_gemini")),
                   "model": c.get("llm_model_gemini") or LLM_MODEL_GEMINI,
                   "note": "同一中转站 Gemini 令牌分组；模型名含 gemini 时自动路由到该密钥"},
        "hint": "" if configured else
        "管理员后台 → 配置 → 文案模型（LLM）填 base_url / api_key / model 后即可用",
    }
    return out


SYSTEM_PROMPT = """你是一位擅长小红书 / 抖音爆款口播的短视频编导。
你的稿子必须满足：
1. 前 3 秒给出钩子：直接给结论、给冲突、给数字，不要铺垫、不要问句开场；
2. 一句话一个信息点，句子短、可念、口语化，不要书面语和长定语；
3. 结构清楚：钩子 → 展开（2-4 个点）→ 收尾（可带行动号召）；
4. 不说极限词（最、第一、国家级、100% 有效等广告法禁止用语）；
5. 不编造数据、不虚构资质，没给的信息就写通用表达。

只输出一个 JSON 对象，不要 markdown 代码块，不要解释。字段：
{
  "title_options": ["3 个标题，各不超过 20 字"],
  "hook": "前 3 秒的第一句话",
  "script": "完整口播稿，一句一行，用\\n分隔",
  "structure": [{"beat": "钩子|展开|收尾", "text": "该段的句子"}],
  "shot_hints": ["每个段落建议配什么画面，最多 5 条"],
  "cta": "收尾的行动号召（可为空字符串）"
}"""


def _build_user_prompt(*, topic: str, audience: str, duration: float | None,
                       tone: str, extra: str, reference: str,
                       must_include: str) -> str:
    lines = [f"主题 / 产品：{topic or '（未填，按常见内容方向处理）'}"]
    if audience:
        lines.append(f"目标人群：{audience}")
    if duration:
        lines.append(f"目标时长：约 {duration:.0f} 秒（按每秒 4-5 个字估算字数）")
    if tone:
        lines.append(f"语气风格：{tone}")
    if must_include:
        lines.append(f"必须包含：{must_include}")
    if extra:
        lines.append(f"补充要求：{extra}")
    if reference:
        lines.append(
            "\n下面是一段参考文案，请**只模仿它的语感、句式节奏和口头禅**，"
            "不要照抄内容，也不要复用其中的具体事实：\n"
            f"<<<参考文案开始\n{reference.strip()[:2000]}\n参考文案结束>>>")
    lines.append("\n请按系统要求输出 JSON。")
    return "\n".join(lines)


def _extract_json(raw: str) -> dict:
    raw = (raw or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", raw, re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            pass
    raise ValueError("模型没有返回可解析的 JSON")




def call_chat(db: Session, *, system_prompt: str, user_prompt: str,
              max_tokens: int = 2000, temperature: float = 0.7,
              model: str | None = None, images: list[str] | None = None,
              tenant_id: str | None = None) -> dict:
    """通用聊天接口，供其他服务（如 drama.py / agents.py / review.py）调用。

    ``model`` 可按调用方覆盖；``images`` 为 data URL 列表（视觉输入）。
    传输走 **SSE 流式聚合**：网关（WAF）会掐「长时间无字节」的非流式长连接，
    流式持续有数据、实测稳定得多；再配粘性降级与重试。
    **双网关热备**：主网关连续失败达阈值自动切备网关，成功后回切。
    **Gemini 渠道**：模型名含 gemini 时自动换用 Gemini 令牌（同一中转站）。
    **积分计费**（P5）：传 ``tenant_id`` 时按 token 扣积分（调用前余额预检，
    调用后按实际 usage 结算；usage 缺失按文本估算并如实标注）。
    """
    c = cfg(db)
    primary = (model or c["llm_model"]).strip()
    fallback = (c.get("llm_fallback_model") or "").strip()
    with _STICKY_LOCK:
        chosen = _STICKY_FALLBACK.get(primary, primary)

    # 积分预检：余额耗尽直接拒绝，明确提示
    if tenant_id:
        try:
            from templateo_engine.services import credits as credits_svc
            pre = credits_svc.check(db, tenant_id)
            if pre.get("ok") and not pre.get("sufficient"):
                return {"ok": False, "code": "INSUFFICIENT_CREDITS",
                        "reason": f"积分不足（余额 {pre.get('balance', 0)}），请升级套餐或等待月度发放"}
        except Exception:  # noqa: BLE001 — 计费故障不阻断主流程
            pass

    if images:
        user_content: object = [{"type": "text", "text": user_prompt}] + [
            {"type": "image_url", "image_url": {"url": u}} for u in images]
    else:
        user_content = user_prompt

    def _key_for(gw: dict, m: str) -> str:
        # Gemini 模型走 Gemini 令牌分组（同一中转站），未配置时回退主令牌
        if "gemini" in (m or "").lower() and c.get("llm_api_key_gemini"):
            return c["llm_api_key_gemini"]
        return gw["api_key"]

    def _headers(gw: dict, m: str) -> dict:
        return {"Authorization": f"Bearer {_key_for(gw, m)}",
                "Content-Type": "application/json"}

    def _stream_post(gw: dict, m: str) -> dict:
        url = (gw["base_url"] or "").rstrip("/") + "/chat/completions"
        body = {
            "model": m,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        timeout = httpx.Timeout(30.0, read=float(LLM_TIMEOUT))
        with gateway_client(timeout=timeout) as client:
            with client.stream("POST", url, headers=_headers(gw, m), json=body) as r:
                if r.status_code >= 300:
                    return {"status": r.status_code,
                            "detail": r.read().decode("utf-8", "ignore")[:300],
                            "content": ""}
                acc: list[str] = []
                usage: dict = {}
                for line in r.iter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        j = json.loads(payload)
                        if j.get("usage"):
                            usage = j["usage"]
                        delta = ((j.get("choices") or [{}])[0].get("delta") or {}).get("content") or ""
                    except json.JSONDecodeError:
                        continue
                    if delta:
                        acc.append(delta)
                return {"status": 200, "content": "".join(acc), "detail": "",
                        "usage": usage}

    def _nonstream_post(gw: dict, m: str) -> dict:
        url = (gw["base_url"] or "").rstrip("/") + "/chat/completions"
        body = {
            "model": m,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        with gateway_client(timeout=float(LLM_TIMEOUT)) as client:
            r = client.post(url, headers=_headers(gw, m), json=body)
        if r.status_code >= 300:
            return {"status": r.status_code, "detail": r.text[:300], "content": ""}
        data = r.json()
        raw = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
        return {"status": 200, "content": raw or "", "detail": "",
                "usage": data.get("usage") or {}}

    gws = _ordered_gateways(c)
    if not gws:
        return {"ok": False, "reason": "文案模型未配置（无可用网关）"}

    try:
        last_reason = "未发起请求"
        for gw in gws:
            # 每个网关用自己的模型（主=m-a / 备=m-b），调用方显式指定时优先
            gw_model = ((model or gw.get("model") or "").strip()) or primary
            with _STICKY_LOCK:
                chosen = _STICKY_FALLBACK.get(gw_model, gw_model)
            fb = (gw.get("fallback_model") or "").strip()

            res: dict | None = None
            transport_dead = False
            for attempt in range(3):
                try:
                    res = _stream_post(gw, chosen)
                    break
                except httpx.TransportError as exc:  # 网关偶发断连（WAF 抽风）
                    last_reason = f"网关 {gw['id']} 传输失败: {exc}"
                    time.sleep(0.8 * (attempt + 1))
            if res is None:
                try:  # 流式全挂 → 最后试一次非流式
                    res = _nonstream_post(gw, chosen)
                except Exception as exc:  # noqa: BLE001
                    transport_dead = True
                    last_reason = f"网关 {gw['id']} 不可达: {type(exc).__name__}: {exc}"
                    res = {"status": 599, "detail": last_reason, "content": ""}

            # 模型无渠道（403/404/503）→ 同网关粘性降级到兜底模型重试一次
            if (res.get("status") in (403, 404, 503) and fb
                    and chosen == gw_model and fb != chosen):
                with _STICKY_LOCK:
                    _STICKY_FALLBACK[gw_model] = fb
                try:
                    res = _stream_post(gw, fb)
                except Exception:  # noqa: BLE001
                    res = {"status": 503, "detail": "fallback 也失败", "content": ""}
                chosen = fb

            if res.get("status", 500) < 300:
                _gw_success(gw["id"])
                content = res.get("content") or ""
                out = {"ok": True, "content": content,
                       "model": chosen, "gateway": gw["id"]}
                # 积分结算：按网关返回的 usage 扣除（缺失则估算并标注）
                if tenant_id:
                    try:
                        from templateo_engine.services import credits as credits_svc
                        usage = res.get("usage") or {}
                        tokens = int((usage.get("prompt_tokens") or 0)
                                     + (usage.get("completion_tokens") or 0))
                        estimated = False
                        if tokens <= 0:
                            tokens = max(1, (len(user_prompt) + len(content)) // 2)
                            estimated = True
                        cr = credits_svc.consume(db, tenant_id, model=chosen,
                                                 tokens=tokens,
                                                 note="estimated" if estimated else "")
                        if cr.get("ok"):
                            out["credits"] = {"cost": cr["cost"],
                                              "balance": cr["balance"],
                                              "estimated": estimated,
                                              "insufficient_after": cr.get("insufficient_after")}
                    except Exception:  # noqa: BLE001 — 计费故障不吞内容
                        pass
                return out

            # 失败：记熔断计数。本请求内立即试下一个已配置网关（热备语义），
            # 全部失败才报错。网关不可达（transport_dead）时不做模型降级直接切。
            _gw_failure(gw["id"])
            if not transport_dead:
                last_reason = (f"模型接口返回 {res.get('status')}（网关 {gw['id']}）"
                               f"：{res.get('detail', '')}")
            continue
        return {"ok": False, "reason": f"全部网关均不可用（{last_reason}）",
                "detail": last_reason}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"调用失败：{type(exc).__name__}: {exc}"}


def generate(db: Session, *, topic: str, audience: str = "", duration: float | None = None,
             tone: str = "", extra: str = "", reference: str = "",
             must_include: str = "", tenant_id: str | None = None) -> dict:
    c = cfg(db)
    st = status(db)
    if not st["configured"]:
        return {"ok": False, "reason": "文案模型未配置", "hint": st["hint"]}

    # 复用 call_chat：流式聚合 + 双网关热备 + 粘性降级，一处维护
    res = call_chat(db, system_prompt=SYSTEM_PROMPT,
                    user_prompt=_build_user_prompt(
                        topic=topic, audience=audience, duration=duration, tone=tone,
                        extra=extra, reference=reference, must_include=must_include),
                    max_tokens=int(c.get("llm_max_tokens") or 2000),
                    temperature=float(c.get("llm_temperature") or 0.7),
                    tenant_id=tenant_id)
    if not res.get("ok"):
        out = {"ok": False, "reason": res.get("reason", "调用失败"),
               "hint": st["hint"]}
        if res.get("detail"):
            out["detail"] = res["detail"]
        return out
    raw = res.get("content") or ""

    try:
        parsed = _extract_json(raw)
    except ValueError as exc:
        return {"ok": False, "reason": str(exc), "raw": raw[:1500]}

    script = (parsed.get("script") or "").strip()
    structure = parsed.get("structure") or []
    if not script and structure:
        script = "\n".join(str(x.get("text") or "") for x in structure).strip()

    lines = [ln.strip() for ln in script.splitlines() if ln.strip()]
    word_count = len(re.sub(r"\s", "", script))

    return {
        "ok": True,
        "model": res.get("model") or c["llm_model"],
        "gateway": res.get("gateway"),
        "title_options": [str(t)[:40] for t in (parsed.get("title_options") or [])][:3],
        "hook": (parsed.get("hook") or "").strip(),
        "script": script,
        "lines": lines,
        "structure": [{"beat": str(x.get("beat") or ""), "text": str(x.get("text") or "")}
                      for x in structure][:12],
        "shot_hints": [str(x) for x in (parsed.get("shot_hints") or [])][:6],
        "cta": (parsed.get("cta") or "").strip(),
        "word_count": word_count,
        "est_seconds": round(word_count / 4.5, 1),
    }
