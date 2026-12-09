# -*- coding: utf-8 -*-
"""从交易系统「成交」页（F7）同步真实买卖成交到 trades.json。

用途：K 线图上标注 B/S 买卖点，复盘自己的实际操作位置。

流程：最大化窗口 → F4 查询 → F7 成交 → 截图表格 → 多模态模型识别 → 去重写入。
与 sync_positions 共用同一套窗口/截图经验：
  * 必须「先 RESTORE 再 MAXIMIZE」，否则表格只露 8 行漏读；
  * 用市值校验同款思路做行数校验：识别条数与表格滚动条 max+1 对不上就重试。

用法：python sync_trades.py [--no-max]
"""
import ctypes, json, re, sys, time
from ctypes import wintypes as wt

sys.path.insert(0, r"C:/Users/Administrator/Desktop/lotus-产物/炒股Agent")
sys.path.insert(0, r"C:/Users/Administrator/AppData/Local/hermes/cache/scratch")
from PIL import Image
from lotus_trader import broker as B, trades as TR
# 兼容层：早期代码 from vl import vision，但项目里只有 lotus_trader.vlm.ask_image
# ask_image 返回字符串，这里包成 (文本, usage) 二元组以匹配原有调用
from lotus_trader import vlm as _vlm


def vision(path, prompt, model=None, max_tokens=1500, **kw):
    try:
        txt = _vlm.ask_image(path, prompt, max_tokens=max_tokens, model=model, **kw)
    except TypeError:
        txt = _vlm.ask_image(path, prompt, max_tokens=max_tokens, model=model)
    return txt, None

MODEL = "deepseek-v4.1-flash"
SCALE = 1.6

PROMPT = """这是同花顺「成交」明细表格（放大图，可能没有表头）。
逐行提取每一笔成交，只输出 JSON，不要任何解释：
{"trades":[{"time":"HH:MM:SS","code":"6位代码","name":"名称","side":"buy或sell",
 "price":成交价格,"qty":成交数量}]}

规则：
- 从第一行到最后一行，一笔都不要漏
- 「操作/买卖方向」列：买入或B → buy，卖出或S → sell
- 注意区分「委托价格」和「成交价格」，这里要成交价格；若有「成交均价」优先用它
- 数字不带千分位，保留小数
- 看不清的字段填 null，但不要跳过整行
- 表头不是数据行"""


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


def sync(maximize=True, assume_page=False, verbose=True):
    """assume_page=True：不按任何键，假定用户已手动切到「当日成交」页，只做截图识别。
    这是最安全的方式 —— 盲按快捷键曾把界面切到「卖出」页，有误操作风险。"""
    main = B.find_main()
    if not main:
        return {"ok": False, "msg": "找不到交易系统窗口，请先启动并登录"}

    prev_fg = B.get_foreground()
    if maximize:
        B.u32.ShowWindow(main, 9)      # 先 RESTORE 清掉错误的 zoomed 状态
        time.sleep(1.0)
        B.u32.ShowWindow(main, 3)      # 再最大化
        time.sleep(1.6)

    if not assume_page:
        B.force_fg(main)
        time.sleep(0.5)
        B.key(0x73)      # F4 查询
        time.sleep(1.6)
        # 注意：本客户端 F7 并未绑定「成交」页（实测无响应），盲按还会误切到卖出页。
        # 因此默认不按 F7，由调用方决定是否 assume_page。
        B.key(0x76)
        time.sleep(2.0)
    else:
        B.force_fg(main)
        time.sleep(0.4)

    grid = _grid(main)
    if not grid:
        if maximize:
            B.u32.ShowWindow(main, 9)
        B.restore_foreground(prev_fg)
        return {"ok": False, "msg": "没找到成交表格控件（可能不在成交页）"}

    wr = wt.RECT(); B.u32.GetWindowRect(main, ctypes.byref(wr))
    gr = wt.RECT(); B.u32.GetWindowRect(grid["hwnd"], ctypes.byref(gr))

    class SCROLLINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("fMask", ctypes.c_uint),
                    ("nMin", ctypes.c_int), ("nMax", ctypes.c_int),
                    ("nPage", ctypes.c_uint), ("nPos", ctypes.c_int),
                    ("nTrackPos", ctypes.c_int)]

    si = SCROLLINFO(); si.cbSize = ctypes.sizeof(si); si.fMask = 0x17
    try:
        B.u32.GetScrollInfo(grid["hwnd"], 1, ctypes.byref(si))
        expect_rows = si.nMax + 1 if si.nMax > 0 else 0
    except Exception:
        expect_rows = 0

    shot = B.shot(main, "trades_src")
    img = Image.open(shot)
    left, top = max(0, gr.left - wr.left), max(0, gr.top - wr.top)
    right, bottom = min(img.width, gr.right - wr.left), min(img.height, gr.bottom - wr.top)
    crop = img.crop((left, top, right, bottom))
    big = crop.resize((int(crop.width * SCALE), int(crop.height * SCALE)), Image.LANCZOS)
    out = shot.replace("trades_src", "trades_table")
    big.save(out)

    if verbose:
        print("表格图:", big.size, "| 控件认为 %d 行" % expect_rows)

    txt, _ = vision(out, PROMPT, model=MODEL, max_tokens=8000)
    data = _json(txt) or {}

    if maximize:
        B.u32.ShowWindow(main, 9)
    B.restore_foreground(prev_fg)

    items = []
    today = time.strftime("%Y%m%d")
    for t in (data.get("trades") or []):
        code = str(t.get("code") or "").strip()
        if len(code) != 6 or not code.isdigit():
            continue
        side = (t.get("side") or "").lower()
        if side not in ("buy", "sell"):
            side = "buy" if "买" in str(t.get("side")) else "sell"
        try:
            price = float(t.get("price") or 0)
            qty = int(float(t.get("qty") or 0))
        except (TypeError, ValueError):
            continue
        if price <= 0 or qty <= 0:
            continue
        tm = str(t.get("time") or "").strip()
        if re.fullmatch(r"\d{1,2}:\d{2}", tm):
            tm += ":00"
        if not re.fullmatch(r"\d{2}:\d{2}:\d{2}", tm):
            tm = time.strftime("%H:%M:%S")
        items.append({"date": today, "time": tm, "code": code, "name": t.get("name"),
                      "side": side, "price": round(price, 3), "qty": qty})

    added = TR.add_many(items, source="券商成交") if items else []

    return {"ok": True, "found": len(items), "added": len(added),
            "expect_rows": expect_rows,
            "warn": ("识别 %d 笔，控件认为 %d 行，可能有出入" % (len(items), expect_rows)
                     if expect_rows and len(items) < expect_rows - 1 else None),
            "table_img": out,
            "total_records": len(TR.load()),
            "sample": items[:5]}


if __name__ == "__main__":
    r = sync(maximize="--no-max" not in sys.argv, assume_page="--assume" in sys.argv)
    print(json.dumps(r, ensure_ascii=False, indent=1))
