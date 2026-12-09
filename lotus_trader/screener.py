# -*- coding: utf-8 -*-
"""选股层：从全市场筛出「值得看的买入候选」。

数据源：新浪 hs_a 全市场分页（56 页 × 100 ≈ 5580 只，串行约 9 秒，8 并发约 2 秒）
  东财 push2 榜单信息更全（有主力净流入），但请求密集会被封 IP（HTTP 000），
  只作为「补字段」的可选来源，不作为必需路径。

流程：
  全市场 → 硬规则过滤 → 打分排序 → 技术面复核（Top N）→ LLM 精选
"""
import json, time, urllib.request
from concurrent.futures import ThreadPoolExecutor

from .feed import index_ret, _dip_quota

HEAD = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Connection": "keep-alive",
    "Referer": "https://finance.sina.com.cn/",
}

SINA_PAGE = ("http://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
             "Market_Center.getHQNodeData?page=%d&num=%d&sort=symbol&asc=1"
             "&node=hs_a&symbol=&_s_r_a=page")
MAX_PAGES = 60
PAGE_SIZE = 100

_cache = {"ts": 0, "rows": [], "src": "none"}


def _num(v, d=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def _fetch_page(page):
    req = urllib.request.Request(SINA_PAGE % (page, PAGE_SIZE), headers=HEAD)
    raw = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "ignore")
    return json.loads(raw) or []


def _norm(r):
    try:
        return {
            "code": r.get("code"), "name": r.get("name"),
            "price": float(r.get("trade") or 0),
            "pct": float(r.get("changepercent") or 0),
            "amount": float(r.get("amount") or 0),
            "turnover": float(r.get("turnoverratio") or 0),
            "vol_ratio": None,          # 新浪不提供量比
            "high": float(r.get("high") or 0),
            "low": float(r.get("low") or 0),
            "open": float(r.get("open") or 0),
            "prev_close": float(r.get("settlement") or 0),
            # 新浪市值单位是「万元」，统一换算成元
            "mkt_cap": float(r.get("mktcap") or 0) * 1e4,
            "float_cap": float(r.get("nmc") or 0) * 1e4,
            "main_in": None,            # 新浪无资金流
            "src": "sina",
        }
    except (TypeError, ValueError):
        return None


def full_market(workers=8, ttl=20):
    """拉全市场快照。ttl 秒内复用缓存（选股时避免重复拉全量）。"""
    if _cache["rows"] and time.time() - _cache["ts"] < ttl:
        return _cache["rows"], "cache"

    def job(p):
        for _ in range(2):                  # 单页失败重试一次
            try:
                return _fetch_page(p)
            except Exception:
                time.sleep(0.3)
        return []

    pages = list(range(1, MAX_PAGES + 1))
    rows, seen = [], set()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for batch in ex.map(job, pages):
            for r in batch:
                n = _norm(r)
                if n and n["code"] and n["code"] not in seen:
                    seen.add(n["code"])
                    rows.append(n)

    if rows:
        _cache.update(ts=time.time(), rows=rows, src="sina")
    return rows, "sina"



# ---------------- 同花顺热榜（人气维度） ----------------
THS_HOT = ("https://dq.10jqka.com.cn/fuyao/hot_list_data/out/hot_list/v1/stock"
           "?stock_type=a&type=hour&list_type=normal")
THS_HEAD = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                  "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
    "Referer": "https://eq.10jqka.com.cn/",
    "Accept": "application/json, text/plain, */*",
}


def ths_hot(limit=100):
    """同花顺热榜（按热度排序）。
    参数 stock_type=a&type=hour&list_type=normal 三者缺一就 Param Error。
    返回带：rank 名次 / rate 热度 / chg 排名变化 / analyse 上榜理由。
    """
    try:
        req = urllib.request.Request(THS_HOT, headers=THS_HEAD)
        js = json.loads(urllib.request.urlopen(req, timeout=12).read().decode("utf-8", "ignore"))
        lst = (js.get("data") or {}).get("stock_list") or []
    except Exception:
        return []

    out = []
    for i, r in enumerate(lst[:limit], 1):
        code = str(r.get("code") or "")
        try:
            pct = float(r.get("rise_and_fall") or 0)
        except (TypeError, ValueError):
            pct = 0.0
        out.append({
            "code": code,
            "name": r.get("name"),
            "rank": i,
            "rate": float(r.get("rate") or 0),
            "pct": pct,
            "chg": r.get("hot_rank_chg"),
            "analyse": (r.get("analyse") or r.get("analyse_title") or "").strip(),
            "tag": r.get("tag"),
            "src": "ths_hot",
        })
    return out


def _limit_room_pct(code, price):
    """距涨停还有多少空间（%）。没有涨停价时按板块幅度估算。

    原来用固定 max_pct=9.6 判定「接近涨停买不进」，那是按主板 10% 定的，
    套到创业板（20%）上就把涨 13% 的票误杀了——它距涨停还有 6 个点，完全能买。
    """
    try:
        price = float(price or 0)
    except (TypeError, ValueError):
        return None
    if price <= 0:
        return None
    if code.startswith(("300", "301", "688")):
        lim = 0.20
    elif code.startswith(("8", "4", "920")):
        lim = 0.30
    else:
        lim = 0.10
    return lim * 100   # 这条只是估算上限，实际用下面的 limit_up


def _clamp(v, lo=0.0, hi=100.0):
    return max(lo, min(hi, v))


def _intraday_progress(now=None):
    """当前时点已成交的量占全天的比例（0~1）。非交易时段返回 1.0。

    A 股的成交量在日内极不均匀：开盘半小时就占全天 22%，
    所以 10:00 的成交额只有全天的两成多。选股门槛（成交额 3000 万、换手 1.2%）
    是按「收盘口径」定的，盘中直接套用会把一大批好票挡在门外
    （300270 中威电子 12-02 10:00 只有 1600 万成交额，全天却是 20.9 亿）。
    """
    import datetime as _dt
    n = now or _dt.datetime.now()
    t = n.hour * 60 + n.minute
    marks = [(570, 0.00), (600, 0.22), (630, 0.34), (660, 0.43), (690, 0.51),
             (780, 0.51), (810, 0.61), (840, 0.70), (870, 0.82), (900, 1.00)]
    if t < 570 or t >= 900:
        return 1.0
    if t <= 572:                 # 刚开盘，还没有可用的成交占比
        return 0.02
    for i in range(len(marks) - 1):
        a, pa = marks[i]
        b, pb = marks[i + 1]
        if a <= t <= b:
            return pb if b == a else pa + (pb - pa) * (t - a) / (b - a)
    return 1.0


def _band(v, table, default=None):
    """分段打分：table = [(上界, 分数), ...]，返回第一个满足 v < 上界 的分数。"""
    try:
        v = float(v or 0)
    except (TypeError, ValueError):
        v = 0.0
    for hi, sc in table:
        if v < hi:
            return sc
    return table[-1][1] if table else (default or 0)


def _score_strong_basic(pct, to, strength, pos_day=0.5, center=5.5):
    """强势组第一阶段打分（连续，只用池子里的数据）。

    两个关键修正（16 天回测得出，见 ui 帮助弹窗）:

    ① 换手从「倒 U 型」改成「单边递减」。
       原来的 100-|换手-8.5|*7 把 8.5% 当成最优点，但实测涨 3~9.6% 的票里：
         换手 3~6%  次日 +0.50% 胜率 51%
         换手 8~10% 次日 -0.29% 胜率 42%
         换手 13~17% 次日 -1.44% 胜率 38%
       换手越高越差，而且高换手票恰好就是「涨停炸板」之后的样子——
       用户反馈「推荐的强势股很多是炸板后的」，根因就是这条公式把 10% 换手算成了好票。

    ② 新增「日内位置」分。
       原来强势组完全不看位置，实测这是最强的区分指标：
         位置 0.85-1.00（收在最高附近）次日 +0.93% 胜率 60%
         位置 0.50-0.70                次日 -0.15% 胜率 45%
         位置 0.00-0.30（收在最低附近）次日 -2.72% 胜率 28%
       炸板票的位置是 0.62（冲高回落），正常放量上涨票是 0.81。
    """
    s1 = _clamp(100 - abs(pct - center) * 8)              # 涨幅：center% 满分
    s2 = _clamp(100 - max(0.0, to - 6.0) * 10)            # 换手：6% 以内满分，超过每 1% 扣 10
    s3 = _clamp(strength * 5.0)                           # 资金强度：20% 封顶
    s4 = _clamp(100 - max(0.0, 0.85 - pos_day) * 105)     # 位置：0.85 以上满分，越靠下扣得越狠
    return round(s1 * 3 + s2 * 2 + s3 * 2 + s4 * 2, 1)


def _score_dip_basic(pct, to, pos_day, strength):
    """低吸组第一阶段打分（不拉日线时的近似）。

    低吸要的是「跌但有量、位置低」，不是「换手高」。
    """
    # 位置 0.30~0.50 最优 —— 16 天回测（21299 只横盘票）：
    #   位置 0.00-0.30 次日 -1.41% 胜率 25%   （还在创新低，接飞刀）
    #   位置 0.30-0.50 次日 +1.16% 胜率 49%   ← 峰值
    #   位置 0.50-0.70 次日 -0.29% 胜率 39%
    #   位置 0.70-0.85 次日 -0.62% 胜率 33%
    #   位置 0.85-1.01 次日 -0.84% 胜率 25%
    # 之前设 0.5 最优是看 12-02 单日得出的，那天普涨，属于特例。
    if pos_day < 0.30:
        s1 = _clamp(100 - (0.30 - pos_day) * 200)     # 0.30 → 100　0.00 → 40
    elif pos_day <= 0.50:
        s1 = 100.0                                     # 0.30~0.50 满分
    else:
        s1 = _clamp(100 - (pos_day - 0.50) * 130)     # 0.70 → 74　0.85 → 54
    # 换手 6.5% 最理想（有余量但不过热）
    s2 = _clamp(100 - abs(to - 6.5) * 6)
    # 涨幅：横盘最好，跌太多是接刀
    s3 = _clamp(100 - abs(pct) * 18)          # 0% → 100　跌3% → 46
    return round(s1 * 3 + s2 * 2 + s3 * 1, 1)


def _score_start_basic(pct, to, strength, pos_day):
    """启动组：小涨 + 放量。

    专抓「上午涨幅不大、但资金已经在进」的票——这类形态在强势组里分数不高
    （涨幅只有 2-4%），在低吸组里又被「缩量分」打死（它明明在放量）。
    典型例子：300270 中威电子 12-02 上午涨 3%、量比 2.29，下午拉到涨停。
    """
    # 量能是核心：放量才有资金在吸筹（4% 起步，14% 满分）
    s1 = _clamp((strength - 4) * 10)
    # 涨幅 3% 最优：刚启动，还没走完
    s2 = _clamp(100 - abs(pct - 3) * 28)
    # 日内位置 0.5 最理想：太低在走弱，太高已追高
    s3 = _clamp(100 - abs(pos_day - 0.5) * 110)
    return round(s1 * 3 + s2 * 2 + s3 * 2, 1)


def screen(cfg=None, top=12, mode="full"):
    """mode: full=全市场 5580 只；rank=只扫涨幅/换手榜（快，但会漏票）"""
    cfg = cfg or {}
    # 下限放到 -3%：今日回落的票也可能是好买点（低吸），
    # 原来卡 2% 会把所有「今天没怎么涨」的票全部过滤掉，只剩高位股。
    min_pct = cfg.get("min_pct", -3.0)
    max_pct = cfg.get("max_pct", 9.6)
    min_to = cfg.get("min_turnover", 3.0)
    max_to = cfg.get("max_turnover", 25.0)
    min_fc = cfg.get("min_float_cap", 20e8)
    max_fc = cfg.get("max_float_cap", 800e8)
    min_px, max_px = cfg.get("min_price", 3.0), cfg.get("max_price", 200.0)
    # 强势组分界线与涨幅打分中心 —— 23 个交易日回测（T日选股→次日开盘买→次日收盘卖）：
    #   分界 3% / 中心 5.5%  → 平均 +0.49%，胜率 59%
    #   分界 5% / 中心 6.5%  → 平均 +0.42%，胜率 36%（原配置，最差）
    # 两种口径（收盘买/开盘买）下 3%/5.5% 都排第一，结论稳健。
    strong_line = cfg.get("min_pct_strong", 3.0)
    strong_center = cfg.get("strong_center", 5.5)
    start_lo = cfg.get("start_min_pct", 1.5)
    exclude_star = cfg.get("exclude_star", True)
    exclude_bj = cfg.get("exclude_bj", True)

    t0 = time.time()
    pool, src = full_market()
    pull_sec = round(time.time() - t0, 1)
    if not pool:
        return {"total_scanned": 0, "dropped": {"数据源不可用": 1},
                "candidates": [], "source": "none", "pull_sec": pull_sec}

    cands, dropped = [], {}
    step = {}
    step["拉取"] = len(pool)

    def drop(reason):
        dropped[reason] = dropped.get(reason, 0) + 1

    for r in pool:
        code = str(r.get("code") or "")
        name = r.get("name") or ""
        pct = _num(r.get("pct"))
        to = _num(r.get("turnover"))
        fc = _num(r.get("float_cap"))
        px = _num(r.get("price"))
        px_open = _num(r.get("open"))
        amt = _num(r.get("amount"))
        # 盘中折算：下面的门槛（成交额 3000 万、换手 1.2%/3%）都是按「收盘口径」定的。
        # 盘中直接套用会误杀一大批票 —— 300270 中威电子 12-02 10:00 只有 1600 万成交额、
        # 换手 0.55%，被挡在门外，但它当天成交 20.9 亿、下午涨停。
        # 用「已成交占比」反推全天口径，收盘后 _intraday_progress() 返回 1.0，等于不折算。
        _prog = _intraday_progress()
        _scale = (1.0 / _prog) if _prog < 0.999 else 1.0
        # 只有强势组和启动组折算；低吸组不折算。
        # 回测发现折算后低吸池从 569 只稀释到 1131 只，前 15 平均从 +2.11% 掉到 +0.60%
        # ——池子太大反而选出平庸票，所以低吸组保持原始口径。
        _dip_only = (pct < start_lo) or (
            pct < strong_line and fc > 0 and (amt * _scale / fc * 100) < 6)
        amt_eff = amt if _dip_only else amt * _scale

        if len(code) != 6:
            drop("代码异常"); continue
        if amt_eff < 3e7:                    # 成交额 < 3000 万（全天口径），流动性太差
            drop("成交额过小(流动性差)"); continue
        if "ST" in name.upper() or "退" in name:
            drop("ST/退市风险"); continue
        if exclude_star and code.startswith("688"):
            drop("科创板(需权限)"); continue
        if exclude_bj and code.startswith(("8", "4", "920")):
            drop("北交所"); continue
        # 能不能买得看「距涨停还有多少空间」，而不是固定百分比。
        # 主板 10% 涨停、创业板 20%、北交所 30%，用统一阈值必然误杀。
        _lu = _num(r.get("limit_up"))
        _px = _num(r.get("price")) or _num(r.get("now"))
        _room = ((_lu / _px - 1) * 100) if (_lu and _px and _px > 0) else None
        if _room is None:
            # 行情源没给涨停价，就按板块幅度估算剩余空间
            _lim = 20.0 if code.startswith(("300", "301", "688")) else (
                30.0 if code.startswith(("8", "4", "920")) else 10.0)
            _room = _lim - abs(pct or 0)
        if _room is not None and _room < 2.5:
            drop("距涨停过近(买不进)"); continue
        if pct < min_pct:
            drop("跌幅过大"); continue
        # 低吸/启动票多数在低位横盘，换手天然比强势票低，统一卡 3% 会把它们筛空。
        # 分界线 5%（和后面三组分流一致：>=5% 才是强势组）。
        is_strong = pct >= strong_line
        to_floor = min_to if is_strong else cfg.get("min_turnover_dip", 1.2)
        to_ceil = max_to if is_strong else cfg.get("max_turnover_dip", 15.0)
        # 行情源经常不给换手率（turnover=None），直接判「不合适」会把强势票误杀。
        # 缺了就自己算：换手 = 成交额 / 流通市值。
        if to is None or to <= 0:
            if fc and amt_eff and fc > 0:
                to = amt_eff / fc * 100
            else:
                drop("换手率缺失"); continue
        to_eff = to * _scale                 # 全天的换手估算
        if not (to_floor <= to_eff <= to_ceil):
            drop("换手率不合适"); continue
        if not (min_fc <= fc <= max_fc):
            drop("市值不合适"); continue
        if not (min_px <= px <= max_px):
            drop("价格不合适"); continue

        # 无资金流时用「成交额/流通市值」当资金强度代理（换手金额比）
        strength = (amt_eff / fc * 100) if fc else 0
        # 日内位置：0=当日最低，1=当日最高。用来判断"现在买是不是在半山腰"
        hi_, lo_ = _num(r.get("high")), _num(r.get("low"))
        pos_day = round((px - lo_) / (hi_ - lo_), 2) if hi_ > lo_ else 0.5
        pos_day = max(0.0, min(1.0, pos_day))

        risk_penalty = 0.0   # 风险扣分在候选确定后再算（全市场逐只算会打几千次请求）

        # 三组：强势（明显上涨）/ 启动（小涨放量）/ 低吸（横盘缩量）
        # 「启动」是后来加的：300270 中威电子 12-02 上午涨 3%、量比 2.29 下午涨停，
        # 这种票在强势组分数不够、在低吸组又被缩量分打成 0，两边都抓不住。
        if pct >= strong_line:
            # 强势组硬门槛（16 天回测得出）：
            #   换手 > 6%  → 次日平均 -1.4%（游资博弈、涨停炸板都在这）
            #   位置 < 0.80 → 冲高回落，次日平均 -0.3%
            # 两者都满足的票，次日 +0.40%、胜率 67%；不加门槛是 -1.25%、胜率 38%。
            # 用户反馈「推荐的强势股很多是炸板后的」，根因就是这两类票被选进来了。
            if to_eff > 6.0 or pos_day < 0.80:
                drop("强势组门槛(换手>6%%或位置<0.80)"); continue
            group = "强势"
            s = _score_strong_basic(pct, to_eff, strength, pos_day=pos_day,
                                    center=strong_center) - risk_penalty
        elif pct >= start_lo and strength >= 6 and to_eff <= 8:
            # 换手上限 8%（原 15%）：16 天回测，启动形态里
            # 换手 6-8% 次日 +0.17%、8-10% -0.48%、10-12% -0.86%、12-15% -2.32%。
            # 15% 的上限把最差的一段全放进来了。
            group = "启动"
            s = _score_start_basic(pct, to_eff, strength, pos_day) - risk_penalty
        else:
            group = "低吸"
            s = _score_dip_basic(pct, to_eff, pos_day, strength) - risk_penalty
        cands.append(dict(r, score=round(s, 2), fund_strength=round(strength, 3),
                            turnover_eff=round(to_eff, 2), intraday_pct=round(_prog * 100, 0),
                            risk_penalty=round(risk_penalty, 1),
                            group=group, pos_day=pos_day))

    step["硬过滤后"] = len(cands)
    # 两组先各取 top*2，做风险扣分后重排，再取 top ——
    # 只对入围的这几十只请求日线，避免全候选逐只打请求（几百只会拖到两分钟）
    strong_g = sorted([c for c in cands if c.get("group") == "强势"],
                      key=lambda x: -x["score"])[:top * 2 + 4]
    _mkt_ret0 = index_ret("sh000001", 5)
    _dip_n0 = _dip_quota(top, _mkt_ret0)
    dip_g = sorted([c for c in cands if c.get("group") == "低吸"],
                   key=lambda x: -x["score"])[:max(_dip_n0 * 3, 12)]
    start_g = sorted([c for c in cands if c.get("group") == "启动"],
                     key=lambda x: -x["score"])[:top + 4]
    _short = strong_g + dip_g + start_g

    try:
        from concurrent.futures import ThreadPoolExecutor
        from . import feed as _fd

        def _risk(c0):
            """第二阶段：补技术指标后按完整公式重算。

            第一阶段的分段打分有天花板（一组票常常同分），必须靠这一轮把
            位置、量能、支撑、波动这些真正决定质量的维度算进去。
            """
            pen = 0.0
            note = ""
            code0 = c0.get("code")
            pct0 = float(c0.get("pct") or 0)
            to0 = float(c0.get("turnover") or 0)
            px0 = float(c0.get("price") or 0)
            hi0, lo0 = float(c0.get("high") or 0), float(c0.get("low") or 0)
            pos0 = round((px0 - lo0) / (hi0 - lo0), 2) if hi0 > lo0 else 0.5
            strength0 = c0.get("fund_strength") or 0
            extra = {}
            try:
                _bs = _fd.daily_recent(code0, days=26, with_today=True) or []
                if len(_bs) >= 6:
                    closes = [x.get("close") or 0 for x in _bs]
                    vols = [x.get("volume") or 0 for x in _bs]
                    # 量比（今日 vs 前5日均量）
                    _base = sum(vols[-6:-1]) / 5.0
                    vr = (vols[-1] / _base) if _base > 0 else 1.0
                    # MA20 乖离
                    ma20 = sum(closes[-20:]) / 20.0 if len(closes) >= 20 else None
                    bias = ((px0 / ma20 - 1) * 100) if ma20 else None
                    # 近10日振幅/最大跌幅
                    amps, drops = [], []
                    for x in _bs[-10:]:
                        l, h = x.get("low") or 0, x.get("high") or 0
                        if l > 0:
                            amps.append((h / l - 1) * 100)
                    prev = None
                    for x in _bs:
                        c = x.get("close") or 0
                        if prev:
                            drops.append((c / prev - 1) * 100)
                        prev = c
                    max_amp = max(amps) if amps else None
                    max_drop = min(drops[-10:]) if drops else None
                    ret5 = ((closes[-1] / closes[-6] - 1) * 100) if len(closes) >= 6 else 0
                    ret20 = ((closes[-1] / closes[0] - 1) * 100) if len(closes) >= 20 else 0
                    extra = {"vol_ratio": round(vr, 2), "ma20": ma20, "bias": round(bias, 2) if bias is not None else None,
                             "max_amp": round(max_amp, 1) if max_amp else None,
                             "max_drop": round(max_drop, 1) if max_drop else None,
                             "ret5": round(ret5, 1), "ret20": round(ret20, 1)}

                    # --- 昨涨停/天量/低开（原有风险项）---
                    if len(_bs) >= 3:
                        _y, _yy = _bs[-2], _bs[-3]
                        _ychg = ((_y["close"] / _yy["close"]) - 1) * 100 if _yy.get("close") else 0
                        _volt = (_y.get("volume") or 0) / (_yy.get("volume") or 1)
                        _gap = ((float(c0.get("open") or 0) / _y["close"] - 1) * 100) if _y.get("close") else 0
                        if _ychg >= 9.5:
                            pen += 45; note += "昨涨停"
                        if _volt >= 1.8:
                            pen += 25; note += ("+" if note else "") + "天量"
                        if _gap <= -2:
                            pen += 20; note += ("+" if note else "") + "今日低开"

                    # --- 新增：高波动/连涨/深跌（拦住妖股）---
                    # 12% 太严：A 股活跃股常态就是这个水平，会把温和上行的票也误杀
                    # （三联虹普 振幅18% 但乖离仅 +0.5%、5日涨12%，本身很健康）。
                    # 放宽到 20%，真正的妖股（华是科技 30%、乾照 16%）仍能拦住。
                    if max_amp and max_amp >= 20:
                        pen += 40; note += ("+" if note else "") + "高波动%.0f%%" % max_amp
                    if max_drop and max_drop <= -8:
                        pen += 20; note += ("+" if note else "") + "曾跌%.0f%%" % abs(max_drop)
                    if ret5 > 15:
                        pen += 30; note += ("+" if note else "") + "5日涨%.0f%%" % ret5
            except Exception:
                pass

            # --- 按完整公式重算 ---
            if c0.get("group") == "强势":
                s1 = _band(pct0, [(5, 60), (8, 100), (12, 80), (15, 50), (999, 20)])
                s2 = _band(to0, [(3, 30), (5, 60), (12, 100), (18, 60), (999, 20)])
                r20 = extra.get("ret20") or 0
                s3 = _band(r20, [(5, 100), (15, 80), (30, 50), (9999, 10)])
                s4 = _band(strength0, [(6, 0), (12, 40), (20, 70), (9999, 100)])
                base = s1 * 3 + s2 * 2 + s3 * 2 + s4 * 2
            elif c0.get("group") == "启动":
                # 启动组必须真放量。第一阶段用「成交额/流通市值」代理不准
                # （换手天然高的票即便缩量 strength 也大），这里按真实量比重排。
                vr2 = extra.get("vol_ratio") or 1.0
                if vr2 < 1.2:
                    # 缩量的不该算启动，重罚让它排到最后
                    pen += 200
                    note += ("+" if note else "") + "量比%.2f非放量" % vr2
                s1 = _band(vr2, [(1.2, 30), (1.5, 60), (2.0, 85), (9999, 100)])
                s2 = _band(pct0, [(2, 60), (4, 100), (5, 80), (99, 40)])
                s3 = _band(pos0, [(0.3, 50), (0.7, 100), (0.9, 60), (9, 20)])
                base = s1 * 3 + s2 * 2 + s3 * 2
            else:
                s1 = _band(pos0, [(0.2, 100), (0.4, 70), (0.6, 40), (9, 10)])
                vr = extra.get("vol_ratio") or 1.0
                s2 = _band(vr, [(0.6, 100), (0.8, 80), (1.0, 50), (1.5, 30), (999, 0)])
                bias = extra.get("bias")
                if bias is None:
                    s3 = 50
                elif abs(bias) < 2:
                    s3 = 100
                elif -5 < bias < -2:
                    s3 = 70
                elif 2 < bias < 5:
                    s3 = 50
                else:
                    s3 = 20
                r20 = extra.get("ret20") or 0
                s4 = _band(r20, [(0, 80), (10, 100), (25, 50), (9999, 0)])
                base = s1 * 3 + s2 * 2 + s3 * 2 + s4 * 1

            c0.update(extra)
            c0["pos_day"] = pos0
            c0["risk_penalty"] = round(pen, 1)
            c0["risk_note"] = note
            c0["score"] = round(base - pen, 2)
            return c0

        with ThreadPoolExecutor(max_workers=6) as ex:
            _short = list(ex.map(_risk, _short))
    except Exception:
        pass

    strong_g = sorted([c for c in _short if c.get("group") == "强势"],
                      key=lambda x: -x["score"])[:top]
    # 低吸组按大盘减配：普涨行情里低吸池本身跑输全市场，出得越多越拖累
    _mkt_ret = index_ret("sh000001", 5)
    _dip_n = _dip_quota(top, _mkt_ret)
    dip_g = sorted([c for c in _short if c.get("group") == "低吸"],
                   key=lambda x: -x["score"])[:_dip_n]
    start_g = sorted([c for c in _short if c.get("group") == "启动"],
                     key=lambda x: -x["score"])[:max(6, top // 2)]
    cands = strong_g + start_g + dip_g

    # 给送模型的候选补技术面：没有 MA/分位，模型根本判断不了「位置高不高」，
    # 这正是低吸组最需要的数据（贴近 MA20/MA60？60 日分位多少？）。
    try:
        from concurrent.futures import ThreadPoolExecutor
        from . import feed as _feed

        def _tech(c):
            try:
                return c["code"], (_feed.technicals(c["code"]), _feed.profile(c["code"]))
            except Exception:
                return c["code"], (None, None)

        with ThreadPoolExecutor(max_workers=3) as ex:   # 并发太高会被东财限流
            _tm = dict(ex.map(_tech, cands))
        for c in cands:
            _tech_v, _prof = _tm.get(c["code"]) or (None, None)
            c["tech"] = _tech_v
            c["profile"] = _prof or {}

        # 低吸组必须真的在均线附近。只看「今日涨幅<3%」不够 ——
        # 一只票可能今天跌 2%，但前 5 天涨了 25%，价格离 MA20 还有 10% 的距离：
        # 那不是低吸，是垂直拉升后的第一根杀跌，接刀概率极高。
        kept = []
        for c in cands:
            if c.get("group") == "低吸":
                t = c.get("tech") or {}
                ma20 = t.get("ma20")
                px = c.get("price") or 0
                if ma20 and px:
                    bias = (px / ma20 - 1) * 100
                    c["ma20_bias"] = round(bias, 1)
                    if bias > 8:
                        dropped["低吸但离MA20过远(追高)"] = dropped.get("低吸但离MA20过远(追高)", 0) + 1
                        continue
            kept.append(c)
        cands = kept
    except Exception as e:
        print("补技术面失败:", e)

    # ---- 并入同花顺热榜前 100（人气维度，与涨幅/换手互补）----
    by_code = {r["code"]: r for r in pool}
    hot = ths_hot(limit=100)
    hot_pick = []
    for h in hot:
        code = h["code"]
        row = by_code.get(code)
        pct = h["pct"]
        name = h["name"] or ""
        blocked = None
        if not row:
            blocked = "不在A股列表"
        elif "ST" in name.upper() or "退" in name:
            blocked = "ST/退市"
        elif code.startswith("688"):
            blocked = "科创板无权限"
        elif code.startswith(("8", "4", "920")):
            blocked = "北交所"
        elif (pct or 0) >= (20.0 if code.startswith(("300","301","688")) else 10.0) - 2.5:
            blocked = "已涨停/接近涨停买不进"
        elif (row.get("amount") or 0) < 3e7:
            blocked = "成交额过小"

        item = dict(row or {"code": code, "name": name}, **h)
        item["blocked"] = blocked
        item["hot"] = True
        if row:
            # 热榜自带涨幅比行情源更权威（同一时刻）
            item["pct"] = pct
        hot_pick.append(item)

    # 热榜里也有、规则也选中的，标记出来（双维度共振）
    cand_codes = {c["code"] for c in cands[:top]}
    for h in hot_pick:
        if h["code"] in cand_codes:
            h["also_rule"] = True
            for c in cands:
                if c["code"] == h["code"]:
                    c["hot_rank"] = h["rank"]
                    c["hot_rate"] = h["rate"]

    step["热榜"] = len(hot_pick)
    step["热榜可买"] = sum(1 for h in hot_pick if not h["blocked"])
    # 注意：cands 已经是「强势 top + 低吸 top」，这里再切 [:top] 会把低吸组整体砍掉
    return {"total_scanned": len(pool), "after_filter": len(cands),
            "dropped": dropped, "candidates": cands, "hot": hot_pick,
            "source": src, "pull_sec": pull_sec, "steps": step,
            "market_ret5": _mkt_ret, "dip_quota": _dip_n,
            "intraday_pct": round(_intraday_progress() * 100, 0)}
