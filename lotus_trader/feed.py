# -*- coding: utf-8 -*-
"""数据层：行情快照、个股新闻、公告、大盘快讯。

数据源（均已实测可用，无需登录）：
  行情  d.10jqka.com.cn/v2/realhead/hs_<code>/last.js     同花顺，与 PC 客户端同源
  日线  d.10jqka.com.cn/v6/line/hs_<code>/01/<year>.js
  新闻  np-listapi.eastmoney.com/comm/web/getListInfo    东财个股新闻
  公告  np-anotice-stock.eastmoney.com/api/security/ann  东财公告
  快讯  news.10jqka.com.cn/tapp/news/push/stock/         同花顺 7x24
"""
import json, re, urllib.request, urllib.parse, time

UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Referer": "http://stockpage.10jqka.com.cn/",
}
# 东财接口不要带同花顺 Referer，否则返回空
EM_UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Referer": "https://so.eastmoney.com/",
}


def _get(url, timeout=12, headers=None):
    req = urllib.request.Request(url, headers=headers or UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


# ---------------- 行情 ----------------

# ===== 缓存 =====
# quote：盘中 3 秒够新；daily_recent：日线一天才变一次，60 秒绰绰有余。
# 这两个是 /api/state 的主要耗时点（27 次 quote + 20 次日线，原来全是裸请求）。
_QUOTE_CACHE = {}
_DAILY_CACHE = {}
QUOTE_TTL = 6.0   # 前端 3-5 秒轮询一次，给到 6 秒才能稳定命中
DAILY_TTL = 60.0


def quote_cached(code, ttl=None):
    """给工作台展示用的行情缓存。下单前请用 quote() 拿实时价，
    不要走这里 —— 委托价格要校验涨跌停区间，必须是最新价。"""
    ttl = QUOTE_TTL if ttl is None else ttl
    now = time.time()
    c = _QUOTE_CACHE.get(code)
    if c and now - c[0] < ttl:
        return c[1]
    v = quote(code)
    try:
        if v:
            _QUOTE_CACHE[code] = (now, v)
    except Exception:
        pass
    return v


def clear_quote_cache(code=None):
    if code:
        _QUOTE_CACHE.pop(code, None)
    else:
        _QUOTE_CACHE.clear()


def quote(code, retries=3):
    """单只实时快照，字段已按 A 股语义对齐。"""
    url = "http://d.10jqka.com.cn/v2/realhead/hs_%s/last.js" % code
    last = None
    for i in range(retries):
        try:
            raw = _get(url)
            m = re.search(r"\((.*)\)\s*;?\s*$", raw, re.S)
            it = json.loads(m.group(1) if m else raw)["items"]

            def f(k, d=None):
                v = it.get(k)
                if v in (None, "", "null"):
                    return d
                try:
                    return float(v)
                except ValueError:
                    return v

            return {
                "code": code,
                "name": it.get("name", code),
                "price": f("10"),
                "prev_close": f("6"),
                "open": f("7"),    # 7=今开 8=最高 9=最低（与新浪口径一致，别接反）
                "high": f("8"),
                "low": f("9"),
                "chg": f("264648"),
                "pct": f("199112"),
                "volume": f("13"),
                "amount": f("19"),
                "limit_up": f("69"),
                "limit_down": f("70"),
                "update": it.get("updateTime"),
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
        except Exception as e:
            last = e
            time.sleep(0.5 * (i + 1))
    return {"code": code, "error": str(last)}


def batch_quote(codes):
    """一次取多只实时行情（腾讯接口，单请求最多几十只）。
    复盘/批量场景必须用它 —— 逐只调 quote() 每只都可能重试+超时，20 多只会拖几分钟。"""
    out = {}
    codes = [str(c) for c in (codes or []) if len(str(c)) == 6]
    if not codes:
        return out
    for i in range(0, len(codes), 60):
        chunk = codes[i:i + 60]
        qs = []
        for c in chunk:
            if c.startswith(("6", "5", "9")):
                qs.append("sh" + c)
            elif c.startswith(("4", "8")):
                qs.append("bj" + c)
            else:
                qs.append("sz" + c)
        try:
            req = urllib.request.Request(
                "http://qt.gtimg.cn/q=" + ",".join(qs),
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"})
            raw = urllib.request.urlopen(req, timeout=10).read().decode("gbk", "ignore")
        except Exception:
            continue
        for line in raw.strip().splitlines():
            if "~" not in line:
                continue
            f = line.split("~")
            if len(f) < 38:
                continue

            def _f(idx, d=None):
                try:
                    return float(f[idx])
                except (ValueError, IndexError):
                    return d

            code = (f[2] or "").strip()
            if len(code) != 6:
                continue
            out[code] = {
                "code": code, "name": f[1],
                "price": _f(3), "prev_close": _f(4), "open": _f(5),
                "high": _f(33), "low": _f(34),
                "pct": _f(32), "chg": _f(31),
                "amount": (_f(37, 0) or 0) * 1e4,   # 万元 → 元
                "turnover": _f(38),
            }
    return out


def daily_bars(code, year=None, limit=60):
    """日线收盘序列，用于算均线/位置/波动。返回 [{date,close,high,low,vol}]"""
    year = year or time.strftime("%Y")
    url = "http://d.10jqka.com.cn/v6/line/hs_%s/01/%s.js" % (code, year)
    try:
        raw = _get(url)
        m = re.search(r"\((.*)\)\s*;?\s*$", raw, re.S)
        js = json.loads(m.group(1) if m else raw)
        data = js.get("data", "")
        rows = []
        for seg in data.split(";"):
            p = seg.split(",")
            if len(p) >= 5 and re.fullmatch(r"\d{8}", p[0]):
                try:
                    rows.append({"date": p[0], "open": float(p[1]), "high": float(p[2]),
                                 "low": float(p[3]), "close": float(p[4]),
                                 "volume": float(p[5]) if len(p) > 5 and p[5] else None})
                except ValueError:
                    continue
        return rows[-limit:]
    except Exception:
        return []


_PROFILE_CACHE = {}


_FF_CACHE = {}


def fundflow(codes):
    """批量取主力资金流（东方财富 ulist 接口）。

    返回 {code: {main: 主力净流入(元), main_pct: 占比%, xl: 超大单, l: 大单}}
    f62=主力净流入 f184=主力净占比 f66=超大单 f72=大单

    注意：push2 的 stock/get 接口经常 Remote end closed，但 ulist.np/get 稳定，
    并且支持一次查多只（secids 逗号分隔），正好适合选股场景。
    """
    out = {}
    codes0 = list(codes or [])
    codes = [str(c) for c in (codes or []) if len(str(c)) == 6]
    if not codes:
        return out

    # 缓存 5 分钟：连点「找买点」时同一批票会被重复查，东财有频率限制，
    # 打太密会直接不返回，表现为「主力净流入全是 0」。
    _now = time.time()
    _hit = [c for c in codes if c in _FF_CACHE and _now - _FF_CACHE[c][0] < 300]
    for c in _hit:
        out[c] = _FF_CACHE[c][1]
    codes = [c for c in codes if c not in out]
    if not codes:
        return out

    def _sec(c):
        return ("1." if c.startswith(("6", "5", "9")) else "0.") + c

    # 批次不能太大：选股前面的环节（拉全市场/技术面/板块/热榜）已经打了不少请求，
    # 到这里再一次性查 30 只×2 批，东财会直接不给数据（表现为「主力净流入全是未获取」）。
    # 改成小批 + 批间停顿 + 更长的退避，成功率明显提高。
    _BATCH = 10
    for _bi, i in enumerate(range(0, len(codes), _BATCH)):
        chunk = codes[i:i + _BATCH]
        if _bi > 0:
            import time as _t3
            _t3.sleep(1.2)              # 批与批之间让一下
        url = ("https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&secids=%s"
               "&fields=f12,f14,f62,f184,f66,f72" % ",".join(_sec(c) for c in chunk))
        d = None
        for _try in range(4):          # 东财这个接口时通时断，多试几次很有效
            try:
                req = urllib.request.Request(url, headers={
                    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"),
                    "Referer": "https://quote.eastmoney.com/center/"})
                d = json.loads(urllib.request.urlopen(req, timeout=10).read().decode("utf-8", "ignore"))
                if d and (d.get("data") or {}).get("diff"):
                    break
            except Exception:
                pass
            import time as _t3
            _t3.sleep(1.5 + _try * 1.5)     # 1.5 / 3.0 / 4.5s 退避（原来太短，限流窗口没过去）
        if not d:
            continue
        for x in ((d.get("data") or {}).get("diff") or []):
            code = str(x.get("f12") or "")
            if len(code) != 6:
                continue
            _v = {
                "main": x.get("f62"),
                "main_pct": x.get("f184"),
                "xl": x.get("f66"),
                "l": x.get("f72"),
            }
            out[code] = _v
            if _v["main"] is not None:
                _FF_CACHE[code] = (_now, _v)

    # 兜底：这次没取到的，用上次的缓存（哪怕过期），总比显示「未获取」强。
    # 东财 ulist 限流很随缘，连点几次就可能一条都不给。
    for c in (str(x) for x in (codes0 or [])):
        if c not in out and c in _FF_CACHE:
            out[c] = dict(_FF_CACHE[c][1], stale=round(time.time() - _FF_CACHE[c][0]))
    return out


def profile(code, ttl=1800):
    """个股所属行业 / 地区板块 / 概念题材（东财），带进程内缓存。
    f127=行业板块 f128=地区板块 f129=概念题材（逗号分隔）"""
    import urllib.request as _ur
    code = str(code or "")
    if len(code) != 6:
        return {}
    _c = _PROFILE_CACHE.get(code)
    if _c and time.time() - _c[0] < ttl:
        return _c[1]
    sec = ("1." if code.startswith(("6", "5", "9")) else "0.") + code
    url = ("https://push2.eastmoney.com/api/qt/stock/get?secid=%s"
           "&fields=f57,f58,f127,f128,f129" % sec)
    d = None
    for _try in range(3):          # 东财接口偶发超时，重试两次，别因为一次失败就整只没板块
        try:
            req = _ur.Request(url, headers={"User-Agent": "Mozilla/5.0",
                                            "Referer": "https://quote.eastmoney.com/"})
            d = json.loads(_ur.urlopen(req, timeout=8).read().decode("utf-8", "ignore")).get("data")
            if d:
                break
        except Exception:
            import time as _t2
            _t2.sleep(0.25)
    if not d:
        return {}
    concepts = [c.strip() for c in str(d.get("f129") or "").split(",") if c.strip()]
    out = {
        "industry": (d.get("f127") or "").strip(),
        "region": (d.get("f128") or "").strip(),
        "concepts": concepts,
    }
    if out["industry"] or concepts:
        _PROFILE_CACHE[code] = (time.time(), out)
    return out


def technicals(code):
    """轻量技术指标：均线、位置分位、近20日涨跌、振幅。"""
    bars = daily_bars(code, limit=80)
    if len(bars) < 20:
        return {}
    closes = [b["close"] for b in bars]
    last = closes[-1]

    def ma(n):
        return round(sum(closes[-n:]) / n, 3) if len(closes) >= n else None

    hi = max(closes[-60:])
    lo = min(closes[-60:])
    pos = (last - lo) / (hi - lo) * 100 if hi > lo else 50.0
    ret20 = (last / closes[-20] - 1) * 100 if len(closes) > 20 else None
    amp = sum((b["high"] - b["low"]) / b["close"] for b in bars[-20:] if b["close"]) / 20 * 100
    return {
        "ma5": ma(5), "ma10": ma(10), "ma20": ma(20), "ma60": ma(60),
        "pos_in_60d": round(pos, 1),
        "ret20d_pct": round(ret20, 2) if ret20 is not None else None,
        "avg_amp20d_pct": round(amp, 2),
        "high60": round(hi, 2), "low60": round(lo, 2),
        "bars": len(bars),
    }

# ---------------- 新闻 / 公告 ----------------

def stock_news(code, name=None, pagesize=8):
    """东财个股新闻。"""
    url = ("https://np-listapi.eastmoney.com/comm/web/getListInfo"
           "?client=web&biz=web_news_col&column=345&order=1&needInteractData=0"
           "&pageIndex=1&pageSize=%d&type=1&mTypeAndCode=0.%s" % (pagesize, code))
    out = []
    try:
        js = json.loads(_get(url, headers=EM_UA))
        for it in (js.get("data") or {}).get("list", []) or []:
            out.append({"time": it.get("Art_ShowTime", ""), "title": it.get("Art_Title", ""),
                        "url": it.get("Art_Url", "")})
    except Exception as e:
        out.append({"error": "news: %s" % e})
    return out


def stock_announcements(code, pagesize=5):
    """东财公告。"""
    url = ("https://np-anotice-stock.eastmoney.com/api/security/ann"
           "?sr=-1&page_size=%d&page_index=1&ann_type=A&client_source=web&stock_list=%s"
           % (pagesize, code))
    out = []
    try:
        js = json.loads(_get(url, headers=EM_UA))
        for it in (js.get("data") or {}).get("list", []) or []:
            out.append({"date": (it.get("notice_date") or "")[:10], "title": it.get("title", "")})
    except Exception as e:
        out.append({"error": "ann: %s" % e})
    return out


def market_flash(pagesize=12):
    """同花顺 7x24 快讯。"""
    url = ("http://news.10jqka.com.cn/tapp/news/push/stock/?page=1&tag=&track=website&pagesize=%d"
           % pagesize)
    out = []
    try:
        js = json.loads(_get(url))
        for it in (js.get("data") or {}).get("list", []) or []:
            out.append({"title": it.get("title", ""), "digest": (it.get("digest") or "")[:160],
                        "time": it.get("rtime") or it.get("ctime")})
    except Exception as e:
        out.append({"error": "flash: %s" % e})
    return out


_IDX_CACHE = {}


def index_ret(code="sh000001", days=5, ttl=1800):
    """指数近 N 个交易日涨幅（%）。取不到返回 None。

    用来判断行情强弱：普涨时低吸组是拖累（选的都是还没涨的票），
    弱势时低吸才是主力。所以低吸组的配额要跟着大盘走。
    """
    import time as _t
    key = "%s_%d" % (code, days)
    now = _t.time()
    hit = _IDX_CACHE.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    try:
        url = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
               "CN_MarketData.getKLineData?symbol=%s&scale=240&ma=no&datalen=%d"
               % (code, days + 2))
        req = urllib.request.Request(url, headers={
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"),
            "Referer": "https://finance.sina.com.cn"})
        raw = urllib.request.urlopen(req, timeout=10).read().decode("utf-8", "ignore")
        arr = json.loads(raw)
        if not arr or len(arr) < days + 1:
            return None
        closes = [float(x["close"]) for x in arr]
        ret = (closes[-1] / closes[-1 - days] - 1) * 100
        ret = round(ret, 2)
        _IDX_CACHE[key] = (now, ret)
        return ret
    except Exception:
        return None


def _dip_quota(top, ret5):
    """低吸组出几只 —— 按沪指 5 日涨幅自适应。

    12-02 回测：普涨行情里低吸池全池平均 +0.86%，同期全市场 +1.53%，
    低吸组本身没有 alpha，出得越多越拖累组合。
    """
    if ret5 is None:
        return top
    if ret5 > 1.5:
        return 3          # 普涨：低吸是拖累，只留 3 只占位
    if ret5 >= 0:
        return 8          # 震荡：正常出 8 只
    return top            # 弱势：低吸才是主力，满配


def index_snapshot():
    """主要指数，用于判断大盘环境。"""
    idx = [("1A0001", "上证指数"), ("399001", "深证成指"), ("399006", "创业板指"), ("1B0300", "沪深300")]
    out = []
    for code, nm in idx:
        q = quote(code)
        if q.get("price"):
            out.append({"code": code, "name": nm, "price": q["price"], "pct": q.get("pct")})
    return out



# ---------------- 图表数据 ----------------

def intraday(code):
    """当日分时。返回 {name, date, pre, points:[{t,px,avg,vol}], rt}
    接口格式：时间,最新价,成交额,均价,成交量"""
    url = "http://d.10jqka.com.cn/v6/time/hs_%s/last.js" % code
    try:
        raw = _get(url)
        m = re.search(r"\((.*)\)\s*;?\s*$", raw, re.S)
        js = json.loads(m.group(1) if m else raw)
        d = js.get("hs_" + code) or {}
        pts = []
        for seg in (d.get("data") or "").split(";"):
            p = seg.split(",")
            if len(p) >= 5 and re.fullmatch(r"\d{4}", p[0]):
                try:
                    pts.append({"t": p[0], "px": float(p[1]),
                                "avg": float(p[3]), "vol": float(p[4])})
                except ValueError:
                    continue
        return {"ok": True, "name": d.get("name", code), "date": d.get("date", ""),
                "pre": float(d.get("pre") or 0), "rt": d.get("rt", ""),
                "points": pts}
    except Exception as e:
        return {"ok": False, "error": str(e), "points": []}


def _index_daily_amount(code, year=None):
    """取指数日线里的成交额。返回 {YYYYMMDD: 亿元}。
    同花顺日线字段：date,open,high,low,close,volume(股),amount(元),..."""
    import time as _t
    import urllib.request as _ur
    year = year or int(_t.strftime("%Y"))
    url = "http://d.10jqka.com.cn/v6/line/hs_%s/01/%s.js" % (code, year)
    try:
        req = _ur.Request(url, headers={"User-Agent": "Mozilla/5.0",
                                        "Referer": "https://stockpage.10jqka.com.cn/"})
        raw = _ur.urlopen(req, timeout=10).read().decode("utf-8", "ignore")
        m = re.search(r"\((.*)\)\s*;?\s*$", raw, re.S)
        js = json.loads(m.group(1) if m else raw)
    except Exception:
        return {}
    out = {}
    for seg in (js.get("data") or "").split(";"):
        p = seg.split(",")
        if len(p) >= 7 and re.fullmatch(r"\d{8}", p[0]):
            try:
                out[p[0]] = float(p[6]) / 1e8     # 元 → 亿元
            except (ValueError, IndexError):
                continue
    return out


def _trade_progress(now=None):
    """A 股当日交易进度 0~1（9:30-11:30 + 13:00-15:00，共 240 分钟）。
    盘中用它把「已成交额」折成「预估全天」，才能和昨日全天公平比较。"""
    import time as _t
    now = now or _t.localtime()
    minutes = now.tm_hour * 60 + now.tm_min
    am_start, am_end = 9 * 60 + 30, 11 * 60 + 30
    pm_start, pm_end = 13 * 60, 15 * 60
    if minutes <= am_start:
        return 0.0, 0
    if minutes <= am_end:
        used = minutes - am_start
    elif minutes < pm_start:
        used = 120
    elif minutes <= pm_end:
        used = 120 + (minutes - pm_start)
    else:
        used = 240
    return round(used / 240.0, 4), used


def market_turnover(avg_days=5):
    """沪深两市成交额 + 量能对比。

    主指标：与**昨日**比较（实时性最好）——盘中先按交易进度折算成"预估全天"再比，
            否则上午的金额拿去比昨天一整天，永远是缩量，毫无意义。
    辅指标：与前 N 日均量比较（看趋势位置）。
    """
    import urllib.request as _ur
    import time as _t

    try:
        req = _ur.Request("http://qt.gtimg.cn/q=sh000001,sz399001",
                          headers={"User-Agent": "Mozilla/5.0",
                                   "Referer": "https://gu.qq.com/"})
        raw = _ur.urlopen(req, timeout=8).read().decode("gbk", "ignore")
    except Exception:
        return {}
    out = {"sh": 0.0, "sz": 0.0}
    for line in raw.strip().splitlines():
        if "~" not in line:
            continue
        f = line.split("~")
        if len(f) < 38:
            continue
        try:
            amt_yi = float(f[37]) / 1e4
        except (TypeError, ValueError):
            continue
        if "000001" in (f[2] or ""):
            out["sh"] = round(amt_yi, 2)
        elif "399001" in (f[2] or ""):
            out["sz"] = round(amt_yi, 2)
        # 字段 30 形如 20261125150003，用它当"数据所属交易日"，
        # 不能用系统日期 —— 凌晨跑的时候系统已是次日，会把刚收盘的一天当成"昨日"。
        try:
            ds = str(f[30])[:8]
            if len(ds) == 8 and ds.isdigit():
                out["data_date"] = ds
        except (IndexError, TypeError):
            pass
    if not (out["sh"] or out["sz"]):
        return {}
    total = round(out["sh"] + out["sz"], 2)
    out["total"] = total

    # 历史两市成交额
    hist = {}
    for code in ("1A0001", "399001"):
        for d, amt in _index_daily_amount(code).items():
            hist[d] = hist.get(d, 0.0) + amt
    today = out.get("data_date") or _t.strftime("%Y%m%d")
    days_sorted = sorted(d for d in hist if d < today)

    # ---- 主指标：对昨日 ----
    progress, used_min = _trade_progress()
    out["progress"] = progress
    out["used_min"] = used_min
    intraday = 0 < progress < 1
    if days_sorted:
        y = days_sorted[-1]
        y_amt = hist[y]
        out["yesterday"] = round(y_amt, 2)
        out["yesterday_date"] = y
        if intraday and progress > 0.02:
            est = total / progress
            out["est_total"] = round(est, 2)
            r_y = est / y_amt if y_amt else 0
        else:
            r_y = total / y_amt if y_amt else 0
        out["ratio_yesterday"] = round(r_y, 2)

    # ---- 辅指标：对 N 日均量 ----
    # 盘中必须用「预估全天」去比全天均量，否则上午 6000 亿比均量 14000 亿，
    # 永远显示 0.4 倍"极度缩量"，纯属口径错配。
    past = [v for d, v in sorted(hist.items()) if d < today][-avg_days:]
    if past:
        avg = sum(past) / len(past)
        out["avg"] = round(avg, 2)
        out["avg_days"] = len(past)
        cmp_amt = (out.get("est_total") or total) if intraday else total
        out["ratio"] = round(cmp_amt / avg, 2) if avg else 0

    # 量能状态以「对昨日」为主（更灵敏），缺失时退回均量
    base_ratio = out.get("ratio_yesterday") or out.get("ratio") or 0
    if base_ratio >= 1.2:
        out["volume_state"] = "明显放量"
    elif base_ratio >= 1.05:
        out["volume_state"] = "温和放量"
    elif base_ratio >= 0.85:
        out["volume_state"] = "平量"
    elif base_ratio >= 0.7:
        out["volume_state"] = "温和缩量"
    elif base_ratio > 0:
        out["volume_state"] = "明显缩量"

    parts = ["两市 %.0f 亿" % total]
    if out.get("ratio_yesterday"):
        if intraday:
            parts.append("预估全天 %.0f 亿 / 昨日 %.0f 亿 = %.2f 倍（已走 %d/240 分钟）"
                         % (out.get("est_total") or total, out.get("yesterday") or 0,
                            out["ratio_yesterday"], used_min))
        else:
            parts.append("较昨日 %.2f 倍" % out["ratio_yesterday"])
    if out.get("ratio"):
        parts.append("%d 日均量 %.2f 倍" % (out.get("avg_days") or avg_days, out["ratio"]))
    if out.get("volume_state"):
        parts.append(out["volume_state"])
    out["turnover_text"] = " · ".join(parts)
    out["time"] = _t.strftime("%H:%M:%S")
    return out


def daily_recent(code, days=63, with_today=True, ttl=None):
    """日线。带缓存 —— 日线数据一天才变一次，没必要每次重新拉。"""
    _ttl = DAILY_TTL if ttl is None else ttl
    _key = (code, days, with_today)
    _now = time.time()
    _c = _DAILY_CACHE.get(_key)
    if _c and _now - _c[0] < _ttl:
        return _c[1]
    _v = _daily_recent_raw(code, days, with_today)
    try:
        if _v:
            _DAILY_CACHE[_key] = (_now, _v)
    except Exception:
        pass
    return _v


def _daily_recent_raw(code, days=63, with_today=True):
    """近 N 个交易日的日线（自动跨年合并）。返回 [{date,open,high,low,close,volume}]
    with_today=True 时，若接口还没收录今日，就用实时行情补一根（标记 today=True），
    否则当天的买卖点会因为没有对应 K 线而画不出来。"""
    import time as _t
    this_year = int(_t.strftime("%Y"))
    rows = []
    for y in (this_year - 1, this_year):
        url = "http://d.10jqka.com.cn/v6/line/hs_%s/01/%s.js" % (code, y)
        try:
            raw = _get(url)
            m = re.search(r"\((.*)\)\s*;?\s*$", raw, re.S)
            js = json.loads(m.group(1) if m else raw)
            for seg in (js.get("data") or "").split(";"):
                p = seg.split(",")
                if len(p) >= 6 and re.fullmatch(r"\d{8}", p[0]):
                    try:
                        rows.append({"date": p[0], "open": float(p[1]), "high": float(p[2]),
                                     "low": float(p[3]), "close": float(p[4]),
                                     "volume": float(p[5]) if p[5] else 0})
                    except ValueError:
                        continue
        except Exception:
            continue
    rows.sort(key=lambda r: r["date"])
    if with_today:
        try:
            import time as _t2
            today = _t2.strftime("%Y%m%d")
            if not rows or rows[-1]["date"] != today:
                q = quote(code)
                px = q.get("price")
                if px:
                    rows.append({"date": today,
                                 "open": q.get("open") or px,
                                 "high": q.get("high") or px,
                                 "low": q.get("low") or px,
                                 "close": px,
                                 "volume": q.get("volume") or 0,
                                 "today": True})
        except Exception:
            pass
    return rows[-days:]

def collect(code):
    """一只股票的完整上下文（数据层输出，交给大脑分析）。"""
    q = quote(code)
    ctx = {
        "quote": q,
        "technicals": technicals(code),
        "news": stock_news(code),
        "announcements": stock_announcements(code),
    }
    return ctx
