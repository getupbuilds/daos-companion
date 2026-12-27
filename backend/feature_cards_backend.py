# -*- coding: utf-8 -*-
"""后端功能卡：听歌统计、军团沙盘与后台监听守护。

本模块仅做本地持久化与进程调度；导入时不会启动线程，也不会发起网络请求。
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

import psutil
import yaml


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_DEFAULT_HISTORY_FILE = os.path.join(BASE_DIR, "listen_history.json")
_DEFAULT_BOARD_FILE = os.path.join(BASE_DIR, "legion_board.json")

HISTORY_FILE = _DEFAULT_HISTORY_FILE
BOARD_FILE = _DEFAULT_BOARD_FILE

CREATE_NO_WINDOW = 0x08000000

HISTORY_CACHE_TTL = 8.0
LISTEN_TICK_SEC = 5.0
LISTEN_SAVE_EVERY_SEC = 15.0
PLAY_COUNT_THRESHOLD_SEC = 15.0
INACTIVE_RESET_SEC = 30.0
RETENTION_DAYS = 45

import config as _cfg

DOWNLOADS_DIR = _cfg.DOWNLOADS_DIR
DSH_CREDENTIALS_FILE = _cfg.DSH_CREDENTIALS_FILE
NODE_EXE = _cfg.NODE_EXE
DSH_BIN = _cfg.DSH_BIN
CODEBUDDY_BIN = _cfg.CODEBUDDY_BIN

DSH_CMD = [p for p in (NODE_EXE, DSH_BIN, "--profile", "headless") if p]
if _cfg.DSH_PATCH_YML:
    DSH_CMD += ["--patch", _cfg.DSH_PATCH_YML]
DSH_CMD += ["--permission-mode", "workspace-write", "-"]
WB_BIN = CODEBUDDY_BIN
MUSIC_FORTUNE_PROMPT = (
    "禁止使用任何工具，不要读文件不要写文件，直接以损友又带点文艺的口吻写一句 "
    "45 字以内的今日听歌运势签（老大爱听方大同陶喆 R&B、草东摇滚和陈粒民谣），"
    "只输出这一句签文，不要引号不要 markdown"
)

PRESET_TITLES = {
    "battle_brief": "军团战报",
    "dl_scan": "下载目录体检",
    "music_fortune": "今日听歌运势签",
}

GENRE_ORDER = [
    ("R&B", "#0a84ff", ["陶喆", "方大同", "单依纯", "袁娅维", "余佳运", "Bruno Mars", "The Weeknd", "Chris Brown"]),
    ("摇滚", "#ff453a", ["草东", "万能青年旅店", "万青", "回春丹", "犬儒", "哪吒乐队", "当代电影大师", "痛仰", "新裤子", "二手玫瑰"]),
    ("民谣", "#30d158", ["陈粒", "赵雷", "宋冬野", "马頔", "房东的猫", "隔壁老樊"]),
    ("流行/其他", "#ff9f0a", []),
]


def _history_path() -> str:
    if HISTORY_FILE != _DEFAULT_HISTORY_FILE:
        return HISTORY_FILE
    return os.path.join(BASE_DIR, "listen_history.json")


def _board_path() -> str:
    if BOARD_FILE != _DEFAULT_BOARD_FILE:
        return BOARD_FILE
    return os.path.join(BASE_DIR, "legion_board.json")


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        number = float(value)
        if math.isnan(number) or math.isinf(number):
            return default
        return number
    except (TypeError, ValueError):
        return default


def _to_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _read_json_file(path: str, default: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError, TypeError):
        return default


def _atomic_write_json(path: str, payload: Any) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp_path = "{}.{}.{}.{}.tmp".format(
        path, os.getpid(), threading.get_ident(), uuid.uuid4().hex[:8]
    )
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _read_text_file(path: str) -> str:
    try:
        with open(path, "rb") as handle:
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


# ---------------------------------------------------------------------------
# 听歌记录持久化与统计
# ---------------------------------------------------------------------------

_history_lock = threading.RLock()
_HISTORY_CACHE_LOCK = threading.Lock()
_HISTORY_CACHE: Dict[str, Any] = {
    "path": None,
    "sig": None,
    "ts": 0.0,
    "data": None,
}


def _reset_ears_cache() -> None:
    with _HISTORY_CACHE_LOCK:
        _HISTORY_CACHE.update({"path": None, "sig": None, "ts": 0.0, "data": None})


def _normalise_history(raw: Any) -> Dict[str, Any]:
    sessions: List[Dict[str, Any]] = []
    if isinstance(raw, dict) and isinstance(raw.get("sessions"), list):
        for item in raw["sessions"]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            date_str = str(item.get("date") or "").strip()
            if not date_str:
                continue
            sessions.append(
                {
                    "date": date_str,
                    "title": title,
                    "artist": str(item.get("artist") or "").strip(),
                    "sec": max(0.0, _to_float(item.get("sec"), 0.0)),
                    "plays": max(0, _to_int(item.get("plays"), 0)),
                    "updated": _to_float(item.get("updated"), time.time()),
                }
            )
    return {"sessions": sessions}


def _read_history_file(path: str) -> Dict[str, Any]:
    raw = _read_json_file(path, {"sessions": []})
    return _normalise_history(raw)


def _merge_history_sessions(sessions: List[Dict[str, Any]]) -> Dict[Tuple[str, str, str], Dict[str, Any]]:
    merged: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for item in sessions:
        key = (item["date"], item["title"], item["artist"])
        existing = merged.get(key)
        if existing is None:
            merged[key] = dict(item)
        else:
            existing["sec"] = float(existing.get("sec", 0.0)) + float(item.get("sec", 0.0))
            existing["plays"] = int(existing.get("plays", 0)) + int(item.get("plays", 0))
            existing["updated"] = max(
                _to_float(existing.get("updated"), 0.0),
                _to_float(item.get("updated"), 0.0),
            )
    return merged


def _prune_history_map(sessions: Dict[Tuple[str, str, str], Dict[str, Any]]) -> None:
    cutoff = datetime.now().date() - timedelta(days=RETENTION_DAYS - 1)
    for key in list(sessions.keys()):
        date_str = key[0]
        try:
            day = date.fromisoformat(date_str)
        except (ValueError, TypeError):
            del sessions[key]
            continue
        if day < cutoff:
            del sessions[key]


def _history_payload(sessions: Dict[Tuple[str, str, str], Dict[str, Any]]) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    for key in sorted(sessions.keys()):
        item = sessions[key]
        rows.append(
            {
                "date": str(item.get("date", key[0])),
                "title": str(item.get("title", key[1])),
                "artist": str(item.get("artist", key[2])),
                "sec": round(max(0.0, _to_float(item.get("sec"), 0.0)), 2),
                "plays": max(0, _to_int(item.get("plays"), 0)),
                "updated": round(_to_float(item.get("updated"), time.time()), 3),
            }
        )
    return {"sessions": rows}


def _file_signature(path: str) -> Optional[Tuple[int, int]]:
    try:
        stat = os.stat(path)
        return (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None


def _load_history_cached() -> Dict[str, Any]:
    path = _history_path()
    signature = _file_signature(path)
    now = time.monotonic()
    with _HISTORY_CACHE_LOCK:
        cache = _HISTORY_CACHE
        if (
            cache["data"] is not None
            and cache["path"] == path
            and cache["sig"] == signature
            and now - _to_float(cache["ts"], 0.0) < HISTORY_CACHE_TTL
        ):
            return cache["data"]

    data = _read_history_file(path)
    with _HISTORY_CACHE_LOCK:
        _HISTORY_CACHE.update(
            {"path": path, "sig": signature, "ts": time.monotonic(), "data": data}
        )
    return data


def _genre_for_artist(artist: str) -> str:
    text = str(artist or "").casefold()
    for name, _color, keywords in GENRE_ORDER:
        for keyword in keywords:
            if keyword.casefold() in text:
                return name
    return "流行/其他"


def get_ears_stats(range_type: str = "today") -> Dict[str, Any]:
    """返回 today / week 的听歌统计，字段结构供前端直接消费。"""
    rt = range_type if range_type in ("today", "week") else "today"
    today = datetime.now().date()
    if rt == "today":
        start_day = today
    else:
        start_day = today - timedelta(days=6)

    data = _load_history_cached()
    sessions = data.get("sessions", []) if isinstance(data, dict) else []

    valid_rows: List[Dict[str, Any]] = []
    for item in sessions:
        try:
            day = date.fromisoformat(str(item.get("date", "")))
        except (ValueError, TypeError):
            continue
        if day < start_day or day > today:
            continue
        sec = max(0.0, _to_float(item.get("sec"), 0.0))
        plays = max(0, _to_int(item.get("plays"), 0))
        if sec <= 0 and plays <= 0:
            continue
        row = dict(item)
        row["sec"] = sec
        row["plays"] = plays
        valid_rows.append(row)

    genre_sec: Dict[str, float] = {name: 0.0 for name, _c, _k in GENRE_ORDER}
    song_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    artist_map: Dict[str, Dict[str, Any]] = {}
    total_sec = 0.0

    for item in valid_rows:
        title = str(item.get("title") or "").strip()
        artist = str(item.get("artist") or "").strip()
        sec = float(item["sec"])
        plays = int(item["plays"])
        total_sec += sec

        genre = _genre_for_artist(artist)
        genre_sec[genre] = genre_sec.get(genre, 0.0) + sec

        song_key = (title, artist)
        song = song_map.get(song_key)
        if song is None:
            song_map[song_key] = {"title": title, "artist": artist, "sec": sec, "plays": plays}
        else:
            song["sec"] += sec
            song["plays"] += plays

        artist_row = artist_map.get(artist)
        if artist_row is None:
            artist_map[artist] = {"name": artist, "sec": sec, "plays": plays}
        else:
            artist_row["sec"] += sec
            artist_row["plays"] += plays

    genres: List[Dict[str, Any]] = []
    for name, color, _keywords in GENRE_ORDER:
        sec_value = genre_sec.get(name, 0.0)
        if total_sec > 0:
            pct = int(math.floor(sec_value / total_sec * 100.0 + 0.5))
        else:
            pct = 0
        genres.append(
            {
                "name": name,
                "pct": pct,
                "sec": int(round(sec_value)),
                "color": color,
            }
        )

    top_song: Optional[Dict[str, Any]] = None
    if song_map:
        best_song = max(
            song_map.values(),
            key=lambda row: (row["plays"], row["sec"], row["title"], row["artist"]),
        )
        top_song = {
            "title": best_song["title"],
            "artist": best_song["artist"],
            "plays": int(best_song["plays"]),
            "art_id": _lookup_cover_art_id(best_song["title"], best_song["artist"]),
        }

    top_artists: List[Dict[str, Any]] = []
    if artist_map:
        ranked_artists = sorted(
            artist_map.values(),
            key=lambda row: (-row["plays"], -row["sec"], row["name"]),
        )[:3]
        top_artists = [
            {"name": row["name"], "plays": int(row["plays"])}
            for row in ranked_artists
        ]

    return {
        "ok": True,
        "range": rt,
        "total_min": int(math.floor(total_sec / 60.0 + 0.5)),
        "song_count": len(song_map),
        "genres": genres,
        "top_song": top_song,
        "top_artists": top_artists,
        "note": "按听歌时长与有效播放实时统计",
    }


# ---------------------------------------------------------------------------
# 封面索引 & 手机端播放上报（v5 合并）
# ---------------------------------------------------------------------------
_PHONE_NP = {"data": {}, "ts": 0.0}
_PHONE_LOCK = threading.RLock()


def _cover_cache_dir() -> str:
    d = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cover_cache")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


_COVER_FETCH_TRIED = set()
_COVER_FETCH_LOCK = threading.Lock()

def _fetch_ne_cover_bg(title: str, artist: str) -> None:
    try:
        import urllib.request as _u, urllib.parse as _up, hashlib as _hl
        q = _up.quote((title + " " + artist).strip())
        req = _u.Request("https://music.163.com/api/search/get/web?csrf_token=&s=" + q + "&type=1&offset=0&limit=5", headers={"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/"})
        with _u.urlopen(req, timeout=8) as resp:
            sr = json.loads(resp.read().decode("utf-8", "ignore"))
        songs = ((sr or {}).get("result") or {}).get("songs") or []
        if not songs:
            return
        # 优先歌手名匹配的第一首
        best = songs[0]
        for s in songs:
            arts = " ".join(a.get("name", "") for a in (s.get("artists") or []))
            if artist and artist[:2] in arts:
                best = s; break
        pic = ""
        for s in [best] + list(songs):
            cand = ((s.get("album") or {}).get("picUrl") or (s.get("al") or {}).get("picUrl") or "").strip()
            if cand:
                pic = cand; best = s; break
        if not pic and (best.get("album") or {}).get("id"):
            _alb = (best.get("album") or {}).get("id")
            dreq = _u.Request("https://music.163.com/api/album/" + str(_alb), headers={"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/"})
            with _u.urlopen(dreq, timeout=8) as dr:
                dt = json.loads(dr.read().decode("utf-8", "ignore"))
            pic = (((dt.get("album") or {}).get("picUrl")) or "").strip()
        if not pic:
            _q2 = _up.quote((title + " " + artist).strip())
            _r3 = _u.Request("https://music.163.com/api/search/get/web?csrf_token=&s=" + _q2 + "&type=10&offset=0&limit=5", headers={"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/"})
            with _u.urlopen(_r3, timeout=8) as _r4:
                _sr3 = json.loads(_r4.read().decode("utf-8", "ignore"))
            for _al in ((_sr3.get("result") or {}).get("albums") or []):
                _p3 = (_al.get("picUrl") or "").strip()
                _an = _al.get("name") or ""
                if _p3 and (_an in title or title in _an or len(songs) > 0):
                    pic = _p3
                    if _an in title or title in _an or (_an and artist[:2] in str((_al.get("artist") or {}).get("name", ""))):
                        break
        if not pic:
            return
        pic_url = pic + "?param=400y400" if pic.startswith("http") else pic
        preq = _u.Request(pic_url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/"})
        with _u.urlopen(preq, timeout=10) as r2:
            raw = r2.read()
        if len(raw) < 1500:
            return
        aid = "ne_" + _hl.md5(raw).hexdigest()[:12]
        cdir = _cover_cache_dir()
        open(os.path.join(cdir, aid + ".jpg"), "wb").write(raw)
        with _COVER_FETCH_LOCK:
            idx_p = os.path.join(cdir, "index.json")
            idx = _read_json_file(idx_p, {})
            if not isinstance(idx, dict):
                idx = {}
            idx[(title or "").strip() + "|" + (artist or "").strip()] = aid
            idx[(title or "").strip()] = aid
            _atomic_write_json(idx_p, idx)
    except Exception:
        pass

def _lookup_cover_art_id(title: str, artist: str) -> str:
    try:
        idx_p = os.path.join(_cover_cache_dir(), "index.json")
        data = _read_json_file(idx_p, {})
        if isinstance(data, dict):
            k1 = (title or "").strip() + "|" + (artist or "").strip()
            if data.get(k1):
                return str(data[k1])
            k2 = (title or "").strip()
            if data.get(k2):
                return str(data[k2])
    except Exception:
        pass
    if title and (title, artist or "") not in _COVER_FETCH_TRIED:
        _COVER_FETCH_TRIED.add((title, artist or ""))
        try:
            threading.Thread(target=_fetch_ne_cover_bg, args=(title, artist or ""), daemon=True).start()
        except Exception:
            pass
    return ""


def report_phone_playback(payload: Any) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        return {"ok": False, "err": "payload must be dict"}
    title = str(payload.get("title") or "").strip()
    artist = str(payload.get("artist") or "").strip()
    status = str(payload.get("status") or "playing").strip().lower()
    with _PHONE_LOCK:
        _PHONE_NP["data"] = {"title": title, "artist": artist, "status": status}
        _PHONE_NP["ts"] = time.time()
    # 若手机上报附带 base64 封面，落盘并建立索引
    b64 = payload.get("art_b64")
    if title and b64 and isinstance(b64, str) and len(b64) > 100:
        try:
            import base64 as _b64, hashlib as _hl
            raw = _b64.b64decode(b64.split(",")[-1])
            if 1000 < len(raw) < 5_000_000:
                aid = "ph_" + _hl.md5(raw).hexdigest()[:12]
                open(os.path.join(_cover_cache_dir(), aid + ".jpg"), "wb").write(raw)
                idx_p = os.path.join(_cover_cache_dir(), "index.json")
                idx = _read_json_file(idx_p, {})
                if not isinstance(idx, dict):
                    idx = {}
                idx[title + "|" + artist] = aid
                idx[title] = aid
                _atomic_write_json(idx_p, idx)
        except Exception:
            pass
    return {"ok": True, "title": title, "status": status}


# ---------------------------------------------------------------------------
# 后台监听守护：听歌记录 + 外部军团进程监视
# ---------------------------------------------------------------------------

_worker_error_lock = threading.Lock()
_worker_errors: List[Tuple[str, str]] = []


def _record_worker_error(name: str, exc: BaseException) -> None:
    with _worker_error_lock:
        _worker_errors.append((name, repr(exc)))
        if len(_worker_errors) > 20:
            del _worker_errors[:-20]


def _listen_history_loop(get_np_fn: Callable[[], Any]) -> None:
    last_tick = time.monotonic()
    last_save = last_tick
    sessions: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    try:
        initial = _read_history_file(_history_path())
        sessions = _merge_history_sessions(initial.get("sessions", []))
    except Exception:
        sessions = {}

    # PC 与 PH 各自维护独立播放段状态机，聚合进同一个 sessions
    def persist() -> None:
        nonlocal dirty, last_save
        path = _history_path()
        with _history_lock:
            _prune_history_map(sessions)
            payload = _history_payload(sessions)
            _atomic_write_json(path, payload)
        dirty = False
        last_save = time.monotonic()

    pc_st = {"key": None, "seg": 0.0, "counted": False, "active": None}
    ph_st = {"key": None, "seg": 0.0, "counted": False, "active": None}

    def step_source(st, title, artist, status, dt, now, today_str, dirty_flag):
        nonlocal dirty
        dirty = dirty or dirty_flag
        if status == "playing" and title:
            key = (today_str, title, artist)
            if key != st["key"]:
                st["key"] = key
                st["seg"] = 0.0
                st["counted"] = False
            if dt > 0:
                rec = sessions.get(key)
                if rec is None:
                    rec = {"date": today_str, "title": title, "artist": artist,
                           "sec": 0.0, "plays": 0, "updated": time.time()}
                    sessions[key] = rec
                rec["sec"] = float(rec.get("sec", 0.0)) + dt
                rec["updated"] = time.time()
                dirty = True
            st["seg"] += dt
            st["active"] = now
            if not st["counted"] and st["seg"] >= PLAY_COUNT_THRESHOLD_SEC:
                rec = sessions.get(key)
                if rec is None:
                    rec = {"date": today_str, "title": title, "artist": artist,
                           "sec": 0.0, "plays": 0, "updated": time.time()}
                    sessions[key] = rec
                rec["plays"] = int(rec.get("plays", 0)) + 1
                rec["updated"] = time.time()
                st["counted"] = True
                dirty = True
        else:
            if st["key"] is not None and st["active"] is not None and now - st["active"] > INACTIVE_RESET_SEC:
                st["key"] = None
                st["seg"] = 0.0
                st["counted"] = False
                st["active"] = None

    while True:
        try:
            now = time.monotonic()
            dt = now - last_tick
            last_tick = now
            if dt < 0:
                dt = 0.0
            if dt > 15.0:
                dt = 15.0
            today_str = datetime.now().strftime("%Y-%m-%d")
            dirty = False
            dirty_flag = dirty

            try:
                now_playing = get_np_fn()
            except Exception:
                now_playing = {}
            if not isinstance(now_playing, dict):
                now_playing = {}
            pc_status = str(now_playing.get("status") or "").strip().lower()
            pc_title = str(now_playing.get("title") or "").strip()
            pc_artist = str(now_playing.get("artist") or "").strip()
            step_source(pc_st, pc_title, pc_artist, pc_status, dt, now, today_str, False)

            # 手机源（45 秒内有上报才视为在线）
            ph_d = {}
            with _PHONE_LOCK:
                if time.time() - _PHONE_NP["ts"] < 45.0:
                    ph_d = dict(_PHONE_NP.get("data") or {})
            ph_status = str(ph_d.get("status") or "").strip().lower()
            ph_title = str(ph_d.get("title") or "").strip()
            ph_artist = str(ph_d.get("artist") or "").strip()
            step_source(ph_st, ph_title, ph_artist, ph_status, dt, now, today_str, False)

            if dirty and (now - last_save >= LISTEN_SAVE_EVERY_SEC):
                persist()
        except Exception as exc:
            _record_worker_error("listen", exc)

        time.sleep(LISTEN_TICK_SEC)


_ext_lock = threading.RLock()
_ext_slots: Dict[str, Dict[str, Any]] = {
    "dsh": {"pids": {}, "start_ts": None, "last_seen": None},
    "wb": {"pids": {}, "start_ts": None, "last_seen": None},
}
_own_pids_lock = threading.Lock()
_own_child_pids = set()


def _update_external_state(slot: str, found: Dict[int, Optional[float]], now_wall: float) -> None:
    with _ext_lock:
        state = _ext_slots[slot]
        if found:
            new_pids: Dict[int, float] = {}
            old_pids = state.get("pids", {}) or {}
            for pid, create_ts in found.items():
                if create_ts is None:
                    create_ts = old_pids.get(pid)
                if create_ts is None:
                    create_ts = now_wall
                new_pids[pid] = float(create_ts)
            state["pids"] = new_pids
            state["start_ts"] = min(new_pids.values())
            state["last_seen"] = now_wall
        else:
            last_seen = state.get("last_seen")
            if last_seen is not None and (now_wall - float(last_seen)) > 8.0:
                state["pids"] = {}
                state["start_ts"] = None
                state["last_seen"] = None


def _scan_external_processes() -> None:
    now_wall = time.time()
    found_dsh: Dict[int, Optional[float]] = {}
    found_wb: Dict[int, Optional[float]] = {}
    with _own_pids_lock:
        own_pids = set(_own_child_pids)

    try:
        iterator = psutil.process_iter(["pid", "name", "cmdline", "create_time"])
    except Exception:
        return

    for proc in iterator:
        try:
            info = proc.info
            pid = info.get("pid")
            if pid is None or pid in own_pids:
                continue
            raw_cmd = info.get("cmdline")
            if isinstance(raw_cmd, (list, tuple)):
                cmd_text = " ".join(str(part) for part in raw_cmd if part is not None)
            else:
                cmd_text = str(raw_cmd or "")
            if not cmd_text:
                continue
            normalised = cmd_text.replace("/", "\\").lower()
            create_ts = info.get("create_time")
            if not isinstance(create_ts, (int, float)) or create_ts <= 0:
                create_ts = None
            else:
                create_ts = float(create_ts)

            if "dsh\\lib\\bin.js" in normalised or "@deepseek-ai\\dsh" in normalised:
                found_dsh[int(pid)] = create_ts
            if (
                "codebuddy-code\\bin\\codebuddy" in normalised
                or "codebuddy-code" in normalised
            ):
                found_wb[int(pid)] = create_ts
        except Exception:
            continue

    _update_external_state("dsh", found_dsh, now_wall)
    _update_external_state("wb", found_wb, now_wall)


def _get_external_running(slot: str) -> Tuple[bool, int]:
    now_wall = time.time()
    with _ext_lock:
        state = _ext_slots.get(slot, {})
        start_ts = state.get("start_ts")
        pids = state.get("pids") or {}
        last_seen = state.get("last_seen")
        if start_ts is None:
            return False, 0
        still_recent = last_seen is not None and (now_wall - float(last_seen)) <= 8.0
        if not pids and not still_recent:
            return False, 0
        elapsed = max(0, int(now_wall - float(start_ts)))
        return True, elapsed


def _legion_process_monitor_loop() -> None:
    while True:
        try:
            _scan_external_processes()
        except Exception as exc:
            _record_worker_error("monitor", exc)
        time.sleep(4.0)


_daemon_lock = threading.RLock()
_daemon_started = False
_daemon_threads: Dict[str, Optional[threading.Thread]] = {
    "listen": None,
    "monitor": None,
}


def start_daemon(get_np_fn: Callable[[], Any]) -> bool:
    """幂等启动听歌记录线程与外部进程监视线程。"""
    global _daemon_started
    with _daemon_lock:
        listen_thread = _daemon_threads.get("listen")
        monitor_thread = _daemon_threads.get("monitor")
        if (
            _daemon_started
            and listen_thread is not None
            and listen_thread.is_alive()
            and monitor_thread is not None
            and monitor_thread.is_alive()
        ):
            return True

        if listen_thread is None or not listen_thread.is_alive():
            listen_thread = threading.Thread(
                target=_listen_history_loop,
                args=(get_np_fn,),
                name="feature-listen-history",
                daemon=True,
            )
            _daemon_threads["listen"] = listen_thread
            listen_thread.start()

        if monitor_thread is None or not monitor_thread.is_alive():
            monitor_thread = threading.Thread(
                target=_legion_process_monitor_loop,
                name="feature-process-monitor",
                daemon=True,
            )
            _daemon_threads["monitor"] = monitor_thread
            monitor_thread.start()

        _daemon_started = True
        return True


# ---------------------------------------------------------------------------
# 军团沙盘与派单
# ---------------------------------------------------------------------------

_board_lock = threading.RLock()


def _load_board_jobs_locked() -> List[Dict[str, Any]]:
    path = _board_path()
    data = _read_json_file(path, {"jobs": []})
    raw_jobs = data.get("jobs") if isinstance(data, dict) else []
    if not isinstance(raw_jobs, list):
        raw_jobs = []
    jobs = [item for item in raw_jobs if isinstance(item, dict)]
    if len(jobs) > 20:
        jobs = jobs[-20:]
    return jobs


def _save_board_jobs_locked(jobs: List[Dict[str, Any]]) -> None:
    path = _board_path()
    _atomic_write_json(path, {"jobs": jobs[-20:]})


def _date_of_ts(ts: Any) -> Optional[date]:
    number = _to_float(ts, -1.0)
    if number < 0:
        return None
    try:
        return datetime.fromtimestamp(number).date()
    except (OSError, OverflowError, ValueError):
        return None


def _build_board_response(jobs: List[Dict[str, Any]], now: Optional[float] = None) -> Dict[str, Any]:
    now_wall = time.time() if now is None else now
    today = datetime.fromtimestamp(now_wall).date()
    slot_defs = [
        ("dsh", "DSH", "DeepSeek V4.1"),
        ("wb", "WB", "Kimi K3.2"),
    ]

    slots_out: List[Dict[str, Any]] = []
    for slot_id, name, model in slot_defs:
        slot_jobs = [job for job in jobs if job.get("slot") == slot_id]
        running_jobs = [job for job in slot_jobs if job.get("state") == "running"]
        ext_running, ext_elapsed = _get_external_running(slot_id)

        today_done = 0
        for job in slot_jobs:
            if job.get("state") != "done":
                continue
            ts = job.get("end_ts")
            if ts is None:
                ts = job.get("start_ts")
            if _date_of_ts(ts) == today:
                today_done += 1

        if running_jobs:
            current = max(
                running_jobs,
                key=lambda job: _to_float(job.get("start_ts"), 0.0),
            )
            start_ts = _to_float(current.get("start_ts"), now_wall)
            elapsed = max(0, int(now_wall - start_ts))
            slot_payload = {
                "id": slot_id,
                "name": name,
                "model": model,
                "state": "running",
                "task": str(current.get("title") or "任务执行中"),
                "elapsed": elapsed,
                "cost_sec": _to_float(current.get("cost_sec"), 0.0),
                "summary": str(current.get("summary") or "")[:60],
                "today_done": today_done,
            }
        elif ext_running:
            slot_payload = {
                "id": slot_id,
                "name": name,
                "model": model,
                "state": "running",
                "task": "外部军团 CLI 派单执行中",
                "elapsed": int(ext_elapsed),
                "cost_sec": 0,
                "summary": "",
                "today_done": today_done,
            }
        elif slot_jobs:
            latest = max(
                slot_jobs,
                key=lambda job: (
                    _to_float(job.get("start_ts"), 0.0),
                    _to_float(job.get("end_ts"), 0.0),
                ),
            )
            latest_state = str(latest.get("state") or "")
            if latest_state not in ("done", "error"):
                latest_state = "idle"
            slot_payload = {
                "id": slot_id,
                "name": name,
                "model": model,
                "state": latest_state,
                "task": str(latest.get("title") or ""),
                "elapsed": 0,
                "cost_sec": _to_float(latest.get("cost_sec"), 0.0),
                "summary": str(latest.get("summary") or "")[:60],
                "today_done": today_done,
            }
        else:
            slot_payload = {
                "id": slot_id,
                "name": name,
                "model": model,
                "state": "idle",
                "task": "待命中",
                "elapsed": 0,
                "cost_sec": 0,
                "summary": "",
                "today_done": today_done,
            }
        slots_out.append(slot_payload)

    recent_jobs: List[Dict[str, Any]] = []
    for index, job in enumerate(jobs):
        ts = job.get("end_ts")
        if ts is None:
            ts = job.get("start_ts")
        recent_jobs.append(
            {
                "slot": job.get("slot"),
                "title": str(job.get("title") or ""),
                "summary": str(job.get("summary") or ""),
                "ts": _to_float(ts, 0.0),
                "ok": job.get("state") == "done",
                "_index": index,
            }
        )
    recent_jobs.sort(key=lambda item: (item["ts"], item["_index"]), reverse=True)
    for item in recent_jobs:
        item.pop("_index", None)

    return {"ok": True, "slots": slots_out, "recent_jobs": recent_jobs}


def get_legion_board() -> Dict[str, Any]:
    """返回军团沙盘当前状态。"""
    with _board_lock:
        jobs = _load_board_jobs_locked()
    return _build_board_response(jobs)


def _make_battle_brief(snapshot: Dict[str, Any]) -> str:
    slot_map: Dict[str, Dict[str, Any]] = {}
    for item in (snapshot or {}).get("slots", []):
        if isinstance(item, dict) and item.get("id"):
            slot_map[str(item["id"])] = item

    def describe(slot_id: str, fallback_name: str) -> str:
        item = slot_map.get(slot_id, {})
        name = str(item.get("name") or fallback_name)
        state = str(item.get("state") or "idle")
        task = str(item.get("task") or "").strip()
        if state == "running":
            short_task = task[:8]
            if short_task and short_task != "待命中":
                return "{} 正在忙{}".format(name, short_task)
            return "{} 正在忙活".format(name)
        if state == "done":
            short_task = task[:8] if task else "任务"
            return "{} 刚办完{}".format(name, short_task)
        if state == "error":
            return "{} 刚失手".format(name)
        return "{} 正在待命".format(name)

    sentence = "报告老大，{}，{}。".format(
        describe("dsh", "DSH"), describe("wb", "WB")
    )
    return sentence[:45]


def _clean_text_block(text: str) -> str:
    if not text:
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    pairs = {
        '"': '"',
        "'": "'",
        "`": "`",
        "“": "”",
        "‘": "’",
        "「": "」",
        "『": "』",
    }
    changed = True
    while changed and len(cleaned) >= 2:
        changed = False
        first = cleaned[0]
        if first in pairs and cleaned[-1] == pairs[first]:
            cleaned = cleaned[1:-1].strip()
            changed = True
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _summary_last_line(text: str, limit: int = 55) -> str:
    if not text:
        return ""
    lines = [line.strip() for line in re.split(r"[\r\n]+", text) if line.strip()]
    if not lines:
        return ""
    cleaned = _clean_text_block(lines[-1])
    cleaned = re.sub(r"^[#>*\-\s]+", "", cleaned).strip()
    cleaned = _clean_text_block(cleaned)
    return cleaned[:limit]


def _summary_whole_text(text: str, limit: int = 55) -> str:
    if not text:
        return ""
    cleaned = _clean_text_block(text)
    cleaned = re.sub(r"^[#>*\-\s]+", "", cleaned).strip()
    cleaned = _clean_text_block(cleaned)
    return cleaned[:limit]


def _job_cost(elapsed: float) -> float:
    return max(0.1, round(max(0.0, float(elapsed)), 1))


def _run_cli(
    cmd: List[str],
    env: Dict[str, str],
    stdin_bytes: Optional[bytes] = None,
    timeout: float = 150.0,
) -> Dict[str, Any]:
    out_path: Optional[str] = None
    err_path: Optional[str] = None
    out_handle = None
    err_handle = None
    proc: Optional[subprocess.Popen] = None
    timed_out = False
    try:
        out_fd, out_path = tempfile.mkstemp(prefix="legion_out_", suffix=".log")
        os.close(out_fd)
        err_fd, err_path = tempfile.mkstemp(prefix="legion_err_", suffix=".log")
        os.close(err_fd)
        out_handle = open(out_path, "wb")
        err_handle = open(err_path, "wb")

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
            stdout=out_handle,
            stderr=err_handle,
            env=env,
            creationflags=CREATE_NO_WINDOW,
        )
        with _own_pids_lock:
            _own_child_pids.add(proc.pid)

        if stdin_bytes is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.write(stdin_bytes)
                    proc.stdin.flush()
            except Exception:
                pass
            finally:
                try:
                    if proc.stdin is not None:
                        proc.stdin.close()
                except Exception:
                    pass

        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass

        returncode = proc.returncode
        try:
            out_handle.flush()
            out_handle.close()
        except Exception:
            pass
        out_handle = None
        try:
            err_handle.flush()
            err_handle.close()
        except Exception:
            pass
        err_handle = None

        stdout = _read_text_file(out_path)
        stderr = _read_text_file(err_path)
        return {
            "returncode": returncode,
            "stdout": stdout,
            "stderr": stderr,
            "timed_out": timed_out,
            "exception": None,
        }
    except Exception as exc:
        return {
            "returncode": None,
            "stdout": "",
            "stderr": "",
            "timed_out": timed_out,
            "exception": str(exc),
        }
    finally:
        if proc is not None:
            with _own_pids_lock:
                _own_child_pids.discard(proc.pid)
            try:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)
            except Exception:
                pass
        for handle in (out_handle, err_handle):
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass
        for path in (out_path, err_path):
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass


def _load_dsh_env() -> Dict[str, str]:
    env = os.environ.copy()
    try:
        with open(DSH_CREDENTIALS_FILE, "r", encoding="utf-8") as handle:
            payload = yaml.safe_load(handle)
    except Exception:
        return env
    if not isinstance(payload, dict):
        return env
    refs = payload.get("refs")
    if not isinstance(refs, dict):
        return env

    def resolve(name: str, stack: set) -> str:
        if name in stack:
            return ""
        if name not in refs:
            return str(os.environ.get(name, ""))
        value = refs.get(name)
        if not isinstance(value, str):
            return "" if value is None else str(value)
        stack.add(name)
        try:
            def replace(match: re.Match) -> str:
                ref_name = match.group(1)
                if ref_name in refs:
                    return resolve(ref_name, stack)
                return str(os.environ.get(ref_name, ""))

            return re.sub(r"\$\{([^}]+)", replace, value)
        finally:
            stack.discard(name)

    for key, value in refs.items():
        if not isinstance(value, str):
            continue
        env_name = str(key)
        env[env_name] = resolve(env_name, set())
    return env


def _scan_downloads_prompt() -> str:
    rows: List[Tuple[str, int]] = []
    try:
        with os.scandir(DOWNLOADS_DIR) as iterator:
            for entry in iterator:
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    stat = entry.stat(follow_symlinks=False)
                    rows.append((str(entry.name), int(stat.st_size)))
                except OSError:
                    continue
    except OSError:
        rows = []
    rows.sort(key=lambda item: item[0].lower())
    rows = rows[:80]
    listing = []
    for name, size in rows:
        safe_name = name.replace("\r", " ").replace("\n", " ")
        listing.append("- {} | {:.2f} MB".format(safe_name, size / (1024.0 * 1024.0)))
    body = "\n".join(listing) if listing else "（目录为空或无法列出）"
    return (
        "禁止使用任何工具、禁止读写文件，直接基于下面列表在 50 字内输出一句"
        "下载目录体检结论与一条清理建议，不要 markdown 不要引号。\n"
        "下载目录第一层文件（名称 | 大小 MB）：\n" + body
    )


def _execute_dl_scan() -> Tuple[str, str]:
    prompt = _scan_downloads_prompt()
    env = _load_dsh_env()
    result = _run_cli(
        list(DSH_CMD),
        env,
        stdin_bytes=prompt.encode("utf-8"),
        timeout=150.0,
    )
    if result.get("exception"):
        return "error", "DSH 启动失败：{}".format(str(result["exception"])[:40])
    if result.get("timed_out"):
        return "error", "DSH 超时未回，任务已中止"

    stdout = str(result.get("stdout") or "")
    stderr = str(result.get("stderr") or "")
    returncode = result.get("returncode")

    summary = _summary_last_line(stdout, 55)
    if summary:
        return "done", summary

    err_summary = _summary_last_line(stderr, 55)
    if err_summary:
        if returncode not in (0, None):
            return "error", err_summary
        return "done", err_summary

    return "done", "DSH 已完成下载目录扫描"


def _execute_music_fortune() -> Tuple[str, str]:
    cmd = [
        NODE_EXE,
        WB_BIN,
        "-p",
        "--model",
        "kimi-k3.2-flash",
        "--dangerously-skip-permissions",
        "--strict-mcp-config",
        "--mcp-config",
        "{}",
        MUSIC_FORTUNE_PROMPT,
    ]
    env = os.environ.copy()
    env["CODEBUDDY_SKIP_GIT_BASH_CHECK"] = "1"
    result = _run_cli(cmd, env, stdin_bytes=None, timeout=150.0)
    if result.get("exception") or result.get("timed_out"):
        return "error", "Kimi 军团超时或无响应"
    stdout = str(result.get("stdout") or "")
    summary = _summary_whole_text(stdout, 55)
    if not summary:
        return "error", "Kimi 军团超时或无响应"
    return "done", summary


def _finish_job(
    job_id: str,
    state: str,
    summary: str,
    cost_sec: float,
    end_ts: float,
) -> None:
    with _board_lock:
        jobs = _load_board_jobs_locked()
        for job in jobs:
            if job.get("id") == job_id:
                job["state"] = state
                job["summary"] = str(summary)[:60]
                job["end_ts"] = end_ts
                job["cost_sec"] = cost_sec
                break
        _save_board_jobs_locked(jobs)


def _run_dispatched_job(
    job_id: str,
    slot: str,
    preset_id: str,
    snapshot: Optional[Dict[str, Any]],
) -> None:
    started = time.monotonic()
    state = "error"
    summary = "任务异常"
    try:
        if preset_id == "battle_brief":
            summary = _make_battle_brief(snapshot or {"slots": []})
            state = "done"
        elif preset_id == "dl_scan":
            state, summary = _execute_dl_scan()
        elif preset_id == "music_fortune":
            state, summary = _execute_music_fortune()
    except Exception as exc:
        state = "error"
        summary = "任务异常：{}".format(str(exc)[:45])
    cost_sec = _job_cost(time.monotonic() - started)
    try:
        _finish_job(job_id, state, summary, cost_sec, time.time())
    except Exception as exc:
        _record_worker_error("dispatch-finish", exc)


def dispatch_legion_job(slot: str, preset_id: str) -> Dict[str, Any]:
    """后台派单给指定军团席位；立即返回。"""
    slot_id = str(slot) if slot is not None else ""
    preset = str(preset_id) if preset_id is not None else ""

    if slot_id not in ("dsh", "wb"):
        return {"ok": False, "err": "未知军团席位"}
    if preset not in PRESET_TITLES:
        return {"ok": False, "err": "未知预设"}
    if preset == "dl_scan" and slot_id != "dsh":
        return {"ok": False, "err": "下载目录体检仅支持 DSH 席位"}
    if preset == "music_fortune" and slot_id != "wb":
        return {"ok": False, "err": "听歌运势签仅支持 WB 席位"}

    with _board_lock:
        jobs = _load_board_jobs_locked()
        if any(
            job.get("slot") == slot_id and job.get("state") == "running"
            for job in jobs
        ):
            return {"ok": False, "err": "该军团正在干活，稍等"}

        snapshot = _build_board_response(jobs) if preset == "battle_brief" else None
        job = {
            "id": uuid.uuid4().hex[:12],
            "slot": slot_id,
            "preset": preset,
            "title": PRESET_TITLES[preset],
            "state": "running",
            "start_ts": time.time(),
            "end_ts": None,
            "cost_sec": 0,
            "summary": "",
        }
        jobs.append(job)
        if len(jobs) > 20:
            jobs = jobs[-20:]
        _save_board_jobs_locked(jobs)

    thread = threading.Thread(
        target=_run_dispatched_job,
        args=(job["id"], slot_id, preset, snapshot),
        name="legion-{}-{}".format(slot_id, preset),
        daemon=True,
    )
    thread.start()
    return {"ok": True, "msg": "已派单"}

