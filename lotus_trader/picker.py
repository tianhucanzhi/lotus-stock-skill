# -*- coding: utf-8 -*-
"""选股大脑：把筛选出的候选（已带技术面）+ 同花顺热榜交给 LLM 精选，产出「买什么」。

与 brain.analyze 的区别：
  analyze  = 对一只已知的票判断买卖（持仓管理）
  pick     = 从一堆候选/热榜里挑出值得买的（机会发现）

两组输入：
  A 组 = 规则筛选（涨幅、换手、资金/成交额、市值、流动性达标）
  B 组 = 同花顺热榜 Top100（人气维度，与 A 组口径完全不同，含事件驱动）
"""
import json, time

from .core import llm_chat, parse_json_loose

PICK_SYSTEM = """你是一名严谨的 A 股短线选股分析员。你的任务是从给定候选里**精选出真正值得买入的**，
而不是把候选全部夸一遍。必须遵守：

1. 只依据我给的数据，不得编造题材、消息、财报。
2. 不要为凑数塞垃圾，但也不要过度保守：强势 2~3 只、低吸 1~2 只、持仓加仓 0~2 只是合理区间（合计 4~6 只）。
3. 短线选股看四件事：资金是否真流入、位置是否不过高、活跃度是否足够、有没有明显雷（利空/质押/异动公告）。
4. 必须为每只写清「买点区间」和「止损位」，不能只说"可以关注"。
5. 我给两组数据：A 组是规则筛出来的（涨幅/换手/资金达标），B 组是同花顺人气热榜（含事件驱动，
   也含已涨停买不进的）。两组都出现的叫双维度共振。B 组里纯粹因为涨停/炒作上榜的不要选。
6. 输出必须是 JSON，不要任何 JSON 以外的文字。

输出 schema：
{
  "market_view": "一句话判断当下大盘环境（30字内）",
  "picks": [
    {
      "code": "6位代码",
      "name": "名称",
      "confidence": 0.0-1.0,
      "reason": "为什么买，必须引用我给的具体数字（资金/换手/位置/均线/热度/上榜理由）",
      "entry_zone": {"low": number, "high": number},
      "stop_loss": number,
      "risk": "最大的一个风险点",
      "source": "A组 或 B组 或 共振",
      "kind": "new=新建仓 或 add=加仓（该股已在持仓里）",
      "repeat": "true=这只上一轮也推荐过（仅在确实依然最优时用）",
      "catalyst": "这只票受益于哪条今日消息/哪个题材（没有就写空字符串）"
    }
  ],
  "policy_view": "对今日消息面的判断（30字内）：真正的驱动是什么、哪个方向受益，没有明显消息就写「无」",
  "hot_view": "对 B 组热榜整体的判断（60字内）：哪几个题材在聚人气、哪些是纯炒作/涨停不该追、热榜与 A 组有无共振",
  "avoid": ["候选里你特意排除的，写代码+一句话原因，最多3条"]
}"""


def _evidence_score(p, src, cand):
    """可数证据打分：只算能被事实核对的项。

    分数代表「有多少条独立证据同时指向这只票」，而不是「模型有多看好」。
    模型的 confidence 常年 0.45~0.55 没有区分度，不能再当强度指标用。
    """
    sc = 1          # 基础分：模型愿意把它选进候选，本身算一条弱证据
    hits = []

    cat = (p.get("catalyst") or "").strip()
    if cat:
        sc += 2; hits.append("消息催化")

    mp = src.get("main_pct")
    try:
        if mp is not None:
            mp = float(mp)
            if mp >= 8:
                sc += 2; hits.append("主力强流入%.0f%%" % mp)
            elif mp >= 4:
                sc += 1; hits.append("主力流入%.0f%%" % mp)
            elif mp <= -5:
                sc -= 2; hits.append("主力流出%.0f%%" % abs(mp))
    except Exception:
        pass

    hr = src.get("hot_rank") or src.get("rank")
    try:
        if hr:
            hr = int(hr)
            if hr <= 20:
                sc += 2; hits.append("热榜第%d" % hr)
            elif hr <= 50:
                sc += 1; hits.append("热榜第%d" % hr)
    except Exception:
        pass

    tech = str(cand.get("tech") or "")
    if "MA20上方" in tech or "多头" in tech:
        sc += 1; hits.append("技术面多头")

    if src.get("group") == "低吸":
        sc += 1; hits.append("低位")

    try:
        bias = src.get("ma20_bias")
        if bias is not None and float(bias) > 5:
            sc -= 2; hits.append("乖离过大%.0f%%" % float(bias))
    except Exception:
        pass
    if src.get("yest_limit_up"):
        sc -= 2; hits.append("昨日涨停")
    try:
        vr = src.get("yest_vol_ratio")
        if vr is not None and float(vr) >= 1.8:
            sc -= 1; hits.append("昨日天量")
    except Exception:
        pass

    if sc >= 5:
        grade, label = "A", "强"
    elif sc >= 2:
        grade, label = "B", "中"
    else:
        grade, label = "C", "弱"

    return {"score": sc, "grade": grade, "label": label, "hits": hits[:6]}


def _entry_mode(rec_price, lo, hi):
    """买点区间相对「推荐时价格」的位置，反映模型的态度。

      entry_high > 现价  → 愿意追到更高价 = 看好，快速买入
      entry_high < 现价  → 要求更低价才买   = 等回调
    另附两个百分比，方便直接看「要追几个点」或「要等几个点」。
    """
    try:
        rec = float(rec_price or 0)
        lo = float(lo or 0)
        hi = float(hi or 0)
    except (TypeError, ValueError):
        return {"entry_mode": None}
    if rec <= 0 or hi <= 0:
        return {"entry_mode": None}

    up_pct = round((hi / rec - 1) * 100, 2)     # 上限相对现价
    dn_pct = round((lo / rec - 1) * 100, 2)     # 下限相对现价

    # 判定口径按「买点上限 vs 推荐时价格」：
    #   上限高于现价 → 模型愿意追到更高价才买 = 看好，快买
    #   上限低于现价 → 模型要求跌下来才买     = 等回调
    if hi > rec * 1.02:
        mode, label = "chase_strong", "强势追入"     # 愿追 2% 以上，非常看好
    elif hi > rec * 1.002:
        mode, label = "chase", "看好·可追"           # 略高于现价
    elif hi >= rec * 0.998:
        mode, label = "inline", "现价可买"           # 基本等于现价
    else:
        mode, label = "wait", "等回调"               # 上限低于现价

    return {"entry_mode": mode, "entry_label": label,
            "entry_up_pct": up_pct, "entry_dn_pct": dn_pct}


def _brief_profile(c):
    """行业·概念，给模型看「这家公司是做什么的」"""
    pr = c.get("profile") or {}
    ind = pr.get("industry") or ""
    cs = [x for x in (pr.get("concepts") or []) if x][:6]
    if not ind and not cs:
        return "板块未知"
    out = ind or ""
    if cs:
        out += ("·" if out else "") + "、".join(cs)
    return out


def _fmt_cand(c, i):
    t = c.get("tech") or {}
    mi = c.get("main_in")
    # 资金流可能缺失（新浪数据源不提供），缺就说"未提供"，不要写成 0 万误导模型
    if mi is None:
        fund = "主力资金(未提供)"
    else:
        _p = c.get("main_pct")
        _x = c.get("main_xl")
        fund = "主力净流入%+.0f万" % (float(mi) / 1e4)
        if _p is not None:
            fund += "(%+.1f%%)" % float(_p)
        if _x is not None:
            fund += " 超大单%+.0f万" % (float(_x) / 1e4)
    vr = c.get("vol_ratio")
    vrs = ("量比%.2f" % float(vr)) if vr is not None else "量比n/a"
    hotmark = ""
    if c.get("hot_rank"):
        hotmark = " [同花顺热榜第%d名]" % c["hot_rank"]
    return (
        "%d) [%s] %s %s 现价%.2f 涨幅%+.2f%% 换手%.2f%% %s 流通市值%.0f亿 成交额%.2f亿 %s "
        "| 60日分位%s%% MA5=%s MA20=%s 乖离%s%% 近20日%s%%%s [%s]"
        % (i, c.get("group") or "-", c.get("code"), c.get("name"),
           c.get("price") or 0, c.get("pct") or 0,
           c.get("turnover") or 0, vrs,
           (c.get("float_cap") or 0) / 1e8, (c.get("amount") or 0) / 1e8, fund,
           t.get("pos_in_60d", "?"), t.get("ma5", "?"), t.get("ma20", "?"),
           c.get("ma20_bias") if c.get("ma20_bias") is not None else "?",
           t.get("ret20d_pct", "?"), hotmark, _brief_profile(c))
    )


def _fmt_hot(h):
    """同花顺热榜一行：名次/代码/名称/涨幅/热度/名次变化/是否可买/上榜理由"""
    row = "#%-3d %s %s %+.2f%%" % (h.get("rank") or 0, h.get("code"),
                                    h.get("name") or "", h.get("pct") or 0)
    extra = []
    if h.get("rate"):
        extra.append("热度%.0f万" % (h["rate"] / 1e4))
    chg = h.get("chg")
    if chg not in (None, "", 0, "0"):
        try:
            c = int(float(chg))
            extra.append("名次%s%d" % ("↑" if c > 0 else "↓", abs(c)))
        except (TypeError, ValueError):
            extra.append("名次变化%s" % chg)
    if h.get("blocked"):
        extra.append("[不可买:%s]" % h["blocked"])
    if extra:
        row += " " + " ".join(extra)
    if h.get("analyse"):
        row += " ｜" + h["analyse"][:70]
    return row


def build_pick_prompt(cands, market=None, cash=None, held_codes=None, hot=None, held_detail=None, total_assets=None, sell_codes=None, recent_codes=None, flash=None):
    lines = []
    if market:
        lines.append("【大盘】" + "；".join("%s %.2f(%+.2f%%)" % (m["name"], m["price"], m["pct"]) for m in market))
    if cash:
        lines.append("【可用资金】%.2f 元" % cash)
    if held_codes:
        # 已持有不再是「别推荐」，而是「可以加仓」——需要带上成本和仓位，模型才判断得了该不该加
        hd = held_detail or {}
        if hd:
            lines.append("【当前持仓】共 %d 只（可以加仓，但要过仓位关）：" % len(held_codes))
            for code in held_codes:
                d = hd.get(code) or {}
                wtxt = ""
                ta = float(total_assets or 0)
                if ta > 0 and d.get("mv"):
                    wtxt = " 占总资产%.1f%%" % (float(d["mv"]) / ta * 100)
                lines.append("  %s %s %s股 可用%s 成本%.3f 浮盈%s%s" % (
                    code, d.get("name") or "",
                    d.get("qty") or 0, d.get("avail") or 0,
                    float(d.get("cost") or 0),
                    ("%+.1f%%" % d["pnl_pct"]) if d.get("pnl_pct") is not None else "?",
                    wtxt))
        else:
            lines.append("【已持有】" + "、".join(held_codes) + "（可以加仓，需说明理由）")
    lines.append("")
    lines.append("5.2 判断位置不能只看今日涨幅和 60 日分位：【乖离】= 现价比 MA20 高多少，"
                 "超过 +8% 说明已经跑离成本区，即使今天没涨也属于追高，不是低吸。"
                 "同时警惕【放量滞涨】：连续多日成交额是平常的数倍、但价格不涨甚至转跌，"
                 "一般是高位派发，别当成「资金关注度高」。")
    lines.append("5.5 B 组是同花顺人气热榜（含涨停买不进的），必须看完并给出 hot_view："
                 "它反映的是「眼下资金和散户注意力在哪」，不是买入建议。"
                 "热榜票若同时出现在 A 组叫共振，可信度更高；纯靠涨停/消息上榜且已经涨很多的不要选。")
    # 今日市场快讯：政策/宏观/行业要闻，是量价背后真正的驱动
    if flash:
        lines.append("【今日市场快讯】（时间倒序，已剔除个股增持/中标等噪音）")
        for f0 in flash[:14]:
            lines.append("  · " + (f0.get("title") or f0.get("content") or "")[:70])
        lines.append("  判断要求：这些消息里哪些是真正的市场驱动？受益的是哪些板块/概念？"
                      "当前候选里有没有正好踩在风口上的？如果某只票明显受益，请在 reason 里点名是哪条消息。"
                      "同时警惕「消息已经涨完了」——如果板块已连续大涨，别追高。")
        lines.append("")

    rc = [c for c in (recent_codes or []) if c]
    if rc:
        lines.append("【最近 2 小时内已推荐过】" + "、".join(rc[:12]) + "（共 %d 只）" % len(rc))
        lines.append("  如果这些票依然是最优选择，可以保留并在 kind 旁标注 repeat=true；"
                     "但只要出现同等甚至更好的新机会，优先给新票 —— 用户短时间内重复看到同一批会失去价值。"
                     "不要为了换新而降低标准，也不要无脑复制上一轮。")
    sc = [c for c in (sell_codes or []) if c]
    if sc:
        lines.append("【巡盘已判卖出的股票】" + "、".join(sc)
                     + "：这些票刚被持仓分析判为 SELL（减仓/止盈/趋势走弱）。"
                     "绝不要对它们给 add（加仓）——同一时刻又卖又买是自相矛盾的。"
                     "若你认为卖出判断有误，只能在 picks 之外的文字里说明，不要放进 picks。")
    lines.append("5.8 关于已持有的票：不要一概排除。它们可能正是最好的加仓对象（回踩支撑不破、"
                 "突破平台、趋势强化）。但加仓必须过三关："
                 "① 加仓后该股市值不超过总资产 20%（超了就别加，集中度风险）；"
                 "② 说清是「回踩加仓」还是「突破加仓」，并给出加仓后可守的止损；"
                 "③ 加仓的股数当日 T+1 不可卖，要接受这个流动性代价。"
                 "满足条件就把 kind 写成 add，理由里讲清加仓逻辑；不满足就写明为什么有仓位也不加。")
    lines.append("6. 【硬性要求】picks 必须尽量覆盖三组，不要全押强势："
                 "① 强势组（涨幅≥3%，看动量）2~3 只；"
                 "② 启动组（涨幅 1.5~3% 且放量，资金刚进去、还没拉起来）1~2 只；"
                 "③ 低吸组（横盘缩量、贴着支撑）1~2 只；"
                 "④ 持仓加仓 0~2 只。合计 4~6 只。"
                 "哪一组确实没有合理标的，就在 market_view 里写明原因（例如「今日无低吸机会」）。"
                 "不要因为强势票看起来更亮眼就只推强势票——用户明确需要不同位置的选择，"
                 "全是当天大涨的票他没法买。")
    lines.append("   各组看点：强势组看动量+资金强度；"
                 "启动组看量比是否真放大（缩量的不算启动，那是横盘不是启动）；"
                 "低吸组看是否贴近 MA20/MA60 支撑、日内是否已由弱转强"
                 "（现价从当日最低抬起来、pos_day 在 0.4~0.6 之间，pos_day 接近 0 说明还在创新低，别买）。")
    lines.append("【A 组：规则筛选候选】共 %d 只（涨幅 -3~9.6%%、换手 3~25%%、成交额≥3000万、"
                 "市值 20~800亿），按 强势/启动/低吸 三组各取前若干，组内按得分排序：" % len(cands))
    for i, c in enumerate(cands, 1):
        lines.append(_fmt_cand(c, i))

    if hot:
        buyable = sum(1 for h in hot if not h.get("blocked"))
        lines.append("")
        lines.append("【B 组：同花顺热榜 Top%d（人气维度，含事件驱动；与 A 组口径完全不同）】"
                     "其中可买 %d 只，另 %d 只已标 [不可买]（涨停/科创无权限/ST），"
                     "列出来是为了让你看清当下市场人气集中在哪："
                     % (len(hot), buyable, len(hot) - buyable))
        for h in hot:
            lines.append(_fmt_hot(h))
        lines.append("")
        lines.append("选股指引：A 组看「资金与技术位置」，B 组看「人气与事件驱动」。"
                     "两组都出现的是双维度共振，通常最值得关注；"
                     "只在 B 组出现、且没有真实基本面或事件支撑的纯炒作票，不要选。")

    lines.append("")
    lines.append("现在是 %s。请精选买入标的，注意 A 股 T+1 和涨跌停限制。"
                 % time.strftime("%Y-%m-%d %H:%M"))
    return "\n".join(lines)


def pick(candidates, cfg, market=None, cash=None, held_codes=None, max_picks=None, hot=None, held_detail=None, total_assets=None, sell_codes=None, recent_codes=None, flash=None):
    """返回 (result_dict, usage, prompt)"""
    hot = hot or []
    if not candidates and not hot:
        return {"market_view": "无候选", "picks": [], "avoid": []}, {}, ""

    if max_picks is None:
        try:
            max_picks = int(((cfg or {}).get("screen") or {}).get("max_picks") or 6)
        except (TypeError, ValueError):
            max_picks = 6
    prompt = build_pick_prompt(candidates, market, cash, held_codes, hot=hot,
                              held_detail=held_detail, total_assets=total_assets,
                              sell_codes=sell_codes, recent_codes=recent_codes, flash=flash)
    msgs = [{"role": "system", "content": PICK_SYSTEM}, {"role": "user", "content": prompt}]
    raw, usage = llm_chat(msgs, cfg)

    try:
        res = parse_json_loose(raw)
    except Exception as _e1:
        # 常见两种：①输出被 max_tokens 截断 ②格式跑偏。
        # 重试时明确要求精简，否则同样的长度会再截断一次。
        _truncated = bool((usage or {}).get("truncated"))
        _hint = ("上面的输出被长度上限截断了。请重新输出，务必精简："
                 "market_view/policy_view/hot_view 各不超过 40 字，"
                 "每只票的 reason 不超过 40 字，risks 只写 1 条。"
                 "先保证 JSON 结构完整，宁可少写分析也不要被截断。"
                 if _truncated else
                 "输出不是合法 JSON，请只输出 JSON 对象，不要任何解释文字。")
        msgs.append({"role": "assistant", "content": raw[:600]})
        msgs.append({"role": "user", "content": _hint})
        raw, usage = llm_chat(msgs, cfg)
        try:
            res = parse_json_loose(raw)
        except Exception as _e2:
            res = {"market_view": "解析失败（%s）" % ("输出被截断" if _truncated else "JSON 格式错误"),
                   "picks": [], "avoid": []}

    cand_by_code = {c.get('code'): c for c in (candidates or [])}
    picks = []
    by_code = {c["code"]: c for c in candidates}
    # 热榜里可买的也允许被选中（模型可能基于人气/事件选它）
    for h in hot:
        if not h.get("blocked") and h["code"] not in by_code:
            by_code[h["code"]] = h

    _sell_set = set(c for c in (sell_codes or []) if c)
    dropped_conflict = []
    for p in (res.get("picks") or [])[:max_picks]:
        code = str(p.get("code") or "").strip()
        if code not in by_code:
            continue          # 模型幻觉出的代码一律丢弃
        # 同一只票刚被判卖出，又出现在加仓建议里 —— 直接丢掉，别自相矛盾
        if code in _sell_set:
            dropped_conflict.append(code)
            continue
        src = by_code[code]
        if src.get("blocked"):
            continue          # 模型选了不可买的（涨停/无权限），丢弃
        ez = p.get("entry_zone") or {}
        try:
            lo = float(ez.get("low") or src.get("price") or 0)
            hi = float(ez.get("high") or src.get("price") or 0)
        except (TypeError, ValueError):
            lo = hi = float(src.get("price") or 0)
        picks.append({
            "code": code,
            "name": src.get("name"),
            "price": src.get("price"),
            "pct": src.get("pct"),
            "turnover": src.get("turnover"),
            "main_in": src.get("main_in"),
            "main_pct": src.get("main_pct"),
            "main_xl": src.get("main_xl"),
            "float_cap": src.get("float_cap"),
            "tech": src.get("tech"),
            "profile": src.get("profile") or {},
            # A 组候选的热榜名次存在 hot_rank，B 组热榜条目存在 rank
            "hot_rank": src.get("hot_rank") or src.get("rank"),
            "hot_rate": src.get("rate"),
            "hot_reason": (src.get("analyse") or "")[:100],
            "pick_source": (p.get("source") or "")[:20],
            # 三组标签，前端标出来，让用户一眼看清位置高低。
            # 热榜票没有 group 字段（不是选股出来的），按涨幅兜底：>=3 强势、1.5~3 启动、其余低吸
            "pos_day": src.get("pos_day"),          # 日内位置（0=当日最低，1=最高），前端用于显示买点高低
            "group": src.get("group") or (
                "强势" if (src.get("pct") or 0) >= 3
                else ("启动" if (src.get("pct") or 0) >= 1.5 else "低吸")),
            "kind": "add" if code in (held_codes or []) else "new",
            "catalyst": (p.get("catalyst") or "")[:80],
            "repeat": bool(p.get("repeat")) or (code in set(recent_codes or [])),
            "held": (held_detail or {}).get(code),
            "confidence": max(0.0, min(1.0, float(p.get("confidence") or 0))),   # 模型自评，区分度差，仅存档
            "evidence": _evidence_score(p, src, cand_by_code.get(code) or {}),
            "reason": (p.get("reason") or "")[:200],
            "entry_low": round(min(lo, hi), 2),
            "entry_high": round(max(lo, hi), 2),
            **_entry_mode(src.get("price") or 0, min(lo, hi), max(lo, hi)),
            "stop_loss": p.get("stop_loss"),
            "risk": (p.get("risk") or "")[:120],
            "ts": time.strftime("%H:%M:%S"),
            "ts_epoch": time.time(),
        })

    # 热榜来源的 picks 没有经过 screener，profile 是空的，这里统一补齐
    if picks:
        try:
            from . import feed as _feed
            for pk in picks:
                if not (pk.get("profile") or {}).get("industry") and not (pk.get("profile") or {}).get("concepts"):
                    try:
                        pk["profile"] = _feed.profile(pk["code"]) or {}
                    except Exception:
                        pass
        except Exception:
            pass

    return ({"market_view": res.get("market_view") or "",
             "hot_view": (res.get("hot_view") or "")[:160],
             "policy_view": (res.get("policy_view") or "")[:120],
             "conflict_dropped": dropped_conflict,
             "picks": picks,
             "avoid": (res.get("avoid") or [])[:3],
             "candidate_count": len(candidates)},
            usage, prompt)
