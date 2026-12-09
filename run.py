# -*- coding: utf-8 -*-
"""炒股 Agent 主入口。

用法：
  python run.py watch 002240                    # 单只：数据 → LLM 分析 → 风控 → 建议单（不执行）
  python run.py watch 002240 --live             # 允许执行（仍需 can_execute）
  python run.py scan                            # 扫自选清单，逐只出信号
  python run.py scan --live --yes               # 实盘模式（危险，需明确）
  python run.py brief                           # 只出数据快照，不调 LLM（省 token）
"""
import json, os, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lotus_trader.core import ROOT, load_config, audit
from lotus_trader import feed, brain, planner, executor

POS_PATH = os.path.join(ROOT, "positions.json")


def load_positions():
    try:
        return json.load(open(POS_PATH, encoding="utf-8"))
    except Exception:
        return {"holdings": {}, "cash": 0, "total_assets": 0}


def holding_for(code, pos):
    h = (pos.get("holdings") or {}).get(code)
    if not h:
        return None
    return {"qty": h.get("qty"), "avail": h.get("avail"), "cost": h.get("cost"),
            "price": None}  # price 由 quote 填


def fmt_pct(v):
    try:
        return "%+.2f%%" % float(v)
    except (TypeError, ValueError):
        return "n/a"


def separator(ch="─", n=72):
    return ch * n


def one(code, cfg, pos, live=False, auto_yes=False, brief=False):
    print(separator("═"))
    ctx = feed.collect(code)
    q = ctx["quote"]
    if q.get("error"):
        print("× %s 行情获取失败：%s" % (code, q["error"]))
        return None
    t = ctx.get("technicals") or {}
    print("  %s %s   现价 %s  %s   成交额 %.2f亿"
          % (q["code"], q["name"], q["price"], fmt_pct(q.get("pct")), (q.get("amount") or 0) / 1e8))
    print("  技术面: MA5=%s MA10=%s MA20=%s | 60日分位 %s%% | 近20日 %s%% | 均振幅 %s%%"
          % (t.get("ma5"), t.get("ma10"), t.get("ma20"), t.get("pos_in_60d"),
             t.get("ret20d_pct"), t.get("avg_amp20d_pct")))
    news = [n for n in ctx.get("news", []) if n.get("title")]
    print("  新闻 %d 条，公告 %d 条" % (len(news), len([a for a in ctx.get("announcements", []) if a.get("title")])))
    if news:
        print("   · " + news[0]["title"][:56])

    h = holding_for(code, pos)
    if h and q.get("price"):
        h["price"] = q["price"]

    if brief:
        return {"code": code, "quote": q}

    market = feed.index_snapshot()
    sig, usage, raw = brain.analyze(ctx, cfg, holding=h, market=market)
    plan, checks = planner.make_plan(sig, q, h, cfg, allow_live=live)

    print(separator())
    print("  【信号】%s   置信度 %.2f   周期 %s" % (sig["action"].upper(), sig["confidence"], sig.get("horizon")))
    print("  【一句话】%s" % sig.get("one_line"))
    for r_ in (sig.get("reasons") or [])[:3]:
        print("   + %s" % r_)
    for r_ in (sig.get("risks") or [])[:2]:
        print("   ! %s" % r_)
    if sig.get("invalidation"):
        print("   ⊥ 作废条件：%s" % sig["invalidation"])

    if plan:
        print(separator("·"))
        print("  【委托计划】%s %s %d 股 @ %.2f  金额 %.2f 元"
              % (plan["side"], plan["code"], plan["qty"], plan["price"], plan["amount"]))
        bad = [c for c in checks if not c[1]]
        print("  【风控】%s" % ("全部通过" if not bad else "；".join("%s(%s)" % (c[0], c[2]) for c in bad)))
        if plan["can_execute"]:
            print("  【可执行】是 → 加 --live 即会真提交")
        else:
            print("  【可执行】否 → %s" % plan["blocked_reason"])

        res = executor.execute(plan, cfg, sig, live=(live and plan["can_execute"]), auto_confirm=auto_yes)
        print("  【执行】mode=%s ok=%s" % (res.get("mode"), res.get("ok")))
        if res.get("output"):
            tail = [l for l in res["output"].splitlines() if l.strip()][-4:]
            for l in tail:
                print("     " + l[:150])
    else:
        print("  【委托计划】无（信号不需要动作）")

    audit("signal", cfg, {"code": code, "name": q.get("name"), "price": q.get("price"),
                          "signal": sig, "plan": plan, "usage": usage})
    return {"code": code, "signal": sig, "plan": plan, "quote": q}


def main():
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd = args[0]
    cfg = load_config()
    pos = load_positions()
    live = "--live" in args
    auto_yes = "--yes" in args
    brief = cmd == "brief"

    if cmd in ("watch", "a", "analyze", "brief"):
        codes = [a for a in args[1:] if a.isdigit() and len(a) == 6]
        if not codes:
            print("× 请给出 6 位股票代码，例如：python run.py watch 002240")
            return 1
        for c in codes:
            one(c, cfg, pos, live=live, auto_yes=auto_yes, brief=brief)
        return 0

    if cmd == "scan":
        codes = cfg.get("watchlist") or []
        if not codes:
            print("× watchlist 为空，请在 config.json 里配置")
            return 1
        print("扫描 %d 只：%s" % (len(codes), ", ".join(codes)))
        results = []
        for c in codes:
            try:
                r = one(c, cfg, pos, live=live, auto_yes=auto_yes, brief=brief)
                if r:
                    results.append(r)
            except Exception as e:
                print("× %s 出错：%s" % (c, e))
            time.sleep(0.3)
        # 汇总排序
        rs = [r for r in results if r.get("signal")]
        if rs:
            print(separator("═"))
            print("  汇总（按置信度降序）")
            for r in sorted(rs, key=lambda x: -x["signal"]["confidence"]):
                print("   %-8s %-6s %-6s %.2f  %s" % (
                    r["code"], (r.get("quote") or {}).get("name", "")[:6],
                    r["signal"]["action"].upper(), r["signal"]["confidence"],
                    r["signal"].get("one_line", "")))
        return 0

    print("× 未知命令：%s" % cmd)
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main() or 0)
