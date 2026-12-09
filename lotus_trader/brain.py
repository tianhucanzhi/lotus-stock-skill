# -*- coding: utf-8 -*-
"""大脑层：把数据层的上下文交给 LLM，产出结构化交易信号。

设计原则：
  1. LLM 只产出「信号」，不产出「下单动作」。执行由 planner/executor 决定。
  2. 输出严格 JSON，便于机器校验；解析失败重试一次并降级为 watch。
  3. 强制模型写出「判断作废条件」，避免它给一次性结论。
"""
import json
from .core import llm_chat, parse_json_loose

SYSTEM = """你是一名严谨的 A 股短线交易分析员，为一位个人投资者提供结构化的交易信号。
你只做分析与建议，不负责下单。必须严格遵守：

1. 只依据我给你的数据，不要编造新闻、财报、公告或价格。数据缺失就写"数据缺失"。
2. 你的输出是给程序解析的 JSON，不要输出任何 JSON 以外的文字。
3. 宁可给 hold/watch，也不要为了给建议而给建议。置信度低于 0.6 时一律 hold 或 watch。
   —— 但注意：收盘后给 hold 不是「没判断」，而是「今天动不了」。此时必须用 plan_tomorrow
   把明天的操作预案讲清楚，否则这条信号毫无用处。
4. 显著性要求：新闻若只是常规融资余额、股权质押、行业泛泛而谈，不构成交易理由。
5. 必须写清「判断作废条件」（invalidation），即什么情况出现时这个结论就失效。
6. order_price 必须是**现在就能成交的合理价**，不许敷衍：
   - 买入：挂着要能吃到货。强势/急可挂 现价×1.003~1.005，弱势/不着急就挂现价或略低于现价等回落；
     但绝不能挂到涨停价附近（那是替别人抬轿）。
   - 卖出：挂着要能走掉。想立刻清仓就挂 现价×0.997~现价；判断还能冲一冲就挂现价×1.005~1.01 等回抽。
   - 严禁给「现价+5%」这类永远不会成交的价格来图省事——那等于没给建议。
   - order_price 必须落在 price_zone 区间内，且不能超出当日涨跌停。

输出 schema（字段必须齐全）：
{
  "action": "buy" | "sell" | "hold" | "cancel" | "watch",
  "confidence": 0.0-1.0,
  "horizon": "intraday" | "swing",
  "qty_pct": 0.0-1.0,          // 若买卖，建议动用「可用数量/可用资金」的比例；hold/watch 填 0
  "order_price": number,        // 直接下单用的委托价（见第 6 条，必须是能成交的价）
  "price_reason": "30字内，为什么挂这个价，必须引用现价/均线/涨跌停/当日振幅等具体依据",
  "price_zone": {"low": number, "high": number},  // 可接受的价格区间，程序用它做越界校验
  "reasons": ["最多3条，每条不超过40字，必须引用具体数据"],
  "risks": ["最多2条"],
  "invalidation": "一句话，什么情况下这个判断作废",
  "one_line": "一句话总结，中文，35字以内",
  "plan_tomorrow": "非交易时段必填：明日核心动作一句话（如「高开不追，回踩52.0可加」）；盘中可留空"
}"""


def _fmt_pos(holding):
    if not holding:
        return "无持仓"
    return ("持仓 %s 股，可用 %s 股，成本 %.3f，现价 %.2f，浮动盈亏 %+.2f 元（%+.2f%%）"
            % (holding.get("qty"), holding.get("avail"), holding.get("cost", 0),
               holding.get("price", 0),
               (holding.get("price", 0) - holding.get("cost", 0)) * (holding.get("qty") or 0),
               ((holding.get("price", 0) / holding.get("cost", 1)) - 1) * 100 if holding.get("cost") else 0))


def build_user_prompt(ctx, holding=None, market=None, extra=""):
    q = ctx.get("quote", {})
    t = ctx.get("technicals", {})
    news = ctx.get("news", [])
    anns = ctx.get("announcements", [])
    mkt = market or []

    lines = []
    lines.append("【标的】%s %s" % (q.get("code"), q.get("name")))
    lines.append("【行情】现价 %s，昨收 %s，涨跌 %s%%，开 %s 高 %s 低 %s，成交额 %s 亿，涨停 %s 跌停 %s，数据时间 %s"
                 % (q.get("price"), q.get("prev_close"), q.get("pct"), q.get("open"), q.get("high"),
                    q.get("low"), round((q.get("amount") or 0) / 1e8, 2), q.get("limit_up"),
                    q.get("limit_down"), q.get("update")))
    lines.append("【可报区间】涨停 %s，跌停 %s（order_price 必须落在其间）"
                 % (q.get("limit_up"), q.get("limit_down")))
    # 两市成交额：判断市场情绪强弱的硬指标（放量 vs 缩量）
    try:
        from . import feed as _feed
        tv = _feed.market_turnover()
        if tv and tv.get("total"):
            seg = "【两市成交额】%.0f 亿元" % tv["total"]
            if tv.get("ratio_yesterday"):
                seg += "，为昨日(%.0f 亿)的 %.2f 倍" % (tv.get("yesterday") or 0, tv["ratio_yesterday"])
            if tv.get("ratio"):
                seg += "，为前 %d 日均量的 %.2f 倍" % (tv.get("avg_days") or 5, tv["ratio"])
            if tv.get("volume_state"):
                seg += "（%s）" % tv["volume_state"]
            seg += "。放量下跌说明抛压真实，缩量下跌多为观望；放量上攻更可信。"
            lines.append(seg)
    except Exception:
        pass
    if t:
        lines.append("【技术面】MA5=%s MA10=%s MA20=%s MA60=%s；60日区间 %s~%s，当前分位 %s%%；近20日涨跌 %s%%；20日均振幅 %s%%"
                     % (t.get("ma5"), t.get("ma10"), t.get("ma20"), t.get("ma60"),
                        t.get("low60"), t.get("high60"), t.get("pos_in_60d"),
                        t.get("ret20d_pct"), t.get("avg_amp20d_pct")))
    else:
        lines.append("【技术面】数据缺失")

    if holding:
        lines.append("【我的持仓】" + _fmt_pos(holding))
    else:
        lines.append("【我的持仓】无")

    if mkt:
        lines.append("【大盘】" + "；".join("%s %s(%s%%)" % (m["name"], m["price"], m["pct"]) for m in mkt))

    if news:
        lines.append("【近期新闻】")
        for n in news[:8]:
            if n.get("title"):
                lines.append(" - %s %s" % (n.get("time", "")[:16], n["title"]))
    else:
        lines.append("【近期新闻】数据缺失")

    if anns:
        lines.append("【公告】")
        for a in anns[:5]:
            if a.get("title"):
                lines.append(" - %s %s" % (a.get("date", ""), a["title"]))

    if extra:
        lines.append("【补充】" + extra)

    lines.append("")
    # ---- 分时段：只要今天还没收盘，就必须给「今天还能怎么办」，不能给明日预案 ----
    # 之前的 bug：午休 11:30-13:00 和尾盘 14:57-15:00 被算成「非交易时段」，
    # 结果中午跑巡盘会给「明日预案」，等于把当天下午的机会整段丢掉。
    import time as _t
    _now = _t.localtime()
    _hhmm = _now.tm_hour * 60 + _now.tm_min
    _now_str = _t.strftime("%Y-%m-%d %H:%M")
    _weekday = _now.tm_wday < 5
    # 所有分支都必须先过「工作日」这道关，否则周末 10:00 会被当成盘中
    _in_session = _weekday and ((570 <= _hhmm < 690) or (780 <= _hhmm < 900))  # 9:30-11:30, 13:00-15:00
    _in_lunch = _weekday and (690 <= _hhmm < 780)                              # 午休 11:30-13:00
    _pre_open = _weekday and _hhmm < 570                                       # 开盘前
    _closed = (not _weekday) or _hhmm >= 900                                   # 周末或已收盘

    if _in_session:
        lines.append("请基于以上数据给出信号。注意：现在的时间是 %s（交易时段内，可成交）。" % _now_str)
        lines.append("reasons 要写成「现在就能执行的判断」——给具体价位和动作，不要写「明天再看」。")
    elif _in_lunch:
        lines.append("注意：现在的时间是 %s，**午间休市（11:30-13:00）**，13:00 开盘后可以成交。" % _now_str)
        lines.append("")
        lines.append("所以不要给明日预案，也不要写「今天已经结束」——今天还有整个下午。请给出【下午开盘怎么做】：")
        lines.append("① 13:00 开盘如果直接冲高（比上午收盘价再涨 1% 以上）怎么处理：追、等、还是减？")
        lines.append("② 如果平开或小幅波动，什么价位动手？")
        lines.append("③ 如果低开（比上午收盘价低 1% 以上），是补仓机会还是减仓信号？")
        lines.append("④ 下午的关键压力位、支撑位（引用 MA5/MA10/MA20 或上午的最高/最低具体数值）。")
        lines.append("⑤ 今天之内什么价位必须止损离场。")
        lines.append("")
        lines.append("action 按你对这只票中短期的判断给（buy/sell/hold），"
                     "reasons 写成「今天下午可执行的动作」，要带具体价位。")
        lines.append("plan_tomorrow 字段留空，或写「今日下午为主」。")
    elif _pre_open:
        lines.append("注意：现在的时间是 %s，**今天还没开盘**。" % _now_str)
        lines.append("")
        lines.append("请给出【今日开盘预案】：")
        lines.append("① 高开（+2% 以上）怎么处理：追、等、还是减？给具体价位。")
        lines.append("② 平开（-2%~+2%）怎么处理：给具体价位。")
        lines.append("③ 低开（-2% 以下）是补仓机会还是止损信号？")
        lines.append("④ 今日关键压力位、支撑位（引用 MA5/MA10/MA20 或前高前低的具体数值）。")
        lines.append("⑤ 什么价位必须止损离场。")
        lines.append("")
        lines.append("action 按你对这只票中短期的判断给（buy/sell/hold），"
                     "reasons 写成「今天可执行的预案」。")
        lines.append("另在 plan_tomorrow 字段用一句话概括今日核心动作（如「高开不追，回踩 52.0 附近可加」）。")
        lines.append("数据是上一交易日的收盘数据，开盘前若有新消息，预案可能失效——这一点要在 risks 里说明。")
    else:
        lines.append("注意：现在的时间是 %s，**已收盘，今天无法再成交**。" % _now_str)
        lines.append("")
        lines.append("所以不要回答「现在该不该买/卖」——今天已经做不了了。请给出【明日操作预案】：")
        lines.append("① 明日高开（+2% 以上）怎么处理：追、等、还是减？给具体价位。")
        lines.append("② 明日平开（-2%~+2%）怎么处理：给具体价位。")
        lines.append("③ 明日低开（-2% 以下）怎么处理：是补仓机会还是止损信号？")
        lines.append("④ 明日关键压力位、支撑位分别是多少（引用 MA5/MA10/MA20 或前高前低的具体数值）。")
        lines.append("⑤ 什么价位必须止损离场。")
        lines.append("")
        lines.append("action 仍按你对这只票中短期的判断给出（buy/sell/hold），")
        lines.append("但 reasons 必须写成「明日可执行的预案」而不是今天的马后炮；")
        lines.append("另在 plan_tomorrow 字段用一句话概括明日核心动作（如「高开不追，回踩 52.0 附近可加」）。")
        lines.append("现有数据是今天的收盘数据，明天开盘前如果有新消息，预案可能失效——这一点要在 risks 里说明。")


    return "\n".join(lines)


def _is_in_session_now():
    """当前是否处于可成交时段。周末一律 False（否则周六 10:00 会被当成盘中）。"""
    import time as _t
    _n = _t.localtime()
    if _n.tm_wday >= 5:
        return False
    _m = _n.tm_hour * 60 + _n.tm_min
    return (570 <= _m < 690) or (780 <= _m < 900)


def analyze(ctx, cfg, holding=None, market=None, extra=""):
    """返回 (signal_dict, usage, raw_text)"""
    user = build_user_prompt(ctx, holding=holding, market=market, extra=extra)
    msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]
    raw, usage = llm_chat(msgs, cfg)
    try:
        sig = parse_json_loose(raw) or {}
        if not sig:
            raise ValueError("empty json")
    except Exception:
        # 降级重试一次：把上次的输出丢回去，明确要求只出 JSON
        msgs.append({"role": "assistant", "content": (raw or "")[:800]})
        msgs.append({"role": "user", "content": "上面的输出不是合法 JSON。请只输出 JSON 对象，不要任何解释。"})
        raw, usage2 = llm_chat(msgs, cfg)
        usage = usage2
        try:
            sig = parse_json_loose(raw) or {}
            if not sig:
                raise ValueError("empty json")
        except Exception:
            sig = {"action": "watch", "confidence": 0.0, "horizon": "swing", "qty_pct": 0,
                   "price_zone": {}, "reasons": ["模型输出无法解析"], "risks": ["解析失败"],
                   "invalidation": "无", "one_line": "解析失败，按观望处理"}

    # 归一化 + 兜底
    sig.setdefault("action", "watch")
    if sig["action"] not in ("buy", "sell", "hold", "cancel", "watch"):
        sig["action"] = "watch"
    try:
        sig["confidence"] = max(0.0, min(1.0, float(sig.get("confidence") or 0)))
    except (TypeError, ValueError):
        sig["confidence"] = 0.0
    try:
        sig["qty_pct"] = max(0.0, min(1.0, float(sig.get("qty_pct") or 0)))
    except (TypeError, ValueError):
        sig["qty_pct"] = 0.0
    sig.setdefault("reasons", [])
    sig.setdefault("risks", [])
    sig.setdefault("one_line", "")
    sig.setdefault("plan_tomorrow", "")
    sig["market_session"] = "open" if _is_in_session_now() else "closed"
    sig["code"] = ctx.get("quote", {}).get("code")
    sig["name"] = ctx.get("quote", {}).get("name")
    sig["prompt_preview"] = user[:1200]
    return sig, usage, raw
