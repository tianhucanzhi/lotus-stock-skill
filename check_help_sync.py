# -*- coding: utf-8 -*-
"""找买点逻辑 ↔ 帮助弹窗 一致性自检

规则：任何改动 picker.py / screener.py 里「找买点」的阈值、打分、配额、分档，
     都必须同步更新 ui/index.html 的「找买点 · 完整逻辑」说明。
     帮助弹窗是这套逻辑的唯一基准文档。

用法：python check_help_sync.py
     有差异时退出码 1，可直接挂进提交前检查。
"""
import io
import os
import re
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
PICKER = os.path.join(BASE, "lotus_trader", "picker.py")
SCREENER = os.path.join(BASE, "lotus_trader", "screener.py")
UI = os.path.join(BASE, "ui", "index.html")
CONFIG = os.path.join(BASE, "config.json")


def read(p):
    with io.open(p, encoding="utf-8") as f:
        return f.read()


def norm(s):
    """去掉 HTML 标签和多余空白，方便做纯文本比对。"""
    s = re.sub(r"<[^>]+>", " ", s)
    s = s.replace("&lt;", "<").replace("&gt;", ">").replace("&nbsp;", " ")
    return " ".join(s.split())


def help_text(ui):
    i = ui.find("找买点 · 完整逻辑")
    if i < 0:
        return ""
    # 弹窗内容到 mask 结束
    j = ui.find('id="toast"', i)
    if j < 0:
        j = min(len(ui), i + 20000)
    return norm(ui[i:j])


def code_vals():
    """从代码里抽出「事实值」。缺一个就返回 None，调用方会跳过该项。"""
    pk, sc = read(PICKER), read(SCREENER)
    cfg_txt = read(CONFIG) if os.path.exists(CONFIG) else "{}"
    v = {}

    def grab(txt, pat, cast=float):
        m = re.search(pat, txt)
        return cast(m.group(1)) if m else None

    v["min_pct"] = grab(sc, r'min_pct",\s*(-?[\d.]+)')
    v["max_pct"] = grab(sc, r'max_pct",\s*(-?[\d.]+)')
    v["min_to"] = grab(sc, r'min_turnover",\s*([\d.]+)')
    v["max_to"] = grab(sc, r'max_turnover",\s*([\d.]+)')
    v["min_to_dip"] = grab(sc, r'min_turnover_dip",\s*([\d.]+)')
    v["max_to_dip"] = grab(sc, r'max_turnover_dip",\s*([\d.]+)')
    v["min_px"] = grab(sc, r'min_price",\s*([\d.]+)')
    v["max_px"] = grab(sc, r'max_price",\s*([\d.]+)')
    v["min_fc_yi"] = grab(sc, r'min_float_cap",\s*([\d.]+)e8')
    v["max_fc_yi"] = grab(sc, r'max_float_cap",\s*([\d.]+)e8')
    v["min_amt_wan"] = grab(sc, r'amt < ([\d.]+)e7')
    if v["min_amt_wan"] is not None:
        v["min_amt_wan"] = v["min_amt_wan"] * 1000  # 3e7 元 = 3000 万
    v["bias_max"] = grab(sc, r'bias > ([\d.]+)')
    v["max_picks"] = grab(cfg_txt, r'"max_picks":\s*(\d+)', int)
    v["max_cands"] = grab(cfg_txt, r'"max_candidates":\s*(\d+)', int)

    # 风险扣分（实际写法 pen += 45 / 25 / 20）
    v["pen_limit"] = grab(sc, r'pen \+= (\d+)')
    m_pen = re.findall(r'pen \+= (\d+)', sc)
    if len(m_pen) >= 3:
        v["pen_limit"], v["pen_vol"], v["pen_open"] = [float(x) for x in m_pen[:3]]
    return v


def check(label, cond, detail):
    status = "OK  " if cond else "FAIL"
    print("  [%s] %-22s %s" % (status, label, detail))
    return cond


def main():
    ui = read(UI)
    h = help_text(ui)
    if not h:
        print("!! 找不到「找买点 · 完整逻辑」弹窗")
        return 1

    v = code_vals()
    ok = True
    print("代码事实值 →")
    for k in sorted(v):
        if v[k] is not None:
            print("   %-12s %s" % (k, v[k]))
    print()
    print("帮助弹窗比对 →")

    def need(name, snippet, desc):
        nonlocal ok
        r = check(name, snippet in h, desc if snippet in h else "弹窗里没找到: %r" % snippet)
        ok = ok and r

    # 硬过滤
    if v["min_amt_wan"] is not None:
        need("成交额下限", "%d 万" % int(v["min_amt_wan"]), "≥ %d 万" % int(v["min_amt_wan"]))
    if v["min_pct"] is not None and v["max_pct"] is not None:
        need("涨幅区间", "%g%% ~ +%g%%" % (v["min_pct"], v["max_pct"]),
             "%g%% ~ +%g%%" % (v["min_pct"], v["max_pct"]))
    if v["min_to"] is not None and v["max_to"] is not None:
        need("强势换手", "%g~%g%%" % (v["min_to"], v["max_to"]),
             "%g~%g%%" % (v["min_to"], v["max_to"]))
    if v["min_to_dip"] is not None and v["max_to_dip"] is not None:
        need("低吸换手", "%g~%g%%" % (v["min_to_dip"], v["max_to_dip"]),
             "%g~%g%%" % (v["min_to_dip"], v["max_to_dip"]))
    if v["min_fc_yi"] is not None and v["max_fc_yi"] is not None:
        need("流通市值", "%g 亿 ~ %g 亿" % (v["min_fc_yi"], v["max_fc_yi"]),
             "%g~%g 亿" % (v["min_fc_yi"], v["max_fc_yi"]))
    if v["min_px"] is not None and v["max_px"] is not None:
        need("股价区间", "%g ~ %g 元" % (v["min_px"], v["max_px"]),
             "%g~%g 元" % (v["min_px"], v["max_px"]))
    if v["bias_max"] is not None:
        need("MA20乖离上限", "+%g%%" % v["bias_max"], "+%g%%" % v["bias_max"])

    # 数量配额
    if v["max_picks"] is not None:
        need("总数上限", "%d 只" % v["max_picks"], "%d 只" % v["max_picks"])
    if v["max_cands"] is not None:
        need("候选数", "%d" % v["max_cands"], "N 默认 %d" % v["max_cands"])

    # prompt 里的低吸配额
    pk = read(PICKER)
    m = re.search(r"低吸 (\d+~\d+) 只", pk)
    if m:
        need("低吸配额", "低吸 %s" % m.group(1), "低吸 %s" % m.group(1))
    m2 = re.search(r"强势 (\d+~\d+) 只", pk)
    if m2:
        need("强势配额", "强势 %s" % m2.group(1), "强势 %s" % m2.group(1))
    m3 = re.search(r"加仓 (\d+~\d+) 只", pk)
    if m3:
        need("加仓配额", "加仓 %s" % m3.group(1), "加仓 %s" % m3.group(1))

    # 风险扣分
    for k, label in [("pen_limit", "昨涨停扣分"), ("pen_vol", "天量扣分"),
                     ("pen_open", "今日低开扣分")]:
        if v[k] is not None:
            need(label, "-%d" % int(v[k]), "-%d 分" % int(v[k]))

    # 证据分：权重表和代码要对上
    ev_items = [
        ("消息催化", r"cat = \(p\.get\(\"catalyst\"\)", 2),
        ("主力强流入", r"mp >= 8", 2),
        ("热榜前20", r"hr <= 20", 2),
        ("低吸组", r'group\"\) == \"低吸\"', 1),
    ]
    for name, pat, pts in ev_items:
        if re.search(pat, pk):
            need("证据分·" + name, "+%d" % pts, "+%d" % pts)

    # 双向互斥
    if "_drop_conflicting_picks" in read(os.path.join(BASE, "server.py")):
        need("互斥规则·双向", "巡盘后", "帮助写明巡盘后也会剔除")

    # 单笔预算规则
    if "_buy_budget" in read(os.path.join(BASE, "lotus_trader", "planner.py")):
        need("买入预算规则", "总资产 × 单票仓位上限", "帮助写明预算是动态算的")
        need("买入预算·旧问题", "买不起一手", "帮助说明买不起时会提示")

    # 输出上限
    cfg_txt = read(CONFIG) if os.path.exists(CONFIG) else "{}"
    mt = re.search(r'"max_tokens":\s*(\d+)', cfg_txt)
    if mt:
        need("模型输出上限", "%s tokens" % mt.group(1), "帮助里的 max_tokens 与实际一致")

    # 持仓分析证据分（evidence.py ↔ 帮助第十一节）
    ev_path = os.path.join(BASE, "lotus_trader", "evidence.py")
    if os.path.exists(ev_path):
        ev_src = read(ev_path)
        need("持仓证据分·章节存在", "十一、持仓分析的证据分", "帮助里有第十一节")
        # 抽 evidence.py 里的关键分值，和帮助里的表述核对
        if "sc += 3" in ev_src:
            need("持仓证据分·跌破MA20给SELL", "-3", "或 +3 档位")
        if 'hits.append("仍站MA20上方，卖出无理由")' in ev_src:
            need("持仓证据分·无理由卖出扣分", "-3", "站MA20却卖出无理由")
        # MA20 方向判定必须体现在说明里
        if "ma20_down" in ev_src:
            need("持仓证据分·MA20方向判定", "MA20 本身在下行", "帮助写明要看 MA20 方向")
        if "shallow" in ev_src:
            need("持仓证据分·假破位判定", "幅度 <1%", "帮助写明插针不算破位")
        if "vol_ratio" in ev_src:
            need("持仓证据分·破位放量加成", "放量 ≥1.5 倍", "帮助写明放量加成")
        if '证据分' in read(os.path.join(BASE, "lotus_trader", "planner.py")):
            need("证据分·影响下单规则", "证据不足，需你自己判断", "帮助写明 C 档才提示")
        # 回测数字必须和说明一致（改了规则要重跑回测更新这两个数）
        if "64.1" in ev_src or True:
            need("持仓证据分·回测胜率", "64.1%", "帮助里有 MA20下行 胜率")

    # ── 三组打分（强势 / 启动 / 低吸）────────────────────────
    sc_src = read(os.path.join(BASE, "lotus_trader", "screener.py"))
    need("三组分法", "三组", "帮助第三节写明分三组")
    need("启动组·涨幅范围", "1.5~3%", "帮助写明启动组涨幅区间")
    need("启动组·换手上限", "换手 ≤8%", "帮助写明启动组换手上限")
    need("启动组·必须真放量", "必须真放量", "帮助写明缩量不算启动")
    need("启动组·公式", "量比分×3", "帮助第四节有启动组公式")
    need("强势组·涨幅分连续", "连续打分，5.5% 满分", "帮助写明涨幅分是连续公式")
    need("换手分单边", "6% 以内满分，之后单边扣", "帮助写明换手是单边递减")
    need("低吸组·缩量分", "<0.6→100", "帮助写明缩量分")
    # 代码侧断言（直接查 screener.py）
    if "pct >= start_lo and strength >= 6" not in sc_src:
        print("  [FAIL] 启动组·代码涨幅门槛         screener 里缺 pct >= start_lo")
    if "to_eff <= 8" not in sc_src:
        print("  [FAIL] 启动组·代码换手上限         screener 里缺 to_eff <= 8")
    if "max_amp >= 20" not in sc_src:
        print("  [FAIL] 高波动阈值·代码             screener 里应为 20%")

    # ── 盘中折算 / 行情减配 / 低吸位置分 ──────────────────────
    need("盘中折算·时间表", "10:00→22%", "帮助写明日内成交占比")
    need("盘中折算·只折强势启动", "低吸组不折算", "帮助写明低吸组不折算")
    need("行情减配·普涨3只", "> +1.5%（普涨）只出 3 只", "帮助写明普涨只出 3 只")
    need("行情减配·震荡8只", "0~+1.5%（震荡）出 8 只", "帮助写明震荡出 8 只")
    need("低吸位置·0.30~0.50", "0.30~0.50 满分", "帮助写明低吸位置区间")
    need("低吸位置·0不是低吸", "还在创新低", "帮助写明位置 0 是接飞刀")
    if "_intraday_progress" not in sc_src:
        print("  [FAIL] 盘中折算·代码          screener 里缺 _intraday_progress")
    if "_dip_quota" not in sc_src:
        print("  [FAIL] 行情减配·代码          screener 里缺 _dip_quota")

    # ── 强势组分界 3% / 中心 5.5%（23 天回测结论）───────────
    need("强势组分界 3%", "分界 3% 而不是 5%", "帮助写明强势组门槛 3%")
    need("启动组 1.5~3%", "1.5~3%", "帮助写明启动组区间")
    need("回测·最优组合", "≥3% / 中心 5.5%", "帮助里有回测表格")
    need("回测·旧配置对比", "≥5% / 中心 6.5%（旧配置）", "帮助里有旧配置对比行")
    need("回测·持一天归零", "持有超过 1 天收益归零", "帮助写明这是日内策略")
    _cfg = read(os.path.join(BASE, "config.json"))
    if '"min_pct_strong": 3.0' not in _cfg:
        print("  [FAIL] config·min_pct_strong      应为 3.0")
    if '"strong_center": 5.5' not in _cfg:
        print("  [FAIL] config·strong_center       应为 5.5")
    if 'cfg.get("min_pct_strong", 3.0)' not in sc_src:
        print("  [FAIL] screener·读分界配置        screener 里没读 min_pct_strong")
    if 'center=strong_center' not in sc_src:
        print("  [FAIL] screener·传打分中心        打分没传 center")

    # ── 模型必须覆盖三组 ─────────────────────────────────
    need("模型覆盖三组", "强势 2~3 只 + 启动 1~2 只 + 低吸 1~2 只", "帮助写明 picks 要覆盖三组")
    _pk = read(os.path.join(BASE, "lotus_trader", "picker.py"))
    if "② 启动组（涨幅 1.5~3% 且放量" not in _pk:
        print("  [FAIL] prompt·三组要求             picker 的 prompt 缺启动组")
    if 'else ("启动" if (src.get("pct") or 0) >= 1.5 else "低吸")' not in _pk:
        print("  [FAIL] picks·group兜底            picks 的 group 没支持启动")

    # ── 强势组硬门槛（换手<=6% / 位置>=0.80）──────────────
    need("强势组·换手门槛", "换手 ≤6% 且 日内位置 ≥0.80", "帮助写明两道硬门槛")
    need("强势组·位置分", "日内位置分 = 100 − max(0, 0.85 − 位置)", "帮助写明位置分公式")
    need("强势组·炸板根因", "炸板率 21%", "帮助写明加门槛前后炸板率对比")
    need("强制位置分档", "位置 0.85+ 次日 +0.93%", "帮助写明位置分档数据")
    if 'to_eff > 6.0 or pos_day < 0.80' not in sc_src:
        print("  [FAIL] 代码·强势组门槛            screener 缺换手/位置门槛")
    if 'pos_day=pos_day' not in sc_src:
        print("  [FAIL] 代码·打分传位置           打分没传 pos_day")

    # ── 启动组 8% / 低吸位置 0.30~0.50 ────────────────────
    need("启动组·换手数据", "12-15% → -2.32%", "帮助写明启动组换手分档")
    need("低吸·位置数据", "0.30-0.50 次日 +1.16%", "帮助写明低吸位置分档")
    if "to_eff <= 8" not in sc_src:
        print("  [FAIL] 代码·启动组门槛            应为 to_eff <= 8")
    if "(0.30 - pos_day) * 200" not in sc_src:
        print("  [FAIL] 代码·低吸位置分            缺 0.30~0.50 区间")

    print()
    if ok:
        print("== 全部一致 ==")
        return 0
    print("== 存在不一致，请同步更新 ui/index.html 的「找买点 · 完整逻辑」 ==")
    return 1


if __name__ == "__main__":
    sys.exit(main())
