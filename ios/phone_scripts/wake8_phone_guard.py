# -*- coding: utf-8 -*-
"""iPhone7 本地 8 点叫早兜底守护（独立于 PC 运行）：
- 07:59:20 起持有屏幕常亮断言并两次拉起 DaosApp 到前台
- 08:00 起轮询 PC 8899 /api/wake8_status：
  * PC 正在主导叫人（25 秒内刚播过一句）或扬声器正在响 -> 静默旁观，不抢话
  * PC 宕机 / 断网 / 超过 25 秒没出声 -> 自动用手机本地预生成 MP3 按节奏轻柔喊人
- 收到 PC done / 本地停止标记 / enabled=False -> 立刻停外放并结束本轮
支持环境变量 W8_GUARD_CONF 指定配置文件、W8_GUARD_DRY_RUN=1 静音模拟测试。
"""
import json, os, time, ctypes, urllib.request, subprocess

CONF_PATH = os.environ.get("W8_GUARD_CONF", "/var/root/wake8_phone_conf.json")
DONE_FLAG = os.environ.get("W8_GUARD_DONE", "/var/tmp/wake8_done_flag")
STATUS_PATH = os.environ.get("W8_GUARD_STATUS", "/var/tmp/wake8_guard_status.json")
DRY_RUN = os.environ.get("W8_GUARD_DRY_RUN", "0") == "1"
WAV_DIR = "/var/root/wake8_wavs"
PHRASES_COUNT = 8

# 持有防息屏断言，保证识醒相机可用
_iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
_cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
_iokit.IOPMAssertionCreateWithName.restype = ctypes.c_int
_iokit.IOPMAssertionCreateWithName.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
_cf.CFStringCreateWithCString.restype = ctypes.c_void_p
_cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
_aid = ctypes.c_uint32(0)

def _hold_assertion():
    global _aid
    if _aid.value:
        return
    try:
        t = _cf.CFStringCreateWithCString(None, b"PreventUserIdleDisplaySleep", 0x08000100)
        n = _cf.CFStringCreateWithCString(None, b"Daos-Wake8-Screen-Keep", 0x08000100)
        r = _iokit.IOPMAssertionCreateWithName(t, 255, n, ctypes.byref(_aid))
        if r != 0:
            _aid.value = 0
    except Exception:
        pass

def _http_json(url, timeout=3.0):
    with urllib.request.urlopen(urllib.request.Request(url), timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))

def _post_spk(path, obj=None, timeout=8.0):
    data = json.dumps(obj or {}).encode("utf-8") if obj is not None else b""
    req = urllib.request.Request("http://127.0.0.1:8898" + path, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore") or "{}")

def speaker_busy():
    try:
        d = _http_json("http://127.0.0.1:8898/", timeout=2.0)
        return bool((d.get("state") or {}).get("current_playing"))
    except Exception:
        return False

def fetch_pc_status():
    _PC_IP = os.environ.get("DAOS_PC_IP", "127.0.0.1")
    for url in (f"http://{_PC_IP}:8899/api/wake8_status", "http://127.0.0.1:8899/api/wake8_status"):
        try:
            return _http_json(url, timeout=3.0)
        except Exception:
            continue
    return None

def write_status(obj):
    obj["ts"] = time.time()
    obj["pid"] = os.getpid()
    obj["dry_run"] = DRY_RUN
    try:
        tmp = STATUS_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, STATUS_PATH)
    except Exception:
        pass

def uiopen_daos():
    if DRY_RUN:
        return
    try:
        env = dict(os.environ)
        env["PATH"] = "/var/jb/usr/bin:/var/jb/bin:/usr/bin:/bin:" + env.get("PATH", "")
        subprocess.Popen(["/var/jb/usr/bin/uiopen", "--bundleid", "com.daos.companion"],
                         env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass

def is_done_for(target_ts):
    try:
        return os.path.exists(DONE_FLAG) and os.path.getmtime(DONE_FLAG) >= (target_ts - 1.0)
    except Exception:
        return False

def mark_done_flag():
    try:
        open(DONE_FLAG, "w").write(str(time.time()))
    except Exception:
        pass

def main():
    last_uiopen_key = ""
    last_pull_ts = 0.0
    next_local_play_at = 0.0
    local_plays = 0
    pc_reachable = False
    not_driving_since = None
    mode = "init"
    while True:
        try:
            conf = {}
            if os.path.exists(CONF_PATH):
                try:
                    conf = json.load(open(CONF_PATH))
                except Exception:
                    conf = {}
            target_ts = float(conf.get("target_ts") or 0.0)
            now = time.time()
            enabled = bool(conf.get("enabled", False))

            if not enabled or target_ts <= 0:
                mode = "disabled_idle"
                write_status({"state": mode})
                time.sleep(4.0)
                continue

            # 到点前窗口：预拉起 App 并常亮屏幕
            if target_ts - 45 <= now < target_ts:
                _hold_assertion()
                key = conf.get("date", "") + conf.get("hm", "")
                if key != last_uiopen_key or now - last_pull_ts >= 18:
                    uiopen_daos()
                    last_uiopen_key = key
                    last_pull_ts = now
                mode = "prearm_window"
                write_status({"state": mode, "remaining_sec": int(max(0, target_ts - now)), "target_ts": target_ts})
                time.sleep(2.0)
                continue

            if now < target_ts - 45:
                write_status({"state": "waiting", "remaining_sec": int(target_ts - now), "target_ts": target_ts})
                time.sleep(5.0)
                continue

            # now >= target_ts：本轮叫早时段
            if is_done_for(target_ts):
                mode = "done_for_today"
                try:
                    if not DRY_RUN:
                        _post_spk("/queue_clear", {}, timeout=4)
                except Exception:
                    pass
                write_status({"state": mode, "local_plays": local_plays})
                time.sleep(5.0)
                continue

            # 检查 PC 是否在正常主导叫早
            pc_st = fetch_pc_status()
            pc_reachable = bool(pc_st)
            if pc_st and pc_st.get("state") == "done":
                mark_done_flag()
                try:
                    if not DRY_RUN:
                        _post_spk("/queue_clear", {}, timeout=4)
                except Exception:
                    pass
                write_status({"state": "done_by_pc", "pc_state": pc_st.get("state")})
                time.sleep(5.0)
                continue

            pc_driving = bool(pc_st and pc_st.get("active") and pc_st.get("state") in ("prearmed", "ringing"))
            _hold_assertion()

            if pc_driving:
                not_driving_since = None
            else:
                if not_driving_since is None:
                    not_driving_since = now

            # 若 App 还没到前台，每 25s 补一次拉起
            if now - last_pull_ts > 25:
                uiopen_daos()
                last_pull_ts = now

            # 铁律：只要 PC 在线且处于 prearmed/ringing，本地守护绝不抢话，只旁观守屏幕
            if pc_driving:
                mode = "watch_pc_driving"
                write_status({"state": mode, "pc_plays": pc_st.get("plays_count"), "local_plays": local_plays, "pc_reachable": pc_reachable})
                time.sleep(2.5)
                continue

            # PC 未在主导时，必须连续超过 15 秒未主导才启动本地兜底（防切换瞬间误触发）
            if now - not_driving_since < 15.0:
                mode = "grace_wait_pc"
                write_status({"state": mode, "grace_left": round(15.0 - (now - not_driving_since), 1), "local_plays": local_plays, "pc_reachable": pc_reachable})
                time.sleep(1.5)
                continue

            if now < next_local_play_at:
                mode = "fallback_gap_wait"
                write_status({"state": mode, "next_in_sec": round(next_local_play_at - now, 1), "local_plays": local_plays, "pc_reachable": pc_reachable})
                time.sleep(1.5)
                continue

            if speaker_busy():
                mode = "speaker_already_busy"
                write_status({"state": mode, "local_plays": local_plays, "pc_reachable": pc_reachable})
                time.sleep(1.5)
                continue

            # 进入本地兜底发声：播放预合成的轻柔慢速 MP3（Dry-run 下只记录不发声）
            idx = (local_plays * 3 + 1) % PHRASES_COUNT
            path = os.path.join(WAV_DIR, "phrase_%d.mp3" % idx)
            dur = 5.5
            if DRY_RUN:
                mode = "DRY_RUN_would_play_local"
                local_plays += 1
                write_status({"state": mode, "would_play": path, "local_plays": local_plays})
                # dry-run 下模拟推进间隔
                next_local_play_at = time.time() + 4.0
                time.sleep(1.0)
                continue

            if not os.path.exists(path):
                mode = "missing_local_wav"
                write_status({"state": mode, "missing": path})
                next_local_play_at = time.time() + 6.0
                time.sleep(2.0)
                continue

            try:
                d = _post_spk("/local_play", {"path": path}, timeout=10)
                dur = float(((d.get("state") or {}).get("last_len")) or 5.5)
            except Exception as ex:
                dur = 5.5
                mode = "local_play_err:" + str(ex)[:40]
            local_plays += 1
            next_local_play_at = time.time() + max(2.5, min(15.0, dur)) + 7.5
            mode = "fallback_local_played"
            write_status({"state": mode, "last_file": os.path.basename(path), "last_dur": round(dur, 2), "local_plays": local_plays, "pc_reachable": pc_reachable})
            time.sleep(1.0)
        except Exception as ex_outer:
            write_status({"state": "outer_err", "err": str(ex_outer)[:80]})
            time.sleep(3.0)

if __name__ == "__main__":
    main()
