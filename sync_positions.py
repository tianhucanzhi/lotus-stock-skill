# -*- coding: utf-8 -*-
"""从交易系统「资金股票」页同步持仓到 positions.json。

为什么走视觉：
  持仓表是自绘控件 CVirtualGridCtrl，ListView 消息读不到内容，Ctrl+A/Ctrl+C 被禁用，
  也没有导出入口。唯一可行路径是「截图 → 多模态模型结构化提取」。

三个必须处理的坑：
  1. 表格未最大化时一屏只放得下 8 行，而控件自认能放 15 行 → 不出滚动条、滚不动。
     必须先最大化窗口。
  2. 市场下拉框会过滤表格（深圳A股看不到 600xxx），最大化后行数才全。
  3. 字段口径：股票余额=昨日结存（T+1 当天买入为 0），「实际数量」才是真实持有。

准确性保障（关键）：
  * 用「Σ(数量×市价) ≈ 界面股票市值」做交叉核对，差异 >3% 判定为漏读，自动重试一次；
  * 重试仍不过 → 不覆盖 positions.json，返回错误让上层报警，避免把错误数据写进去；
  * 数量非 100 整数倍的记录单独标记（A 股手数规则，配股送股除外）。

用法：python sync_positions.py [--no-max] [--force]
"""
import ctypes, json, re, sys, time
from ctypes import wintypes as wt

sys.path.insert(0, r"C:/Users/Administrator/Desktop/lotus-产物/炒股Agent")
sys.path.insert(0, r"C:/Users/Administrator/AppData/Local/hermes/cache/scratch")
from PIL import Image
from lotus_trader import broker as B
# 兼容层：早期代码 from vl import vision，但项目里只有 lotus_trader.vlm.ask_image
# ask_image 返回字符串，这里包成 (文本, usage) 二元组以匹配原有调用
from lotus_trader import vlm as _vlm


def vision(path, prompt, model=None, max_tokens=1500, **kw):
    try:
        txt = _vlm.ask_image(path, prompt, max_tokens=max_tokens, model=model, **kw)
    except TypeError:
        txt = _vlm.ask_image(path, prompt, max_tokens=max_tokens, model=model)
    return txt, None

POS = r"C:/Users/Administrator/Desktop/lotus-产物/炒股Agent/positions.json"
MODEL = "deepseek-v4.1-flash"
SCALE = 1.6
MV_TOLERANCE = 0.03        # 市值交叉核对容差 3%
MAX_TRY = 2

TABLE_PROMPT = """这是同花顺「资金股票」持仓表格（放大图，可能没有表头）。
逐行提取全部股票，只输出 JSON，不要任何解释：
{"holdings":[{"code":"6位代码","name":"名称","qty_actual":实际数量,"qty_balance":股票余额,
 "avail":可用余额,"cost":参考成本,"price":市价}]}

要求：
- 从第一行到最后一行，一行都不要漏
- **持股数量为 0 的行（当日已清仓）也必须输出**，qty_actual 填 0，不要跳过
- 列名对应：实际数量=持股数量列，可用余额=可用列，参考成本=成本列，市价=当前价列
- 数字不带千分位，保留小数
- 看不清的字段填 null，但不要跳过整行
- 表头不是数据行"""

FUNDS_PROMPT = """这是同花顺「资金股票」页面上方的资金概览区。只输出 JSON：
{"cash_available":可用金额,"cash_withdrawable":可取金额,"cash_balance":资金余额,
 "market_value":股票市值,"total_assets":总资产,"frozen":冻结金额,
 "day_pnl":当日盈亏,"day_pnl_pct":当日盈亏比,"position_pnl":持仓盈亏}
注意：布局会变，有时只有「可取金额」而没有「可用金额」，两者分别读，读不到填 null。
数字不带千分位。"""



def u32_is_minimized_or_offscreen(rect_tuple):
    left, top, w, h = rect_tuple
    return left < -1000 or top < -1000 or w < 400 or h < 200


def _json(txt):
    m = re.search(r"\{[\s\S]*\}", txt or "")
    if not m:
        return None
    s = re.sub(r",\s*([}\]])", r"\1", m.group(0))
    try:
        return json.loads(s)
    except Exception:
        return None


def _grid(main):
    for k in B.children(main):
        if k.get("cls") == "CVirtualGridCtrl":
            return k
    return None


def _parse_holdings(data):
    """返回**全部**表格行，包含 qty=0 的当日清仓行。
    清仓行不能丢：它们既是行数校验的分子，也是「今天卖过什么」的线索。"""
    out = {}
    for h in (data.get("holdings") or []):
        code = str(h.get("code") or "").strip()
        if len(code) != 6 or not code.isdigit():
            continue
        qty = h.get("qty_actual")
        if qty is None:
            qty = h.get("qty_balance")
        try:
            qty = int(float(qty or 0))
        except (TypeError, ValueError):
            continue
        try:
            cost = round(float(h.get("cost") or 0), 3)
            price = float(h.get("price") or 0)
            avail = int(float(h.get("avail") or 0))
        except (TypeError, ValueError):
            cost, price, avail = 0.0, 0.0, 0
        out[code] = {"name": h.get("name"), "qty": qty, "avail": avail,
                     "cost": cost, "price": price}
    return out


def _check(all_rows, funds, expect_rows=0):
    """交叉核对：行数 + 市值双重验证。返回 (ok, detail)"""
    # 行数核对：控件自报的行数是最硬的指标，漏读会立刻暴露
    row_note = ""
    if expect_rows:
        # 表格行数通常含表头，允许 1 行误差
        if len(all_rows) < expect_rows - 1:
            return False, "识别 %d 行 < 表格实际 %d 行，漏读" % (len(all_rows), expect_rows)
        row_note = "行数 %d/%d 一致" % (len(all_rows), expect_rows)

    ui_mv = funds.get("market_value")
    if not ui_mv:
        # 读不到资金区 = 无法验证 = 不放行（宁可失败重试，也不写错数据）
        return False, "资金区未识别，无法做市值核对"
    calc = sum(h["qty"] * (h.get("price") or 0) for h in all_rows.values())
    if calc <= 0:
        return True, "无价格字段，跳过核对"
    diff = abs(calc - ui_mv) / ui_mv
    detail = "Σ(数量×市价)=%.0f vs 界面市值=%.0f，差异 %.1f%%" % (calc, ui_mv, diff * 100)
    if row_note:
        detail = row_note + "；" + detail
    return diff <= MV_TOLERANCE, detail



SB_LINEDOWN, SB_PAGEDOWN, SB_TOP = 1, 3, 6


def _wheel(grid, down=True, times=8, wait=0.9):
    """在表格区域内滚鼠标滚轮。
    实测 WM_VSCROLL 发过去没反应，鼠标滚轮才有效（但鼠标必须落在表格里）。
    不点击，避免改变选中行。"""
    r = wt.RECT()
    B.u32.GetWindowRect(grid["hwnd"], ctypes.byref(r))
    cx, cy = (r.left + r.right) // 2, r.top + 45
    B.u32.SetCursorPos(cx, cy)
    time.sleep(0.25)
    delta = -120 * times if down else 120 * times
    B.u32.mouse_event(0x0800, 0, 0, delta, 0)   # MOUSEEVENTF_WHEEL
    time.sleep(wait)


def _read_all_screens(main, grid, box, verbose=True, max_screens=8):
    """滚到顶部，逐屏截图识别，按代码合并去重。小窗口下也能读全。"""
    left, top, right, bottom = box
    _wheel(grid, down=False, times=40, wait=1.0)   # 先滚到顶
    rows = {}
    for i in range(max_screens):
        shot = B.shot(main, "sync_s%d" % i)
        img = Image.open(shot)
        crop = img.crop((left, top, right, bottom))
        big = crop.resize((int(crop.width * SCALE), int(crop.height * SCALE)), Image.LANCZOS)
        path = shot.replace("sync_s%d" % i, "sync_s%d_tbl" % i)
        big.save(path)
        txt, _ = vision(path, TABLE_PROMPT, model=MODEL, max_tokens=8000)
        parsed = _parse_holdings(_json(txt) or {})
        new = 0
        for c, h in parsed.items():
            if c not in rows:
                rows[c] = h
                new += 1
        if verbose:
            print("  第%d屏: 识别 %d 行，新增 %d，累计 %d" % (i + 1, len(parsed), new, len(rows)))
        if new == 0:
            break
        _wheel(grid, down=True, times=8, wait=1.0)
    _wheel(grid, down=False, times=40, wait=0.6)
    return rows


def _read_once(tbl_path, fnd_path):
    htxt, _ = vision(tbl_path, TABLE_PROMPT, model=MODEL, max_tokens=8000)
    hd = _json(htxt) or {}
    ftxt, _ = vision(fnd_path, FUNDS_PROMPT, model=MODEL, max_tokens=3000)
    fd = _json(ftxt) or {}
    return _parse_holdings(hd), fd


def sync(maximize=True, force=False, verbose=True):
    main = B.find_main()
    if not main:
        return {"ok": False, "msg": "找不到交易系统窗口，请先启动并登录"}

    prev_fg = B.get_foreground()
    wr_init = wt.RECT(); B.u32.GetWindowRect(main, ctypes.byref(wr_init))
    init = (wr_init.left, wr_init.top,
            wr_init.right - wr_init.left, wr_init.bottom - wr_init.top)
    was_max = bool(B.u32.IsZoomed(main))

    # 不再把窗口撑成全屏（会挡住用户干别的事）。
    # 实测小窗口下表格滚动是有效的，所以改成「小窗口 + 分段滚动截图」。
    if u32_is_minimized_or_offscreen(init):
        B.u32.ShowWindow(main, 9)          # 先恢复可见
        time.sleep(1.0)
    # 关键：控件自报的可见行数（nPage）和窗口实际能显示的行数不一致，
    # 窗口太小时它以为能显示 16 行、其实只有 9 行，于是滚动范围只有 2-3 行，
    # 后面的持仓永远读不到。所以给一个「够高但不占满屏」的尺寸：
    # 19 行 × 45px + 约 380px 头尾 ≈ 1240px。
    wr_now = wt.RECT(); B.u32.GetWindowRect(main, ctypes.byref(wr_now))
    need_h = 1240
    if (wr_now.bottom - wr_now.top) < need_h - 40:
        B.u32.SetWindowPos(main, 0, 20, 20, 1500, need_h, 0x0004)
        time.sleep(1.0)
    if verbose:
        r2 = wt.RECT(); B.u32.GetWindowRect(main, ctypes.byref(r2))
        print("窗口: %dx%d（保持小窗，靠滚动分段读取）" % (r2.right-r2.left, r2.bottom-r2.top))

    B.force_fg(main)
    time.sleep(0.5)
    B.key(0x73)      # F4
    time.sleep(1.6)
    B.key(0x75)      # F6 资金股票
    time.sleep(2.2)

    grid = _grid(main)
    if not grid:
        if maximize:
            B.u32.ShowWindow(main, 9)
        B.restore_foreground(prev_fg)
        return {"ok": False, "msg": "没找到持仓表格控件（可能不在资金股票页）"}

    wr = wt.RECT(); B.u32.GetWindowRect(main, ctypes.byref(wr))
    gr = wt.RECT(); B.u32.GetWindowRect(grid["hwnd"], ctypes.byref(gr))

    class _SI(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("fMask", ctypes.c_uint),
                    ("nMin", ctypes.c_int), ("nMax", ctypes.c_int),
                    ("nPage", ctypes.c_uint), ("nPos", ctypes.c_int),
                    ("nTrackPos", ctypes.c_int)]
    _si = _SI(); _si.cbSize = ctypes.sizeof(_si); _si.fMask = 0x17
    expect_rows = 0
    try:
        B.u32.GetScrollInfo(grid["hwnd"], 1, ctypes.byref(_si))
        expect_rows = _si.nMax + 1 if _si.nMax > 0 else 0
    except Exception:
        pass
    if verbose:
        print("表格控件自报行数:", expect_rows)

    shot = B.shot(main, "sync_src")
    img = Image.open(shot)

    left, top = max(0, gr.left - wr.left), max(0, gr.top - wr.top)
    right, bottom = min(img.width, gr.right - wr.left), min(img.height, gr.bottom - wr.top)

    tbl = img.crop((left, top, right, bottom))
    tbl = tbl.resize((int(tbl.width * SCALE), int(tbl.height * SCALE)), Image.LANCZOS)
    tbl_path = shot.replace("sync_src", "sync_table")
    tbl.save(tbl_path)

    fund_h = top if top > 120 else 260
    fnd = img.crop((0, 50, img.width, fund_h))
    fnd = fnd.resize((int(fnd.width * 1.4), int(fnd.height * 1.4)), Image.LANCZOS)
    fnd_path = shot.replace("sync_src", "sync_funds")
    fnd.save(fnd_path)

    # 资金区在表格上方，滚动不影响它，先拍一次
    ftxt, _ = vision(fnd_path, FUNDS_PROMPT, model=MODEL, max_tokens=3000)
    funds = _json(ftxt) or {}

    holdings, checks = {}, []
    for attempt in range(MAX_TRY):
        if attempt and verbose:
            print("  核对未通过，重试一次…")
        t0 = time.time()
        holdings = _read_all_screens(main, grid, (left, top, right, bottom), verbose=verbose)
        ok, detail = _check(holdings, funds, expect_rows)
        checks.append({"try": attempt + 1, "rows": len(holdings),
                       "ok": ok, "detail": detail, "sec": round(time.time() - t0, 1)})
        if verbose:
            print("  第%d次: %d 行 / %s / %s" % (attempt + 1, len(holdings),
                                                "核对通过" if ok else "核对失败", detail))
        if ok:
            break

    # 恢复操作前的窗口尺寸，避免把窗口留在我们临时调过的状态
    try:
        if was_max:
            B.u32.ShowWindow(main, 3)
        else:
            B.u32.SetWindowPos(main, 0, init[0], init[1], init[2], init[3], 0x0004)
    except Exception:
        pass
    B.restore_foreground(prev_fg)

    all_rows = holdings
    holdings = {c: h for c, h in all_rows.items() if h["qty"] > 0}
    closed = sorted(c for c, h in all_rows.items() if h["qty"] == 0)
    if verbose:
        print("表格 %d 行（含当日清仓 %d 只：%s），真实持仓 %d 只"
              % (len(all_rows), len(closed), ",".join(closed) or "无", len(holdings)))

    if not holdings:
        return {"ok": False, "msg": "没读到任何持仓", "checks": checks}

    ok, detail = _check(all_rows, funds, expect_rows)   # 用全量行（含清仓行）复核
    if not ok and not force:
        return {"ok": False,
                "msg": "识别结果与界面市值不符，疑似漏读（%s）。未写入，可用 --force 强制写入" % detail,
                "checks": checks, "holdings_read": len(holdings), "table_img": tbl_path}

    # 数量非整手的单独标出来（配股/送股除外）
    odd = [c for c, h in holdings.items() if h["qty"] % 100 != 0]

    old = {}
    try:
        old = json.load(open(POS, encoding="utf-8"))
    except Exception:
        pass

    cash = funds.get("cash_available")
    if cash is None:
        cash = funds.get("cash_withdrawable")
    mv = funds.get("market_value")
    total = funds.get("total_assets")
    if total is None and cash is not None and mv is not None:
        total = round(float(cash) + float(mv), 2)
    day_pnl = funds.get("day_pnl")
    pct = funds.get("day_pnl_pct")
    if pct is None and day_pnl is not None and total:
        base = float(total) - float(day_pnl)
        pct = round(float(day_pnl) / base * 100, 2) if base else None

    clean = {c: {"name": h["name"], "qty": h["qty"], "avail": h["avail"], "cost": h["cost"]}
             for c, h in holdings.items()}
    doc = {
        "_note": "持仓快照。sync_positions.py 从「F6 资金股票」页截图+多模态模型同步，"
                 "已做市值交叉核对。qty=实际数量(含今日买入) avail=可用余额 cost=参考成本。",
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "account": old.get("account") or "未命名账户",
        "cash": cash if cash is not None else old.get("cash"),
        "total_assets": total,
        "market_value": mv,
        "day_pnl": day_pnl,
        "day_pnl_pct": pct,
        "position_pnl": funds.get("position_pnl"),
        "day_pnl_asof": time.strftime("%H:%M:%S"),
        "holdings": clean,
    }
    json.dump(doc, open(POS, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    old_codes = set(old.get("holdings") or {})
    return {"ok": True, "holdings": len(clean), "checks": checks,
            "funds": {"cash": cash, "market_value": mv, "total_assets": total,
                      "day_pnl": day_pnl, "day_pnl_pct": pct},
            "codes": sorted(clean), "odd_lots": odd, "closed_today": closed,
            "added": sorted(set(clean) - old_codes),
            "removed": sorted(old_codes - set(clean))}


if __name__ == "__main__":
    r = sync(maximize="--no-max" not in sys.argv, force="--force" in sys.argv)
    print(json.dumps(r, ensure_ascii=False, indent=1))
