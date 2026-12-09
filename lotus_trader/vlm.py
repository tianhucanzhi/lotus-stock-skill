# -*- coding: utf-8 -*-
"""多模态调用封装（项目内使用，不依赖临时脚本）。

real-api 的 deepseek-v4.1-flash 支持图片输入：
  * 必须把 max_tokens 给足（会先输出 reasoning_content，token 太少会导致 content 为空）
  * 返回可能是标准 JSON，也可能是 SSE 流（data: {...}），两种都要兼容
"""
import base64, json, os, urllib.request

KEY_FILES = [
    os.path.expandvars(r"%LOCALAPPDATA%\hermes\apps\微信数字员工\data\llm.json"),
    os.path.expandvars(r"%LOCALAPPDATA%\hermes\config\seedance.json"),
]
BASE = "https://real-api.yunfm.cn/v1"
MODEL = "deepseek-v4.1-flash"

_api_key = None
Opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _key():
    global _api_key
    if _api_key:
        return _api_key
    for p in KEY_FILES:
        try:
            d = json.load(open(p, encoding="utf-8"))
            if d.get("api_key"):
                _api_key = d["api_key"]
                return _api_key
        except Exception:
            continue
    raise RuntimeError("找不到可用的 API Key（llm.json / seedance.json）")


def _parse_sse(text):
    parts = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        body = line[5:].strip()
        if body in ("[DONE]", ""):
            continue
        try:
            j = json.loads(body)
        except Exception:
            continue
        ch = ((j.get("choices") or [{}])[0]).get("delta") or {}
        if ch.get("content"):
            parts.append(ch["content"])
    return "".join(parts)


def ask_image(img_path, prompt, max_tokens=1500, model=None, timeout=120):
    """给一张图 + 提示，返回模型文本。"""
    b64 = base64.b64encode(open(img_path, "rb").read()).decode()
    payload = {
        "model": model or MODEL,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}},
        ]}],
        "max_tokens": max_tokens,
        "temperature": 0,
        "stream": False,
    }
    req = urllib.request.Request(BASE + "/chat/completions",
                                 data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json",
                                          "Authorization": "Bearer " + _key()},
                                 method="POST")
    raw = Opener.open(req, timeout=timeout).read().decode("utf-8", "ignore")
    if raw.lstrip().startswith("data:"):
        return _parse_sse(raw)
    return json.loads(raw)["choices"][0]["message"]["content"]
