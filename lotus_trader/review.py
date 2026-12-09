# -*- coding: utf-8 -*-
"""今日复盘：把当天买卖、盈亏、推荐命中情况汇总，交模型分析好坏与改进。

数据来源：
  * positions.json      —— 当前持仓、资金、券商口径当日盈亏
  * 持仓中 avail=0 的   —— 视为「今日买入」（A股 T+1，当日买入不可卖）
  * trades.json         —— 若存在，取其当日买卖记录（更精确）
  * SCREEN / SIGNALS    —— 我推荐的票、给出的信号，用于对比命中率
"""
import json
import os
import time

from . import core
from . import feed

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
POS_PATH = os.path.join(BASE, "positions.json")
TRADES_PATH = os.path.join(BASE, "trades.json")


def _load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def collect_today(pos=None, signals=None, screen=None):
    """汇总今日操作素材（确定性计算，不调模型）"""
    pos = pos or _load(POS_PATH, {})
    holds = pos.get("holdings") or {}
    today = time.strftime("%Y%m%d")

    # 一次性批量取行情：逐只 quote() 在 20+ 只时可能拖几分钟（每只带重试和超时）
    _need = list(holds.keys())
    _need += [x.get("code") for x in ((screen or {}).get("picks") or [])]
    _need += [x for x in (signals or {}).keys()]
    _Q = feed.batch_quote([c for c in _need if c])

    def _q(code):
        return _Q.get(code) or {}

    buys, sells = [], []

    # 1) trades.json 里今天的真实成交
    tr = _load(TRADES_PATH, {})
    for t in (tr.get("trades") or []):
        if str(t.get("date") or "").replace("-", "") != today:
            continue
        item = {"code": t.get("code"), "name": t.get("name"),
                "qty": t.get("qty"), "price": t.get("price"),
                "time": t.get("time"), "src": "成交记录"}
        (buys if t.get("side") == "buy" else sells).append(item)

    # 2) 持仓里 avail=0 且有数量的 —— T+1 当日买入（成交记录可能缺失时靠这个兜底）
    traded_codes = {x["code"] for x in buys}
    for code, h in holds.items():
        qty = int(h.get("qty") or 0)
        avail = int(h.get("avail") or 0)
        if qty > 0 and avail <= 0 and code not in traded_codes:
            q = _q(code)
            buys.append({"code": code, "name": h.get("name"),
                         "qty": qty, "price": h.get("cost"),
                         "now": q.get("price"), "pct": q.get("pct"),
                         "time": "", "src": "T+1推断"})

    # 3) 每只持仓的当日盈亏，按金额排序
    rows = []
    for code, h in holds.items():
        q = _q(code)
        px = q.get("price") or h.get("price") or 0
        cost = h.get("cost") or 0
        qty = int(h.get("qty") or 0)
        prev = q.get("prev_close") or 0
        avail = int(h.get("avail") or 0)
        today_qty = max(0, qty - avail)
        dpl = 0.0
        if prev:
            dpl = (px - prev) * avail + (px - (cost or prev)) * today_qty
        rows.append({
            "code": code, "name": h.get("name"), "qty": qty, "avail": avail,
            "cost": round(cost, 3), "price": round(px, 3), "pct": q.get("pct"),
            "day_pnl": round(dpl, 2),
            "float_pnl": round((px - cost) * qty, 2) if cost else 0.0,
            "float_pct": round((px / cost - 1) * 100, 2) if cost else None,
            "is_today_buy": today_qty > 0,
        })
    rows.sort(key=lambda x: -(x["day_pnl"] or 0))

    # 4) 我今天推荐的票 vs 实际表现
    picks_perf = []
    for p in ((screen or {}).get("picks") or []):
        code = p.get("code")
        q = _q(code)
        px = q.get("price") or p.get("price") or 0
        rec_px = p.get("price") or 0
        held = code in holds
        picks_perf.append({
            "code": code, "name": p.get("name"), "group": p.get("group"),
            "rec_price": rec_px, "now": px,
            "chg_since_rec": round((px / rec_px - 1) * 100, 2) if rec_px else None,
            "today_pct": q.get("pct"),
            "confidence": p.get("confidence"),
            "held": held,
            "reason": (p.get("reason") or "")[:120],
        })

    # 5) 今天给出 SELL/BUY 信号的票，后来怎么走了
    sigs = []
    for code, s in (signals or {}).items():
        g = (s.get("signal") or {})
        act = (g.get("action") or "").upper()
        if act not in ("BUY", "SELL"):
            continue
        q = _q(code)
        px = q.get("price") or 0
        snap = s.get("price") or 0
        sigs.append({
            "code": code, "name": s.get("name"), "action": act,
            "at_price": snap, "now": px,
            "chg_since": round((px / snap - 1) * 100, 2) if snap and px else None,
            "ts": s.get("ts"),
        })

    acct = {
        "day_pnl": pos.get("day_pnl"),
        "day_pnl_pct": pos.get("day_pnl_pct"),
        "total_assets": pos.get("total_assets"),
        "cash": pos.get("cash"),
        "market_value": pos.get("market_value"),
        "updated": pos.get("updated"),
    }
    return {"date": time.strftime("%Y-%m-%d"), "account": acct,
            "buys": buys, "sells": sells, "holdings": rows,
            "picks_perf": picks_perf, "signals": sigs}


def build_review_prompt(d):
    """把素材整理成给模型看的文本"""
    L = []
    a = d["account"]
    L.append("【日期】%s" % d["date"])
    L.append("【账户】当日盈亏 %s 元 (%s%%)｜总资产 %s｜可用 %s｜持仓市值 %s" % (
        a.get("day_pnl"), a.get("day_pnl_pct"), a.get("total_assets"),
        a.get("cash"), a.get("market_value")))
    L.append("")

    L.append("【今日买入】共 %d 笔" % len(d["buys"]))
    for b in d["buys"]:
        extra = ""
        # 只有真实成交价才能算涨跌幅。T+1 推断出来的「成本」是券商摊薄后的价，
        # 老仓位今天加仓时会被摊成很离谱的数（比如 29.5 的票现价 15.8），
        # 拿它算 -46% 纯属误导。
        if b.get("src") == "成交记录" and b.get("now") and b.get("price"):
            try:
                extra = " → 现价 %s (%+.2f%%)" % (
                    b["now"], (float(b["now"]) / float(b["price"]) - 1) * 100)
            except (TypeError, ValueError, ZeroDivisionError):
                extra = ""
        elif b.get("src") == "T+1推断":
            extra = " → 现价 %s（成本为券商摊薄值，不代表今日成交价）" % (b.get("now") or "-")
        L.append("  %s %s 买 %s 股 @ %s%s ［%s］" % (
            b.get("code"), b.get("name"), b.get("qty"), b.get("price"),
            extra, b.get("src")))
    L.append("")

    if d["sells"]:
        L.append("【今日卖出】共 %d 笔" % len(d["sells"]))
        for s in d["sells"]:
            L.append("  %s %s 卖 %s 股 @ %s ［%s %s］" % (
                s.get("code"), s.get("name"), s.get("qty"), s.get("price"),
                s.get("time") or "", s.get("src")))
        L.append("")

    L.append("【持仓当日盈亏排行】")
    for h in d["holdings"][:12]:
        L.append("  %s %s %s股 今日 %+.0f 元 (%+.2f%%) 浮动 %+.1f%%%s" % (
            h["code"], h["name"], h["qty"], h["day_pnl"] or 0, h["pct"] or 0,
            h["float_pct"] or 0, " ←今日买入" if h["is_today_buy"] else ""))
    if len(d["holdings"]) > 12:
        L.append("  …其余 %d 只" % (len(d["holdings"]) - 12))
    L.append("")

    if d["picks_perf"]:
        L.append("【我今天推荐的票，之后表现】")
        for p in d["picks_perf"]:
            L.append("  %s %s [%s] 推荐价 %s → 现价 %s (%+.2f%%) 置信度 %s%s" % (
                p["code"], p["name"], p["group"], p["rec_price"], p["now"],
                p["chg_since_rec"] or 0, p["confidence"],
                " 【已买入】" if p["held"] else ""))
        L.append("")

    if d["signals"]:
        L.append("【今日给出的买卖信号及事后走势】")
        for s in d["signals"][:10]:
            L.append("  %s %s %s 触发于 %s → 现价 %s (%+.2f%%)" % (
                s["code"], s["name"], s["action"], s["at_price"], s["now"],
                s["chg_since"] or 0))
        L.append("")

    L.append("""【任务】对今天这一天的交易做复盘。要求：
1. 只依据上面给的数据，不要编造没发生的事，不要臆测我的心理。
2. 「做得好」和「做得差」各 2~3 条，每条都要引用具体数字（哪只票、多少钱、多少百分点）。
3. 改进意见要可执行：具体到「下次遇到某情况该怎么做」，不要写"加强研究""控制风险"这类空话。
4. 如果整体是赚的，也要指出赚里有多少是运气（比如大盘普涨），别一味夸。
5. 输出 JSON，不要任何额外文字。

输出 schema：
{
  "summary": "一句话总结今天（50字内，要有具体数字）",
  "good": ["做得好1", "做得好2"],
  "bad": ["做得差1", "做得差2"],
  "improve": ["改进1", "改进2", "改进3"],
  "next_focus": "明天最该注意的一件事（40字内）"
}""")
    return "\n".join(L)


def review(cfg, pos=None, signals=None, screen=None):
    """生成复盘。返回 (result, usage, prompt)"""
    d = collect_today(pos=pos, signals=signals, screen=screen)
    prompt = build_review_prompt(d)

    msgs = [{"role": "system",
             "content": "你是一名严谨的交易复盘教练，擅长用数据指出问题，不说套话。"},
            {"role": "user", "content": prompt}]

    import copy
    c = copy.deepcopy(cfg or {})
    c.setdefault("llm", {})["max_tokens"] = 5000   # 注意：要改 cfg["llm"]["max_tokens"]，顶层改了没用
    raw, usage = core.llm_chat(msgs, c, json_mode=False)   # json_object 模式下这个 prompt 会返回空
    if not raw or len(raw.strip()) < 20:
        print("[review] 模型输出异常，原始内容=%r" % raw)
    try:
        res = core.parse_json_loose(raw)
    except Exception:
        res = {"summary": "复盘解析失败", "good": [], "bad": [],
               "improve": [], "next_focus": ""}

    return ({"date": d["date"], "account": d["account"],
             "buys": d["buys"], "sells": d["sells"],
             "holdings": d["holdings"][:15],
             "holdings_total": len(d["holdings"]),   # 前端显示用，避免「15只」vs模型说的24只对不上
             "picks_perf": d["picks_perf"],
             "summary": res.get("summary") or "",
             "good": (res.get("good") or [])[:4],
             "bad": (res.get("bad") or [])[:4],
             "improve": (res.get("improve") or [])[:4],
             "next_focus": res.get("next_focus") or "",
             "ts": time.strftime("%H:%M:%S"), "ts_epoch": time.time()},
            usage, prompt)
