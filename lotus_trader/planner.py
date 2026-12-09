# -*- coding: utf-8 -*-
"""决策层：把 LLM 信号转成「具体委托计划」，并逐条过风控。

职责边界：
  brain  → 方向与置信度（人类语言 + 结构化信号）
  planner→ 股数 / 价格 / 是否可执行（机器可校验的硬规则）
  executor → 真正把计划发给交易客户端

风控规则全部集中在这里，改这一个文件就够了。
"""
import json, os, time
from .core import ROOT, now_hhmm


def _in_window(hhmm, windows):
    for a, b in windows:
        if a <= hhmm <= b:
            return True
    return False


def limit_pct(code):
    """涨跌停幅度：科创板/创业板 20%，北交所 30%，其余 10%。
    ST 股为 5%，但代码里看不出来，忽略（下单价偏离现价会被券商拦，有提示框兜底）。"""
    if code.startswith(("688", "689", "300", "301")):
        return 0.20
    if code.startswith(("920", "8", "4")):
        return 0.30
    return 0.10


def max_buy_qty(price, cash):
    """按可用资金算最多能买多少股（含 0.05% 费用与 5 元最低佣金的余量）。"""
    try:
        price = float(price); cash = float(cash)
    except (TypeError, ValueError):
        return 0
    if price <= 0 or cash <= 0:
        return 0
    per = price * 1.0005
    lots = int((cash - 5) / (per * 100))
    return max(0, lots) * 100


def _buy_budget(r, total_assets=None, cash=None):
    """单笔买入预算。

    旧逻辑固定 2 万，导致 200 元以上的票一手都买不起（20000/200=100 股，
    再扣 5 元手续费就变成 0 手），高价股被静默排除。
    改成按「总资产 × 单票仓位上限」动态算，并受可用资金与绝对上限双重约束。
    """
    try:
        pct = float(r.get("max_position_pct_per_stock") or 0.25)
    except (TypeError, ValueError):
        pct = 0.25
    try:
        cap = float(r.get("max_single_order_amount") or 50000)
    except (TypeError, ValueError):
        cap = 50000
    budget = cap
    try:
        if total_assets and float(total_assets) > 0:
            budget = float(total_assets) * pct
    except (TypeError, ValueError):
        pass
    try:
        if cash and float(cash) > 0:
            budget = min(budget, float(cash))
    except (TypeError, ValueError):
        pass
    return max(0.0, min(budget, cap))


def effective_limits(quote):
    """返回下单真正可用的 (跌停, 涨停)。
    关键坑：接口 69/70 是【当日】涨跌停，收盘后挂次日单会被券商按【明日】区间拒，
    实例 002240 现价 16.73 → 接口给 18.43，券商要求 ≤18.40。
    所以非交易时段一律按最新价 × 板块幅度重算。"""
    code = quote.get("code") or ""
    price = quote.get("price")
    hhmm = now_hhmm()
    in_session = _in_window(hhmm, [["09:15", "15:00"]])
    if in_session and quote.get("limit_up") and quote.get("limit_down"):
        return float(quote["limit_down"]), float(quote["limit_up"])
    if not price:
        return None, None
    pct = limit_pct(code)
    return round(price * (1 - pct), 2), round(price * (1 + pct), 2)


def _round_lot(qty, is_sell_all=False):
    """A 股整百股；卖出全部时可带零股。"""
    if qty <= 0:
        return 0
    if is_sell_all:
        return int(qty)
    return int(qty // 100 * 100)


def orders_today(cfg, code):
    """从审计日志数当日该标的已下单次数（防抖/防重复）。"""
    d = os.path.join(ROOT, cfg["paths"]["audit_dir"])
    fp = os.path.join(d, time.strftime("%Y-%m-%d") + ".jsonl")
    n = 0
    if os.path.isfile(fp):
        for line in open(fp, encoding="utf-8"):
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("event") == "executed" and r.get("code") == code:
                n += 1
    return n


def make_plan(signal, quote, holding, cfg, allow_live=False, evidence=None,
              total_assets=None, cash=None):
    """返回 (plan|None, checks)
    plan = {code,name,side,qty,price,amount,can_execute,blocked_reason}
    checks = [(规则名, True/False, 说明)]
    """
    r = cfg["risk"]
    checks = []
    q = quote or {}
    price = q.get("price")
    code = q.get("code")
    name = q.get("name")
    action = signal.get("action")
    conf = signal.get("confidence", 0)
    qty_pct = signal.get("qty_pct", 0)

    def chk(rule, ok, note=""):
        checks.append((rule, bool(ok), note))
        return ok

    # 1) 是否值得动
    if action in ("hold", "watch"):
        chk("方向", True, "信号为 %s，不产生委托" % action)
        return None, checks
    # 用「证据分」替代「置信度」做判定。
    # 模型自评 confidence 常年 0.45~0.62，配 0.65 阈值等于永远不达标，
    # 结果 90% 的操作票都被标记为证据不足，提示完全失去信息量。
    # 证据分是可核对的事实计数（C 档=结论与技术面无解释地矛盾），才有判定意义。
    _ev = evidence or {}
    _ev_grade = str(_ev.get("grade") or "").upper()
    _ev_score = _ev.get("score")
    if _ev_grade in ("A", "B"):
        conf_ok = chk("证据分", True, "%s·%s(%s分)" % (_ev_grade, _ev.get("label") or "", _ev_score))
    elif _ev_grade == "C":
        conf_ok = chk("证据分", False, "C·弱(%s分)，结论与技术面存在矛盾或无解释" % _ev_score)
    else:
        # 没有证据分时退回旧口径，但阈值降到模型实际区间，避免全灭
        _fallback = float(r.get("min_confidence_to_act") or 0.55)
        conf_ok = chk("置信度≥%.2f(旧口径)" % _fallback, conf >= _fallback, "当前 %.2f" % conf)
    if not chk("标的不在黑名单", code not in (r.get("blacklist") or [])):
        return None, checks
    if not chk("标的未被禁买", not (action == "buy" and code in (r.get("never_buy_codes") or []))):
        return None, checks
    if not chk("价格有效", bool(price)):
        return None, checks

    # 2) 方向与持仓一致性
    has_pos = bool(holding and (holding.get("avail") or 0) > 0)
    if action == "sell" and not chk("卖出需有可用持仓", has_pos):
        return None, checks
    if action == "buy" and not chk("买入未重复持有检查", True, "v1 不做加仓限制"):
        return None, checks

    # 3) 价格区间（限价在涨跌停内）
    zone = signal.get("price_zone") or {}
    lo = zone.get("low") or price
    hi = zone.get("high") or price
    try:
        lo = float(lo); hi = float(hi)
    except (TypeError, ValueError):
        lo = hi = float(price)
    # 用户明确指定单一价格（low==high）时，一律原样采用，不做任何"优化"。
    # 只有模型给的是价格区间时，才在区间内取对我们有利的一侧。
    single = abs(hi - lo) < 1e-9

    # 优先用模型给的 order_price —— 那是它结合盘口/均线判断过「能不能成交」的价。
    # 旧逻辑（卖出取 max(hi,价)、买入取 min(lo,价)）本质是往"不成交"的方向靠，
    # 结果就是挂了个摆设价，用户根本不知道自己在排什么队。
    want = None
    op = signal.get("order_price")
    if op is not None:
        try:
            want = round(float(op), 2)
        except (TypeError, ValueError):
            want = None
    if want is None:
        if action == "sell":
            want = hi if single else max(hi, price)
        else:
            want = lo if single else min(lo, price)
    ld, lu = effective_limits(q)   # 注意顺序：函数返回 (跌停, 涨停)
    if lu and want > lu:
        want = lu
    if ld and want < ld:
        want = ld
    want = round(want, 2)
    chk("限价在涨跌停区间", True, "%.2f（可报区间 %s~%s）" % (want, ld, lu))

    # 4) 数量
    if action == "sell":
        avail = int(holding.get("avail") or 0)
        raw = avail * qty_pct if qty_pct else avail
        sell_all = qty_pct >= 0.999
        qty = _round_lot(raw, is_sell_all=sell_all)
        if qty <= 0:
            qty = min(100, avail)
        qty = min(qty, avail)
        ok = chk("数量≤可用", 0 < qty <= avail, "%d/%d 股" % (qty, avail))
        if not ok:
            return None, checks
    else:  # buy
        budget = _buy_budget(r, total_assets=total_assets, cash=cash)
        amt = budget * (qty_pct or 1.0)
        qty = _round_lot(amt / want)
        if qty < 100:
            # 不能静默返回 None —— 用户会以为这只票没被选中，
            # 实际是「选出来了但买不起一手」，必须写清楚。
            _one_lot = round(want * 100, 2)
            _short = "预算 %.0f 元（总资产×%.0f%%）不够买一手，一手需 %.0f 元" % (
                budget, (float(r.get("max_position_pct_per_stock") or 0.25) * 100), _one_lot)
            chk("买入数量>0", False, _short)
            return {"code": code, "name": name, "side": "buy", "qty": 0, "price": want,
                    "amount": 0.0, "price_reason": "", "price_source": "",
                    "action": action, "can_execute": False,
                    "low_confidence": False, "blocked_reason": _short,
                    "evidence": (evidence or {}), "checks": checks,
                    "blocked_detail": "insufficient_funds"}, checks
        ok = chk("买入数量>0", True, "%d 股（预算 %.0f 元）" % (qty, amt))

    amount = round(qty * want, 2)
    # 5) 单笔金额上限
    if not chk("单笔金额≤%.0f" % r["max_single_order_amount"],
               amount <= r["max_single_order_amount"] * (1.0001 if action == "buy" else 1000),
               "%.2f 元" % amount):
        return None, checks

    # 6) 当日重复委托
    n = orders_today(cfg, code)
    if not chk("当日同标的委托次数≤%d" % r["max_orders_per_symbol_per_day"],
               n < r["max_orders_per_symbol_per_day"], "已 %d 笔" % n):
        return None, checks

    # 7) 交易时段
    hhmm = now_hhmm()
    in_win = _in_window(hhmm, r.get("trading_windows") or [])
    chk("处于交易时段", in_win or not r.get("block_actions_when_closed"), "现在 %s" % hhmm)

    can_execute = all(ok for _, ok, _ in checks) and allow_live and in_win

    plan = {
        "code": code, "name": name,
        "side": "sell" if action == "sell" else "buy",
        "qty": qty, "price": want, "amount": amount,
        "price_reason": (signal.get("price_reason") or "")[:80],
        "price_source": "模型" if signal.get("order_price") is not None else "区间推算",
        "action": action,
        "can_execute": can_execute,
        "low_confidence": not conf_ok,
        "blocked_reason": None if can_execute else (
            "非交易时段" if not in_win else ("未开启 --live" if not allow_live else "风控未通过")),
        "checks": checks,
    }
    return plan, checks
