# -*- coding: utf-8 -*-
"""执行层：把「委托计划」交给交易客户端。

当前实现：
  卖出 —— 调 ths_sell.py（已实测全链路可用）
  买入 —— v1 未接通，计划会打印出来让人手动执行（避免半成品脚本误下单）
  撤单 —— 调 ths_sell.py --cancel 只能关弹窗，真撤单需接 F3 流程（v2）

铁律：
  * 默认 dry-run，只有 plan.can_execute == True 且调用方显式 live 才真跑。
  * 执行前后各写一条审计。
"""
import json, os, subprocess, sys

from .core import ROOT, audit


def _run(cmd, timeout=180):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                       encoding="utf-8", errors="ignore")
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def execute(plan, cfg, signal, live=False, auto_confirm=True):
    """返回 dict{ok, mode, output}"""
    if plan is None:
        return {"ok": False, "mode": "noop", "output": "无委托计划"}

    script = cfg["exec"]["broker_script"]
    py = sys.executable

    if plan["side"] == "sell":
        base = [py, script, plan["code"], "--qty", str(plan["qty"]), "--price", "%.2f" % plan["price"]]
        if not live or not plan["can_execute"]:
            cmd = base + ["--dry"]
            mode = "dry"
        else:
            cmd = base + (["--yes"] if auto_confirm else [])
            mode = "live"
    else:
        return {"ok": False, "mode": "manual",
                "output": "买入流程 v1 未接通，请按计划手动下单：%s %d 股 @ %.2f" %
                          (plan["code"], plan["qty"], plan["price"])}

    audit("exec_attempt", cfg, {"plan": plan, "mode": mode, "signal_action": signal.get("action"),
                                "confidence": signal.get("confidence")})
    code, out = _run(cmd)
    ok = (code == 0) and ("提交失败" not in out)
    result = {"ok": ok, "mode": mode, "output": out[-1500:], "returncode": code}
    audit("executed" if (ok and mode == "live") else "exec_result", cfg,
          {"code": plan["code"], "side": plan["side"], "qty": plan["qty"],
           "price": plan["price"], "mode": mode, "ok": ok})
    return result


def cancel_dialogs(cfg):
    script = cfg["exec"]["broker_script"]
    return _run([sys.executable, script, "--cancel"])


def read_positions(cfg):
    """只读持仓：调 ths_quote.py 的 self 不适用，持仓需走交易系统。
    v1 用「人工传入」或截屏识别；这里提供占位返回，便于上层判断。"""
    return None
