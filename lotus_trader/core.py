# -*- coding: utf-8 -*-
"""核心工具：配置加载、LLM 调用、审计落盘。"""
import json, os, time, urllib.request, urllib.error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG_PATH = os.path.join(ROOT, "config.json")


def load_config():
    """加载配置。API Key 按三级优先级取，保证换台电脑也能跑。

    ① config.json 里自己填的 llm.api_key（最直接，也方便分发）
    ② 环境变量 LLM_API_KEY（适合 CI / 不想把 key 写进文件）
    ③ 本机已有的 hermes 配置（开发者自己的机器上免配）
    """
    cfg = json.load(open(CFG_PATH, encoding="utf-8"))
    llm = cfg.setdefault("llm", {})

    # ① 项目自己的 config.json
    if llm.get("api_key"):
        return cfg

    # ② 环境变量
    env_key = os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if env_key:
        llm["api_key"] = env_key
        if os.environ.get("LLM_BASE_URL"):
            llm["base_url"] = os.environ["LLM_BASE_URL"].rstrip("/")
        return cfg

    # ③ 本机已有配置（开发者自己机器上的免配路径）
    home = os.path.expanduser("~")
    for cand in [
        os.path.join(home, "AppData/Local/hermes/apps/微信数字员工/data/llm.json"),
        os.path.join(home, "AppData/Local/hermes/config/seedance.json"),
        os.path.join(os.path.dirname(CFG_PATH), "llm.json"),
    ]:
        if os.path.isfile(cand):
            try:
                d = json.load(open(cand, encoding="utf-8"))
            except Exception:
                continue
            if d.get("api_key"):
                llm["api_key"] = d["api_key"]
                if d.get("base_url") and "yunfm" in str(d.get("base_url")):
                    llm["base_url"] = d["base_url"].rstrip("/")
                if d.get("model") and not llm.get("model"):
                    llm["model"] = d["model"]
                break
    return cfg


def _post_json(url, payload, headers, timeout):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


# 熔断器：模型连续失败就在一段时间内直接跳过它。
# 没有这个的话，上游挂了以后每只股票都要先白等一次超时才降级，20 只就是 20 次浪费。
_LLM_BREAKER = {"fail": {}, "down_until": {}}
_BREAK_AFTER = 1        # 连续失败几次开始熔断（refusal/空内容基本都是稳定故障，1 次即可）
_BREAK_SECONDS = 600    # 熔断时长（秒），期间直接用备用模型


def _llm_is_down(model):
    return time.time() < _LLM_BREAKER["down_until"].get(model, 0)


def _llm_mark_fail(model):
    n = _LLM_BREAKER["fail"].get(model, 0) + 1
    _LLM_BREAKER["fail"][model] = n
    if n >= _BREAK_AFTER:
        _LLM_BREAKER["down_until"][model] = time.time() + _BREAK_SECONDS
        print("[llm] %s 连续失败 %d 次，熔断 %d 秒，期间直连备用模型"
              % (model, n, _BREAK_SECONDS))


def _llm_mark_ok(model):
    _LLM_BREAKER["fail"][model] = 0
    _LLM_BREAKER["down_until"].pop(model, None)


def llm_chat(messages, cfg, temperature=None, json_mode=True):
    """OpenAI 兼容 chat/completions，带自动降级。

    主模型（config.llm.model，如 claude opus 5.5）如果：
      * HTTP 5xx / 网络异常
      * finish_reason == "refusal"（模型拒答）
      * 返回内容为空
    就依次切到 config.llm.fallback_models 里的备用模型（如 gpt-6.2-astra），
    避免上游一挂整个工作台的分析全废。

    返回 (文本, 用量dict)，用量里会带 "model" 表示实际用的哪个模型。
    """
    lc = cfg["llm"]
    if not lc.get("api_key"):
        raise RuntimeError("没有可用的 LLM api_key，检查 hermes 的 llm.json / seedance.json")

    primary = lc["model"]
    chain = [primary]
    for m in (lc.get("fallback_models") or []):
        if m and m != primary and m not in chain:
            chain.append(m)

    headers = {"Content-Type": "application/json",
               "Authorization": "Bearer " + lc["api_key"]}
    url = lc["base_url"].rstrip("/") + "/chat/completions"

    last = None
    for mi, model in enumerate(chain):
        # 熔断中的模型直接跳过（但保留最后一个可用模型，避免全被跳过）
        if len(chain) > 1 and mi < len(chain) - 1 and _llm_is_down(model):
            last = "%s: 熔断中，跳过" % model
            continue
        payload = {
            "model": model,
            "messages": messages,
            "temperature": lc.get("temperature", 0.2) if temperature is None else temperature,
            "max_tokens": lc.get("max_tokens", 1600),
            "stream": False,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        tries = 2 if mi == 0 else 1
        for attempt in range(tries):
            try:
                js = _post_json(url, payload, headers, lc.get("timeout", 120))
                ch = (js.get("choices") or [{}])[0]
                text = (ch.get("message") or {}).get("content") or ""
                fr = ch.get("finish_reason")
                if fr == "refusal" or not text.strip():
                    last = "%s: finish=%s, content 空" % (model, fr)
                    _llm_mark_fail(model)
                    break            # 这个模型不能用，换下一个
                if fr == "length":
                    # 输出被 max_tokens 截断：JSON 必然不完整，直接拿来解析只会失败。
                    # 标到 usage 里，让调用方决定是加大额度重试还是要求精简。
                    last = "%s: finish=length（输出被截断）" % model
                    usage_len = js.get("usage") or {}
                    usage_len["model"] = model
                    usage_len["truncated"] = True
                    usage_len["finish_reason"] = "length"
                    print("[llm] 警告：%s 输出被 max_tokens 截断（%s tokens）"
                          % (model, usage_len.get("completion_tokens")))
                    return text, usage_len
                usage = js.get("usage") or {}
                usage["model"] = model
                _llm_mark_ok(model)
                if mi > 0:
                    print("[llm] 主模型 %s 不可用（%s），已降级到 %s" % (primary, last, model))
                    usage["fallback_from"] = primary
                return text, usage
            except urllib.error.HTTPError as e:
                last = "%s HTTP %s %s" % (model, e.code, str(e.read())[:200])
                if e.code >= 500:
                    _llm_mark_fail(model)
                time.sleep(1.2 * (attempt + 1))
            except Exception as e:
                last = "%s %s: %s" % (model, type(e).__name__, e)
                time.sleep(1.2 * (attempt + 1))

    raise RuntimeError("所有模型都不可用，最后一次错误: " + str(last))


def parse_json_loose(text):
    """模型偶尔会包 ```json，容错解析。"""
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.strip("`")
        if t.lower().startswith("json"):
            t = t[4:]
    i, j = t.find("{"), t.rfind("}")
    if i >= 0 and j > i:
        t = t[i:j + 1]
    return json.loads(t)


def audit(event, cfg, payload):
    """每次决策/动作落盘 JSONL，可回溯。"""
    d = os.path.join(ROOT, cfg["paths"]["audit_dir"])
    os.makedirs(d, exist_ok=True)
    fp = os.path.join(d, time.strftime("%Y-%m-%d") + ".jsonl")
    rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "event": event}
    rec.update(payload)
    with open(fp, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return fp


def now_hhmm():
    return time.strftime("%H:%M")
