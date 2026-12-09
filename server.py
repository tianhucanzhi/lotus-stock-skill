# -*- coding: utf-8 -*-
"""炒股工作台后端：http://127.0.0.1:8901

职责：
  * 向 UI 提供全量状态（账户/持仓/行情/信号/任务/日志）
  * 接收命令（巡盘、下单、确认、取消），交给单线程 worker 串行执行
  * 交易动作全部走 broker，天然串行，避免并发点坏界面

启动：python server.py [--port 8901] [--no-browser]
"""
import json
import re, os, sys, threading, time, traceback
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from lotus_trader.core import load_config, audit
from lotus_trader import feed, brain, planner, broker, trades, evidence

CONFIG = load_config()
POS_PATH = os.path.join(ROOT, "positions.json")
STATE_PATH = os.path.join(ROOT, "data", "state.json")
SHOT_DIR = os.path.join(ROOT, "data", "shots")

LOCK = threading.RLock()
QUEUE = deque()
LOGS = deque(maxlen=500)
TASKS = {}          # id -> task
SIGNALS = {}        # code -> signal dict
HIST_FILE = os.path.join(ROOT, "data", "pick_history.json")   # 推荐历史（最近 3 天）
HIST = []                                                # [{ts, date, picks: [...]}]

SCREEN = {}         # 选股结果（买入候选）


def _hist_load():
    """读推荐历史。文件坏了就当空的，不要让整个服务起不来。"""
    global HIST
    try:
        if os.path.exists(HIST_FILE):
            HIST = json.load(open(HIST_FILE, encoding="utf-8")) or []
    except Exception:
        HIST = []
    return HIST


def _hist_view(days=2):
    """给前端用的推荐历史：按天分组，每天内按「被推荐次数」降序。

    返回 {"today": {...}, "yesterday": {...}}
    每只票带 count（今天被推了几次）、rounds（每轮的时间和分组）、last（最新一轮的涨幅/理由）。
    """
    now = time.localtime()
    today = time.strftime("%Y%m%d", now)
    yesterday = time.strftime("%Y%m%d", time.localtime(time.time() - 86400))

    def pack(day):
        rounds = [h for h in HIST if h.get("date") == day]
        agg = {}
        for r in rounds:
            for p in (r.get("picks") or []):
                code = p.get("code")
                if not code:
                    continue
                a = agg.get(code)
                if not a:
                    a = agg[code] = {"code": code, "name": p.get("name"), "count": 0, "rounds": []}
                a["count"] += 1
                a["rounds"].append({
                    "ts": r.get("ts", "")[11:16],
                    "group": p.get("group"),
                    "kind": p.get("kind"),
                    "pct": p.get("pct"),
                })
                # 最新一轮的字段覆盖（HIST 是按时间追加的，后面的更新）
                a["group"] = p.get("group")
                a["kind"] = p.get("kind")
                a["pct"] = p.get("pct")
                a["price"] = p.get("price")
                a["reason"] = p.get("reason")
                a["evidence"] = p.get("evidence")
        items = sorted(agg.values(), key=lambda x: (-x["count"], -(x.get("pct") or 0)))
        return {"date": day, "rounds": len(rounds), "items": items}

    return {"today": pack(today), "yesterday": pack(yesterday)}


def _record_history(res):
    """把本轮精选追加进历史，只保留最近 3 个自然日。"""
    global HIST
    try:
        picks = res.get("picks") or []
        if not picks:
            return
        now = time.time()
        day = time.strftime("%Y%m%d", time.localtime(now))
        rec = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "date": day,
            "market_ret5": res.get("market_ret5"),
            "picks": [{
                "code": x.get("code"), "name": x.get("name"),
                "group": x.get("group"), "kind": x.get("kind") or "new",
                "pct": x.get("pct"), "price": x.get("price"),
                "reason": (x.get("reason") or "")[:120],
                "evidence": (x.get("evidence") or {}).get("grade"),
            } for x in picks if x.get("code")],
        }
        HIST.append(rec)
        # 只留最近 3 天
        keep = set()
        for i in range(3):
            keep.add(time.strftime("%Y%m%d", time.localtime(now - 86400 * i)))
        HIST = [h for h in HIST if h.get("date") in keep]
        os.makedirs(os.path.dirname(HIST_FILE), exist_ok=True)
        json.dump(HIST, open(HIST_FILE, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception as e:
        log("写推荐历史失败：%s" % e, "warn")



ONESHOT = {}        # 单只股票即时分析结果
PENDING_IMAGE = {}  # 待识别的粘贴截图（base64，不持久化）
LAST_SKIPPED = {}   # 最近一次巡盘跳过的「今日不可卖」持仓
REVIEW = {}         # 今日复盘结果
RECENT_PICKS = {}   # 最近推荐过的票 {code: 时间戳}，用于避免短时间内重复推同一批
WORKER_BUSY = {"busy": False, "doing": "", "since": None}
SEQ = {"task": 0, "signal": 0}


def log(msg, level="info"):
    with LOCK:
        LOGS.append({"ts": time.strftime("%H:%M:%S"), "level": level, "msg": msg})
    print("[%s] %s %s" % (time.strftime("%H:%M:%S"), level.upper(), msg), flush=True)


def apply_t1_release(pos):
    """跨日 T+1 解禁推算（就地修改并返回 pos）。

    positions.json 是快照，昨天买入的 avail=0；进入新交易日后这些票开盘就能卖。
    显示（build_state）和巡盘（scan）都必须走这个函数，
    否则会出现「界面显示可用 100，巡盘却按可用 0 跳过」的矛盾。
    """
    if not isinstance(pos, dict):
        return pos
    _pos_date = str(pos.get("updated") or "")[:10]
    _today = time.strftime("%Y-%m-%d")
    if not _pos_date or _pos_date == _today:
        return pos
    for _h in (pos.get("holdings") or {}).values():
        try:
            if int(_h.get("avail") or 0) <= 0 and int(_h.get("qty") or 0) > 0:
                _h["avail"] = int(_h.get("qty") or 0)
                _h["avail_est"] = True
        except (TypeError, ValueError):
            continue
    return pos


def save_positions(pos):
    """写回 positions.json（先备份，避免识别出错把好数据覆盖掉）。"""
    try:
        if os.path.exists(POS_PATH):
            import shutil
            shutil.copy(POS_PATH, POS_PATH + ".bak")
        with open(POS_PATH, "w", encoding="utf-8") as f:
            json.dump(pos, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        log("保存持仓失败：%s" % e, "error")
        return False


def load_positions():
    try:
        return json.load(open(POS_PATH, encoding="utf-8"))
    except Exception:
        return {"holdings": {}}


def save_state():
    try:
        # 终态任务自动补一个结束时间（不必在 11 处状态赋值点逐个改）
        now = time.strftime("%H:%M:%S")
        for _t in TASKS.values():
            if _t.get("status") in ("done", "failed", "submitted", "cancelled") and not _t.get("finished"):
                _t["finished"] = now
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        json.dump({"tasks": TASKS, "signals": SIGNALS, "screen": SCREEN, "seq": SEQ},
                  open(STATE_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    except Exception:
        pass


def load_state():
    global TASKS, SIGNALS, SCREEN, SEQ
    try:
        d = json.load(open(STATE_PATH, encoding="utf-8"))
        TASKS = d.get("tasks") or {}
        SIGNALS = d.get("signals") or {}
        SCREEN = d.get("screen") or {}
        SEQ.update(d.get("seq") or {})
        # 重启后 QUEUE 不会恢复，还在 queued/filling/submitting 的任务会永远卡住，
        # 统一标记为中断，避免界面显示「1 进行中」但其实没人跑
        _now = time.strftime("%H:%M:%S")
        for _t in TASKS.values():
            if _t.get("status") in ("queued", "running", "filling", "submitting"):
                _t["status"] = "failed"
                _t["step"] = ((_t.get("step") or "") + " · 服务重启，任务中断").strip(" ·")
                _t["finished"] = _t.get("finished") or _now
    except Exception:
        pass


def new_task(kind, payload):
    with LOCK:
        SEQ["task"] += 1
        tid = "T%03d" % SEQ["task"]
        t = {"id": tid, "kind": kind, "status": "queued", "created": time.strftime("%H:%M:%S"),
             "step": "已入队", "payload": payload, "result": None, "shot": None}
        TASKS[tid] = t
        QUEUE.append(tid)
        save_state()
        return t


# ---------------- worker ----------------

ANALYSIS_KINDS = ("scan", "screen")      # 不碰券商界面，可并行
ANALYSIS_SEM = threading.Semaphore(2)    # 分析类最多 2 个同时跑
ANALYZING = {}                           # tid -> {kind, since}


def _run_analysis(t):
    """巡盘/选股只读行情 + 调模型，不操作券商界面，可以并行。"""
    tid = t["id"]
    with ANALYSIS_SEM:
        with LOCK:
            ANALYZING[tid] = {"kind": t["kind"], "since": time.strftime("%H:%M:%S")}
            t["status"] = "running"
            t["step"] = "开始分析…"
        try:
            run_task(t)
        except Exception as e:
            tb = traceback.format_exc(limit=3)
            with LOCK:
                t["status"] = "failed"
                t["step"] = "异常"
                t["result"] = {"error": str(e), "trace": tb}
            log("任务 %s 异常：%s" % (tid, e), "error")
        finally:
            with LOCK:
                ANALYZING.pop(tid, None)
            save_state()


def worker_loop():
    while True:
        try:
            tid = QUEUE.popleft()
        except IndexError:
            time.sleep(0.2)
            continue
        with LOCK:
            t = TASKS.get(tid)
        if not t:
            continue
        # 分析类丢给独立线程并行跑；交易类留在主线程串行（券商界面只能一个人操作）
        if t.get("kind") in ANALYSIS_KINDS:
            threading.Thread(target=_run_analysis, args=(t,), daemon=True).start()
            continue
        WORKER_BUSY.update({"busy": True, "doing": tid, "since": time.strftime("%H:%M:%S")})
        try:
            run_task(t)
        except Exception as e:
            tb = traceback.format_exc(limit=3)
            with LOCK:
                t["status"] = "failed"
                t["step"] = "异常"
                t["result"] = {"error": str(e), "trace": tb}
            log("任务 %s 异常：%s" % (tid, e), "error")
        finally:
            WORKER_BUSY.update({"busy": False, "doing": "", "since": None})
            save_state()


def run_task(t):
    p = t["payload"]
    kind = t["kind"]

    if kind == "fill":
        side, code, qty, price = p["side"], p["code"], p["qty"], p["price"]
        with LOCK:
            t["status"] = "filling"; t["step"] = "正在填单 %s %s %d股 @%.2f" % (side, code, qty, price)
        log("开始填单：%s %s %d 股 @ %.2f" % (side, code, qty, price))
        r = broker.fill_order(side, code, qty, price, submit=True)
        with LOCK:
            t["shot"] = r.get("shot")
            t["form_shot"] = r.get("form_shot")
            if r.get("ok"):
                t["status"] = "awaiting_confirm"
                t["step"] = "参数已填完，等你确认"
                t["dialog"] = r.get("dialog")
                log("委托已填好，确认框已弹出（%s），等待人工确认" % code, "warn")
            else:
                t["status"] = "failed"
                t["step"] = r.get("msg") or "填单失败"
                t["result"] = r
                log("填单失败：%s" % t["step"], "error")
        save_state()
        return

    if kind == "confirm":
        tid_ref = p.get("task_id")
        with LOCK:
            target = TASKS.get(tid_ref)
            dlg = (target or {}).get("dialog")
        if not dlg:
            with LOCK:
                t["status"] = "failed"; t["step"] = "找不到待确认的委托框"
            log("确认失败：没有待确认委托", "error")
            return
        with LOCK:
            t["status"] = "submitting"; t["step"] = "正在提交"
            if target:
                target["status"] = "submitting"; target["step"] = "提交中"
        log("向券商提交委托…")
        r = broker.confirm(dlg)
        rt = (r.get("result_text") or "")
        ok = bool(r.get("ok"))
        # 结果框正文是自绘的、读不到文字，只能靠按钮特征判断：
        # 委托成功时会给出「查询当前委托」入口；失败提示一般只有「确定」。
        if not ok:
            success = False
        elif ("成功" in rt) or ("查询当前委托" in rt):
            success = True
        elif rt:
            success = True   # 对话框已关闭且无失败字样，按已提交处理，后续以账户冻结为准
        else:
            success = True
        with LOCK:
            t["status"] = "done" if ok else "failed"
            # step 必须跟着改，否则卡片会一直挂着第 236 行写下的「正在提交」
            t["step"] = ("委托已提交券商，合同编号见回执" if (ok and success)
                         else ("提交失败" if not ok else "回执异常，请在券商端核对"))
            t["result"] = r
            t["shot"] = r.get("result_shot")
            if target:
                target["status"] = "submitted" if (ok and success) else "failed"
                target["step"] = "已提交券商" if (ok and success) else ("提交回执异常" if ok else "提交失败")
                target["result"] = r
                target["shot"] = r.get("result_shot")
        if rt:
            log("回执：%s" % rt[:120], "info" if success else "error")
        audit("workbench_confirm", CONFIG, {"task": tid_ref, "result": r})
        save_state()
        return

    if kind == "cancel":
        tid_ref = p.get("task_id")
        with LOCK:
            target = TASKS.get(tid_ref)
            dlg = (target or {}).get("dialog")
        if dlg:
            r = broker.cancel(dlg)
        else:
            r = {"ok": True, "msg": "无确认框，直接取消"}
        with LOCK:
            t["status"] = "done"
            if target:
                target["status"] = "cancelled"
                target["step"] = "已取消（未提交）"
        log("已取消委托 %s" % (target or {}).get("payload", {}).get("code", ""), "warn")
        save_state()
        return

    if kind == "sync_image":
        with LOCK:
            t["status"] = "running"; t["step"] = "识别截图中的资金与持仓…"
        b64 = PENDING_IMAGE.get("data")
        if not b64:
            with LOCK:
                t["status"] = "failed"; t["step"] = "没有拿到图片数据"
            save_state(); return
        ok, msg, extra = sync_from_shot(b64)
        with LOCK:
            PENDING_IMAGE.clear()
            if ok:
                t["status"] = "done"
                p2 = extra.get("pos") or {}
                t["step"] = "%s（总资产 %s，可用 %s）" % (
                    msg, p2.get("total_assets"), p2.get("cash"))
                t["shot"] = extra.get("shot")
            else:
                t["status"] = "failed"
                t["step"] = msg
                t["shot"] = extra.get("shot")
        log("粘贴截图同步：%s" % msg)
        save_state()
        return

    if kind == "review":
        from lotus_trader import review as _review
        with LOCK:
            t["status"] = "running"; t["step"] = "汇总今日买卖与盈亏…"
        pos = load_positions()
        res, usage, _pr = _review.review(
            CONFIG, pos=pos, signals=dict(SIGNALS), screen=dict(SCREEN))
        with LOCK:
            res["usage"] = usage
            res["flash_news"] = _flash_news
            REVIEW.clear(); REVIEW.update(res)
            t["status"] = "done"
            t["step"] = "复盘完成：%s" % (res.get("summary") or "")[:40]
        log("今日复盘完成（成本 %.4f 元）" % (usage.get("cost") or 0))
        save_state()
        return

    if kind == "analyze_one":
        code = str(p.get("code") or "")
        with LOCK:
            t["status"] = "running"
            t["step"] = "拉取行情/技术面/新闻…"
        log("单只分析：%s" % code)
        ctx = feed.collect(code)
        q = ctx.get("quote") or {}
        if not q.get("price"):
            with LOCK:
                t["status"] = "failed"
                t["step"] = "取不到行情（代码是否正确？）"
            save_state()
            return
        pos = load_positions()
        h = (pos.get("holdings") or {}).get(code)
        holding = None
        if h:
            holding = {"qty": h.get("qty"), "avail": h.get("avail"),
                       "cost": h.get("cost"), "price": q.get("price")}
        with LOCK:
            t["step"] = "调用模型分析…"
        sig, usage, _ = brain.analyze(ctx, CONFIG, holding=holding, market=feed.index_snapshot())
        _ev = evidence.score_signal(sig, price=(q or {}).get("price"),
                                    prompt_preview=(sig or {}).get("prompt_preview"),
                                    tech=_tech_ctx(code, (q or {}).get("price")))
        plan, checks = planner.make_plan(sig, q, holding, CONFIG, allow_live=True, evidence=_ev,
                                            total_assets=(load_positions().get("total_assets") or 0),
                                            cash=(load_positions().get("cash") or 0))
        with LOCK:
            ONESHOT.clear()
            ONESHOT.update({
                "code": code, "name": q.get("name"), "price": q.get("price"),
                "pct": q.get("pct"), "prev_close": q.get("prev_close"),
                "high": q.get("high"), "low": q.get("low"),
                "turnover_rate": q.get("turnover"),
                "amount": q.get("amount"),
                "holding": holding,
                "signal": sig, "plan": plan, "checks": checks,
                "tech": ctx.get("technicals"),
                "news": (ctx.get("news") or [])[:3],
                "usage": usage,
                "ts": time.strftime("%H:%M:%S"), "ts_epoch": time.time(),
            })
            t["status"] = "done"
            t["step"] = "%s %s → %s" % (q.get("name"), code, (sig.get("action") or "").upper())
        log("单只分析完成：%s %s → %s（置信度 %.2f）"
            % (q.get("name"), code, (sig.get("action") or "").upper(), sig.get("confidence") or 0))
        save_state()
        return

    if kind == "sync_pos":
        with LOCK:
            t["step"] = "读取交易系统持仓（会短暂最大化窗口）…"
        log("开始同步持仓：F6 资金股票 → 截图识别")
        import sync_positions
        r = sync_positions.sync(maximize=True)
        with LOCK:
            t["status"] = "done" if r.get("ok") else "failed"
            t["step"] = ("持仓已同步 %d 只" % r.get("holdings")) if r.get("ok") else ("同步失败：" + str(r.get("msg")))
            t["result"] = r
        if r.get("ok"):
            log("持仓同步完成：%d 只，新增 %s，减少 %s" % (
                r.get("holdings"), r.get("added") or "无", r.get("removed") or "无"))
            if r.get("added") or r.get("removed"):
                log("持仓变化：+%s -%s" % (r.get("added"), r.get("removed")), "warn")

        # 顺带同步当日成交（供 K 线标注买卖点）
        try:
            with LOCK:
                t["step"] = "同步当日成交…"
            import sync_trades
            tr = sync_trades.sync(maximize=True)
            if tr.get("ok"):
                log("成交同步：识别 %d 笔，新增 %d 笔（累计 %d 笔）" % (
                    tr.get("found"), tr.get("added"), tr.get("total_records")))
                if tr.get("warn"):
                    log("成交同步提醒：" + tr["warn"], "warn")
            else:
                log("成交同步失败：%s" % tr.get("msg"), "warn")
            r["trades"] = tr
        except Exception as e:
            log("成交同步异常：%s" % e, "warn")

        with LOCK:
            t["status"] = "done" if r.get("ok") else "failed"
            t["step"] = ("持仓已同步 %d 只" % r.get("holdings")) if r.get("ok") else ("同步失败：" + str(r.get("msg")))
            t["result"] = r
        save_state()
        return

    if kind == "screen":
        from lotus_trader import screener, picker
        with LOCK:
            t["status"] = "running"; t["step"] = "扫描全市场…"
        log("开始选股：拉取全市场榜单")
        try:
            _top = int(((CONFIG.get("screen") or {}).get("max_candidates")) or 8)
        except (TypeError, ValueError):
            _top = 8
        sr = screener.screen(top=p.get("top") or _top)   # 每组候选数，读 config.screen.max_candidates
        cands = sr.get("candidates") or []
        with LOCK:
            t["step"] = "候选 %d 只，补技术面并请模型精选…" % len(cands)
        for c in cands:
            try:
                c["tech"] = feed.technicals(c["code"])
            except Exception:
                c["tech"] = {}
        pos0 = load_positions()
        # 持仓明细（成本/浮盈/仓位），让模型能判断该不该加仓
        _hq = feed.batch_quote(list((pos0.get("holdings") or {}).keys()))
        _held_detail = {}
        for _c, _h in (pos0.get("holdings") or {}).items():
            _px = ((_hq.get(_c) or {}).get("price")) or _h.get("price") or 0
            _cost = _h.get("cost") or 0
            _qty = int(_h.get("qty") or 0)
            _held_detail[_c] = {
                "name": _h.get("name"), "qty": _qty, "avail": int(_h.get("avail") or 0),
                "cost": round(_cost, 3), "price": round(_px, 3),
                "mv": round(_px * _qty, 2),
                "pnl_pct": round((_px / _cost - 1) * 100, 2) if _cost else None,
            }
        pos0 = apply_t1_release(pos0)

        # 把持仓票并入候选池：screener 按涨幅/换手筛，很多持仓票根本不进候选，
        # 模型看不到它们自然提不出「加仓」。这里补齐行情+技术面后追加。
        _cand_codes = {c.get("code") for c in cands}
        _added = 0
        for _c, _h in (pos0.get("holdings") or {}).items():
            if _c in _cand_codes:
                continue
            _q = _hq.get(_c) or {}
            _px = _q.get("price") or _h.get("price") or 0
            _cost = _h.get("cost") or 0
            try:
                _tech = feed.technicals(_c)
            except Exception:
                _tech = {}
            try:
                _prof = feed.profile(_c)
            except Exception:
                _prof = {}
            _pct = _q.get("pct")
            cands.append({
                "code": _c, "name": _h.get("name") or _q.get("name"),
                "price": round(_px, 3), "pct": _pct,
                "turnover": _q.get("turnover"), "amount": _q.get("amount"),
                "float_cap": None, "main_in": None,
                "group": "持仓", "pos_day": None,
                "tech": _tech, "profile": _prof,
                "held": True,
            })
            _added += 1
        if _added:
            log("已把 %d 只持仓票并入候选池（评估加仓机会）" % _added)

        # 批量补主力资金流：新浪源没有资金流，东财 ulist 接口一次能查几十只
        try:
            _ff = feed.fundflow([c.get("code") for c in cands])
            _filled = 0
            for _c in cands:
                _f = _ff.get(_c.get("code"))
                if _f and _f.get("main") is not None:
                    _c["main_in"] = _f["main"]
                    _c["main_pct"] = _f.get("main_pct")
                    _c["main_xl"] = _f.get("xl")
                    _filled += 1
            log("已补 %d/%d 只候选的主力资金流" % (_filled, len(cands)))
            if _filled < len(cands):
                _miss = [c.get("code") for c in cands
                         if (c.get("main_in") is None)]
                _in_ff = [c for c in _miss if c in _ff]
                log("缺资金流 %d 只：接口有返回但 main 为空 %d 只 %s；接口未返回 %d 只 %s"
                    % (len(_miss), len(_in_ff), _in_ff[:10],
                       len(_miss) - len(_in_ff), [c for c in _miss if c not in _ff][:10]),
                    "warn")
            if _filled == 0:
                log("资金流一条都没取到，东财接口可能被限流", "warn")
        except Exception as _e:
            log("补资金流失败：%s" % _e, "warn")

        hot = sr.get("hot") or []
        # 今日市场快讯：政策/宏观/行业驱动。个股公告类（增持、中标、获批）全是噪音，滤掉。
        _flash_news = []
        try:
            _raw = feed.market_flash(pagesize=40) or []
            _KEEP = ("国常会", "政策", "央行", "证监会", "国务院", "降准", "降息", "利率",
                     "资本市场", "监管", "财政", "货币", "指数", "板块", "题材", "外资",
                     "北向", "平准", "印花税", "IPO", "融资", "并购重组", "注册制")
            _DROP = ("增持", "减持", "中标", "获药品", "获得", "成立", "签约", "调研",
                     "招聘", "质押", "回购", "分红", "解禁", "问询")
            for _f in _raw:
                _t = (_f.get("title") or _f.get("content") or "").strip()
                if not _t or len(_t) < 8:
                    continue
                if any(k in _t for k in _DROP) and not any(k in _t for k in _KEEP):
                    continue
                if any(k in _t for k in _KEEP):
                    _flash_news.append({"title": _t[:90]})
                if len(_flash_news) >= 12:
                    break
            if _flash_news:
                log("今日要闻 %d 条将送入模型：%s" % (len(_flash_news), _flash_news[0]["title"][:30]))
        except Exception as _e:
            log("抓取市场快讯失败：%s" % _e, "warn")

        # 最近 2 小时内推荐过的票（避免几分钟内重复推同一批）
        _now_ts = time.time()
        _recent_codes = [c for c, ts in RECENT_PICKS.items() if _now_ts - ts < 7200]
        if _recent_codes:
            log("最近 2 小时推荐过 %d 只，本轮会在 prompt 里提示模型尽量换新" % len(_recent_codes))

        # 只排除「今天」巡盘判卖出的票 —— 同一时刻既喊卖又喊买是自相矛盾的。
        # 不做隔日冷却：昨天判卖只说明昨天弱，今天可能正是超跌反弹的买点，
        # 一刀切禁掉会把机会挡在门外（用户明确要求撤掉这条）。
        _today = time.strftime("%Y-%m-%d")
        _sell_codes = [
            c for c, sig in SIGNALS.items()
            if ((sig.get("signal") or {}).get("action") or "") == "sell"
            and (sig.get("ts_date") or _today) == _today
        ]
        if _sell_codes:
            log("找买点排除今日判卖出的 %d 只：%s" % (len(_sell_codes), "、".join(_sell_codes)))
        res, usage, _prompt = picker.pick(
            cands, CONFIG, market=feed.index_snapshot(),
            cash=pos0.get("cash"), held_codes=list((pos0.get("holdings") or {}).keys()),
            hot=hot, held_detail=_held_detail, total_assets=pos0.get("total_assets"),
            sell_codes=_sell_codes,
            recent_codes=_recent_codes,
            flash=_flash_news)
        with LOCK:
            res["ts"] = time.strftime("%H:%M:%S")
            res["ts_epoch"] = time.time()
            res["scanned"] = sr.get("total_scanned")
            res["after_filter"] = sr.get("after_filter")
            res["cand_count"] = len(cands)
            res["hot_count"] = len(hot)
            res["hot_buyable"] = sum(1 for h in hot if not h.get("blocked"))
            res["hot_top"] = [{"rank": h["rank"], "code": h["code"], "name": h["name"],
                               "pct": h["pct"], "rate": h["rate"], "blocked": h.get("blocked")}
                              for h in hot[:20]]
            res["source"] = sr.get("source")
            res["pull_sec"] = sr.get("pull_sec")
            res["dropped"] = sr.get("dropped")
            res["usage"] = usage
            res["flash_news"] = _flash_news
            # 选股时的市场环境（沪指 5 日涨幅决定低吸组出几只）
            res["market_ret5"] = sr.get("market_ret5")
            res["dip_quota"] = sr.get("dip_quota")
            res["intraday_pct"] = sr.get("intraday_pct")
            SCREEN.clear(); SCREEN.update(res)
            _record_history(res)
        with LOCK:
            for _pk in (res.get("picks") or []):
                if _pk.get("code"):
                    RECENT_PICKS[_pk["code"]] = time.time()
            # 只保留 2 小时内的，防止无限增长
            _cut = time.time() - 7200
            for _c in [c for c, _t in RECENT_PICKS.items() if _t < _cut]:
                RECENT_PICKS.pop(_c, None)
        log("选股完成：全市场 %s → 过滤 %s → 送模型 %d + 热榜 %d(可买 %d) → 精选 %d（成本 %.4f 元）"
            % (sr.get("total_scanned"), sr.get("after_filter"), len(cands),
               len(hot), sum(1 for h in hot if not h.get("blocked")),
               len(res.get("picks") or []), usage.get("cost") or 0))
        audit("workbench_screen", CONFIG, res)
        with LOCK:
            t["status"] = "done"
            t["step"] = "选股完成：精选 %d 只 / 扫描 %s 只" % (len(res.get("picks") or []), sr.get("total_scanned"))
        save_state()
        return

    if kind == "cancel_orders":
        mode = p.get("mode") or "all"
        code = p.get("code")
        with LOCK:
            t["status"] = "filling"
            t["step"] = "正在执行撤单（%s%s）" % (mode, (" " + code) if code else "")
        log("开始撤单：mode=%s code=%s" % (mode, code or "-"))
        r = broker.cancel_orders(mode=mode, code=code)
        with LOCK:
            t["status"] = "done" if r.get("ok") else "failed"
            texts = r.get("texts") or []
            t["step"] = ("撤单指令已执行" + ("：" + "；".join(texts)[:80] if texts else "")) if r.get("ok") else ("撤单失败：" + str(r.get("msg")))
            t["result"] = r
            t["shot"] = (r.get("shots") or [None])[0]
        log(t["step"], "info" if r.get("ok") else "error")
        audit("workbench_cancel_orders", CONFIG, {"mode": mode, "code": code, "result": r})
        save_state()
        return

    if kind == "scan":
        codes = p.get("codes") or CONFIG.get("watchlist") or []
        pos = apply_t1_release(load_positions())   # 跨日先按 T+1 解禁，否则昨天买的会被误跳过

        # 巡盘时跳过「今日没有可卖数量」的票（T+1 当日买入，可用 0）：
        # 这类票分析出 SELL 也执行不了，纯烧 token。用户仍可单独点「分析」看它。
        skipped_na = []
        if p.get("skip_unavailable", True):
            keep = []
            for c in codes:
                h = (pos.get("holdings") or {}).get(c)
                if h and int(h.get("qty") or 0) > 0 and int(h.get("avail") or 0) <= 0:
                    skipped_na.append(c)
                    continue
                keep.append(c)
            codes = keep
            if skipped_na:
                with LOCK:
                    LAST_SKIPPED.clear()
                    LAST_SKIPPED.update({c: "今日买入(T+1)，可用0" for c in skipped_na})
                log("巡盘跳过 %d 只今日无可卖数量的票：%s"
                    % (len(skipped_na), "、".join(skipped_na)))
        if not codes:
            with LOCK:
                t["status"] = "done"
                t["step"] = ("今日无可操作持仓（%d 只均为 T+1 当日买入，可用 0）"
                             % len(skipped_na)) if skipped_na else "没有要分析的标的"
            save_state()
            return
        with LOCK:
            t["progress"] = {"done": 0, "total": len(codes)}
            if skipped_na:
                t["payload"] = dict(t.get("payload") or {}, skipped=skipped_na)
        market = feed.index_snapshot()

        # ---- 并发分析 ----
        # 串行时 20 多只要两三分钟；每只主要是等模型返回（网络 IO），
        # 并发 4 路能把墙钟时间压到 1/4 左右，token 成本不变。
        from concurrent.futures import ThreadPoolExecutor, as_completed

        workers = 4
        try:
            workers = max(1, min(8, int((CONFIG.get("scan") or {}).get("workers") or 4)))
        except (TypeError, ValueError):
            workers = 4

        def _work_one(code):
            ctx = feed.collect(code)
            h = (pos.get("holdings") or {}).get(code)
            holding = None
            if h:
                holding = {"qty": h.get("qty"), "avail": h.get("avail"),
                           "cost": h.get("cost"),
                           "price": (ctx.get("quote") or {}).get("price")}
            sig, usage, _ = brain.analyze(ctx, CONFIG, holding=holding, market=market)
            _ev = evidence.score_signal(sig, price=(ctx.get("quote") or {}).get("price"),
                                        prompt_preview=(sig or {}).get("prompt_preview"),
                                        tech=_tech_ctx(code, (ctx.get("quote") or {}).get("price")))
            _pos_now = load_positions()
            plan, checks = planner.make_plan(sig, ctx.get("quote"), holding, CONFIG,
                                             allow_live=True, evidence=_ev,
                                             total_assets=(_pos_now.get("total_assets") or 0),
                                             cash=(_pos_now.get("cash") or 0))
            return {"code": code, "ctx": ctx, "holding": holding,
                    "sig": sig, "plan": plan, "checks": checks, "usage": usage}

        done_n = 0
        failed = []
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(_work_one, c): c for c in codes}
            for fut in as_completed(futs):
                code_sub = futs[fut]
                done_n += 1
                try:
                    r = fut.result()
                except Exception as e:
                    failed.append(code_sub)
                    with LOCK:
                        t["progress"] = {"done": done_n, "total": len(codes)}
                        t["step"] = "分析 %s 失败：%s" % (code_sub, str(e)[:50])
                    log("信号 %s 分析失败：%s" % (code_sub, str(e)[:120]), "warn")
                    continue

                ctx = r["ctx"]
                q = ctx.get("quote") or {}
                with LOCK:
                    SEQ["signal"] += 1
                    SIGNALS[r["code"]] = {
                        "id": "S%03d" % SEQ["signal"],
                        "code": r["code"],
                        "name": q.get("name"),
                        "price": q.get("price"),
                        "pct": q.get("pct"),
                        "signal": r["sig"],
                        "plan": r["plan"],
                        "checks": [{"rule": a, "ok": b, "note": c2}
                                   for a, b, c2 in r["checks"]],
                        "holding": r["holding"],
                        "ts": time.strftime("%H:%M:%S"),
                        "ts_date": time.strftime("%Y-%m-%d"),
                        "ts_epoch": time.time(),
                        "usage": r["usage"],
                        "evidence": evidence.score_signal(
                            r["sig"], price=q.get("price"),
                            prompt_preview=(r["sig"] or {}).get("prompt_preview"),
                            tech=_tech_ctx(r["code"], q.get("price"))),
                    }
                    t["progress"] = {"done": done_n, "total": len(codes)}
                    t["step"] = "已完成 %d/%d（%s %s）" % (
                        done_n, len(codes), q.get("name") or "", r["code"])
                log("信号 %s %s → %s %.2f" % (
                    r["code"], q.get("name") or "", (r["sig"].get("action") or "").upper(),
                    r["sig"].get("confidence") or 0))
                audit("workbench_signal", CONFIG,
                      {"code": r["code"], "signal": r["sig"], "plan": r["plan"]})

        save_state()
        if failed:
            log("本轮有 %d 只分析失败：%s" % (len(failed), "、".join(failed)), "warn")

        # 巡盘判了 SELL 的票，必须从「买入候选」里剔掉。
        # 选股通常比巡盘早几分钟，选股当时还不知道它要被判卖出，
        # 结果就出现「买入候选说加仓、持仓分析说卖出」的自相矛盾。
        _now_sell = set()
        for _c in codes:
            _sg2 = SIGNALS.get(_c) or {}
            if str(((_sg2.get("signal") or {}).get("action")) or "").lower() == "sell":
                _now_sell.add(_c)
        if _now_sell:
            with LOCK:
                _before = len(SCREEN.get("picks") or [])
                _dropped = [p0 for p0 in (SCREEN.get("picks") or []) if p0.get("code") in _now_sell]
                if _dropped:
                    SCREEN["picks"] = [p0 for p0 in (SCREEN.get("picks") or [])
                                       if p0.get("code") not in _now_sell]
                    SCREEN["conflict_dropped"] = (
                        [{"code": p0.get("code"), "name": p0.get("name"),
                          "why": "巡盘判为卖出"} for p0 in _dropped])
            if _dropped:
                log("买入候选移除 %d 只（巡盘已判卖出，避免自相矛盾）：%s"
                    % (len(_dropped), "、".join(x.get("name") or x.get("code") for x in _dropped)),
                    "warn")

        # 本次巡盘的结论统计：需要操作几只、各是什么方向
        _acts = {}
        _need_codes = []
        for _c in codes:
            _sg = SIGNALS.get(_c) or {}
            _a = str(((_sg.get("signal") or {}).get("action")) or "").lower()
            if not _a:
                continue
            _acts[_a] = _acts.get(_a, 0) + 1
            if _a in ("buy", "sell"):
                _need_codes.append({"code": _c, "name": _sg.get("name"),
                                    "action": _a,
                                    "evidence": (_sg.get("evidence") or {}).get("grade")})
        _n_sell = _acts.get("sell", 0)
        _n_buy = _acts.get("buy", 0)
        _n_need = _n_sell + _n_buy
        _n_hold = _acts.get("hold", 0)
        _n_watch = _acts.get("watch", 0)

        _parts = []
        if _n_sell:
            _parts.append("卖 %d" % _n_sell)
        if _n_buy:
            _parts.append("买 %d" % _n_buy)
        _summary = ("需要操作 %d 只（%s）" % (_n_need, " / ".join(_parts))) if _n_need else "无需操作"

        with LOCK:
            t["status"] = "done"
            t["step"] = "巡盘完成，共 %d 只 · %s · 持有 %d · 观望 %d" % (
                len(codes), _summary, _n_hold, _n_watch)
            t["result"] = {
                "total": len(codes), "need": _n_need,
                "sell": _n_sell, "buy": _n_buy,
                "hold": _n_hold, "watch": _n_watch,
                "need_list": _need_codes,
                "failed": failed,
            }
            t["progress"] = {"done": len(codes), "total": len(codes)}
        log("巡盘结束：%d 只 · %s" % (len(codes), _summary))
        return

    with LOCK:
        t["status"] = "failed"
        t["step"] = "未知任务类型 %s" % kind


# ---------------- HTTP ----------------

MIME = {".html": "text/html; charset=utf-8", ".js": "application/javascript", ".css": "text/css",
        ".png": "image/png", ".json": "application/json; charset=utf-8"}



def _signal_sort_key(s):
    """排序：需要操作的永远在最上面。
    第1档 买入/卖出且已生成委托计划（点一下就能下单）
    第2档 买入/卖出但置信度不足没生成计划
    第3档 持仓/观望
    同档内：能卖的(T+1 可卖)优先，再按置信度降序。
    """
    sig = s.get("signal") or {}
    act = (sig.get("action") or "").lower()
    conf = sig.get("confidence") or 0
    has_plan = 1 if s.get("plan") else 0
    avail = (s.get("holding") or {}).get("avail") or 0
    if act in ("buy", "sell"):
        tier = 3 if has_plan else 2
        tradable = 1 if (act == "buy" or avail > 0) else 0
    elif act == "cancel":
        tier, tradable = 2, 1
    else:
        tier, tradable = 1, 0
    return (-tier, -tradable, -conf)



SHOT_SYNC_PROMPT = """这是券商交易软件的「资金股票」持仓页面截图。请直接输出数据，用竖线分隔，一行一条。
不要输出 JSON、不要代码块、不要任何解释或思考过程。

第一行固定是资金行，8 个字段：
FUND|可用金额|资金余额|冻结金额|股票市值|总资产|当日盈亏|当日盈亏比

之后每只股票一行，7 个字段：
证券代码|证券名称|实际数量|可用余额|参考成本|市价|参考市值

例：
FUND|23377.03|65419.83|0.00|105606.00|171025.83|3829.82|2.29
600103|青山纸业|1500|1500|3.172|4.160|6240.00

规则：
1. 数量取「实际数量」列，不要取「股票余额」列 —— A股 T+1，当日买入的股票余额为 0 但实际数量是对的。
2. 可用余额取「可用余额」列。
3. 「实际数量」为 0 的行是当日已清仓，不要输出。
4. 数字不要千分位逗号、不要货币符号，纯数字；看不清填 0。
5. 只输出上面描述的行，不要表头、不要汇总行、不要多余文字。
"""


def sync_from_shot(b64, filename="paste"):
    """从用户粘贴的截图同步持仓。返回 (ok, msg, data)"""
    import base64 as _b64
    import tempfile

    raw = b64.split(",", 1)[-1] if "," in b64[:200] else b64
    try:
        blob = _b64.b64decode(raw)
    except Exception as e:
        return False, "图片解码失败：%s" % e, {}
    if len(blob) < 2000:
        return False, "图片太小或为空", {}

    ts = time.strftime("%Y%m%d_%H%M%S")
    path = os.path.join(SHOT_DIR, "paste_%s.png" % ts)
    os.makedirs(SHOT_DIR, exist_ok=True)
    with open(path, "wb") as f:
        f.write(blob)

    from lotus_trader import vlm as _vlm

    # 模型会先输出一大段 reasoning，token 给小了 content 会是空字符串。
    # 30 只持仓的输出量本来就大，偶尔 reasoning 会把额度吃光导致返回空——
    # 这种情况重试通常就好，不能让用户看到「识别失败」白忙一次。
    txt = ""
    _attempts = [
        (12000, "deepseek-v4.1-flash"),
        (20000, "deepseek-v4.1-flash"),
        (16000, "claude opus 5.5"),
    ]
    for _i, (_mt, _model) in enumerate(_attempts):
        try:
            txt = _vlm.ask_image(path, SHOT_SYNC_PROMPT, max_tokens=_mt, model=_model, timeout=240) or ""
        except Exception as _e:
            txt = ""
            if _i == 0:
                log("截图识别第 1 次异常：%s" % str(_e)[:80], "warn")
        # 至少要有一行能解析成持仓/FUND 才算成功
        _ok = any((ln.strip().upper().startswith("FUND")
                   or (len(ln.strip().split("|")[0]) == 6 and ln.strip().split("|")[0].isdigit()))
                  for ln in txt.splitlines() if ln.strip())
        if _ok:
            if _i > 0:
                log("截图识别第 %d 次尝试成功（max_tokens=%d, %s）" % (_i + 1, _mt, _model))
            break
        log("截图识别第 %d 次返回不可用（%d 字符），重试中…" % (_i + 1, len(txt)), "warn")

    fund = None
    holdings = {}
    for raw_line in (txt or "").splitlines():
        line = raw_line.strip().strip("`").strip()
        if not line or line.startswith("```"):
            continue
        parts = [x.strip() for x in re.split(r"[|\t]", line)]
        if parts[0].upper() == "FUND" and len(parts) >= 8:
            fund = parts[1:]
            continue
        if len(parts) < 7:
            continue
        code = parts[0]
        if not (len(code) == 6 and code.isdigit()):
            continue

        def _n(v):
            try:
                return float(str(v).replace(",", "").replace("%", "").strip())
            except (TypeError, ValueError):
                return 0.0

        qty = int(_n(parts[2]))
        if qty <= 0:
            continue
        avail = int(_n(parts[3]))
        cost, price, mv = _n(parts[4]), _n(parts[5]), _n(parts[6])
        if not price:
            try:
                price = float(feed.quote(code).get("price") or 0)
            except Exception:
                price = 0.0
        holdings[code] = {
            "name": (parts[1] or "").strip(),
            "qty": qty,
            "avail": min(avail, qty) if avail else 0,
            "cost": round(cost, 4),
            "price": round(price, 3),
            "mv": round(mv or qty * price, 2),
            "pnl": 0.0,
        }

    if not holdings:
        return False, "没识别到持仓行（模型输出：%s）" % (txt or "")[:200], {"shot": os.path.basename(path)}

    mv_sum = round(sum(v["mv"] for v in holdings.values()), 2)

    def _f(v):
        try:
            return float(str(v).replace(",", "").replace("%", "").strip())
        except (TypeError, ValueError):
            return None

    if fund:
        cash = _f(fund[0]); cash_bal = _f(fund[1]); frozen = _f(fund[2])
        mv_ui = _f(fund[3]); total = _f(fund[4])
        day_pnl = _f(fund[5]); day_pnl_pct = _f(fund[6])
    else:
        cash = cash_bal = frozen = mv_ui = total = day_pnl = day_pnl_pct = None

    if total is None and cash is not None:
        total = round(cash + mv_sum, 2)

    pos = {
        "account": (POS or {}).get("account") or "未命名账户",
        "cash": cash, "cash_balance": cash_bal, "frozen": frozen,
        "market_value": round(mv_ui if mv_ui is not None else mv_sum, 2),
        "total_assets": total,
        "day_pnl": day_pnl, "day_pnl_pct": day_pnl_pct,
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source": "粘贴截图识别",
        "holdings": holdings,
    }
    save_positions(pos)
    return True, "识别到 %d 只持仓" % len(holdings), {"shot": os.path.basename(path), "pos": pos}


def _live_screen(scr):
    """给选股结果补上实时价格/涨幅。

    picks 里的 price/pct 是「推荐那一刻」的快照，界面一直显示它就会变成历史数字。
    这里用批量行情刷新成当前值，同时保留推荐时的原始值（rec_price/rec_pct）以便对比。
    """
    if not scr or not (scr.get("picks") or []):
        return scr
    try:
        codes = [x.get("code") for x in scr["picks"] if x.get("code")]
        qs = feed.batch_quote(codes)
    except Exception:
        return scr
    out = dict(scr)
    picks = []
    for x in scr["picks"]:
        y = dict(x)
        q = qs.get(y.get("code")) or {}
        # 第一次刷新的值作为「推荐时」基准，之后不再覆盖
        if y.get("rec_price") is None:
            y["rec_price"] = y.get("price")
            y["rec_pct"] = y.get("pct")
        if q.get("price"):
            y["cur_price"] = q.get("price")
            y["cur_pct"] = q.get("pct")
        else:
            y["cur_price"] = y.get("price")
            y["cur_pct"] = y.get("pct")

        # 实时价已跑过买点上限 → 提醒「已涨过买点」，别按原计划追
        try:
            cp = float(y.get("cur_price") or 0)
            eh = float(y.get("entry_high") or 0)
            el = float(y.get("entry_low") or 0)
            if cp and eh:
                if cp > eh * 1.005:
                    y["entry_now"] = "above"
                    y["entry_now_pct"] = round((cp / eh - 1) * 100, 2)
                elif cp < el * 0.995:
                    y["entry_now"] = "below"
                    y["entry_now_pct"] = round((cp / el - 1) * 100, 2)
                else:
                    y["entry_now"] = "inside"
        except (TypeError, ValueError):
            pass
        picks.append(y)
    out["picks"] = picks
    return out


def sell_rank():
    """按「该卖程度」给持仓排序，用于释放资金时决定先卖哪只。

    评分只看能被核对的事实，不看模型主观：
      模型判 SELL / 跌破均线 / 高波动妖股 / 深亏止损 / 浮盈可兑现 / 仓位过重
    趋势还好的（守住 MA10、浮盈不乱跑）会被降权。
    """
    pos = load_positions()
    apply_t1_release(pos)
    holdings = pos.get("holdings") or {}
    total_assets = float(pos.get("total_assets") or 0) or 1.0
    out = []

    for code, h in holdings.items():
        qty = int(h.get("qty") or 0)
        avail = int(h.get("avail") or 0)
        if qty <= 0:
            continue
        try:
            q = feed.quote_cached(code) or {}
        except Exception:
            q = {}
        price = float(q.get("price") or h.get("price") or 0)
        cost = float(h.get("cost") or 0)
        name = q.get("name") or h.get("name") or ""
        pnl_pct = ((price / cost - 1) * 100) if cost else 0.0
        mv = price * qty
        weight = mv / total_assets * 100

        tech = _tech_ctx(code, price) or {}
        ma10 = tech.get("ma10"); ma20 = tech.get("ma20"); ma20_prev5 = tech.get("ma20_prev5")
        ma20_down = bool(ma20 and ma20_prev5 and ma20 < ma20_prev5 * 0.999)
        ma20_up = bool(ma20 and ma20_prev5 and ma20 > ma20_prev5 * 1.001)

        # 近 10 日波动率（妖股识别）
        max_amp = None; max_drop = None
        try:
            b = feed.daily_recent(code, 20) or []
            recent = b[-10:]
            amps = []
            for x in recent:
                lo = x.get("low") or 0; hi = x.get("high") or 0
                if lo > 0:
                    amps.append((hi / lo - 1) * 100)
            if amps:
                max_amp = max(amps)
            drops = []
            prev_c = None
            for x in b:
                c = x.get("close") or 0
                if prev_c:
                    drops.append((c / prev_c - 1) * 100)
                prev_c = c
            if drops:
                max_drop = min(drops[-10:])
        except Exception:
            pass

        # 只认「今天」的判断。昨天的 SELL 拿到今天当依据，
        # 会让刚买入的票直接排到减仓第一（澳洋健康那次就是这么错的）。
        _sgfull = SIGNALS.get(code) or {}
        _sg_date = _sgfull.get("ts_date") or ""
        _sg_today = (_sg_date == time.strftime("%Y-%m-%d"))
        _sg = (_sgfull.get("signal") or {}) if _sg_today else {}
        action = str(_sg.get("action") or "").lower()

        sc = 0
        why = []

        # ① 模型判卖：权重最高
        if action == "sell":
            sc += 40; why.append("模型今日判卖")
        elif action in ("buy", "add"):
            sc -= 25; why.append("模型看多")

        # ② 趋势
        if ma20 and price and price < ma20:
            sc += 20; why.append("跌破MA20")
            if ma20_down:
                sc += 10; why.append("MA20下行")
        elif ma10 and price and price < ma10:
            sc += 8; why.append("跌破MA10")

        # ③ 高波动妖股：随时可能砸盘
        if max_amp and max_amp >= 12:
            sc += 25; why.append("高波动%.0f%%" % max_amp)
        if max_drop and max_drop <= -8:
            sc += 15; why.append("近10日曾跌%.0f%%" % abs(max_drop))

        # ④ 盈亏结构
        if pnl_pct <= -8:
            sc += 15; why.append("深亏%.1f%%" % pnl_pct)
        elif pnl_pct >= 15:
            sc += 10; why.append("浮盈%.0f%%可兑现" % pnl_pct)

        # ⑤ 仓位过重（集中度风险）
        if weight >= 15:
            sc += 15; why.append("仓位%.0f%%过重" % weight)

        # ⑥ 保护：趋势还好就别乱卖
        if action == "hold" and ma10 and price and price >= ma10:
            sc -= 15; why.append("守住MA10(减分)")
        if action in ("buy", "add") and ma20_up:
            sc -= 10

        # 不可卖的排最后但仍然列出（让你知道为什么卖不了）
        sellable = avail > 0
        if not sellable:
            sc -= 5
            why.append("今日不可卖")

        _old_sell = (not _sg_today
                     and str((_sgfull.get("signal") or {}).get("action") or "").lower() == "sell")
        if _old_sell:
            why.append("%s 曾判卖(已过期)" % (_sg_date or "往日"))

        out.append({
            "code": code, "name": name, "price": price, "cost": cost,
            "qty": qty, "avail": avail, "sellable": sellable,
            "pnl": round((price - cost) * qty, 2) if cost else 0,
            "pnl_pct": round(pnl_pct, 2),
            "mv": round(mv, 2), "weight": round(weight, 1),
            "action": action,
            "score": sc, "why": why[:5],
            "max_amp": round(max_amp, 1) if max_amp else None,
            "cash_if_sold": round(price * avail, 2),
        })

    out.sort(key=lambda x: -x["score"])
    return {
        "items": out,
        "total_assets": round(total_assets, 2),
        "cash": round(float(pos.get("cash") or 0), 2),
        "ts": time.strftime("%H:%M:%S"),
    }


def _tech_ctx(code, price=None):
    """给证据分用的技术上下文：MA20 方向、量比、近20日低点。

    MA20 单独跌破的预测力只有 56%，但「MA20 本身在下行」时升到 64%，
    「MA20 上行」时反而只有 47%（多为回踩洗盘）。所以必须把方向一起算。
    """
    try:
        b = feed.daily_recent(code, 45)
    except Exception:
        return {}
    if not b or len(b) < 25:
        return {}
    closes = [x.get("close") or 0 for x in b]
    vols = [x.get("volume") or 0 for x in b]
    lows = [x.get("low") or 0 for x in b]
    out = {}
    try:
        ma20 = sum(closes[-20:]) / 20.0
        ma20_prev5 = sum(closes[-25:-5]) / 20.0
        out["ma20"] = ma20
        out["ma20_prev5"] = ma20_prev5
    except Exception:
        pass
    try:
        base = sum(vols[-6:-1]) / 5.0
        if base > 0:
            out["vol_ratio"] = vols[-1] / base
    except Exception:
        pass
    try:
        out["prev_low"] = min([x for x in lows[-20:] if x > 0])
    except Exception:
        pass
    return out


def _drop_conflicting_picks():
    """买入候选里剔除「今日已被巡盘判为卖出」的票。

    显示时也拦一道，避免历史数据里残留的矛盾被展示出来。
    """
    picks = SCREEN.get("picks") or []
    if not picks:
        return SCREEN
    _sell = set()
    for c, v in (SIGNALS or {}).items():
        sg = (v.get("signal") or {})
        if str(sg.get("action") or "").lower() != "sell":
            continue
        # 只认今天的判断，隔日的早已失效
        if str(v.get("ts_date") or "") == time.strftime("%Y-%m-%d"):
            _sell.add(c)
    if not _sell:
        return SCREEN
    kept = [p0 for p0 in picks if p0.get("code") not in _sell]
    if len(kept) != len(picks):
        dropped = [p0 for p0 in picks if p0.get("code") in _sell]
        out = dict(SCREEN)
        out["picks"] = kept
        out["conflict_dropped"] = (SCREEN.get("conflict_dropped") or []) + [
            {"code": x.get("code"), "name": x.get("name"), "why": "巡盘判为卖出"} for x in dropped]
        return out
    return SCREEN


def build_state():
    # 修正历史遗留：早期 confirm 任务只改了 status 没改 step，
    # 会出现「状态=完成，文字=正在提交」的矛盾卡片。
    for _t in TASKS.values():
        if (_t.get("kind") == "confirm" and _t.get("status") == "done"
                and (_t.get("step") or "") == "正在提交"):
            _t["step"] = "委托已提交券商，合同编号见回执"
        elif (_t.get("kind") == "confirm" and _t.get("status") == "failed"
                and (_t.get("step") or "") == "正在提交"):
            _t["step"] = "提交失败"

    # 老信号没有 evidence 字段时补算，避免必须重跑巡盘才显示 A/B/C
    for _c, _sg in list(SIGNALS.items()):
        # 每次都用当前规则重算，不沿用存档里的旧分。
        # 否则改了打分规则后，历史信号会一直挂着旧档位（改完仍显示 C）。
        if isinstance(_sg, dict):
            try:
                _sig = _sg.get("signal") or {}
                _sg["evidence"] = evidence.score_signal(
                    _sig, price=_sg.get("price"),
                    prompt_preview=_sig.get("prompt_preview"),
                    tech=_tech_ctx(_c, _sg.get("price")))
            except Exception:
                pass

    pos = load_positions()
    # ---- 跨日 T+1 解禁推算（与巡盘共用同一函数，口径必须一致）----
    _pos_date = str(pos.get("updated") or "")[:10]
    _today_str = time.strftime("%Y-%m-%d")
    _crossed = bool(_pos_date) and _pos_date != _today_str
    apply_t1_release(pos)

    holdings = []
    total_mv = 0.0
    day_pnl_calc = 0.0      # 按 (现价-昨收)×持股 估算的当日盈亏
    for code, h in (pos.get("holdings") or {}).items():
        q = feed.quote_cached(code)
        price = q.get("price") or 0
        mv = price * (h.get("qty") or 0)
        total_mv += mv
        cost = h.get("cost") or 0
        pnl = (price - cost) * (h.get("qty") or 0) if cost else 0
        prev = q.get("prev_close") or 0
        qty_i = h.get("qty") or 0
        avail_i = h.get("avail") or 0
        cost_i = h.get("cost") or 0
        # 当日盈亏：可卖部分按 (现价-昨收)，今日买入的(T+1不可卖)按 (现价-成本)。
        # 只按昨收算会把今天新买的票算错 —— 例如今日买入的票，昨收与买入价差得远。
        today_bought = max(0, qty_i - avail_i)
        if prev:
            day_pnl_calc += (price - prev) * avail_i
            if today_bought and cost_i:
                day_pnl_calc += (price - cost_i) * today_bought
            elif today_bought:
                day_pnl_calc += (price - prev) * today_bought
        holdings.append({
            "code": code, "name": q.get("name") or h.get("name"), "qty": h.get("qty"),
            "prev_close": prev,
            "day_pnl": (round((price - prev) * avail_i
                              + ((price - cost_i) if cost_i else (price - prev)) * today_bought, 2)
                        if prev else None),
            "avail": h.get("avail"), "avail_est": bool(h.get("avail_est")),
            "cost": cost, "price": price, "pct": q.get("pct"),
            "mv": round(mv, 2), "pnl": round(pnl, 2),
            "pnl_pct": round((price / cost - 1) * 100, 2) if cost else None,
            "signal": (SIGNALS.get(code) or {}).get("signal", {}).get("action"),
        })
    holdings.sort(key=lambda x: -(x["mv"] or 0))
    # 持仓分析只对应「当前持仓」。
    # 自选股（config.watchlist）里不在持仓的票，其历史信号不再混进来，
    # 否则会出现「持仓 13 只、持仓分析 16 条」这种对不上的情况。
    visible_codes = set((pos.get("holdings") or {}).keys())
    cash = pos.get("cash") or 0
    # 当日盈亏：positions.json 里人工录入的券商数字优先，否则用行情估算
    broker_day_pnl = pos.get("day_pnl")
    if broker_day_pnl is not None:
        day_pnl = float(broker_day_pnl)
        day_src = "券商"
    else:
        day_pnl = round(day_pnl_calc, 2)
        day_src = "估算"
    # 总资产口径：
    # 券商「总资产 = 资金余额 + 股票市值」，而「资金余额」常常 > 「可用金额」
    # （今日卖出待交收、在途资金等不可用部分），直接用 可用+市值 会少算一大截。
    # 这里取券商总资产里隐含的现金部分，再叠加实时行情变动，兼顾准确与实时。
    broker_total = pos.get("total_assets")
    broker_mv = pos.get("market_value")
    try:
        broker_total_f = float(broker_total) if broker_total is not None else None
    except (TypeError, ValueError):
        broker_total_f = None
    if broker_total_f:
        try:
            bmv = float(broker_mv or 0)
        except (TypeError, ValueError):
            bmv = 0.0
        broker_cash = broker_total_f - bmv
        total = broker_cash + total_mv
    else:
        total = cash + total_mv
    base = total - day_pnl
    return {
        "server_time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "account": {"cash": cash, "market_value": round(total_mv, 2),
                    "total": round(total, 2), "name": pos.get("account", ""),
                    "day_pnl": day_pnl, "day_pnl_source": day_src,
                    "day_pnl_asof": pos.get("day_pnl_asof") if broker_day_pnl is not None else time.strftime("%H:%M:%S"),
                    "day_pnl_pct": round(day_pnl / base * 100, 2) if base else None,
                    "positions_updated": pos.get("updated"),
                    "positions_stale_date": _crossed},
        "holdings": holdings,
        # 只显示「当前持仓 ∪ 自选」范围内的信号。
        # SIGNALS 是累积的，卖出后旧信号不会自动消失，不过滤就会出现
        # 「持仓 13 只、持仓分析 18 条」这种对不上的情况。
        "signals": sorted(
            [s for s in SIGNALS.values()
             if s.get("code") in visible_codes],
            key=_signal_sort_key),
        "screen": _live_screen(_drop_conflicting_picks()),
        "tasks": sorted(TASKS.values(), key=lambda t: t["id"], reverse=True)[:30],
        "logs": list(LOGS)[-120:],
        "turnover": feed.market_turnover(),
        "oneshot": ONESHOT,
        "scan_skipped": LAST_SKIPPED,
        "review": REVIEW,
        "recent_picks": {c: int(ts) for c, ts in RECENT_PICKS.items()},
        "worker": dict(WORKER_BUSY),
        "analyzing": [{"id": k, "kind": v["kind"], "since": v["since"]} for k, v in ANALYZING.items()],
        "queue": list(QUEUE),
        "app": broker.status(),
        "operable": dict(zip(("ok", "reason"), broker.can_operate())),
        "risk": CONFIG.get("risk", {}),
        "watchlist": CONFIG.get("watchlist", []),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "LotusWorkbench/0.2"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False, default=str).encode()
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        if path in ("/", "/index.html"):
            fp = os.path.join(ROOT, "ui", "index.html")
            if os.path.isfile(fp):
                return self._send(200, open(fp, "rb").read(), "text/html; charset=utf-8")
            return self._send(404, "ui/index.html 不存在", "text/plain; charset=utf-8")
        if path == "/api/version":
            # 前端版本探针：文件一改，浏览器就知道该刷新了
            fp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui", "index.html")
            try:
                mt = int(os.path.getmtime(fp))
            except Exception:
                mt = 0
            return self._send(200, {"v": mt})

        if path == "/api/chart":
            qs = parse_qs(u.query)
            code = (qs.get("code") or [""])[0]
            typ = (qs.get("type") or ["intraday"])[0]
            if not (code.isdigit() and len(code) == 6):
                return self._send(400, {"ok": False, "error": "code 必须是 6 位"})
            if typ == "daily":
                # 多取 60 天用于计算 MA60，前端只渲染最近 63 根
                return self._send(200, {"ok": True, "bars": feed.daily_recent(code, 190),
                                        "trades": trades.for_code(code),
                                        "trade_stats": trades.stats(code)})
            data = feed.intraday(code)
            if isinstance(data, dict):
                data = dict(data)
                data["trades"] = trades.for_code(code)
            return self._send(200, data)

        if path == "/api/trades":
            qs = parse_qs(u.query)
            code = (qs.get("code") or [""])[0]
            if code:
                return self._send(200, {"ok": True, "trades": trades.for_code(code),
                                        "stats": trades.stats(code)})
            return self._send(200, {"ok": True, "trades": trades.load()})

        if path == "/api/pick_history":
            try:
                return self._send(200, _hist_view())
            except Exception as e:
                return self._send(500, {"error": str(e), "trace": traceback.format_exc(limit=3)})
        if path == "/api/state":
            try:
                return self._send(200, build_state())
            except Exception as e:
                return self._send(500, {"error": str(e), "trace": traceback.format_exc(limit=3)})
        if path.startswith("/shots/"):
            fp = os.path.join(SHOT_DIR, os.path.basename(path))
            if os.path.isfile(fp):
                return self._send(200, open(fp, "rb").read(), "image/png")
            return self._send(404, b"", "image/png")
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            body = {}
        p = u.path

        if p == "/api/sell_rank":
            return self._send(200, {"ok": True, **sell_rank()})

        if p == "/api/scan":
            scope = body.get("scope") or "all"
            pos0 = load_positions()
            hold_codes = list((pos0.get("holdings") or {}).keys())
            watch = CONFIG.get("watchlist") or []
            if body.get("codes"):
                codes = body["codes"]
            elif scope == "holdings":
                codes = hold_codes
            elif scope == "watchlist":
                codes = watch
            else:  # all：持仓优先，再补自选里的非持仓票
                codes = hold_codes + [c for c in watch if c not in hold_codes]
            if not codes:
                return self._send(400, {"ok": False, "error": "没有可扫描的标的"})
            t = new_task("scan", {"codes": codes, "scope": scope})
            log("收到巡盘请求（%s，%d 只）：%s" % (scope, len(codes), ", ".join(codes)))
            return self._send(200, {"ok": True, "task": t, "count": len(codes), "codes": codes})

        if p == "/api/order":
            side = body.get("side")
            code = str(body.get("code") or "")
            if side not in ("buy", "sell") or not code.isdigit() or len(code) != 6:
                return self._send(400, {"ok": False, "error": "side 必须是 buy/sell，code 必须 6 位"})
            qty = int(body.get("qty") or 0)
            price = float(body.get("price") or 0)
            if qty <= 0 or price <= 0:
                return self._send(400, {"ok": False, "error": "数量/价格必须大于 0"})
            if qty % 100 != 0:
                return self._send(400, {"ok": False, "error": "数量必须是 100 股的整数倍"})
            if side == "buy":
                _cash = float((load_positions() or {}).get("cash") or 0)
                _need = qty * price * 1.0005 + 5
                if _need > _cash:
                    return self._send(400, {
                        "ok": False,
                        "error": "可用资金不足：本单约需 %.2f 元，可用 %.2f 元，最多可买 %d 股" % (
                            _need, _cash, planner.max_buy_qty(price, _cash))})
            # 风控再核一次
            q = feed.quote(code)
            pos = load_positions()
            h = (pos.get("holdings") or {}).get(code)
            holding = None
            if h:
                holding = {"qty": h.get("qty"), "avail": h.get("avail"), "cost": h.get("cost"),
                           "price": q.get("price")}
            sig = {"action": "sell" if side == "sell" else "buy", "confidence": 1.0,
                   "qty_pct": 1.0, "price_zone": {"low": price, "high": price}}
            # 手填价格就是最终价格：只做区间校验，超了就拒绝并说明，绝不擅自改价
            ld, lu = planner.effective_limits(q)
            price = round(float(price), 2)
            if ld and lu and (price < ld or price > lu):
                return self._send(400, {"ok": False,
                    "error": "价格 %.2f 超出今日可报区间 %.2f ~ %.2f" % (price, ld, lu),
                    "limit_low": ld, "limit_up": lu})
            plan, checks = planner.make_plan(sig, q, holding, CONFIG, allow_live=True,
                                            total_assets=(load_positions().get("total_assets") or 0),
                                            cash=(load_positions().get("cash") or 0))
            bad = [c for c in checks if not c[1] and c[0] not in ("处于交易时段",)]
            if bad:
                return self._send(400, {"ok": False, "error": "风控未通过",
                                        "checks": [{"rule": r, "ok": o, "note": n} for r, o, n in checks]})
            t = new_task("fill", {"side": side, "code": code, "qty": qty, "price": price,
                                  "limit_low": ld, "limit_up": lu})
            log("收到委托请求：%s %s %d股 @%.2f（区间 %.2f~%.2f）" % (side, code, qty, price, ld, lu))
            return self._send(200, {"ok": True, "task": t, "final_price": price,
                                    "limit_low": ld, "limit_up": lu})

        if p == "/api/clear_tasks":
            alive = ("queued", "filling", "submitting", "awaiting_confirm")
            with LOCK:
                gone = [tid for tid, t in TASKS.items() if t.get("status") not in alive]
                for tid in gone:
                    TASKS.pop(tid, None)
                kept = [q for q in QUEUE if q in TASKS]
                QUEUE.clear(); QUEUE.extend(kept)
            save_state()
            log("清空执行流历史 %d 条（保留进行中/待确认）" % len(gone))
            return self._send(200, {"ok": True, "removed": len(gone)})

        if p == "/api/clear_logs":
            with LOCK:
                n = len(LOGS)
                LOGS.clear()
            return self._send(200, {"ok": True, "removed": n})

        if p == "/api/review":
            with LOCK:
                busy = [x["id"] for x in TASKS.values()
                        if x.get("kind") == "review" and x.get("status") in ("queued", "running")]
            if busy:
                return self._send(200, {"ok": False, "error": "上一轮复盘还没跑完（%s）" % busy[0]})
            t = new_task("review", {})
            return self._send(200, {"ok": True, "task": t})

        if p == "/api/sync_from_image":
            img = body.get("image") or ""
            if not img:
                return self._send(400, {"ok": False, "error": "没有收到图片数据"})
            PENDING_IMAGE["data"] = img
            t = new_task("sync_image", {"size": len(img)})
            return self._send(200, {"ok": True, "task": t})

        if p == "/api/analyze_single":
            code = str(body.get("code") or "").strip()
            if not (code.isdigit() and len(code) == 6):
                return self._send(400, {"ok": False, "error": "请输入 6 位股票代码"})
            with LOCK:
                busy = [t0["id"] for t0 in TASKS.values()
                        if t0.get("kind") == "analyze_one"
                        and t0.get("status") in ("queued", "running")]
            if busy:
                return self._send(200, {"ok": False, "error": "上一只还在分析（%s），稍等" % busy[0]})
            t = new_task("analyze_one", {"code": code})
            return self._send(200, {"ok": True, "task": t})

        if p == "/api/sync_positions":
            with LOCK:
                busy = [t0["id"] for t0 in TASKS.values()
                        if t0.get("kind") == "sync_pos"
                        and t0.get("status") in ("queued", "running", "filling")]
            if busy:
                return self._send(200, {"ok": False, "error": "同步任务 %s 正在跑" % "、".join(busy)})
            t = new_task("sync_pos", {})
            log("收到同步持仓请求")
            return self._send(200, {"ok": True, "task": t})

        if p == "/api/screen":
            with LOCK:
                busy = [t0["id"] for t0 in TASKS.values()
                        if t0.get("kind") == "screen"
                        and t0.get("status") in ("queued", "filling", "submitting", "running")]
            if busy:
                return self._send(200, {"ok": False,
                                        "error": "选股任务 %s 正在进行中，等它跑完再点（全市场选股一次就够）" % "、".join(busy)})
            t = new_task("screen", {"top": body.get("top") or 10})
            log("收到选股请求（找买点）")
            return self._send(200, {"ok": True, "task": t})

        if p == "/api/cancel_orders":
            mode = body.get("mode") or "all"
            if mode not in ("all", "sell", "buy", "selected"):
                return self._send(400, {"ok": False, "error": "mode 只能是 all/sell/buy/selected"})
            code = body.get("code")
            if code and not (code.isdigit() and len(code) == 6):
                return self._send(400, {"ok": False, "error": "code 必须是 6 位数字"})
            t = new_task("cancel_orders", {"mode": mode, "code": code})
            log("收到撤单请求：%s %s" % (mode, code or ""), "warn")
            return self._send(200, {"ok": True, "task": t})

        if p == "/api/confirm":
            tid = body.get("task_id")
            t = new_task("confirm", {"task_id": tid})
            log("收到确认指令：%s" % tid, "warn")
            return self._send(200, {"ok": True, "task": t})

        if p == "/api/cancel":
            tid = body.get("task_id")
            t = new_task("cancel", {"task_id": tid})
            log("收到取消指令：%s" % tid)
            return self._send(200, {"ok": True, "task": t})

        return self._send(404, {"error": "not found"})


def check_stale_positions():
    """持仓快照不是今天的话，自动排队同步一次。
    positions.json 只在点「同步持仓」时更新，服务开着过夜或用户交易后不同步，
    总资产/可用资金就会一直挂在旧数字上，和券商对不上。

    但可以用 config.auto.sync_positions = false 关掉自动同步：
    截图识别偶尔会把整张表读成 0 行，反而把有用的持仓覆盖成空，风险不小。
    """
    if not ((CONFIG.get("auto") or {}).get("sync_positions", True)):
        return False
    pos = load_positions()
    upd = (pos.get("updated") or "")[:10]
    today = time.strftime("%Y-%m-%d")
    if upd == today:
        return False
    with LOCK:
        pending = [t.get("id") for t in TASKS.values()
                   if t.get("kind") == "sync_pos"
                   and t.get("status") in ("queued", "running")]
    if pending:
        return False
    if not broker.status().get("app"):
        return False
    new_task("sync_pos", {})
    log("持仓快照是 %s 的，已自动排队同步" % (upd or "未知"), "warn")
    return True


def stale_watcher():
    """每 5 分钟检查一次是否跨天，跨天自动同步持仓。"""
    while True:
        time.sleep(300)
        try:
            check_stale_positions()
        except Exception as e:
            log("自动同步检查失败：%s" % e, "warn")


def main():
    port = 8901
    args = sys.argv[1:]
    if "--port" in args:
        port = int(args[args.index("--port") + 1])
    load_state()
    _hist_load()
    threading.Thread(target=worker_loop, daemon=True).start()
    log("工作台启动 http://127.0.0.1:%d" % port)
    if broker.status().get("app"):
        log("已连接交易客户端")
    else:
        log("未检测到交易客户端（xiadan.exe），先在界面操作会失败", "warn")
    # 启动即检查一次，之后每 5 分钟盯跨天
    try:
        check_stale_positions()
    except Exception:
        pass
    threading.Thread(target=stale_watcher, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("已停止")


if __name__ == "__main__":
    main()
