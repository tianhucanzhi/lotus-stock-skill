# -*- coding: utf-8 -*-
"""买卖点记录：存取每一笔真实成交，供 K 线图标注 B/S。

数据来源优先级：
  1. 券商「成交」页同步（F7）——最权威，含成交价与成交时间
  2. 手动补录
  3. 工作台下单成功后的回执

去重键：日期 + 时间 + 代码 + 方向 + 数量（同一笔成交不会重复写入）
"""
import json, os, time

BASE = os.path.dirname(os.path.abspath(__file__))
TRADES_PATH = os.path.join(BASE, "trades.json")


def load():
    try:
        d = json.load(open(TRADES_PATH, encoding="utf-8"))
        return d.get("trades") or []
    except Exception:
        return []


def save(trades):
    trades = sorted(trades, key=lambda t: (t.get("date") or "", t.get("time") or ""))
    json.dump({"_note": "买卖成交记录。K线图据此标注 B/S。date=YYYYMMDD time=HH:MM:SS",
               "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
               "trades": trades},
              open(TRADES_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return trades


def _key(t):
    return "%s|%s|%s|%s|%s" % (t.get("date"), t.get("time"), t.get("code"),
                               t.get("side"), t.get("qty"))


def add_many(items, source="券商"):
    """批量追加，自动去重。items 需含 code/side/price/qty，date+time 可选。"""
    cur = load()
    seen = {_key(t) for t in cur}
    added = []
    for it in items:
        code = str(it.get("code") or "").strip()
        side = (it.get("side") or "").lower()
        if len(code) != 6 or side not in ("buy", "sell"):
            continue
        try:
            price = round(float(it.get("price") or 0), 3)
            qty = int(float(it.get("qty") or 0))
        except (TypeError, ValueError):
            continue
        if price <= 0 or qty <= 0:
            continue
        d = str(it.get("date") or time.strftime("%Y%m%d"))
        tm = str(it.get("time") or time.strftime("%H:%M:%S"))
        if len(tm) == 5:
            tm += ":00"
        rec = {"date": d, "time": tm, "code": code, "name": it.get("name") or "",
               "side": side, "price": price, "qty": qty,
               "amount": round(price * qty, 2), "source": source}
        k = _key(rec)
        if k in seen:
            continue
        seen.add(k)
        cur.append(rec)
        added.append(rec)
    if added:
        save(cur)
    return added


def for_code(code):
    return [t for t in load() if t.get("code") == code]


def by_date_map(codes=None):
    """{code: {YYYYMMDD: [{side, price, qty, time}, ...]}}"""
    out = {}
    for t in load():
        if codes and t.get("code") not in codes:
            continue
        out.setdefault(t["code"], {}).setdefault(t["date"], []).append({
            "side": t["side"], "price": t["price"], "qty": t["qty"], "time": t["time"]})
    return out


def stats(code):
    """该股票的买卖汇总：笔数、总买入、总卖出、最后一次动作。"""
    ts = for_code(code)
    if not ts:
        return None
    buys = [t for t in ts if t["side"] == "buy"]
    sells = [t for t in ts if t["side"] == "sell"]
    return {
        "count": len(ts),
        "buy_count": len(buys), "sell_count": len(sells),
        "buy_amount": round(sum(t["amount"] for t in buys), 2),
        "sell_amount": round(sum(t["amount"] for t in sells), 2),
        "last": ts[-1],
    }
