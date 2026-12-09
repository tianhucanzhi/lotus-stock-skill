# -*- coding: utf-8 -*-
"""持仓信号 / 买入候选 的证据分

两套规则，评的东西不一样：

  买入候选（picker._evidence_score）
      评「这个标的够不够好」——看位置、催化、资金、热榜。

  持仓信号（score_signal）
      评「这个判断够不够硬」——看能不能验证、能不能证伪、结论与事实是否自洽。
      模型说「SELL 置信度 0.55」没有意义，但「它有没有给出作废条件、
      理由里有没有具体数字、结论和技术面是否自洽」是能被核对的。
"""
import re

# 结论与技术面矛盾时的扣分/加分
_POSITIVE_WORDS = ("放量上攻", "突破", "金叉", "多头排列", "企稳", "缩量回踩")
_NEGATIVE_WORDS = ("流出", "滞涨", "跌穿", "破位", "长上影", "跑输", "补跌", "放量下跌", "死叉",
                   "炸板", "抛压", "承压", "回落", "乖离", "监管降温", "分歧")

# 「站上均线也值得卖」的正当理由：止盈、高位兑现、乖离过大、情绪透支
# 这类卖出不是止损，技术面本来就没坏，硬要求它「跌破才准卖」是错的。
_SELL_JUSTIFY = (
    "长上影", "上影", "滞涨", "跑输", "流出", "压力", "承压", "兑现", "减仓", "减半",
    "放量下跌", "锁利", "止盈", "落袋", "炸板", "回落", "冲高", "乖离", "高位", "抛压",
    "监管", "降温", "分歧", "情绪", "透支", "超买", "浮盈", "涨幅过大", "远离",
)


def _has_number(text):
    """文本里有没有具体数字（价格、百分比、金额）——有数字才叫可核对。"""
    return bool(re.search(r"\d+(?:\.\d+)?", str(text or "")))


def _num_with_unit(text):
    """更强的形式：带单位的具体数字（17.04、+7.64%、5.24亿、MA10(16.96)）。"""
    return bool(re.search(r"\d+(?:\.\d+)?\s*(?:%|亿|万|元|股|倍)|MA\d+\(\d", str(text or "")))


def _parse_ma(prompt_preview):
    """从 prompt 里抽 MA5/MA10/MA20/MA60 的数值。"""
    out = {}
    for k in ("MA5", "MA10", "MA20", "MA60"):
        m = re.search(k + r"=(\d+(?:\.\d+)?)", str(prompt_preview or ""))
        if m:
            try:
                out[k] = float(m.group(1))
            except Exception:
                pass
    return out


def _has_price_in_invalidation(inv):
    """作废条件里有没有具体价位——「跌破 16.96」这种才可执行，「注意风险」不可执行。"""
    return bool(re.search(r"\d+(?:\.\d+)?", str(inv or "")))


def score_signal(sig, price=None, prompt_preview=None, tech=None):
    """给一条持仓信号打分。

    参数：
      sig             brain 输出的 signal 字典（action/reasons/risks/invalidation/...）
      price           当前价
      prompt_preview  送模型的 prompt 片段，用来抽均线
      tech            {"ma20": 当前MA20, "ma20_prev5": 5日前MA20,
                       "vol_ratio": 今日量/前5日均量, "prev_low": 近20日最低}

    返回 {"score": int, "grade": "A/B/C", "label": "强/中/弱", "hits": [...]}
    """
    sig = sig or {}
    action = str(sig.get("action") or "").lower()
    reasons = [str(x) for x in (sig.get("reasons") or []) if str(x).strip()]
    risks = [str(x) for x in (sig.get("risks") or []) if str(x).strip()]
    inv = str(sig.get("invalidation") or "").strip()
    pr = str(sig.get("price_reason") or "").strip()
    px = price
    if px is None:
        try:
            px = float(sig.get("order_price") or 0) or None
        except Exception:
            px = None

    sc = 0
    hits = []

    # ── ① 技术面一致性（权重最高：结论和事实对不对得上，这个最能区分好坏）
    ma = _parse_ma(prompt_preview)
    ma10 = (tech or {}).get("ma10") or ma.get("MA10")
    # MA20 优先用调用方传进来的实测值（tech），prompt 里的只是兜底
    _t0 = tech or {}
    ma20 = _t0.get("ma20") or ma.get("MA20")
    above_ma20 = bool(px and ma20 and px > ma20)
    below_ma20 = bool(px and ma20 and px < ma20)
    above_ma10 = bool(px and ma10 and px > ma10)
    below_ma10 = bool(px and ma10 and px < ma10)

    body = " ".join(reasons)

    # 模型有没有为「不合直觉的结论」做解释——
    # 技术状态只是事实，判断质量看它对事实的解释是否到位。
    def _explained(*words):
        return any(w in body for w in words)

    ma20_now = tech.get("ma20") or ma20
    ma20_prev5 = tech.get("ma20_prev5")
    vol_ratio = tech.get("vol_ratio")
    prev_low = tech.get("prev_low")
    # MA20 自身方向：上行=回踩洗盘，下行=趋势破位。实测两者胜率差 17 个点。
    ma20_down = (ma20_prev5 is not None and ma20_now is not None
                 and ma20_now < ma20_prev5 * 0.999)
    ma20_up = (ma20_prev5 is not None and ma20_now is not None
               and ma20_now > ma20_prev5 * 1.001)
    # 破位深度：-1% 以内的多是盘中插针，不算有效破位
    brk_pct = None
    if px and ma20_now:
        try:
            brk_pct = (px / ma20_now - 1) * 100
        except Exception:
            brk_pct = None
    shallow = (brk_pct is not None and brk_pct > -1.0)

    if action == "sell":
        if below_ma20:
            if shallow:
                sc += 1; hits.append("刚跌破MA20(幅度<1%，疑似插针)")
            elif ma20_down:
                sc += 3; hits.append("放量/趋势跌破MA20(MA20下行)")
                if vol_ratio and vol_ratio >= 1.5:
                    sc += 1; hits.append("破位放量%.1f倍" % vol_ratio)
            elif ma20_up:
                sc += 0; hits.append("跌破MA20但MA20仍上行(多为回踩)")
            else:
                sc += 2; hits.append("跌破MA20(MA20走平)")
            # 已破前低 = 支撑失守，比单看均线更硬
            if prev_low and px and px < prev_low:
                sc += 1; hits.append("同时失守近20日低点")
        elif below_ma10:
            sc += 2; hits.append("跌破MA10(短期转弱)")
        elif above_ma20:
            # 技术面没坏却要卖，本来是「高位止盈」的正常动作。
            # 只有连一条止盈理由都说不出来时，才算结论无依据。
            if _explained(*_SELL_JUSTIFY):
                sc += 1; hits.append("站MA20上方但给出止盈理由")
            else:
                sc -= 2; hits.append("仍站MA20上方，卖出无理由")
    elif action in ("buy", "add"):
        if above_ma20:
            sc += 3; hits.append("站上MA20")
        elif below_ma20:
            if _explained("超跌", "反弹", "支撑", "低吸", "回踩", "企稳"):
                sc += 0; hits.append("MA20下方但有逻辑")
            else:
                sc -= 2; hits.append("MA20下方，买入无理由")
    elif action == "hold":
        if below_ma20:
            if ma20_up and not shallow:
                sc += 0; hits.append("跌破MA20但MA20上行(回踩持有合理)")
            elif _explained("MA20", "均线", "支撑位", "反弹", "超跌", "企稳", "回踩", "守住"):
                sc += 1; hits.append("跌破MA20但说明理由")
            elif ma20_down:
                sc -= 2; hits.append("MA20下行且跌破，还无解释")
            else:
                sc -= 1; hits.append("跌破MA20且无解释")
        elif below_ma10:
            sc += 0; hits.append("跌破MA10但守MA20")   # 短期弱、中期未破，持有合理
        elif above_ma10:
            sc += 2; hits.append("守住MA10")

    # ── ② 结论与理由情绪是否自洽（模型自相矛盾是大问题）
    pos = sum(1 for w in _POSITIVE_WORDS if w in body)
    neg = sum(1 for w in _NEGATIVE_WORDS if w in body)
    if action == "sell":
        if neg > pos:
            sc += 2; hits.append("看空理由自洽")
        elif pos > neg + 1:
            # 要明显偏多才算矛盾，「主力净流入」这种事实描述本身不是看多理由
            sc -= 1; hits.append("看多措辞偏多却给SELL")
    elif action in ("buy", "add"):
        if pos > neg:
            sc += 1; hits.append("看多理由自洽")
        elif neg > pos:
            sc -= 2; hits.append("看空理由却给买入")
    elif action == "hold":
        if neg >= 2 and pos == 0:
            sc -= 2; hits.append("全负面信号却持有")

    # ── ③ 可执行性（低了：写得规范只值 1 分，不能靠格式刷分）
    if inv and _has_price_in_invalidation(inv):
        sc += 1; hits.append("作废条件含价位")
    elif inv:
        sc += 0; hits.append("作废条件模糊")
    else:
        sc -= 1; hits.append("没写作废条件")

    if pr and _has_number(pr):
        sc += 1; hits.append("给价引用具体位")

    # ── ④ 风险披露
    if len(risks) >= 2:
        sc += 1; hits.append("风险列了%d条" % len(risks))
    elif not risks:
        sc -= 2; hits.append("没提风险")

    if sc >= 5:
        grade, label = "A", "强"
    elif sc >= 2:
        grade, label = "B", "中"
    else:
        grade, label = "C", "弱"

    return {"score": sc, "grade": grade, "label": label, "hits": hits[:6]}


def grade_color(grade):
    return {"A": "#31c48d", "B": "#e0a33a", "C": "#7b879a"}.get(grade, "#7b879a")
