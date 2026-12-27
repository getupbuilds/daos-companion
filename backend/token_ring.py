# -*- coding: utf-8 -*-
"""Token 燃烧环图后端：聚合 DSH token-ledger 与 CodeBuddy(Kimi) session 日志中今日真实 token 消耗。"""
import os, io, json, time, threading, datetime

HOME = os.path.expanduser("~")
DSH_LEDGER = os.path.join(HOME, ".dsh", "token-ledger", "ledger.json")
CB_PROJECTS = os.path.join(HOME, ".codebuddy", "projects")
WB_DSHW_USAGE = os.path.join(HOME, ".dsh", ".dshw-usage.json")

_CACHE = {"ts": 0.0, "data": None}
_LOCK = threading.Lock()

PALETTE = ["#0a84ff", "#bf5af2", "#32ade6", "#ff9f0a", "#30d158", "#ff375f", "#ffd60a", "#8e8e93"]

def _pretty_model(raw):
    """按 AI 品牌/名称归类，不把同一家的细分型号拆碎，也不混成一锅。"""
    s = str(raw or "unknown")
    if "/" in s:
        s = s.split("/")[-1]
    low = s.lower()
    if "deepseek" in low: return "DeepSeek"
    if "kimi" in low: return "Kimi"
    if "glm" in low or "chatglm" in low: return "智谱 GLM"
    if "hunyuan" in low or low.startswith("hy"): return "混元"
    if "qwen" in low: return "通义 Qwen"
    if "doubao" in low or "seed" in low: return "豆包"
    if "gpt" in low or "openai" in low: return "OpenAI"
    if "claude" in low: return "Claude"
    if "gemini" in low: return "Gemini"
    return s[:16]

def _today_bounds():
    now = datetime.datetime.now()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.strftime("%Y-%m-%d"), start.timestamp() * 1000.0

def _collect():
    today_str, start_ms = _today_bounds()
    by_model = {}
    cache_tokens_total = 0
    input_total = 0
    output_total = 0
    calls_total = 0

    def add(model_raw, inp, out, cache, calls):
        nonlocal cache_tokens_total, input_total, output_total, calls_total
        inp = max(0, int(inp or 0)); out = max(0, int(out or 0)); cache = max(0, int(cache or 0)); calls = max(0, int(calls or 0))
        burn = inp + out
        name = _pretty_model(model_raw)
        slot = by_model.setdefault(name, {"name": name, "burn": 0, "input": 0, "output": 0, "cache": 0, "calls": 0})
        slot["burn"] += burn
        slot["input"] += inp; slot["output"] += out; slot["cache"] += cache; slot["calls"] += calls
        input_total += inp; output_total += out; cache_tokens_total += cache; calls_total += calls

    # 1) DSH token-ledger
    try:
        if os.path.exists(DSH_LEDGER):
            d = json.loads(io.open(DSH_LEDGER, encoding="utf-8").read())
            for u in d.get("usage", []):
                if u.get("date") == today_str:
                    add(u.get("model"), u.get("inputTokens", 0), u.get("outputTokens", 0), u.get("cacheReadTokens", 0), u.get("calls", 0))
    except Exception:
        pass

    # 2) CodeBuddy / WorkBuddy CLI session jsonl (按 id 去重，同一条消息取最后一次 usage)
    try:
        now_ts = time.time()
        files = []
        for root, dirs, fns in os.walk(CB_PROJECTS):
            for fn in fns:
                if not fn.endswith(".jsonl"): continue
                p = os.path.join(root, fn)
                try:
                    mt = os.path.getmtime(p)
                    if mt >= now_ts - 36 * 3600: files.append((mt, p))
                except Exception: pass
        files.sort(reverse=True)
        seen = {}
        for _, p in files[:160]:
            try:
                sz = os.path.getsize(p)
                with io.open(p, "rb") as fh:
                    if sz > 6 * 1024 * 1024:
                        fh.seek(sz - 6 * 1024 * 1024)
                        fh.readline()
                    raw = fh.read().decode("utf-8", "ignore")
                for line in raw.splitlines():
                    if '"rawUsage"' not in line or '"timestamp"' not in line: continue
                    try:
                        o = json.loads(line)
                        ts = float(o.get("timestamp") or 0)
                        if ts < start_ms: continue
                        pd = o.get("providerData") or {}
                        ru = pd.get("rawUsage") or {}
                        if not isinstance(ru, dict): continue
                        pt = int(ru.get("prompt_tokens") or 0)
                        ct = int(ru.get("completion_tokens") or 0)
                        ptd = ru.get("prompt_tokens_details") or {}
                        cached = int(ptd.get("cached_tokens") or 0)
                        key = o.get("id") or (pd.get("messageId") or str(ts))
                        model = pd.get("model") or pd.get("requestModelName") or "unknown"
                        seen[key] = (ts, model, max(0, pt - cached), ct, cached, 1)
                    except Exception:
                        continue
            except Exception:
                continue
        for ts, model, inp, out, cache, calls in seen.values():
            add(model, inp, out, cache, calls)
    except Exception:
        pass

    models = sorted(by_model.values(), key=lambda x: x["burn"], reverse=True)
    total_burn = sum(m["burn"] for m in models)
    for i, m in enumerate(models):
        m["pct"] = round(m["burn"] * 100.0 / total_burn, 1) if total_burn > 0 else 0
        m["color"] = PALETTE[i % len(PALETTE)]

    today_cost = 0.0
    try:
        if os.path.exists(WB_DSHW_USAGE):
            wu = json.loads(io.open(WB_DSHW_USAGE, encoding="utf-8").read())
            if wu.get("date") == today_str:
                today_cost = float(wu.get("todayUsage") or 0)
    except Exception:
        pass

    return {
        "ok": True,
        "date": today_str,
        "total_burn": total_burn,
        "input_tokens": input_total,
        "output_tokens": output_total,
        "cache_tokens": cache_tokens_total,
        "calls": calls_total,
        "today_cost": round(today_cost, 2),
        "models": models[:6],
    }

def get_token_ring(force=False):
    with _LOCK:
        if not force and _CACHE["data"] is not None and time.time() - _CACHE["ts"] < 8:
            return _CACHE["data"]
        d = _collect()
        _CACHE["ts"] = time.time()
        _CACHE["data"] = d
        return d

if __name__ == "__main__":
    import sys
    t0 = time.time()
    res = get_token_ring(True)
    print("cost:", round(time.time() - t0, 3), "s")
    print(json.dumps(res, ensure_ascii=False, indent=2)[:1200])
