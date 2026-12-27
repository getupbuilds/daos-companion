# -*- coding: utf-8 -*-
# Unified Mic Service v2: single continuous AVAudioEngine tap -> 16kHz s16le PCM
# 1) Exposes original 8897 HTTP API (/status /start /stop /file) with instant in-memory WAV finalize (zero flush lag!)
# 2) Continuously streams 16kHz PCM frames [4-byte LE len][3200B PCM] to PC KWS on PC_IP:8898 for wake-word spotting
import ctypes, json, time, threading, os, struct, math, queue, socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8897
WAV_PATH = "/var/tmp/daos_mic.wav"
PC_IP = os.environ.get("DAOS_PC_IP", "127.0.0.1")
PC_PORT = 8898

class ReuseHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

_objc_lock = threading.RLock()
objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
objc.objc_getClass.restype = ctypes.c_void_p
objc.objc_getClass.argtypes = [ctypes.c_char_p]
objc.sel_registerName.restype = ctypes.c_void_p
objc.sel_registerName.argtypes = [ctypes.c_char_p]
ctypes.CDLL("/System/Library/Frameworks/AVFoundation.framework/AVFoundation")
ctypes.CDLL("/System/Library/Frameworks/Foundation.framework/Foundation")

def cls(n): return objc.objc_getClass(n.encode())
def sel(n): return objc.sel_registerName(n.encode())
def msg(obj, s, restype=ctypes.c_void_p, *args):
    objc.objc_msgSend.restype = restype
    objc.objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p] + [type(a) for a in args]
    return objc.objc_msgSend(obj, sel(s), *args)

# Configure AVAudioSession PlayAndRecord + DefaultToSpeaker(8) (proven in mic_service)
sess = msg(cls("AVAudioSession"), "sharedInstance")
objc.objc_msgSend.restype = ctypes.c_void_p
objc.objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p]
s_cat = objc.objc_msgSend(cls("NSString"), sel("stringWithUTF8String:"), b"AVAudioSessionCategoryPlayAndRecord")
objc.objc_msgSend.restype = ctypes.c_bool
objc.objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p]
ok1 = objc.objc_msgSend(sess, sel("setCategory:withOptions:error:"), s_cat, 8, None)
objc.objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool, ctypes.c_void_p]
ok2 = objc.objc_msgSend(sess, sel("setActive:error:"), True, None)
print("AVAudioSession ok1=%s ok2=%s" % (ok1, ok2), flush=True)

engine = msg(msg(cls("AVAudioEngine"), "alloc"), "init")
inp = msg(engine, "inputNode")
objc.objc_msgSend.restype = ctypes.c_void_p
objc.objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
fmt = objc.objc_msgSend(inp, sel("outputFormatForBus:"), 0)
objc.objc_msgSend.restype = ctypes.c_double
objc.objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
sr = float(objc.objc_msgSend(fmt, sel("sampleRate")))
print("input sampleRate=%.1f" % sr, flush=True)

state = {"recording": False, "start_ts": 0.0, "cur_db": -120.0, "max_db": -120.0, "err": "", "size": 0}
rec_chunks = []
lock = threading.Lock()
flt_buf = []
q_wake = queue.Queue(maxsize=80)
pkt_counter = [0]

class BlockDescriptor(ctypes.Structure):
    _fields_ = [("reserved", ctypes.c_ulong), ("size", ctypes.c_ulong)]
class GlobalBlock(ctypes.Structure):
    _fields_ = [("isa", ctypes.c_void_p), ("flags", ctypes.c_int32), ("reserved", ctypes.c_int32), ("invoke", ctypes.c_void_p), ("descriptor", ctypes.c_void_p)]

def on_audio(blk, buf, when):
    objc.objc_msgSend.restype = ctypes.c_ulong
    objc.objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    frames = objc.objc_msgSend(buf, sel("frameLength"))
    if not frames:
        return
    objc.objc_msgSend.restype = ctypes.c_void_p
    objc.objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    chdata = objc.objc_msgSend(buf, sel("floatChannelData"))
    if not chdata:
        return
    arr_ptr = ctypes.cast(chdata, ctypes.POINTER(ctypes.c_void_p))
    c_arr = (ctypes.c_float * frames).from_address(arr_ptr[0])
    # Downsample to 16kHz with linear decimation (fast)
    step = sr / 16000.0
    pos = 0.0
    out = bytearray()
    n = int(frames)
    # compute number of output samples first, then direct pack via bytearray slicing
    cnt = int(n / step)
    import array as _arr
    vals = _arr.array("h")
    i = 0
    # simple strided sample (supports non-integer ratio via step)
    pos = 0.0
    while pos < n:
        v = c_arr[int(pos)]
        if v > 1.0: v = 1.0
        elif v < -1.0: v = -1.0
        vals.append(int(v * 32767.0))
        pos += step
    raw = vals.tobytes()
    if not raw:
        return

    with lock:
        if state["recording"]:
            rec_chunks.append(raw)
            # compute RMS db cheaply on every 8th sample
            import struct as _st
            cnts = len(vals) // 8
            if cnts > 0:
                acc = 0.0
                for k in range(0, cnts, 2):
                    s = vals[k*8]
                    acc += s*s
                rms = math.sqrt(acc / (cnts/2)) if acc > 0 else 0.0
                db = 20.0 * math.log10(max(rms, 1.0) / 32768.0)
                state["cur_db"] = round(db, 1)
                if db > state["max_db"]:
                    state["max_db"] = round(db, 1)

    # feed wake stream in 3200-byte (0.1s) chunks
    buf_acc = on_audio.pending + raw
    on_audio.pending = b""
    off = 0
    while off + 3200 <= len(buf_acc):
        chunk = bytes(buf_acc[off:off+3200])
        off += 3200
        if q_wake.full():
            try: q_wake.get_nowait()
            except Exception: pass
        try:
            q_wake.put_nowait(chunk)
        except Exception:
            pass
    on_audio.pending = bytes(buf_acc[off:])

on_audio.pending = b""

CB = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
cb_inst = CB(on_audio)
desc = BlockDescriptor(0, ctypes.sizeof(GlobalBlock))
blk = GlobalBlock()
blk.isa = objc.objc_getClass(b"_NSConcreteGlobalBlock")
blk.flags = (1 << 26)
blk.reserved = 0
blk.invoke = ctypes.cast(cb_inst, ctypes.c_void_p).value
blk.descriptor = ctypes.addressof(desc)

objc.objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p]
objc.objc_msgSend(inp, sel("installTapOnBus:bufferSize:format:block:"), 0, 1600, fmt, ctypes.addressof(blk))

def start_engine():
    objc.objc_msgSend.restype = ctypes.c_bool
    objc.objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    err = ctypes.c_void_p(0)
    return objc.objc_msgSend(engine, sel("startAndReturnError:"), ctypes.byref(err))

print("engine start=%s" % start_engine(), flush=True)

def make_wav(pcm):
    n = len(pcm)
    hdr = struct.pack("<4sI4s4sIHHIIHH4sI",
                      b"RIFF", 36 + n, b"WAVE", b"fmt ", 16, 1, 1, 16000, 32000, 2, 16, b"data", n)
    return hdr + pcm

def ensure_session_and_engine():
    # Always restore PlayAndRecord session and bounce AVAudioEngine so input IO is revived after TTS Playback session hijack
    try:
        objc.objc_msgSend.restype = ctypes.c_bool
        objc.objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        objc.objc_msgSend(engine, sel("stop"))
        time.sleep(0.08)
        objc.objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p]
        objc.objc_msgSend(sess, sel("setCategory:withOptions:error:"), s_cat, 8, None)
        objc.objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool, ctypes.c_void_p]
        objc.objc_msgSend(sess, sel("setActive:error:"), True, None)
        time.sleep(0.08)
        start_engine()
    except Exception as e:
        state["err"] = "engine restart: " + str(e)[:60]

def start_rec():
    ensure_session_and_engine()
    with lock:
        rec_chunks.clear()
        state["recording"] = True
        state["start_ts"] = time.time()
        state["cur_db"] = -120.0
        state["max_db"] = -120.0
        state["err"] = ""
        state["size"] = 0
    return True, "started"

def stop_rec():
    with lock:
        state["recording"] = False
        pcm = b"".join(rec_chunks)
        rec_chunks.clear()
    wav = make_wav(pcm)
    with open(WAV_PATH, "wb") as f:
        f.write(wav)
    state["size"] = len(pcm)
    return True, len(pcm)

# Network forwarder to PC KWS (reconnect every 3s, never blocks audio thread)
import subprocess

def handle_pc_cmd(b):
    if b and b"W" in b:
        now = time.time()
        if now - getattr(handle_pc_cmd, "last_w", 0) < 8.0:
            return
        handle_pc_cmd.last_w = now
        try:
            subprocess.Popen(["/var/jb/usr/bin/uiopen", "--bundleid", "com.daos.companion"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with open("/var/tmp/daos_wake_last.txt", "w") as wf:
                wf.write(str(now) + "\n")
            print("WAKE command received -> uiopen com.daos.companion", flush=True)
        except Exception as e:
            print("uiopen err:", e, flush=True)

def wake_forward_loop():
    import select as _select
    while True:
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.settimeout(5.0)
            sock.connect((PC_IP, PC_PORT))
            sock.settimeout(0.05)
            print("wake forwarder connected to PC", flush=True)
            while True:
                try:
                    pcm = q_wake.get(timeout=0.05)
                    sock.sendall(struct.pack("<I", len(pcm)) + pcm)
                    pkt_counter[0] += 1
                except queue.Empty:
                    pass
                except socket.timeout:
                    pass
                # non-blocking check for incoming 'W' commands from PC KWS
                try:
                    r, _, _ = _select.select([sock], [], [], 0)
                    if r:
                        data = sock.recv(64)
                        if data:
                            handle_pc_cmd(data)
                except Exception as e2:
                    if isinstance(e2, socket.timeout):
                        pass
                    else:
                        # BlockingIOError or would-block -> ignore, else raise to reconnect
                        if getattr(e2, "errno", None) not in (35, None):
                            raise
        except Exception as e:
            print("wake forward err:", e, flush=True)
            try:
                if sock: sock.close()
            except Exception: pass
            while not q_wake.empty():
                try: q_wake.get_nowait()
                except Exception: break
            time.sleep(3.0)

threading.Thread(target=wake_forward_loop, daemon=True).start()

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        if self.path.startswith("/status"):
            d = dict(state)
            d["dur"] = round(time.time() - d["start_ts"], 2) if d["recording"] else 0
            d["wake_pkts"] = pkt_counter[0]
            return self._json(200, {"ok": True, "state": d})
        if self.path.startswith("/file"):
            if os.path.exists(WAV_PATH):
                b = open(WAV_PATH, "rb").read()
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
                return
            return self._json(404, {"ok": False})
        self._json(404, {"ok": False})
    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n > 0: self.rfile.read(n)
            if self.path.startswith("/start"):
                ok, msg_s = start_rec()
                return self._json(200 if ok else 500, {"ok": ok, "msg": msg_s})
            if self.path.startswith("/stop"):
                ok, sz = stop_rec()
                return self._json(200, {"ok": ok, "size": sz, "max_db": state["max_db"]})
            self._json(404, {"ok": False})
        except Exception as e:
            self._json(500, {"ok": False, "err": str(e)})

if __name__ == "__main__":
    print("Unified MicService v2 ready on %d" % PORT, flush=True)
    ReuseHTTPServer(("0.0.0.0", PORT), H).serve_forever()
