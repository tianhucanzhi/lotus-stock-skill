# -*- coding: utf-8 -*-
"""交易桥接层：直接驱动「网上股票交易系统5.0」，支持买入/卖出/确认/取消。

关键事实（全部实测得出，改动前先读）：
  1. 输入框是自绘控件，WM_SETTEXT 无效 → 只能 SetForegroundWindow + keybd_event。
  2. 小数点必须用 VK_DECIMAL(0x6E)，VK_OEM_PERIOD 会被吞（4.13→413）。
  3. 买卖两页共用同一套 ctrlId，靠 IsWindowVisible 区分当前页：
     当前页的 1006/1007 按钮 vis=1，隐藏页 vis=0。
  4. 点「买入/卖出」后弹【独立顶层】#32770 确认框，PrintWindow 主窗口截不到，
     且是模态会吃掉后续输入 —— 任何后续操作前都必须先处理它。
  5. 确认框：左按钮 cid=6「是」，右按钮 cid=7「否」；结果框确定 cid=1。
"""
import ctypes, ctypes.wintypes as wt
import os, subprocess, time

u32 = ctypes.WinDLL("user32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi = ctypes.WinDLL("gdi32", use_last_error=True)

for name, at, rt in [
    ("EnumWindows", [ctypes.c_void_p, wt.LPARAM], wt.BOOL),
    ("EnumChildWindows", [wt.HWND, ctypes.c_void_p, wt.LPARAM], wt.BOOL),
    ("GetClassNameW", [wt.HWND, wt.LPWSTR, ctypes.c_int], ctypes.c_int),
    ("GetWindowTextW", [wt.HWND, wt.LPWSTR, ctypes.c_int], ctypes.c_int),
    ("GetWindowTextLengthW", [wt.HWND], ctypes.c_int),
    ("GetWindowRect", [wt.HWND, ctypes.POINTER(wt.RECT)], wt.BOOL),
    ("GetWindowThreadProcessId", [wt.HWND, ctypes.POINTER(wt.DWORD)], wt.DWORD),
    ("GetDlgCtrlID", [wt.HWND], ctypes.c_int),
    ("IsWindowVisible", [wt.HWND], wt.BOOL),
    ("IsWindow", [wt.HWND], wt.BOOL),
    ("SetForegroundWindow", [wt.HWND], wt.BOOL),
    ("SetCursorPos", [ctypes.c_int, ctypes.c_int], wt.BOOL),
    ("GetCursorPos", [ctypes.POINTER(wt.POINT)], wt.BOOL),
    ("PrintWindow", [wt.HWND, wt.HDC, wt.UINT], wt.BOOL),
    ("GetWindowDC", [wt.HWND], wt.HDC),
    ("ReleaseDC", [wt.HWND, wt.HDC], ctypes.c_int),
    ("GetParent", [wt.HWND], wt.HWND),
]:
    f = getattr(u32, name); f.argtypes = at; f.restype = rt

u32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, ctypes.c_void_p]
u32.PostMessageW.restype = wt.BOOL
u32.keybd_event.argtypes = [wt.BYTE, wt.BYTE, wt.DWORD, ctypes.c_void_p]
u32.mouse_event.argtypes = [wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.c_void_p]
u32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
k32.GetCurrentThreadId.restype = wt.DWORD
gdi.CreateCompatibleDC.argtypes = [wt.HDC]; gdi.CreateCompatibleDC.restype = wt.HDC
gdi.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]; gdi.CreateCompatibleBitmap.restype = wt.HBITMAP
gdi.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]; gdi.SelectObject.restype = wt.HGDIOBJ
gdi.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT]
gdi.DeleteObject.argtypes = [wt.HGDIOBJ]; gdi.DeleteDC.argtypes = [wt.HDC]

CB = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
SHOT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "shots")
os.makedirs(SHOT_DIR, exist_ok=True)


class BIH(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]


class BI(ctypes.Structure):
    _fields_ = [("bmiHeader", BIH), ("bmiColors", wt.DWORD * 3)]


# ---------- 基础 ----------

def text_of(h):
    n = u32.GetWindowTextLengthW(h)
    if n <= 0:
        return ""
    b = ctypes.create_unicode_buffer(n + 1)
    u32.GetWindowTextW(h, b, n + 1)
    return b.value


def _win_rect(h):
    r = wt.RECT()
    u32.GetWindowRect(h, ctypes.byref(r))
    return r.left, r.top, r.right - r.left, r.bottom - r.top


def _looks_offscreen(h):
    """判断窗口是否被「最小化到托盘」：MFC 常见做法是移到 -21333 并把尺寸缩到很小"""
    x, y, w, hh = _win_rect(h)
    return x < -1000 or y < -1000 or w < 400 or hh < 200


def restore_window(h):
    """把被藏起来的交易系统窗口强行归位到屏幕内、正常尺寸。"""
    u32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    u32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    try:
        u32.ShowWindow(h, 9)          # SW_RESTORE
        time.sleep(0.3)
        u32.ShowWindow(h, 5)          # SW_SHOW
        time.sleep(0.3)
        u32.SetWindowPos(h, None, 152, 152, 1118, 637, 0x0040)  # SWP_SHOWWINDOW
        time.sleep(0.6)
    except Exception:
        return False
    return not _looks_offscreen(h)


def find_main(auto_restore=True):
    """找交易系统主窗口。
    坑1：窗口类名里的十六进制段每次启动都变（Afx:00FF0000 → Afx:00770000）。
    坑2：窗口可能被最小化到托盘 —— 移到屏幕外 (-21333,-21333) 且缩成 158x26，
         此时 IsWindowVisible 仍为 True，靠尺寸/位置才能识别，必须强行归位，
         否则后续所有坐标点击都会落到别处。"""
    cands = []
    def cb(h, lp):
        c = ctypes.create_unicode_buffer(64); u32.GetClassNameW(h, c, 64)
        if not c.value.startswith("Afx:"):
            return True
        t = text_of(h)
        if "交易系统" not in t and "网上股票交易" not in t:
            return True
        cands.append(h)
        return True
    u32.EnumWindows(CB(cb), 0)
    if not cands:
        return 0
    # 先用已经正常的
    for h in cands:
        if u32.IsWindowVisible(h) and not _looks_offscreen(h):
            return h
    if auto_restore:
        for h in cands:
            if restore_window(h):
                return h
    # 不还原时（状态轮询用）：把最小化/托盘态原样返回，让调用方知道「进程还在，只是最小化了」
    return cands[0] if cands else 0


def pid_of(h):
    p = wt.DWORD(); u32.GetWindowThreadProcessId(h, ctypes.byref(p)); return p.value


def children(hwnd, only_visible=True):
    out = []
    def cb(h, lp):
        if only_visible and not u32.IsWindowVisible(h):
            return True
        c = ctypes.create_unicode_buffer(64); u32.GetClassNameW(h, c, 64)
        r = wt.RECT(); u32.GetWindowRect(h, ctypes.byref(r))
        out.append({"hwnd": h, "cid": u32.GetDlgCtrlID(h), "cls": c.value,
                    "x": r.left, "y": r.top, "w": r.right - r.left, "h": r.bottom - r.top})
        return True
    u32.EnumChildWindows(hwnd, CB(cb), 0)
    return out


def by_cid(kids, cid, cls=None):
    for k in kids:
        if k["cid"] == cid and (cls is None or k["cls"] == cls):
            return k
    return None


def dialogs(pid, min_w=250, min_h=100):
    out = []
    def cb(h, lp):
        p = wt.DWORD(); u32.GetWindowThreadProcessId(h, ctypes.byref(p))
        if p.value != pid or not u32.IsWindowVisible(h):
            return True
        c = ctypes.create_unicode_buffer(64); u32.GetClassNameW(h, c, 64)
        r = wt.RECT(); u32.GetWindowRect(h, ctypes.byref(r))
        if c.value == "#32770" and (r.right - r.left) >= min_w and (r.bottom - r.top) >= min_h:
            out.append({"hwnd": h, "w": r.right - r.left, "h": r.bottom - r.top})
        return True
    u32.EnumWindows(CB(cb), 0)
    return out


def shot(hwnd, tag):
    r = wt.RECT(); u32.GetWindowRect(hwnd, ctypes.byref(r))
    w, h = r.right - r.left, r.bottom - r.top
    if w <= 0 or h <= 0:
        return None
    hdc = u32.GetWindowDC(hwnd)
    mdc = gdi.CreateCompatibleDC(hdc)
    bmp = gdi.CreateCompatibleBitmap(hdc, w, h)
    gdi.SelectObject(mdc, bmp)
    u32.PrintWindow(hwnd, mdc, 2)
    bi = BI()
    bi.bmiHeader.biSize = ctypes.sizeof(BIH)
    bi.bmiHeader.biWidth = w
    bi.bmiHeader.biHeight = -h
    bi.bmiHeader.biPlanes = 1
    bi.bmiHeader.biBitCount = 24
    stride = ((w * 3 + 3) // 4) * 4
    buf = ctypes.create_string_buffer(stride * h)
    gdi.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bi), 0)
    bmpf = os.path.join(SHOT_DIR, tag + ".bmp")
    with open(bmpf, "wb") as f:
        import struct
        f.write(b"BM" + struct.pack("<IHHI", 54 + stride * h, 0, 0, 54))
        f.write(struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 24, 0, stride * h, 2835, 2835, 0, 0))
        f.write(buf.raw)
    gdi.DeleteObject(bmp); gdi.DeleteDC(mdc); u32.ReleaseDC(hwnd, hdc)
    png = os.path.join(SHOT_DIR, "%s_%s.png" % (tag, time.strftime("%H%M%S")))
    try:
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", bmpf, png], check=True,
                       capture_output=True)
        os.remove(bmpf)
        return png
    except Exception:
        return bmpf


def force_fg(hwnd):
    fg = u32.GetForegroundWindow()
    t_fg = u32.GetWindowThreadProcessId(fg, None)
    t_me = k32.GetCurrentThreadId()
    u32.AttachThreadInput(t_me, t_fg, True)
    try:
        u32.SetForegroundWindow(hwnd)
    finally:
        u32.AttachThreadInput(t_me, t_fg, False)


def key(vk, shift=False):
    if shift:
        u32.keybd_event(0x10, 0, 0, None); time.sleep(0.04)
    u32.keybd_event(vk, 0, 0, None); time.sleep(0.06)
    u32.keybd_event(vk, 0, 2, None)
    if shift:
        time.sleep(0.04); u32.keybd_event(0x10, 0, 2, None)
    time.sleep(0.07)


def type_text(s):
    for ch in s:
        key(0x6E if ch == "." else ord(ch))


def click_xy(x, y):
    old = wt.POINT(); u32.GetCursorPos(ctypes.byref(old))
    u32.SetCursorPos(x, y); time.sleep(0.3)
    u32.mouse_event(0x0002, 0, 0, 0, None); time.sleep(0.06)
    u32.mouse_event(0x0004, 0, 0, 0, None); time.sleep(0.45)
    u32.SetCursorPos(old.x, old.y)



def get_foreground():
    return u32.GetForegroundWindow()


def can_operate():
    """能否真正操作界面。
    远程桌面断开/锁屏时没有可交互输入桌面，keybd_event 会打空。
    返回 (ok: bool, reason: str)"""
    try:
        u32.OpenInputDesktop.restype = wt.HANDLE
        u32.OpenInputDesktop.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        h = u32.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
        if not h:
            return False, "当前锁屏或远程会话已断开，界面无法操作"
        u32.CloseDesktop.argtypes = [wt.HANDLE]
        u32.CloseDesktop(h)
    except Exception:
        pass
    return True, "ok"


def restore_foreground(hwnd):
    """把焦点还给用户原来的窗口（try/except 兜底，失败就算了）"""
    if not hwnd or not u32.IsWindow(hwnd):
        return False
    try:
        u32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        if u32.IsIconic(hwnd):
            u32.ShowWindow(hwnd, 9)
        force_fg(hwnd)
        return u32.GetForegroundWindow() == hwnd
    except Exception:
        return False


def ensure_ready(main, tries=4):
    """确保交易系统可见、未最小化、在前台。
    坑：Windows 有前台锁定（ForegroundLockTimeout），单纯 SetForegroundWindow 常常
    静默失败 —— 尤其在用户正在别的窗口打字时。可靠做法：
      1) 先模拟一次 ALT 键（系统认为"有用户输入"，解锁前台切换）；
      2) 再 ShowWindow(SW_RESTORE) + SetForegroundWindow；
      3) 还不行就用 SetWindowPos 短暂置顶再取消置顶；
      4) 多次重试。
    最小化时必须先还原 —— 否则后面用屏幕坐标点导航树会点到别的程序上。"""
    u32.IsIconic.argtypes = [wt.HWND]; u32.IsIconic.restype = wt.BOOL
    u32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    u32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    for i in range(tries):
        try:
            if u32.IsIconic(main):
                u32.ShowWindow(main, 9)      # SW_RESTORE
                time.sleep(0.7)
            # 解除前台锁：模拟一次 ALT
            u32.keybd_event(0x12, 0, 0, None)
            time.sleep(0.05)
            u32.keybd_event(0x12, 0, 2, None)
            time.sleep(0.12)
            force_fg(main)
            time.sleep(0.45)
            if get_foreground() == main:
                return True
            # 兜底：短暂 TOPMOST
            u32.SetWindowPos(main, wt.HWND(-1), 0, 0, 0, 0, 0x0001 | 0x0002)
            time.sleep(0.25)
            u32.SetWindowPos(main, wt.HWND(-2), 0, 0, 0, 0, 0x0001 | 0x0002)
            force_fg(main)
            time.sleep(0.45)
            if get_foreground() == main:
                return True
        except Exception:
            pass
        time.sleep(0.4 * (i + 1))
    return get_foreground() == main


# ---------- 高层动作 ----------

def clear_pending(pid):
    """关掉所有残留弹窗（取消优先）。返回关掉了几个。"""
    n = 0
    for d in dialogs(pid):
        kids = children(d["hwnd"], only_visible=False)
        for cid in (7, 2, 1):
            b = by_cid(kids, cid, "Button")
            if b:
                u32.PostMessageW(b["hwnd"], 0x00F5, 0, None)
                n += 1
                time.sleep(1.0)
                break
        time.sleep(0.4)
    return n



def _first_by_cids(kids, cids, cls):
    """控件 ID 跨版本兼容：老版与 Plus 版的 ID 不同，按候选列表依次尝试。"""
    for cid in cids:
        k = by_cid(kids, cid, cls)
        if k:
            return k
    return None

def page_side(main, shot_name="page_check"):
    """用视觉判断当前是买入页还是卖出页。
    必须做这一步：买入/卖出页的按钮控件 ID 完全相同，光看控件存在性无法区分，
    一旦切错页又照着"买入"去填单，点下去就是真实的卖出。返回 'buy'/'sell'/None。"""
    try:
        from . import vlm
        p = shot(main, shot_name)
        if not p:
            return None
        txt = vlm.ask_image(p, "这张交易截图，中间表单的标题是「买入股票」还是「卖出股票」？"
                               "只回答两个字：买入 或 卖出。", max_tokens=800) or ""
        if "买入" in txt and "卖出" not in txt:
            return "buy"
        if "卖出" in txt and "买入" not in txt:
            return "sell"
        return "buy" if txt.strip().startswith("买入") else ("sell" if "卖出" in txt else None)
    except Exception:
        return None



# ---------------- 纯后台操作（不动鼠标、不抢焦点） ----------------
WM_CHAR, WM_KEYDOWN, WM_KEYUP = 0x0102, 0x0100, 0x0101
VK_F1, VK_F2 = 0x70, 0x71
EDIT_CODE, EDIT_PRICE, EDIT_QTY = 1032, 1033, 1034


def _edit_by_cid(kids, cid):
    for k in kids:
        if k.get("cls") == "Edit" and k.get("cid") == cid:
            return k
    return None


def _fill_edit_bg(hwnd, text, clear=12):
    """给输入框直接发 WM_CHAR —— 不需要窗口在前台，也不碰鼠标。"""
    if not hwnd:
        return False
    for _ in range(clear):
        u32.SendMessageW(hwnd, WM_CHAR, 0x08, 0)      # 退格清空
    time.sleep(0.15)
    for ch in str(text):
        u32.SendMessageW(hwnd, WM_CHAR, ord(ch), 0)
        time.sleep(0.05)
    return True


def _post_key(hwnd, vk):
    """后台按键（PostMessage 到窗口，不抢前台）。实测 F1/F2 在后台可切页。"""
    u32.PostMessageW(hwnd, WM_KEYDOWN, vk, 0)
    time.sleep(0.08)
    u32.PostMessageW(hwnd, WM_KEYUP, vk, 0)


def switch_page(main, side, prev_fg=None):
    """side: 'buy' | 'sell'。切页后**必须**确认页面身份，切错就报错。"""
    ensure_ready(main)
    want = 0x70 if side == "buy" else 0x71

    for attempt in range(3):
        # 先确保真的在前台 —— 不在前台时键盘全打空（实测前台是别的窗口，F1 完全无效）
        force_fg(main)
        time.sleep(0.4)
        if u32.GetForegroundWindow() != main:
            u32.ShowWindow(main, 9)
            time.sleep(0.4)
            force_fg(main)
            time.sleep(0.4)
        in_front = (u32.GetForegroundWindow() == main)

        # 不再点击左侧菜单！
        # 原代码为了「把焦点放进交易系统」会点一下菜单树，但 children() 给的是相对
        # 父控件的坐标，被当成屏幕坐标用，实际落在了「条件单 → 涨跌幅条件」上，
        # 界面会跳到条件单页面。纯粹为了拿焦点的话，用键盘/前台就够了。
        if in_front:
            key(want)
        else:
            # 前台拿不到时，才退而点击窗口标题栏空白处（安全位置，不触发任何功能）
            wr = wt.RECT()
            u32.GetWindowRect(main, ctypes.byref(wr))
            click_xy((wr.left + wr.right) // 2, wr.top + 8)
            time.sleep(0.3)
            key(want)
        time.sleep(1.6)

        cur = page_side(main, "page_check_%d" % attempt)
        if cur is None:
            continue                      # 判断不出来，再试
        if cur != side:
            time.sleep(0.6)
            continue                      # 切错了，重试

        kids = children(main)
        # 1007 = 老版「重填」；11999 = Plus 版「重填」；1006 = 买入/卖出（两版相同）
        btn_refill = _first_by_cids(kids, (1007, 11999), "Button")
        btn_submit = by_cid(kids, 1006, "Button")
        if not (btn_refill and btn_submit):
            raise RuntimeError("切页失败：找不到重填/提交按钮（%s）" % side)
        return btn_refill, btn_submit

    raise RuntimeError("切页失败：连续 3 次都没能切到「%s」页（实际是 %s 页）"
                       % ("买入" if side == "buy" else "卖出", cur or "未知"))


def market_index(code):
    """按代码判断所属市场，返回下拉框索引（本客户端：0=深圳A股 1=上海A股 3=北京A股）"""
    if code.startswith("6"):
        return 1
    if code.startswith(("920", "8", "4")):
        return 3
    return 0   # 0/3 开头走深圳


def set_market(main, code):
    """把顶部市场下拉切到该股票所属市场。
    只发 CB_SETCURSEL 不会让程序刷新（必须补 WM_COMMAND/CBN_SELCHANGE），
    否则代码框里输进去也带不出名称。"""
    u32.GetParent.argtypes = [wt.HWND]; u32.GetParent.restype = wt.HWND
    kids = children(main)
    # 1003 = 老版市场下拉；2322 = Plus 版
    combo = _first_by_cids(kids, (1003, 2322), "ComboBox")
    if not combo:
        return False, "找不到市场下拉框"
    idx = market_index(code)
    cur = u32.SendMessageW(combo["hwnd"], 0x0147)      # CB_GETCURSEL
    if cur == idx:
        return True, "已在目标市场"
    u32.SendMessageW(combo["hwnd"], 0x014E, idx, None)  # CB_SETCURSEL
    parent = u32.GetParent(combo["hwnd"])
    # 关键：必须发 CBN_SELENDOK(9)，不能发 CBN_SELCHANGE(1)。
    # 实测该客户端收到 SELCHANGE 会把下拉框弹回原值（3 -> 3），SELENDOK 才能保住选择。
    wparam = (9 << 16) | (combo["cid"] & 0xFFFF)
    u32.SendMessageW(parent, 0x0111, wparam, ctypes.cast(combo["hwnd"], ctypes.c_void_p))
    time.sleep(0.8)
    now = u32.SendMessageW(combo["hwnd"], 0x0147)
    return now == idx, "索引 %s -> %s" % (cur, now)


def fill_order(side, code, qty, price, submit=True):
    """填单 —— 纯后台：不动鼠标、不抢焦点，用户照常干别的。

    实测有效的后台手段：
      切页  PostMessage(main, WM_KEYDOWN/UP, VK_F1/F2)
      输入  SendMessage(edit, WM_CHAR, ch)      ← 不需要焦点
      按钮  PostMessage(btn, BM_CLICK)          ← 不需要焦点
    只有窗口被最小化时才 restore（否则截不到图，也无法校验）。
    """
    main = find_main(auto_restore=False)
    if not main:
        return {"ok": False, "stage": "no_app",
                "msg": "没找到「网上股票交易系统」窗口，请先启动并登录"}

    pid = pid_of(main)
    clear_pending(pid)

    # 窗口必须可见才能截图校验；最小化时只做必要的还原，不抢焦点
    restored = False
    if u32.IsIconic(main):
        u32.ShowWindow(main, 9)
        time.sleep(0.9)
        restored = True

    # 1) 后台切页
    want = VK_F1 if side == "buy" else VK_F2
    _post_key(main, want)
    time.sleep(1.8)

    # 2) 页面身份校验（买卖页按钮 ID 相同，切错会填错方向）
    cur = page_side(main, "fill_page_%s_%s" % (side, code))
    if cur and cur != side:
        _post_key(main, want)
        time.sleep(1.6)
        cur = page_side(main, "fill_page2_%s_%s" % (side, code))
        if cur and cur != side:
            return {"ok": False, "stage": "wrong_page",
                    "msg": "切页失败：想切到「%s」页，实际停在「%s」页"
                           % ("买入" if side == "buy" else "卖出",
                              "买入" if cur == "buy" else "卖出")}

    # 3) 市场（否则代码输进去带不出名称）
    mok, mmsg = set_market(main, code)
    if not mok:
        return {"ok": False, "stage": "market_failed", "msg": "切换市场失败：" + str(mmsg)}

    kids = children(main)
    btn_refill = _first_by_cids(kids, (1007, 11999), "Button")
    btn_submit = by_cid(kids, 1006, "Button")
    if not (btn_refill and btn_submit):
        return {"ok": False, "stage": "no_buttons", "msg": "找不到重填/提交按钮"}

    # 4) 重填清空
    u32.PostMessageW(btn_refill["hwnd"], 0x00F5, 0, None)
    time.sleep(1.2)

    # 5) 三个输入框依次后台填值
    kids = children(main)
    ed_code = _edit_by_cid(kids, EDIT_CODE)
    ed_px = _edit_by_cid(kids, EDIT_PRICE)
    ed_qty = _edit_by_cid(kids, EDIT_QTY)
    if not (ed_code and ed_px and ed_qty):
        return {"ok": False, "stage": "no_edits",
                "msg": "找不到输入框（code=%s px=%s qty=%s）"
                       % (bool(ed_code), bool(ed_px), bool(ed_qty))}

    _fill_edit_bg(ed_code["hwnd"], code)
    time.sleep(1.6)                       # 等名称/行情/可买带出来
    _fill_edit_bg(ed_px["hwnd"], "%.2f" % float(price))
    time.sleep(0.6)
    _fill_edit_bg(ed_qty["hwnd"], str(int(qty)))
    time.sleep(0.9)

    form_shot = shot(main, "form_%s_%s" % (side, code))

    if not submit:
        return {"ok": True, "stage": "filled", "dialog": None, "main": main,
                "shot": form_shot, "restored": restored}

    # 6) 点提交（后台），等确认框
    before = {d["hwnd"] for d in dialogs(pid)}
    u32.PostMessageW(btn_submit["hwnd"], 0x00F5, 0, None)
    time.sleep(2.8)
    new = [d for d in dialogs(pid) if d["hwnd"] not in before]
    if not new:
        return {"ok": False, "stage": "no_confirm", "main": main,
                "shot": shot(main, "no_confirm_%s" % code),
                "msg": "点击%s后没有出现确认框" % ("买入" if side == "buy" else "卖出")}

    dlg = new[0]["hwnd"]
    dshot = shot(dlg, "confirm_%s_%s" % (side, code))
    return {"ok": True, "stage": "awaiting_confirm", "dialog": dlg, "main": main,
            "shot": dshot, "form_shot": form_shot, "restored": restored}


def _real_click(hwnd):
    """真实鼠标点击：移动光标到控件中心并按下抬起，随后把光标移回原位。
    券商确认框是自绘控件，PostMessage/SendMessage 都不吃，只能走真实输入。"""
    try:
        x, y, w, h = _win_rect(hwnd)      # _win_rect 返回 (left, top, w, h)
    except Exception:
        return False
    if w <= 0 or h <= 0:
        return False
    cx, cy = x + w // 2, y + h // 2
    old = wt.POINT()
    u32.GetCursorPos(ctypes.byref(old))
    ox, oy = old.x, old.y
    u32.SetCursorPos(cx, cy)
    time.sleep(0.12)
    u32.mouse_event(0x0002, 0, 0, 0, None)    # LEFTDOWN
    time.sleep(0.06)
    u32.mouse_event(0x0004, 0, 0, 0, None)    # LEFTUP
    time.sleep(0.15)
    u32.SetCursorPos(ox, oy)                  # 移回原位，尽量不打扰
    return True


def confirm(dialog_hwnd):
    """点确认框的「是」，返回结果框信息。

    券商客户端不处理 PostMessage(BM_CLICK)（实测：消息发出去了但对话框不关），
    所以做成多级降级：
      1) PostMessage BM_CLICK        不抢焦点，最快
      2) WM_COMMAND(BN_CLICKED) 发给父窗口，标准 Win32 通知
      3) SendMessage BM_CLICK        同步版
      4) PostMessage Enter           默认按钮
      5) 真实鼠标点击                 前 4 级都无效时才用，点完把光标移回
    """
    prev = get_foreground()
    kids = children(dialog_hwnd, only_visible=False)
    yes = by_cid(kids, 6, "Button")
    yes_cid = 6
    if not yes:
        cand = [k for k in kids
                if (k.get("cls") or "").lower() == "button"
                and (k.get("text") or "").strip() in ("是", "确定", "确认", "Yes", "&Yes")]
        if cand:
            yes = cand[0]
            yes_cid = yes.get("cid") or 0
    if not yes:
        return {"ok": False, "msg": "确认框里找不到「是」按钮",
                "kids": [(k.get("cid"), k.get("cls"), (k.get("text") or "")[:12]) for k in kids][:15]}

    attempts = []

    def _closed():
        return not u32.IsWindow(dialog_hwnd)

    # 1) PostMessage BM_CLICK
    u32.PostMessageW(yes["hwnd"], 0x00F5, 0, None)
    attempts.append("PostMessage BM_CLICK")
    time.sleep(1.5)

    # 2) WM_COMMAND 通知父窗口（有些 MFC/自绘控件只认这个）
    if not _closed():
        try:
            u32.PostMessageW(dialog_hwnd, 0x0111, yes_cid, yes["hwnd"])
            attempts.append("WM_COMMAND cid=%s" % yes_cid)
        except Exception as e:
            attempts.append("WM_COMMAND 失败:%s" % str(e)[:24])
        time.sleep(1.5)

    # 3) SendMessage BM_CLICK
    if not _closed():
        try:
            u32.SendMessageW(yes["hwnd"], 0x00F5, 0, 0)
            attempts.append("SendMessage BM_CLICK")
        except Exception as e:
            attempts.append("SendMessage 失败:%s" % str(e)[:24])
        time.sleep(1.5)

    # 4) Enter 键
    if not _closed():
        try:
            u32.PostMessageW(dialog_hwnd, 0x0100, 0x0D, 0)
            u32.PostMessageW(dialog_hwnd, 0x0101, 0x0D, 0)
            attempts.append("PostMessage Enter")
        except Exception:
            pass
        time.sleep(1.5)

    # 5) 真实鼠标点击（最后手段）。会短暂移动光标（约0.3秒后移回），
    #    可通过 config.confirm.real_click=false 关闭，但关了以后自绘控件大概率点不动。
    if not _closed():
        try:
            from .core import load_config as _lc
            _real_ok = ((_lc().get("confirm") or {}).get("real_click", True))
        except Exception:
            _real_ok = True
        if _real_ok:
            try:
                _real_click(yes["hwnd"])
                attempts.append("真实鼠标点击")
            except Exception as e:
                attempts.append("真实点击失败:%s" % str(e)[:24])
        else:
            attempts.append("真实点击已禁用")
        time.sleep(1.6)

    gone = _closed()

    main = find_main(auto_restore=False)
    pid = pid_of(main) if main else 0
    res = [d for d in dialogs(pid) if d["hwnd"] != dialog_hwnd] if pid else []
    out = {"ok": gone, "dialog_closed": gone, "attempts": attempts,
           "yes_cid": yes_cid, "yes_visible": yes.get("visible")}
    if not gone:
        out["yes_rect"] = yes.get("rect")
    if res:
        rb = res[0]["hwnd"]
        out["result_shot"] = shot(rb, "result")
        txt = []
        def cb(h, lp):
            t = text_of(h).strip()
            if t:
                txt.append(t)
            return True
        u32.EnumChildWindows(rb, CB(cb), 0)
        out["result_text"] = " | ".join(txt)
        kids2 = children(rb, only_visible=False)
        for cid in (1, 1008, 5200, 2392, 2):
            b = by_cid(kids2, cid, "Button")
            if b:
                u32.PostMessageW(b["hwnd"], 0x00F5, 0, None)
                time.sleep(1.0)
                if not u32.IsWindowVisible(rb):
                    break
    restore_foreground(prev)
    return out
def goto_cancel_page(main=None):
    """切到撤单页（F3），返回主窗口 hwnd"""
    main = main or find_main()
    if not main:
        raise RuntimeError("找不到交易系统窗口")
    ensure_ready(main)
    kids = children(main)
    tree = next((k for k in kids if k["cls"] == "SysTreeView32"), None)
    if tree:
        click_xy(tree["x"] + 30, tree["y"] + 20)
        time.sleep(0.8)
    key(0x72)   # F3
    time.sleep(2.2)
    return main


def _click_by_text(dlg, prefer=("是", "确定", "确认", "OK")):
    """按按钮文字点确认类按钮。
    绝不能盲按 cid 顺序点 —— 撤单确认框里 cid=2 是「否」，点错就等于放弃撤单，
    而且界面不会有任何报错，极易误判成"撤单成功"。"""
    kk = children(dlg, only_visible=False)
    for kw in prefer:
        for k in kk:
            if k["cls"] != "Button":
                continue
            t = text_of(k["hwnd"]) or ""
            if not t:
                continue
            if t.startswith(kw) or kw in t:
                # 明确排除否定类按钮
                if any(neg in t for neg in ("否", "取消", "关闭")):
                    continue
                u32.PostMessageW(k["hwnd"], 0x00F5, 0, None)
                time.sleep(1.2)
                return True, t
    return False, ""


def _close_result_dialogs(pid, before_hwnds, confirm=True):
    """处理撤单/提交后的弹窗：先点「是」确认，再点「确定」关掉提示。
    返回 (texts, shots, clicked)"""
    new = [d for d in dialogs(pid) if d["hwnd"] not in before_hwnds]
    texts, shots, clicked = [], [], []
    for d in new:
        shots.append(shot(d["hwnd"], "cancel_result"))
        tmp = []
        def cb(h, lp):
            t = text_of(h).strip()
            if t:
                tmp.append(t)
            return True
        u32.EnumChildWindows(d["hwnd"], CB(cb), 0)
        if tmp:
            texts.append(" | ".join(tmp))
        if confirm:
            ok, label = _click_by_text(d["hwnd"], ("是", "确定", "确认"))
            if ok:
                clicked.append(label)
                # 点击后可能有第二个「提示」框
                time.sleep(1.5)
                again = [x for x in dialogs(pid) if x["hwnd"] not in before_hwnds and x["hwnd"] != d["hwnd"]]
                for d2 in again:
                    ok2, label2 = _click_by_text(d2["hwnd"], ("确定", "是"))
                    if ok2:
                        clicked.append(label2)
                    shots.append(shot(d2["hwnd"], "cancel_result2"))
    return texts, shots, clicked


def cancel_orders(mode="all", code=None):
    """撤单。
    mode: all=全撤 / sell=撤所有卖单 / buy=撤所有买单 / selected=撤当前选中行
    code: 给了就先在「查询代码」里过滤该代码再撤（等价于只撤这一只）
    返回 {ok, mode, texts, shots, msg}
    """
    main = find_main()
    if not main:
        return {"ok": False, "msg": "找不到交易系统窗口"}
    prev = get_foreground()
    pid = pid_of(main)
    try:
        goto_cancel_page(main)
    except Exception as e:
        return {"ok": False, "msg": str(e)}

    kids = children(main)
    # 若指定代码，先用「查询代码」过滤
    if code:
        edit = by_cid(kids, 3348)
        btn_q = by_cid(kids, 3349)
        if edit and btn_q:
            ensure_ready(main)
            click_xy(edit["x"] + edit["w"] // 2, edit["y"] + edit["h"] // 2)
            time.sleep(0.3)
            for _ in range(10):
                key(0x08)
            type_text(code)
            time.sleep(0.4)
            u32.PostMessageW(btn_q["hwnd"], 0x00F5, 0, None)
            time.sleep(1.5)
            kids = children(main)

    cid_map = {"all": 30001, "sell": 30003, "buy": 30002, "selected": 1099}
    cid = cid_map.get(mode, 30001)
    btn = by_cid(kids, cid, "Button")
    if not btn:
        return {"ok": False, "msg": "找不到撤单按钮 cid=%s" % cid}

    before = {d["hwnd"] for d in dialogs(pid)}
    u32.PostMessageW(btn["hwnd"], 0x00F5, 0, None)
    time.sleep(3.0)
    texts, shots, clicked = _close_result_dialogs(pid, before, confirm=True)
    restore_foreground(prev)
    return {"ok": True, "mode": mode, "code": code,
            "button": text_of(btn["hwnd"]), "texts": texts, "shots": shots,
            "clicked": clicked}


def cancel(dialog_hwnd):
    kids = children(dialog_hwnd, only_visible=False)
    no = by_cid(kids, 7, "Button") or by_cid(kids, 2, "Button")
    if not no:
        return {"ok": False, "msg": "找不到「否」按钮"}
    u32.PostMessageW(no["hwnd"], 0x00F5, 0, None)
    time.sleep(1.2)
    return {"ok": not u32.IsWindow(dialog_hwnd)}


def status():
    # 关键：这里绝不能 auto_restore —— 前端每次刷新都会调一次，
    # 一旦还原窗口，用户最小化的交易系统就会被反复弹出来。
    main = find_main(auto_restore=False)
    if not main:
        return {"app": False}
    pid = pid_of(main)
    try:
        minimized = bool(u32.IsIconic(main)) or _looks_offscreen(main)
    except Exception:
        minimized = False
    return {"app": True, "main": main, "pid": pid, "minimized": minimized,
            "dialogs": [d["hwnd"] for d in dialogs(pid)]}
