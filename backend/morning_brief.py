# -*- coding: utf-8 -*-
"""语音版「今日科技/游戏/数码信息差早报」独立后端模块。

对外接口：
    init(deps)
    collect_raw_materials() -> list[dict]
    generate_brief(force=False) -> dict
    start_brief_async(force=False) -> dict
    get_status() -> dict
    stop_brief() -> dict

设计要点：
- 只根据真实抓到的 RSS 素材让 LLM 写口播稿，所有源都失败时直接报错，绝不凭空编造。
- 一次生成完整口播稿，优先一次性整段合成一个 mp3 推送播放；仅当整段合成报错时
  才按句号切成两半各合成一次顺序播放，绝不切碎成短句拼播。
- import 时不启动任何后台循环，也不修改 socket 默认超时。
"""

import datetime
import html
import json
import os
import re
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET


# 固定资讯源
_IT_HOME_RSS = "https://www.ithome.com/rss/"
# 游戏 / 数码候选源：循环尝试，成功 2 个即停，失败/超时直接跳过
_EXTRA_RSS_SOURCES = [
    ("机核", "https://www.gcores.com/rss"),
    ("少数派", "https://sspai.com/feed"),
    ("游民星空", "https://www.gamersky.com/rss/"),
    ("3DM", "https://www.3dmgame.com/rss/"),
    ("VGtime", "https://www.vgtime.com/rss"),
]

_DEPS = {}
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 对外状态（路由可直接读取 / get_status 返回）
BRIEF_STATE = {"running": False, "playing": False, "last_err": ""}

_STATE_LOCK = threading.Lock()
_STOP_LOCK = threading.Lock()
_STOP_SEQ = 0
_LAST_TEXT = ""


def init(deps):
    """注入宿主依赖（call_llm / edge_tts_mp3 / post_phone / feed_add /
    bump_speak_gen / TTS_STATE / BASE_DIR 等）。"""
    global _DEPS, _BASE_DIR
    _DEPS = dict(deps or {})
    base = _DEPS.get("BASE_DIR")
    if base:
        _BASE_DIR = str(base)
    else:
        _BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    return {"ok": True}


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _cache_path():
    return os.path.join(_BASE_DIR, "morning_brief_cache.json")


def _today_str():
    return datetime.date.today().isoformat()


def _get_stop_seq():
    with _STOP_LOCK:
        return _STOP_SEQ


def _bump_stop_seq():
    global _STOP_SEQ
    with _STOP_LOCK:
        _STOP_SEQ += 1
        return _STOP_SEQ


def _stopped(my_seq):
    return _get_stop_seq() != my_seq


def _set_last_text(text):
    global _LAST_TEXT
    _LAST_TEXT = text or ""


def _read_cache():
    try:
        with open(_cache_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return None


def _write_cache(record):
    path = _cache_path()
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        # 缓存写失败不影响本次播报
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def _clean_html(s):
    s = s or ""
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


# ---------------------------------------------------------------------------
# 抓取原始素材
# ---------------------------------------------------------------------------

def _fetch_rss_items(url, limit, source_name=""):
    """抓取单个 RSS 源，返回 [{title, pubDate, description, source}]。"""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        xml_data = resp.read()
    root = ET.fromstring(xml_data)
    items = []
    seen = set()
    for item in root.iter("item"):
        title = _clean_html(item.findtext("title"))
        if len(title) < 4 or title in seen:
            continue
        seen.add(title)
        pub = (item.findtext("pubDate") or
               item.findtext("{http://purl.org/dc/elements/1.1/}date") or "").strip()
        desc = _clean_html(item.findtext("description") or "")
        if len(desc) > 180:
            desc = desc[:180] + "…"
        items.append({
            "title": title,
            "pubDate": pub,
            "description": desc,
            "source": source_name,
        })
        if len(items) >= limit:
            break
    return items


def collect_raw_materials():
    """抓 IT之家前 24 条 + 最多 2 个游戏/数码源（至少 3 个候选循环尝试）。
    任何源超时/解析失败都跳过；所有源都失败时返回 []。"""
    items = []
    seen_titles = set()

    try:
        it_items = _fetch_rss_items(_IT_HOME_RSS, 24, "IT之家")
    except Exception:
        it_items = []
    for it in it_items:
        t = it.get("title", "")
        if t and t not in seen_titles:
            seen_titles.add(t)
            items.append(it)

    extra_ok = 0
    for source_name, url in _EXTRA_RSS_SOURCES:
        if extra_ok >= 2:
            break
        try:
            got = _fetch_rss_items(url, 10, source_name)
        except Exception:
            continue
        if not got:
            continue
        extra_ok += 1
        for it in got:
            t = it.get("title", "")
            if t and t not in seen_titles:
                seen_titles.add(t)
                items.append(it)

    # Real Steam specials via official store JSON (avoids 403-blocked gaming RSS sites)
    try:
        req = urllib.request.Request(
            "https://store.steampowered.com/api/featuredcategories/?cc=cn&l=schinese",
            headers={"User-Agent": "Mozilla/5.0"})
        sd = json.loads(urllib.request.urlopen(req, timeout=10).read().decode("utf-8"))
        specials = (sd.get("specials") or {}).get("items") or []
        added_sp = 0
        seen_sp = set()
        for it in specials:
            name = str(it.get("name") or "").strip()
            disc = int(it.get("discount_percent") or 0)
            fin = it.get("final_price")
            orig = it.get("original_price")
            if not name or disc < 20 or name in seen_sp:
                continue
            seen_sp.add(name)
            if isinstance(fin, (int, float)) and isinstance(orig, (int, float)) and orig > 0:
                desc = f"{name} 现 Steam 国区 {10 - disc/10:.1f} 折（原价 {orig/100:.0f} 元，现价 {fin/100:.1f} 元）"
            else:
                desc = f"{name} 现 Steam 国区打 {disc}% off（折扣 {disc}%）"
            items.append({"title": "游戏折扣：" + desc, "summary": desc, "source": "Steam特惠", "pubDate": "", "category": "游戏折扣"})
            added_sp += 1
            if added_sp >= 8:
                break
    except Exception:
        pass

    # Make sure iFanr is included for digital product news
    try:
        got_if = _fetch_rss_items("https://www.ifanr.com/feed", 8, "爱范儿")
        for it in got_if:
            t = it.get("title", "")
            if t and t not in seen_titles:
                seen_titles.add(t)
                items.append(it)
    except Exception:
        pass

    return items


# ---------------------------------------------------------------------------
# LLM 口播稿生成与清理
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = (
    "你是「搭子」，负责给老大写每天早上语音播放的「今日科技/游戏/数码信息差早报」口播稿。\n"
    "必须严格遵守以下规则：\n"
    "1. 只能依据用户提供的真实资讯素材来写，严禁编造、脑补素材里没有的新闻、价格、日期或数据；"
    "素材里没有靠谱内容时宁可不写，游戏或数码没好货就少写甚至不写这一项。\n"
    "2. 选题范围与硬性数量：科技动态写 5~6 条；素材里带「游戏折扣：」的 Steam 国区特惠条目挑折扣大的写 2~3 条（必须念游戏名、几折、现价多少元）；数码上新写 1~3 条，"
    "合计至少 9 条；日期太旧的直接舍弃。\n"
    "3. 结构固定：开头 1~2 句简短口语速览（点出今天最值得听的两三件事），然后依次是科技动态、游戏折扣、数码上新。"
    "每个板块用自然口语过渡（比如「先看科技」「游戏折扣这边」「数码上新方面」），不要念板块标题符号。\n"
    "4. 每条只用口语化一句话说清「发生了什么 + 为什么值得看」，一条占一行；"
    "不要念任何链接 URL，不要输出网址、Markdown 标题、加粗星号、列表符号、编号、括号注释或 emoji。\n"
    "5. 外网英文新闻用中文转述，但保留英文专有名词不翻译，比如 Steam、DeepSeek、RTX、iPhone、OpenAI、Switch。\n"
    "6. 全篇总字数必须写够 380~470 个汉字（严禁少于 360 字，写不够就多加一条科技资讯或把折扣力度讲具体）；直接输出纯口播稿正文，不要任何前言后记。"
)


def _llm_text(res):
    """兼容 call_llm 返回 str 或 (str, label) 两种形态。"""
    if isinstance(res, (tuple, list)):
        res = res[0] if res else ""
    elif isinstance(res, dict):
        res = res.get("text") or res.get("content") or ""
    return str(res or "").strip()


_URL_RE = re.compile(
    r"(?:https?://|www\.)[^\s，。！？、；：）)】\]>\"']+",
    re.I,
)
_BULLET_RE = re.compile(
    r"^\s*(?:[-*+•·●▪–—]|\d+\s*[.、)）]|[（(]\s*\d+\s*[)）])\s*"
)
_EMOJI_RE = re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]")


def _count_zh(text):
    return len(re.findall(r"[\u4e00-\u9fff]", text or ""))


def _trim_to_limit(text, max_zh=500):
    """极端超长时在句子边界收一下，避免 TTS 念太久（正常 380~480 不会触发）。"""
    if _count_zh(text) <= max_zh:
        return text
    parts = re.findall(r"[^。！？!?…\n]+[。！？!?…]*", text)
    out = []
    count = 0
    for p in parts:
        p = p.strip()
        if not p:
            continue
        c = _count_zh(p)
        if out and count + c > max_zh:
            break
        out.append(p)
        count += c
    res = "".join(out).strip()
    return res or text


def clean_brief_text(raw):
    """把 LLM 返回文本清理成适合 TTS 朗读的纯口播稿。"""
    t = str(raw or "")
    t = t.replace("\r\n", "\n").replace("\r", "\n")
    # 代码块围栏
    t = re.sub(r"```[a-zA-Z0-9_-]*", "", t)
    t = t.replace("```", "")
    # Markdown 图片 / 链接先保留可读文字，再去裸 URL
    t = re.sub(r"!\[([^\]]*)\]\([^)]*)", r"\1", t)
    t = re.sub(r"\[([^\]]+)\]\((?:https?://|www\.)[^)]*)", r"\1", t)
    t = _URL_RE.sub("", t)
    # 标题井号
    t = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", t)
    # 水平分隔线
    t = re.sub(r"(?m)^\s*[-_*=]{3,}\s*$", "", t)

    # 列表符号 / 编号换成自然换行（每条单独一行）
    out_lines = []
    for ln in t.split("\n"):
        s = ln.strip()
        if not s:
            continue
        # 行首可能叠了多个列表符
        while True:
            ns = _BULLET_RE.sub("", s, count=1)
            if ns == s:
                break
            s = ns.strip()
        if not s:
            continue
        out_lines.append(s)

    lines = []
    for s in out_lines:
        # 去掉行内加粗 / 斜体 / 行内代码符号
        s = s.replace("**", "").replace("__", "").replace("~~", "")
        s = re.sub(r"`+", "", s)
        s = re.sub(r"(?<!\w)\*(?!\w)", "", s)
        # 去掉残留的 emoji
        s = _EMOJI_RE.sub("", s)
        # 行内多余空白压缩，并清理中文标点前的悬空空格
        s = re.sub(r"[ \t\u3000]+", " ", s).strip()
        s = re.sub(r"\s+([，。！？、；：）】])", r"\1", s)
        if not s:
            continue
        # 每行保证以句末/停顿标点收尾，TTS 念起来更自然
        if s[-1] not in "。！？!?…；;：:，,":
            s += "。"
        lines.append(s)

    t = "\n".join(lines)
    t = re.sub(r"\n{2,}", "\n", t).strip()
    t = _trim_to_limit(t, 500)
    return t


def _estimate_items(text):
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if len(lines) >= 3:
        # 第一行是开头速览，其余一行一条
        return max(1, min(12, len(lines) - 1))
    sents = [s for s in re.split(r"[。！？!?]+", text or "") if s.strip()]
    if len(sents) <= 1:
        return 1 if sents else 0
    return max(1, min(12, len(sents) - 1))


def _build_messages(items, today):
    raw_lines = []
    for i, it in enumerate(items, 1):
        title = (it.get("title") or "").strip()
        pub = (it.get("pubDate") or "").strip()
        desc = (it.get("description") or "").strip()
        src = (it.get("source") or "").strip()
        line = "%d. [%s] %s" % (i, src or "资讯", title)
        if pub:
            line += "（发布时间：%s）" % pub
        if desc:
            line += " 摘要：%s" % desc
        raw_lines.append(line)
    user_content = (
        "今天是 %s。以下是刚抓到的真实资讯素材，共 %d 条：\n%s\n\n"
        "请只根据以上素材，写今天的语音早报口播稿（纯文本、口语化、380~480 个汉字、每条一行）。"
    ) % (today, len(items), "\n".join(raw_lines))
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


def generate_brief(force=False):
    """生成（或读取当天缓存）早报口播稿。"""
    today = _today_str()
    if not force:
        cache = _read_cache()
        if cache and cache.get("date") == today and (cache.get("text") or "").strip():
            text = cache["text"]
            _set_last_text(text)
            try:
                cnt = int(cache.get("items_count") or 0)
            except Exception:
                cnt = 0
            return {
                "ok": True,
                "text": text,
                "items_count": cnt,
                "date": today,
                "cached": True,
            }

    items = collect_raw_materials()
    if not items:
        return {"ok": False, "err": "资讯源暂时都没拉到，稍后再试"}

    call_llm = _DEPS.get("call_llm")
    if not callable(call_llm):
        return {"ok": False, "err": "早报生成失败：call_llm 未注入"}

    messages = _build_messages(items, today)
    try:
        res = call_llm(messages, max_tokens=1200)
    except Exception as e:
        return {"ok": False, "err": "早报生成失败：" + str(e)[:120]}

    text = clean_brief_text(_llm_text(res))
    if not text:
        return {"ok": False, "err": "早报生成失败：模型返回为空"}

    items_count = _estimate_items(text)
    record = {
        "date": today,
        "ts": time.time(),
        "text": text,
        "items_count": items_count,
    }
    _write_cache(record)
    _set_last_text(text)
    return {
        "ok": True,
        "text": text,
        "items_count": items_count,
        "date": today,
        "cached": False,
    }


# ---------------------------------------------------------------------------
# 播报：整段一次性合成 + 推送
# ---------------------------------------------------------------------------

def _split_text_half(text):
    """按句子边界把文本尽量平均切成两半（仅在整段合成报错时兜底）。"""
    text = (text or "").strip()
    if not text:
        return [""]
    sents = re.findall(r"[^。！？!?…\n]+[。！？!?…]*", text)
    sents = [s.strip() for s in sents if s.strip()]
    if len(sents) < 2:
        mid = max(1, len(text) // 2)
        return [text[:mid].strip(), text[mid:].strip()]
    total = sum(len(s) for s in sents)
    acc = 0
    cut = 1
    for i, s in enumerate(sents):
        acc += len(s)
        if acc >= total / 2.0:
            cut = i + 1
            break
    cut = max(1, min(len(sents) - 1, cut))
    p1 = "".join(sents[:cut]).strip()
    p2 = "".join(sents[cut:]).strip()
    return [p1, p2]


def _synth(text, rate="-8%", pitch="-2Hz"):
    edge_tts_mp3 = _DEPS.get("edge_tts_mp3")
    if not callable(edge_tts_mp3):
        raise RuntimeError("edge_tts_mp3 未注入")
    data = edge_tts_mp3(text, rate=rate, pitch=pitch)
    if not data:
        raise RuntimeError("edge_tts_mp3 返回空音频")
    return data


def _post_phone(path, **kwargs):
    post_phone = _DEPS.get("post_phone")
    if not callable(post_phone):
        raise RuntimeError("post_phone 未注入")
    return post_phone(path, **kwargs)


def _tts_state():
    st = _DEPS.get("TTS_STATE")
    return st if isinstance(st, dict) else None


def _wait_playback(part, started_at, my_seq):
    """手机 /play 是立即返回（异步播放）的：按音频时长估算等待到播完，
    期间维护 TTS_STATE 为 playing；若被停止或外部打断则提前退出。"""
    elapsed = time.time() - started_at
    dur = max(2.0, len(part) / 5200.0) + 0.6
    remain = dur - elapsed
    if remain <= 0.1:
        return
    tts = _tts_state()
    end_t = time.time() + remain
    while time.time() < end_t:
        if _stopped(my_seq):
            break
        # 外部打断（例如宿主把 TTS_STATE 置回 idle）时提前结束
        if tts is not None and tts.get("stage") == "idle" and (time.time() - started_at) > 0.8:
            break
        time.sleep(0.2)


def _brief_worker(force=False):
    my_seq = _get_stop_seq()
    tts = _tts_state()
    try:
        gen = generate_brief(force=force)
        if not gen.get("ok"):
            with _STATE_LOCK:
                BRIEF_STATE["last_err"] = gen.get("err") or "早报生成失败"
            return
        text = gen.get("text") or ""
        if not text:
            with _STATE_LOCK:
                BRIEF_STATE["last_err"] = "早报生成失败：内容为空"
            return

        # 写进聊天 feed
        try:
            feed_add = _DEPS.get("feed_add")
            if callable(feed_add):
                feed_add("ai", text, "今日早报")
        except Exception:
            pass

        if _stopped(my_seq):
            return

        if tts is not None:
            tts["stage"] = "synthesizing"
            tts["err"] = ""

        rate, pitch = "-8%", "-2Hz"
        parts = []
        try:
            parts = [_synth(text, rate=rate, pitch=pitch)]
        except Exception:
            # 仅在整段合成报错（如文本过长）时按句号切成两半各合成一次
            halves = _split_text_half(text)
            if len(halves) < 2 or not halves[0] or not halves[1]:
                raise
            parts = [
                _synth(halves[0], rate=rate, pitch=pitch),
                _synth(halves[1], rate=rate, pitch=pitch),
            ]

        if _stopped(my_seq):
            return

        # 打断旧播报并清队列
        try:
            bump = _DEPS.get("bump_speak_gen")
            if callable(bump):
                bump()
        except Exception:
            pass
        try:
            _post_phone("/queue_clear", payload={}, timeout=4)
        except Exception:
            pass

        with _STATE_LOCK:
            BRIEF_STATE["playing"] = True
        if tts is not None:
            tts["stage"] = "playing"
            tts["err"] = ""

        try:
            for idx, part in enumerate(parts):
                if _stopped(my_seq):
                    break
                if idx > 0:
                    try:
                        _post_phone("/queue_clear", payload={}, timeout=4)
                    except Exception:
                        pass
                    if tts is not None:
                        tts["stage"] = "playing"
                started_at = time.time()
                last_play_err = None
                for _attempt in range(4):
                    if _stopped(my_seq):
                        break
                    try:
                        _post_phone("/play", raw_bytes=part, timeout=25)
                        last_play_err = None
                        break
                    except Exception as _pe:
                        last_play_err = _pe
                        time.sleep(2.5)
                if last_play_err is not None:
                    raise last_play_err
                _wait_playback(part, started_at, my_seq)
                if idx < len(parts) - 1 and not _stopped(my_seq):
                    time.sleep(0.3)
        finally:
            with _STATE_LOCK:
                BRIEF_STATE["playing"] = False
            if tts is not None and tts.get("stage") in ("playing", "synthesizing"):
                tts["stage"] = "idle"
    except Exception as e:
        with _STATE_LOCK:
            BRIEF_STATE["last_err"] = str(e)[:200]
    finally:
        with _STATE_LOCK:
            BRIEF_STATE["playing"] = False
            BRIEF_STATE["running"] = False
        if tts is not None and tts.get("stage") in ("playing", "synthesizing"):
            tts["stage"] = "idle"


def start_brief_async(force=False):
    """异步启动生成 + 播报；防并发。"""
    with _STATE_LOCK:
        if BRIEF_STATE["running"]:
            return {"ok": True, "already": True}
        BRIEF_STATE["running"] = True
        BRIEF_STATE["playing"] = False
        BRIEF_STATE["last_err"] = ""
    try:
        t = threading.Thread(target=_brief_worker, args=(bool(force),), daemon=True)
        t.start()
    except Exception as e:
        with _STATE_LOCK:
            BRIEF_STATE["running"] = False
            BRIEF_STATE["playing"] = False
            BRIEF_STATE["last_err"] = "早报启动失败：" + str(e)[:120]
        return {"ok": False, "err": BRIEF_STATE["last_err"]}
    return {"ok": True, "started": True}


def stop_brief():
    """停止早报播报：打断播报代际 + 清手机队列。"""
    _bump_stop_seq()
    try:
        bump = _DEPS.get("bump_speak_gen")
        if callable(bump):
            bump()
    except Exception:
        pass
    try:
        _post_phone("/queue_clear", payload={}, timeout=4)
    except Exception:
        pass
    return {"ok": True}


def get_status():
    """返回当前早报状态与最近生成的早报全文。"""
    today = _today_str()
    cache = _read_cache()
    has_today = bool(
        cache and cache.get("date") == today and (cache.get("text") or "").strip()
    )
    text = _LAST_TEXT
    if not text and cache:
        text = cache.get("text") or ""
    with _STATE_LOCK:
        running = bool(BRIEF_STATE["running"])
        playing = bool(BRIEF_STATE["playing"])
        err = BRIEF_STATE["last_err"] or ""
    return {
        "ok": True,
        "running": running,
        "playing": playing,
        "has_today_cache": has_today,
        "text": text or "",
        "err": err,
    }
