#!/usr/bin/env python3
"""
eeg_httpd.py - Blueprint 1/3: headset-agnostic EEG acquisition + HTTP daemon.

Coverage is via TWO generic routes plus one stub, not per-vendor code:
  brainflow : BrainFlow boards (OpenBCI Cyton/Ganglion, Muse 2/S, Neurosity,
              BrainBit, g.tec, etc. -- check BrainFlow's supported-boards list
              for your exact model, I'm going from memory).
  lsl       : any device that publishes a Lab Streaming Layer EEG stream
              (muselsl, OpenBCI GUI, Emotiv/Neurosity bridges, vendor SDKs).
  emotiv    : STUB. Emotiv's Cortex API (websocket JSON-RPC, license + client
              id/secret) is not implemented; use an LSL bridge meanwhile.
  synthetic : deterministic generator for CI and falsifiers (layer=SYNTHETIC).
"All common headsets" is NOT literally guaranteed; anything without a
BrainFlow driver or an LSL outlet needs its own Backend subclass.

Endpoints (GET unless noted; bind 127.0.0.1 by default):
  /healthz  /eeg/status  /eeg/bandpowers  /eeg/quality
  /eeg/window?seconds=2&raw=1   only if started with --allow-raw (off by default)
  POST /eeg/mode {"mode": "rest|closed|flat|noise|mains"}   synthetic only
Optional auth: env EEG_TOKEN -> header X-EEG-Token.

Deps: numpy scipy ; optional: brainflow, pylsl
"""
from __future__ import annotations
import argparse, hmac, json, math, os, threading, time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
import numpy as np
from scipy.signal import butter, filtfilt, iirnotch, lfilter, sosfiltfilt, welch

_trapz = getattr(np, "trapezoid", None) or np.trapz
BANDS = {"delta": (1, 4), "theta": (4, 8), "alpha": (8, 13),
         "beta": (13, 30), "gamma": (30, 45)}


# ------------------------------------------------------------------ synthetic
class Synth:
    """Pink-ish noise + 10 Hz 'alpha' sinusoid. Deterministic given seed."""
    PB = [0.049922035, -0.095993537, 0.050612699, -0.004408786]
    PA = [1.0, -2.494956002, 2.017265875, -0.522189400]
    ALPHA = {"rest": 2.0, "closed": 4.0, "mains": 2.0, "flat": 0.0, "noise": 0.0}

    def __init__(self, fs=256, n_ch=4, mains=60.0, seed=0):
        self.fs, self.n_ch, self.mains = fs, n_ch, mains
        self.rng = np.random.default_rng(seed)
        self.n = 0
        self.zi = [np.zeros(3) for _ in range(n_ch)]
        self.phase = self.rng.uniform(0, 2 * np.pi, n_ch)

    def chunk(self, n: int, mode: str = "rest") -> np.ndarray:
        t = (self.n + np.arange(n)) / self.fs
        self.n += n
        out = np.zeros((self.n_ch, n))
        if mode == "flat":
            return out + 1e-3 * self.rng.standard_normal((self.n_ch, n))
        for c in range(self.n_ch):
            w = self.rng.standard_normal(n)
            if mode == "noise":
                out[c] = 20 * w
                continue
            p, self.zi[c] = lfilter(self.PB, self.PA, w, zi=self.zi[c])
            x = 60 * p + self.ALPHA[mode] * np.sin(2 * np.pi * 10 * t + self.phase[c])
            if mode == "mains":
                x = x + 50 * np.sin(2 * np.pi * self.mains * t)
            out[c] = x
        return out


# ------------------------------------------------------------------ backends
class SyntheticBackend:
    name, layer = "synthetic", "SYNTHETIC"

    def __init__(self, mode="rest", fs=256, n_ch=4, mains=60.0):
        self.mode, self.fs, self.n_ch, self.mains = mode, fs, n_ch, mains
        self.ch_names = [f"S{i}" for i in range(n_ch)]

    def start(self):
        self.s = Synth(self.fs, self.n_ch, self.mains)
        self.t0, self.sent = time.monotonic(), 0

    def read(self):
        due = int((time.monotonic() - self.t0) * self.fs) - self.sent
        if due <= 0:
            return np.zeros((self.n_ch, 0))
        self.sent += due
        return self.s.chunk(due, self.mode)

    def stop(self):
        pass


class BrainFlowBackend:
    name = "brainflow"

    def __init__(self, board="SYNTHETIC_BOARD", serial_port="", mac="", ip="", ip_port=0):
        self.board_name, self.serial_port, self.mac = board, serial_port, mac
        self.ip, self.ip_port = ip, ip_port
        self.layer = "SYNTHETIC" if board == "SYNTHETIC_BOARD" else "MEASURED"

    def start(self):
        from brainflow.board_shim import BoardShim, BrainFlowInputParams, BoardIds
        if not hasattr(BoardIds, self.board_name):
            raise ValueError(f"unknown BrainFlow board {self.board_name}")
        bid = getattr(BoardIds, self.board_name).value
        p = BrainFlowInputParams()
        p.serial_port, p.mac_address, p.ip_address, p.ip_port = \
            self.serial_port, self.mac, self.ip, self.ip_port
        self.fs = BoardShim.get_sampling_rate(bid)
        self.rows = BoardShim.get_eeg_channels(bid)
        try:
            self.ch_names = list(BoardShim.get_eeg_names(bid))
        except Exception:
            self.ch_names = [f"ch{i}" for i in range(len(self.rows))]
        self.board = BoardShim(bid, p)
        self.board.prepare_session()
        self.board.start_stream()

    def read(self):
        d = self.board.get_board_data()   # drains buffer; EEG rows are in uV
        return d[self.rows, :] if d.size else np.zeros((len(self.rows), 0))

    def stop(self):
        try:
            self.board.stop_stream()
            self.board.release_session()
        except Exception:
            pass


class LSLBackend:
    name, layer = "lsl", "MEASURED"

    def __init__(self, stype="EEG", scale=1.0):
        self.stype, self.scale = stype, scale   # scale -> uV if stream isn't in uV

    def start(self):
        from pylsl import StreamInlet, resolve_byprop
        found = resolve_byprop("type", self.stype, timeout=10)
        if not found:
            raise RuntimeError(f"no LSL stream of type {self.stype}")
        self.inlet = StreamInlet(found[0], max_buflen=30)
        info = self.inlet.info()
        self.fs, self.n_ch = info.nominal_srate(), info.channel_count()
        names, ch = [], info.desc().child("channels").child("channel")
        for i in range(self.n_ch):
            names.append(ch.child_value("label") or f"ch{i}")
            ch = ch.next_sibling()
        self.ch_names = names

    def read(self):
        s, _ = self.inlet.pull_chunk(timeout=0.0)
        return (np.asarray(s, float).T * self.scale) if s else np.zeros((self.n_ch, 0))

    def stop(self):
        pass


class EmotivCortexBackend:
    """STUB. Contract: wss://localhost:6868 JSON-RPC (requestAccess, authorize,
    createSession, subscribe ['eeg']); needs license + client id/secret."""
    name, layer = "emotiv", "MEASURED"

    def start(self):
        raise NotImplementedError("Emotiv Cortex not implemented; use an LSL bridge")


# ------------------------------------------------------------------ features
def ci_b(series, bins=16, W=32):
    """Normalized Shannon entropy of a [0,1] series. None if < 8 samples."""
    x = np.clip(np.asarray(list(series)[-W:], float), 0, 1)
    if len(x) < 8:
        return None
    c, _ = np.histogram(x, bins=bins, range=(0, 1))
    p = c / c.sum()
    p = p[p > 0]
    h = float(-(p * np.log2(p)).sum())
    return 0.0 if h == 0 else h / math.log2(bins)


def quality(x, fs, mains):
    f, P = welch(x, fs=fs, nperseg=min(x.shape[1], int(2 * fs)), axis=1)
    tot_m, line_m = f >= 1, (f >= mains - 1) & (f <= mains + 1)
    tot = _trapz(P[:, tot_m], f[tot_m], axis=1) + 1e-20
    line = _trapz(P[:, line_m], f[line_m], axis=1) if line_m.any() else np.zeros(len(x))
    rms = np.sqrt((x ** 2).mean(axis=1))
    flat = x.std(axis=1) < 0.5
    sat = (np.abs(x) > 300).mean(axis=1) > 0.05
    lr = line / tot
    good = ~flat & ~sat & (lr < 0.3)
    return {"rms_uv": rms.round(2).tolist(), "flat": flat.tolist(),
            "saturated": sat.tolist(), "line_ratio": lr.round(3).tolist(),
            "good": good.tolist()}


def features(x, fs, mains=60.0):
    x = x - x.mean(axis=1, keepdims=True)
    q = quality(x, fs, mains)
    good = np.array(q["good"])
    out = {"quality": q, "usable": bool(good.any()), "bands_rel": None, "per_channel": None}
    if not good.any():
        return out
    y = x
    if mains < fs / 2 - 2:
        b, a = iirnotch(mains, 30, fs)
        y = filtfilt(b, a, y, axis=1)
    hi = min(45, 0.45 * fs)
    y = sosfiltfilt(butter(4, [1, hi], btype="band", fs=fs, output="sos"), y, axis=1)
    f, P = welch(y, fs=fs, nperseg=min(y.shape[1], int(2 * fs)), axis=1)
    tm = (f >= 1) & (f < 45)
    tot = _trapz(P[:, tm], f[tm], axis=1) + 1e-20
    per = {}
    for k, (lo, h) in BANDS.items():
        m = (f >= lo) & (f < h)
        per[k] = (_trapz(P[:, m], f[m], axis=1) / tot)
    out["per_channel"] = {k: v.round(4).tolist() for k, v in per.items()}
    out["bands_rel"] = {k: float(v[good].mean()) for k, v in per.items()}
    return out


# ------------------------------------------------------------------ engine
class Engine:
    def __init__(self, backend, win_s=4.0, hop_s=1.0, mains=60.0):
        self.b, self.win_s, self.hop_s, self.mains = backend, win_s, hop_s, mains
        self.lock, self.stop = threading.Lock(), threading.Event()
        self.latest, self.seq, self.dropped, self.err = None, 0, 0, None
        self.hist, self.buf = deque(maxlen=32), None

    def run(self):
        try:
            self.b.start()
            fs = self.b.fs
            cap, need = int(fs * 30), int(self.win_s * fs)
            last = time.monotonic()
            while not self.stop.is_set():
                new = self.b.read()
                if new.shape[1]:
                    self.buf = new if self.buf is None else \
                        np.concatenate([self.buf, new], axis=1)[:, -cap:]
                if (self.buf is not None and self.buf.shape[1] >= need
                        and time.monotonic() - last >= self.hop_s):
                    last = time.monotonic()
                    self._compute(self.buf[:, -need:], fs)
                time.sleep(0.02)
        except Exception as e:
            self.err = f"{type(e).__name__}: {e}"
        finally:
            try:
                self.b.stop()
            except Exception:
                pass

    def _compute(self, x, fs):
        f = features(x, fs, self.mains)
        with self.lock:
            if f["usable"]:
                self.hist.append(f["bands_rel"]["alpha"])
            else:
                self.dropped += 1
            self.seq += 1
            c = ci_b(self.hist)
            self.latest = {
                "seq": self.seq, "ts": time.time(), "fs": fs,
                "backend": self.b.name, "layer": self.b.layer,
                "channels": list(self.b.ch_names), "usable": f["usable"],
                "bands_rel": f["bands_rel"], "per_channel": f["per_channel"],
                "quality": f["quality"],
                "CI_B": c, "CI_B_note": "entropy of last<=32 alpha_rel values, 16 bins",
            }

    def status(self):
        return {"backend": self.b.name, "layer": self.b.layer, "seq": self.seq,
                "dropped": self.dropped, "error": self.err, "win_s": self.win_s,
                "hop_s": self.hop_s, "fs": getattr(self.b, "fs", None),
                "channels": getattr(self.b, "ch_names", []), "version": "eeg_httpd-1"}


def make_handler(eng: Engine, token: str, allow_raw: bool):
    def clean(o):
        if isinstance(o, float):
            return None if (o != o or o in (float("inf"), float("-inf"))) else o
        if isinstance(o, dict):
            return {k: clean(v) for k, v in o.items()}
        if isinstance(o, list):
            return [clean(v) for v in o]
        return o

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj):
            body = json.dumps(clean(obj)).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _ok(self):
            return (not token) or hmac.compare_digest(self.headers.get("X-EEG-Token", ""), token)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/healthz":
                return self._send(200 if not eng.err else 503, {"ok": not eng.err, "error": eng.err})
            if not self._ok():
                return self._send(401, {"error": "unauthorized"})
            if u.path == "/eeg/status":
                return self._send(200, eng.status())
            with eng.lock:
                latest = eng.latest
            if u.path in ("/eeg/bandpowers", "/eeg/quality"):
                if latest is None:
                    return self._send(503, {"error": "no_window_yet"})
                if u.path == "/eeg/quality":
                    return self._send(200, {"seq": latest["seq"], "quality": latest["quality"]})
                return self._send(200, latest)
            if u.path == "/eeg/window":
                q = parse_qs(u.query)
                if not (allow_raw and q.get("raw") == ["1"]):
                    return self._send(403, {"error": "raw_disabled"})
                if eng.buf is None:
                    return self._send(503, {"error": "no_data"})
                sec = min(10.0, float(q.get("seconds", ["2"])[0]))
                n = int(sec * eng.b.fs)
                return self._send(200, {"fs": eng.b.fs, "layer": eng.b.layer,
                                        "samples_uv": eng.buf[:, -n:].round(2).tolist()})
            self._send(404, {"error": "not_found"})

        def do_POST(self):
            if not self._ok():
                return self._send(401, {"error": "unauthorized"})
            if urlparse(self.path).path != "/eeg/mode" or eng.b.name != "synthetic":
                return self._send(404, {"error": "not_found"})
            try:
                mode = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))["mode"]
                assert mode in Synth.ALPHA
            except Exception:
                return self._send(400, {"error": "bad_mode"})
            eng.b.mode = mode
            self._send(200, {"mode": mode})
    return H


def build_backend(a):
    if a.backend == "synthetic":
        return SyntheticBackend(a.synthetic_mode, mains=a.mains)
    if a.backend == "brainflow":
        return BrainFlowBackend(a.board, a.serial_port, a.mac, a.ip, a.ip_port)
    if a.backend == "lsl":
        return LSLBackend(a.lsl_type, a.lsl_scale)
    if a.backend == "emotiv":
        return EmotivCortexBackend()
    raise SystemExit("unknown backend")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--backend", default="synthetic",
                    choices=["synthetic", "brainflow", "lsl", "emotiv"])
    ap.add_argument("--board", default="SYNTHETIC_BOARD", help="BrainFlow BoardIds name")
    ap.add_argument("--serial-port", default="")
    ap.add_argument("--mac", default="")
    ap.add_argument("--ip", default="")
    ap.add_argument("--ip-port", type=int, default=0)
    ap.add_argument("--lsl-type", default="EEG")
    ap.add_argument("--lsl-scale", type=float, default=1.0)
    ap.add_argument("--synthetic-mode", default="rest")
    ap.add_argument("--mains", type=float, default=60.0, help="50 or 60")
    ap.add_argument("--win", type=float, default=4.0)
    ap.add_argument("--hop", type=float, default=1.0)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--allow-raw", action="store_true")
    a = ap.parse_args()
    eng = Engine(build_backend(a), a.win, a.hop, a.mains)
    threading.Thread(target=eng.run, daemon=True).start()
    srv = ThreadingHTTPServer((a.host, a.port),
                              make_handler(eng, os.environ.get("EEG_TOKEN", ""), a.allow_raw))
    print(f"eeg_httpd on http://{a.host}:{a.port} backend={a.backend}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        eng.stop.set()


if __name__ == "__main__":
    main()
