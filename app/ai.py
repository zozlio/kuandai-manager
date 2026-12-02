"""AI 能力：自然语言查询 + 催缴话术生成。

对接 OpenAI 兼容协议（/chat/completions），换 AI_BASE_URL 即可接入
MiniMax、DeepSeek、通义千问、OpenAI 等任意兼容服务。
"""

from __future__ import annotations

import json
import re

import httpx

from .config import get_settings
from .models import Account
from .services import account_flags, fmt_dt, money

PHONE_RE = re.compile(r"\d{11}")


def ai_configured(config: dict | None = None) -> bool:
    """三个参数都配齐了才算启用。"""
    config = config or {}
    return bool(
        config.get("ai_base_url") and config.get("ai_api_key") and config.get("ai_model")
    )


def ai_status(config: dict | None = None) -> dict:
    config = config or {}
    return {
        "configured": bool(
            config.get("ai_base_url")
            and config.get("ai_api_key")
            and config.get("ai_model")
        ),
        "model": config.get("ai_model") or "未配置",
        "base_url": config.get("ai_base_url") or "未配置",
    }


def _base_url(config: dict) -> str:
    base = (config.get("ai_base_url") or "").strip().rstrip("/")
    if not base:
        raise RuntimeError("AI 功能未配置：请在「设置」页填写接口地址、密钥和模型名")
    if "/v1" not in base:
        base = f"{base}/v1"
    return base


def chat(messages: list[dict], config: dict, temperature: float | None = None) -> str:
    """调用一次 chat/completions，返回文本内容。"""
    settings = get_settings()
    if not ai_configured(config):
        raise RuntimeError("AI 功能未配置：请在「设置」页填写接口地址、密钥和模型名")

    payload = {
        "model": config["ai_model"],
        "messages": messages,
        "temperature": temperature if temperature is not None else settings.ai_temperature,
        "stream": False,
    }
    headers = {
        "Authorization": f"Bearer {config['ai_api_key']}",
        "Content-Type": "application/json",
    }

    with httpx.Client(timeout=settings.ai_timeout) as client:
        response = client.post(
            f"{_base_url(config)}/chat/completions", json=payload, headers=headers
        )
        if response.status_code >= 400:
            raise RuntimeError(f"AI 接口返回 {response.status_code}：{response.text[:300]}")
        data = response.json()

    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise RuntimeError(f"AI 返回格式异常：{json.dumps(data, ensure_ascii=False)[:300]}")
    return (content or "").strip()


# --------------------------------------------------------------------------
# 上下文构造
# --------------------------------------------------------------------------

def account_context(accounts: list[Account]) -> str:
    """把账号记录拼成给模型看的纯文本，避免模型看到原始数据库。"""
    if not accounts:
        return "（当前没有任何账号记录）"
    lines = []
    for account in accounts:
        flags = account_flags(account)
        parts = [
            f"手机号 {account.phone}",
            f"宽带账号 {account.broadband_account or '无'}",
            f"注册码 {account.registration_code or '无'}",
            f"注册人 {account.registrant or '无'}",
            f"手机卡使用人 {account.sim_user or '无'}",
            f"注册时间 {fmt_dt(account.registered_at) or '未记录'}",
            f"运营商 {account.provider or '未记录'}",
            f"套餐原价 {money(account.monthly_fee)} 元",
            f"实际月费 {flags['fee']} 元"
            + ("（七折）" if flags["discount"] else ""),
            f"每日扣款 {flags['daily']} 元",
            f"余额 {flags['balance']} 元",
            f"累计充值 {money(account.total_recharged)} 元",
            f"本月已扣 {money(account.month_deducted_amount)} 元",
            f"状态 {flags['badge']}",
        ]
        if account.notes:
            parts.append(f"备注 {account.notes}")
        lines.append("- " + " | ".join(parts))
    return "\n".join(lines)


def match_accounts(question: str, accounts: list[Account]) -> list[Account]:
    """先按手机号/宽带账号定位相关记录，减少无关上下文。"""
    compact = re.sub(r"[\s\-]", "", question)
    phones = set(PHONE_RE.findall(compact))
    if phones:
        matched = [a for a in accounts if re.sub(r"[\s\-]", "", a.phone or "") in phones]
        if matched:
            return matched

    lowered = question.lower()
    fuzzy = [
        a for a in accounts if a.broadband_account and a.broadband_account.lower() in lowered
    ]
    if fuzzy:
        return fuzzy

    # 按人名找：注册人 / 手机卡使用人
    by_name = [
        a
        for a in accounts
        if (a.registrant and a.registrant in question)
        or (a.sim_user and a.sim_user in question)
    ]
    if by_name:
        return by_name
    return []


# --------------------------------------------------------------------------
# 对外的两个能力
# --------------------------------------------------------------------------

def answer_question(question: str, accounts: list[Account], config: dict) -> dict:
    """自然语言查询。

    有明确对象时只把相关记录交给模型；问的是整体情况（例如"哪些要催缴"）
    时把全部记录交给模型。
    """
    matched = match_accounts(question, accounts)
    scope = matched if matched else accounts
    scope_note = (
        f"用户问到了具体账号，以下 {len(scope)} 条是与问题相关的记录。"
        if matched
        else f"以下是全部 {len(scope)} 条账号记录。"
    )

    system = (
        "你是一个宽带账号管理助手，负责帮运营人员查询台账、统计应缴金额、"
        "找出需要催缴的账号并给出建议。"
        "规则：1) 只能使用下面给出的记录，不要编造账号、金额或时间；"
        "2) 金额一律直接引用记录里的数字；"
        "3) 回答用简洁的中文，可以用简短的分点；"
        "4) 如果记录里没有相关信息，直接说明没有。"
    )
    user = (
        f"{scope_note}\n\n账号记录：\n{account_context(scope)}\n\n"
        f"用户问题：{question}"
    )
    reply = chat(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        config,
        temperature=get_settings().ai_temperature,
    )
    return {"answer": reply, "scope": len(scope), "focused": bool(matched)}


def generate_reminder_message(account: Account, config: dict) -> str:
    """给单个账号生成一条催缴话术。"""
    flags = account_flags(account)
    gap = flags["gap"] if flags["gap"] > 0 else flags["fee"]

    system = (
        "你是宽带业务客服，要写一条发给客户本人的催缴短信。"
        "要求：中文、80字以内、语气礼貌但明确，"
        "必须包含建议充值金额，不要编造账号或具体日期。"
    )
    user = (
        f"客户手机号：{account.phone}\n"
        f"宽带账号：{account.broadband_account or '无'}\n"
        f"每月套餐费：{flags['fee']} 元\n"
        f"当前余额：{flags['balance']} 元\n"
        f"建议充值金额：{gap} 元\n"
        f"备注：{account.notes or '无'}"
    )
    return chat(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        config,
        temperature=0.7,
    )


def generate_collection_advice(accounts: list[Account], config: dict) -> str:
    """批量催缴建议：按优先级给运营人员一个处理顺序。"""
    targets = [a for a in accounts if account_flags(a)["level"] != "ok"]
    if not targets:
        return "当前没有需要催缴的账号，全部正常。"

    system = (
        "你是宽带业务运营助手。依据给出的待催缴账号，按紧急程度排出处理顺序，"
        "并为每个账号给一句处理建议。简洁中文分点，不要编造数据。"
    )
    user = f"待催缴账号：\n{account_context(targets)}"
    return chat(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        config,
        temperature=0.4,
    )


def test_connection(config: dict) -> str:
    """发一条最短的消息，确认接口地址 / 密钥 / 模型名是对的。"""
    reply = chat(
        [
            {"role": "system", "content": "你是一个连接测试助手，只回复两个字：可用"},
            {"role": "user", "content": "连接测试"},
        ],
        config,
        temperature=0.0,
    )
    return reply or "（接口返回了空内容）"


# --------------------------------------------------------------------------
# 余额对账：AI 复核真实每日扣费
# --------------------------------------------------------------------------

def _extract_json(text: str) -> dict:
    """从模型回复里抠出 JSON 对象。抠不出来就返回空 dict。"""
    text = (text or "").strip()
    if not text:
        return {}
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fenced:
        text = fenced.group(1)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return {}
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def review_daily_rate(account: Account, suggestion: dict, config: dict) -> dict:
    """让 AI 复核「这个账号真实每天扣多少钱」。

    算术由 services.correction_intervals 算好了，这里只请 AI 做两件事：
    1) 判断哪个候选值可信（多段区间是否一致、有没有没记进系统的充值）；
    2) 用一句中文说清楚依据。

    AI 没配置或调用失败时，返回算法结果本身，不影响主流程。
    """
    intervals = suggestion.get("intervals") or []
    candidate = suggestion.get("candidate")
    fallback_note = ""
    if intervals:
        last = intervals[-1]
        fallback_note = (
            f"按 {last['from_day']} → {last['to_day']} 两笔对账算："
            f"余额 {last['balance_from']} → {last['balance_to']}，"
            f"期间系统记的充值 {last['recharged']}，"
            f"共 {last['days']} 天，得出 {candidate} 元/天。"
        )
    else:
        fallback_note = "还没有足够的对账记录，推算不了。"

    result = {
        "daily": candidate,
        "note": fallback_note,
        "anomaly": any(item.get("anomaly") for item in intervals),
        "source": "formula",
    }
    if not ai_configured(config) or not intervals or candidate is None:
        return result

    lines = []
    for item in intervals:
        lines.append(
            f"- {item['from_day']} 余额 {item['balance_from']} → "
            f"{item['to_day']} 余额 {item['balance_to']}；"
            f"期间系统记的充值 {item['recharged']} 元、扣费 {item['charged']} 元；"
            f"跨度 {item['days']} 天；算出的日扣费 {item['implied_daily']} 元/天"
        )

    system = (
        "你是宽带台账的对账助手。系统已经用余额落差算出了候选的每日扣费额，"
        "你的任务是复核这个数字，不重新做算术。"
        "规则：1) 只能依据给出的记录判断，不要编造数字；"
        "2) 如果多段区间指向同一个值，就采纳它；"
        "3) 如果出现负数或各段差异很大，说明可能有没记进系统的充值或退款，"
        "把 anomaly 标成 true，并在说明里指出；"
        "4) 说明用一句到两句中文，讲清楚依据；"
        "5) 严格输出 JSON：{\"daily\": 数字, \"note\": \"说明\", \"anomaly\": true或false}，"
        "daily 是你建议的每日扣费金额（元），保留两位小数，不要输出别的内容。"
    )
    user = (
        f"手机号：{account.phone}\n"
        f"节点平台：{account.platform or '无'}\n"
        f"套餐原价：{money(account.monthly_fee)} 元"
        f"{'（已开七折）' if account.discount_enabled else ''}\n"
        f"当前固定的每日扣费：{money(account.daily_cost)} 元"
        f"{'（0 表示没固定，仍按月费分摊）' if not account.daily_cost else ''}\n"
        f"系统按公式算的每日扣费：{suggestion.get('formula_daily')} 元\n\n"
        f"对账区间：\n" + "\n".join(lines) + "\n\n"
        f"算法给出的候选值：{candidate} 元/天"
    )

    try:
        reply = chat(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            config,
            temperature=0.0,
        )
    except Exception as exc:  # noqa: BLE001  AI 挂了不影响主流程，退回算法结果
        result["note"] = f"{fallback_note}（AI 复核没成功：{exc}）"
        return result

    data = _extract_json(reply)
    if not data:
        result["note"] = fallback_note
        return result

    daily = data.get("daily")
    try:
        daily = money(daily)
    except Exception:  # noqa: BLE001
        daily = candidate
    if daily is None or daily < 0:
        daily = candidate

    result["daily"] = daily
    result["note"] = str(data.get("note") or fallback_note).strip()
    result["anomaly"] = bool(data.get("anomaly", result["anomaly"]))
    result["source"] = "ai"
    return result
