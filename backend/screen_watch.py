# -*- coding: utf-8 -*-
"""电脑屏幕视觉搭子（让「搭子」小云看电脑屏幕并吐槽/解答问题）。

独立模块：import 时不做任何阻塞操作，由主服务调用 init(deps) 注入依赖后使用。
对外主要接口：
    init(deps)
    grab_screen_b64()
    is_screen_changed(new_gray, prev_gray, threshold=2.5)
    analyze_screen(b64, question=None, is_auto=False)
    speak_line(text)
    set_auto(enabled, interval=30)
    get_status()
    do_manual_look(question=None)
"""

import base64
import io
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

import config as _cfg

# ---------- 视觉接口配置（与主服务保持一致） ----------
VL_URL = "https://maas-api.antdigital.com/v1/chat/completions"
VL_MODEL = "lingsante-3.1-air-vl"
CRED_PATH = _cfg.DSH_CREDENTIALS_FILE

# ---------- 模块运行状态 ----------
_DEPS = {
    "edge_tts_mp3": None,
    "post_phone": None,
    "feed_add": None,
    "bump_speak_gen": None,
    "mic_http": None,
    "TTS_STATE": {},
    "VL": {},
    "BASE_DIR": "",
}

_STATE_LOCK = threading.RLock()

# 播报期间为 True（自动看屏循环据此避让）
speaking = False

# 内部播报代际：新的播报会打断旧的播报等待
_SPEAK_GEN = [0]

# 最近一次截图的 640 宽 q60 缩略图（供前端预览）
_LAST_THUMB_B64 = ""

# 最近一次分析结果
LAST_RESULT = {
    "last_text": "",
    "last_ts": 0.0,
    "last_b64_thumb": "",
    "last_error": "",
    "last_mode": "",
    "last_spoken": "",
}

# 自动看屏状态
AUTO = {
    "enabled": False,
    "interval": 30,
    "prev_gray": None,
    "thread": None,
    "stop_event": None,
    "gen": 0,
}

# 手动看屏防重入
_MANUAL_LOCK = threading.Lock()


def init(deps):
    """注入主服务依赖。deps 至少包含：
    edge_tts_mp3, post_phone, feed_add, bump_speak_gen, TTS_STATE, VL, BASE_DIR
    """
    deps = deps or {}
    _DEPS["edge_tts_mp3"] = deps.get("edge_tts_mp3")
    _DEPS["post_phone"] = deps.get("post_phone")
    _DEPS["feed_add"] = deps.get("feed_add")
    _DEPS["bump_speak_gen"] = deps.get("bump_speak_gen")
    _DEPS["mic_http"] = deps.get("mic_http")
    _DEPS["TTS_STATE"] = deps.get("TTS_STATE") if isinstance(deps.get("TTS_STATE"), dict) else {}
    _DEPS["VL"] = deps.get("VL") if isinstance(deps.get("VL"), dict) else {}
    _DEPS["BASE_DIR"] = deps.get("BASE_DIR") or ""
    return {"ok": True}


# ---------- 截屏 ----------
def grab_screen_b64():
    """截全屏并等比缩放到宽 1280 存 JPEG(q75)。

    返回 (base64_str, small_gray_list)；
    small_gray_list 为 64x36 灰度缩略图像素列表，用于画面差异检测。
    截屏失败（如锁屏）时优雅返回 (None, "截屏失败：...")，不抛异常。
    """
    global _LAST_THUMB_B64
    try:
        from PIL import Image, ImageGrab
        img = ImageGrab.grab()
    except Exception as e:
        return None, "截屏失败：" + str(e)[:120]

    try:
        if img.mode != "RGB":
            img = img.convert("RGB")
        w, h = img.size
        if not w or not h:
            return None, "截屏失败：截图尺寸无效"

        new_h = max(1, int(round(h * 1280.0 / w)))
        big = img.resize((1280, new_h), Image.LANCZOS)
        buf = io.BytesIO()
        big.save(buf, format="JPEG", quality=75)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")

        small = img.convert("L").resize((64, 36), Image.BILINEAR)
        gray = list(small.tobytes())

        # 另存一份 640 宽 q60 缩略图供前端预览
        try:
            tw = 640
            th = max(1, int(round(h * 640.0 / w)))
            thumb = img.resize((tw, th), Image.LANCZOS)
            tbuf = io.BytesIO()
            thumb.save(tbuf, format="JPEG", quality=60)
            _LAST_THUMB_B64 = base64.b64encode(tbuf.getvalue()).decode("ascii")
        except Exception:
            _LAST_THUMB_B64 = b64

        return b64, gray
    except Exception as e:
        return None, "截屏处理失败：" + str(e)[:120]


def is_screen_changed(new_gray, prev_gray, threshold=2.5):
    """计算两灰度列表的平均绝对差，大于 threshold 返回 True。"""
    if not isinstance(new_gray, (list, tuple)) or not isinstance(prev_gray, (list, tuple)):
        return True
    if not new_gray or not prev_gray or len(new_gray) != len(prev_gray):
        return True
    total = 0
    for a, b in zip(new_gray, prev_gray):
        try:
            total += abs(float(a) - float(b))
        except Exception:
            return True
    avg = total / float(len(new_gray))
    return avg > float(threshold)


# ---------- 视觉分析 ----------
def _get_ant_key():
    if _cfg.ANTDIGITALL_API_KEY:
        return _cfg.ANTDIGITALL_API_KEY
    if not CRED_PATH:
        return ""
    try:
        import yaml
        with open(CRED_PATH, "r", encoding="utf-8") as f:
            cred = yaml.safe_load(f) or {}
        return str((cred.get("refs", {}) or {}).get("ANTDIGITALL_API_KEY", "") or "")
    except Exception:
        # yaml 不可用时退化为简单文本解析
        try:
            with open(CRED_PATH, "r", encoding="utf-8") as f:
                txt = f.read()
            m = re.search(r"ANTDIGITALL_API_KEY\s*:\s*['\"]?([^'\"\s#]+)", txt)
            return m.group(1) if m else ""
        except Exception:
            return ""


def _build_prompt(question=None, is_auto=False):
    if is_auto:
        p = ("你是老大的损友语音搭子『小云』，现在自动瞟了一眼老大的电脑屏幕。"
             "只在屏幕有值得搭话的新内容（报错、卡关、有趣画面）时回一句话，"
             "口语化、简短（80字以内）、损友口吻但有用；"
             "画面无聊、正常刷网页/聊天或跟上次没差，就严格只回两个字：跳过。"
             "不要输出任何多余解释、markdown、列表或 emoji。")
        if question:
            p += "另外老大问：" + str(question) + "，若画面值得回答就结合屏幕简短回答。"
        return p
    if question:
        return ("你是老大的损友语音搭子『小云』，现在正看着老大的电脑屏幕。"
                "老大问：" + str(question) + "。请结合屏幕内容回答："
                "口语化、简短（120字以内）、损友口吻但有用，别堆客套话。"
                "不要输出 markdown、列表、代码块或 emoji，直接输出要说的话本身。")
    return ("你是老大的损友语音搭子『小云』，现在正看着老大的电脑屏幕。"
            "观察屏幕当前在干啥（代码、游戏、视频、聊天等），"
            "给出 1~2 句有意思的观察/吐槽或实用提醒（80字以内），口语化、损友口吻。"
            "如果是代码报错或写代码场景，顺带指出最显眼的一个问题。"
            "不要输出 markdown、列表、代码块或 emoji，直接输出要说的话本身。")


def analyze_screen(b64, question=None, is_auto=False):
    """调用蚂蚁视觉接口看屏幕，返回模型文本。失败抛 RuntimeError。"""
    key = _get_ant_key()
    if not key:
        raise RuntimeError("缺少 ANTDIGITALL_API_KEY")
    if not b64:
        raise RuntimeError("截屏数据为空")

    img_url = str(b64)
    if not img_url.startswith("data:"):
        img_url = "data:image/jpeg;base64," + img_url

    prompt = _build_prompt(question=question, is_auto=is_auto)
    messages = [{"role": "user", "content": [
        {"type": "text", "text": prompt},
        {"type": "image_url", "image_url": {"url": img_url}},
    ]}]
    body = {
        "model": VL_MODEL,
        "messages": messages,
        "max_tokens": 300,
        "thinking": {"type": "disabled"},
    }

    last_err = ""
    for attempt in range(2):
        req = urllib.request.Request(
            VL_URL,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                d = json.loads(resp.read().decode("utf-8", "ignore"))
            choices = d.get("choices") or []
            if not choices:
                return ""
            content = (choices[0].get("message") or {}).get("content") or ""
            if isinstance(content, list):
                parts = []
                for p in content:
                    if isinstance(p, dict):
                        parts.append(str(p.get("text", "")))
                    else:
                        parts.append(str(p))
                content = "".join(parts)
            return str(content).strip()
        except urllib.error.HTTPError as e:
            ebody = ""
            try:
                ebody = e.read().decode("utf-8", "ignore")
            except Exception:
                pass
            last_err = "视觉接口 HTTP %s: %s" % (e.code, ebody[:100])
            if attempt == 0 and (e.code == 400 or "thinking" in ebody.lower()):
                body.pop("thinking", None)
                continue
            raise RuntimeError(last_err)
        except Exception as e:
            last_err = "视觉接口异常: " + str(e)[:120]
            if attempt == 0 and "thinking" in str(e).lower():
                body.pop("thinking", None)
                continue
            raise RuntimeError(last_err)
    raise RuntimeError(last_err or "视觉接口失败")


def _clean_answer(text):
    t = str(text or "").strip()
    # 去掉模型偶尔包在最外层的引号
    for _ in range(2):
        if len(t) >= 2 and ((t[0] == '"' and t[-1] == '"') or
                            (t[0] == "'" and t[-1] == "'") or
                            (t[0] == "“" and t[-1] == "”") or
                            (t[0] == "‘" and t[-1] == "’")):
            t = t[1:-1].strip()
    return t


# ---------- 播报 ----------
def speak_line(text):
    """整段合成 TTS 并推手机播报，同时写入 feed。"""
    global speaking
    text = str(text or "").strip()
    if not text:
        return False

    edge_tts_mp3 = _DEPS.get("edge_tts_mp3")
    post_phone = _DEPS.get("post_phone")
    feed_add = _DEPS.get("feed_add")
    bump_speak_gen = _DEPS.get("bump_speak_gen")
    tts_state = _DEPS.get("TTS_STATE") or {}

    _SPEAK_GEN[0] += 1
    my_gen = _SPEAK_GEN[0]

    try:
        if callable(bump_speak_gen):
            bump_speak_gen()
    except Exception:
        pass

    with _STATE_LOCK:
        speaking = True

    try:
        if callable(feed_add):
            try:
                feed_add("ai", text, "看屏搭子")
            except Exception:
                pass

        tts_state["stage"] = "synthesizing"
        try:
            tts_state["err"] = ""
        except Exception:
            pass

        # 清掉手机里可能残留的旧播报队列
        if callable(post_phone):
            try:
                post_phone("/queue_clear", payload={}, timeout=4)
            except Exception:
                pass

        if not callable(edge_tts_mp3) or not callable(post_phone):
            return False

        # 整段合成，不切碎、不截断
        audio = edge_tts_mp3(text)
        if not audio or my_gen != _SPEAK_GEN[0]:
            return False

        tts_state["stage"] = "playing"
        post_phone("/play", raw_bytes=audio, timeout=20)

        # 按音频长度估算播放时长，期间保持 speaking=True 防止自动看屏抢麦
        dur = max(2.0, len(audio) / 5200.0) + 0.6
        end_t = time.time() + dur
        while time.time() < end_t:
            if my_gen != _SPEAK_GEN[0]:
                break
            time.sleep(0.2)
        return True
    except Exception as e:
        try:
            tts_state["err"] = str(e)[:120]
        except Exception:
            pass
        return False
    finally:
        with _STATE_LOCK:
            if my_gen == _SPEAK_GEN[0]:
                speaking = False
                try:
                    if tts_state.get("stage") in ("playing", "synthesizing"):
                        tts_state["stage"] = "idle"
                except Exception:
                    pass


# ---------- 自动看屏 ----------
def _set_last_result(**kwargs):
    with _STATE_LOCK:
        LAST_RESULT.update(kwargs)


def _auto_tick():
    """自动看屏单轮逻辑，返回本轮结果标记（便于测试）。"""
    tts_state = _DEPS.get("TTS_STATE") or {}
    vl = _DEPS.get("VL") or {}

    vl = _DEPS.get("VL") or {}
    if vl.get("active"):
        return "vl_active"
    if speaking:
        return "busy_speaking"
    if tts_state.get("stage") in ("playing", "synthesizing"):
        return "busy_tts"
    if vl.get("stage") in ("listening", "thinking", "speaking", "proactive"):
        return "busy_vl"

    b64, gray = grab_screen_b64()
    if not b64 or not isinstance(gray, (list, tuple)):
        _set_last_result(last_error=str(gray or "截屏失败"), last_ts=time.time())
        return "grab_error"
    _set_last_result(last_b64_thumb=_LAST_THUMB_B64, last_error="")

    prev = AUTO.get("prev_gray")
    changed = is_screen_changed(gray, prev)
    AUTO["prev_gray"] = gray
    if not changed:
        return "unchanged"

    try:
        text = _clean_answer(analyze_screen(b64, question=None, is_auto=True))
    except Exception as e:
        _set_last_result(last_error=str(e)[:120], last_ts=time.time())
        return "analyze_error"

    _set_last_result(last_text=text, last_ts=time.time(), last_mode="auto")
    if not text or text.startswith("跳过"):
        return "skip"

    _set_last_result(last_spoken=text)
    speak_line(text)
    return "spoke"


def _auto_loop(stop_event, gen):
    while not stop_event.is_set():
        try:
            interval = max(15, int(AUTO.get("interval") or 30))
        except Exception:
            interval = 30
        if stop_event.wait(interval):
            break
        if not AUTO.get("enabled") or AUTO.get("gen") != gen:
            break
        try:
            _auto_tick()
        except Exception as e:
            _set_last_result(last_error=str(e)[:120])


def set_auto(enabled, interval=30):
    """开关自动看屏。interval 最小 15 秒。"""
    try:
        interval = int(interval)
    except Exception:
        interval = 30
    if interval < 15:
        interval = 15

    with _STATE_LOCK:
        AUTO["interval"] = interval
        if not enabled:
            AUTO["enabled"] = False
            AUTO["gen"] += 1
            ev = AUTO.get("stop_event")
            if ev is not None:
                try:
                    ev.set()
                except Exception:
                    pass
            AUTO["stop_event"] = None
            AUTO["thread"] = None
            return {"ok": True, "auto": False, "interval": interval}

        already = bool(AUTO.get("enabled")) and AUTO.get("thread") is not None and AUTO["thread"].is_alive()
        AUTO["enabled"] = True
        if not already:
            AUTO["gen"] += 1
            gen = AUTO["gen"]
            ev = threading.Event()
            AUTO["stop_event"] = ev
            AUTO["prev_gray"] = None
            th = threading.Thread(target=_auto_loop, args=(ev, gen), daemon=True, name="screen_auto_watch")
            AUTO["thread"] = th
            th.start()
        return {"ok": True, "auto": True, "interval": interval}


def get_status():
    with _STATE_LOCK:
        return {
            "auto": bool(AUTO.get("enabled")),
            "interval": int(AUTO.get("interval") or 30),
            "last_text": str(LAST_RESULT.get("last_text") or ""),
            "last_ts": float(LAST_RESULT.get("last_ts") or 0.0),
            "last_b64_thumb": str(LAST_RESULT.get("last_b64_thumb") or _LAST_THUMB_B64 or ""),
        }


# ---------- 手动看屏 ----------
def do_manual_look(question=None):
    """立即截屏分析（同步等视觉文本），随后起后台线程播报。"""
    if not _MANUAL_LOCK.acquire(blocking=False):
        return {"ok": True, "text": "正在看屏幕，稍等播报"}

    try:
        b64, gray = grab_screen_b64()
        if not b64 or not isinstance(gray, (list, tuple)):
            err = str(gray or "截屏失败")
            _set_last_result(last_error=err, last_ts=time.time(), last_mode="manual")
            return {"ok": False, "text": err}

        _set_last_result(last_b64_thumb=_LAST_THUMB_B64, last_error="")
        # 手动看屏也更新自动对比基准，避免自动循环立刻重复播报同一画面
        AUTO["prev_gray"] = gray

        try:
            text = _clean_answer(analyze_screen(b64, question=question, is_auto=False))
        except Exception as e:
            err = str(e)[:120]
            _set_last_result(last_error=err, last_ts=time.time(), last_mode="manual")
            return {"ok": False, "text": "看屏失败：" + err}

        if not text:
            text = "屏幕我看了，暂时没啥好吐槽的。"

        _set_last_result(last_text=text, last_ts=time.time(), last_mode="manual",
                         last_spoken=text)
    finally:
        _MANUAL_LOCK.release()

    # 播报异步完成，不阻塞 HTTP 返回
    try:
        threading.Thread(target=speak_line, args=(text,), daemon=True,
                         name="screen_manual_speak").start()
    except Exception:
        pass
    return {"ok": True, "text": text}
