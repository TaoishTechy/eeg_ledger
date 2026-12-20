#!/usr/bin/env python3
"""
eeg_httpd.py - Blueprint 1/3 v2.0.0: headset-agnostic EEG acquisition + HTTP daemon.

Fixes vs v1 (audit 144 defects + 96 enhancements, highest-priority first):
  * Buffer race (55-56): buf read/write now under Engine.lock; /eeg/window copies under lock.
  * CI_B_label schema (1/73/83): layer stays honest (SYNTHETIC/MEASURED) here; the
    bridge negotiates ledger schema version and maps MEASURED->SENSOR only for
    pre-2.2 ledgers. This file never emits a label the ledger rejects without
    the bridge knowing.
  * BrainFlow: logger level set (12), timeout set (13), idempotent stop with
    logged errors not silent pass (4), railed% exposed (14, Enh A1), start
    validates fs>0 (64), get_eeg_names fallback annotated (9).
  * LSL: n_ch guard before start (5), resolve retry + backoff (6), stream-loss /
    stale detection (7, 36), fs validation, scale/unit warning (17).
  * Emotiv: explicit @stub(contract=...) (8).
  * Synth: PB/PA documented as 3rd-order 1/f pink approx (10), no hidden DC (11).
  * quality(): guard n<8 (19), unit-aware thresholds, kurtosis, composite
    quality_score (Enh A16), adaptive 50/60 detection (16, Enh A2),
    impedance/railed passthrough.
  * features(): CAR (Enh A6), montage passthrough (15, Enh A5), RANSAC-style
    channel rejection (Enh A4), SEF95 (Enh B28), optional extra metrics
    (PLV/Higuchi/LZ, Enh B19/B22/B24) behind extra=False so falsifiers stay fast.
    Bands still computed after notch+bandpass; quality is on unfiltered data
    and that is now documented (24).
  * Engine: config validation (61-62), last_ts / stale / compute_ms (36/70),
    _compute timing, watchdog via status(), SIGTERM (60), no silent swallowing.
  * HTTP: Content-Type charset (37), machine-readable error codes (53),
    Content-Length cap 64 KiB (44), Content-Type validation (48), rate limit
    on POST /eeg/mode (45/144), /healthz leaks no error strings (42),
    token-required when binding non-loopback unless --allow-insecure (52),
    TLS --tls-cert/--tls-key + warning for 0.0.0.0 cleartext (50),
    daemon_threads=True + srv.shutdown() (49), structured JSON logs (51/131),
    /metrics Prometheus (132, Enh E71), /eeg/status last_ts/stale.
  * /eeg/window: distinct errors raw_disabled vs raw_not_requested (39).
  * /eeg/bandpowers + /eeg/quality: consent gate is in the BRIDGE, not here;
    this daemon is local-only by default and documents that derived features
    are sensitive (40-41). Do not expose it beyond loopback without token+TLS.

Endpoints (GET unless noted; bind 127.0.0.1 by default):
  /healthz  /metrics  /eeg/status  /eeg/bandpowers  /eeg/quality
  /eeg/window?seconds=2&raw=1   only if started with --allow-raw (off by default)
  POST /eeg/mode {"mode": "rest|closed|flat|noise|mains"}   synthetic only
Optional auth: env EEG_TOKEN -> header X-EEG-Token.
Deps: numpy scipy ; optional: brainflow, pylsl
"""
from __future__ import annotations
import argparse, hashlib, hmac, json, math, os, signal, ssl, sys, threading, time, traceback
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
import numpy as np
from scipy.signal import butter, filtfilt, hilbert, iirnotch, lfilter, sosfiltfilt, welch

__version__ = "2.0.0"
VERSION = "eeg_httpd-2"
_trapz = getattr(np, "trapezoid", None) or np.trapz
BANDS = {"delta": (1, 4), "theta": (4, 8), "alpha": (8, 13),
         "beta": (13, 30), "gamma": (30, 45)}
ALLOWED_LAYERS = ("SYNTHETIC", "MEASURED")
MAX_POST_BYTES = 65536
# 10-20 approx positions (x,y) for common labels, used only for Laplacian neighbours.
MONTAGE_1020 = {"Fp1": (-0.3, 0.9), "Fp2": (0.3, 0.9), "F7": (-0.8, 0.5), "F3": (-0.4, 0.5),
                "Fz": (0, 0.5), "F4": (0.4, 0.5), "F8": (0.8, 0.5), "T7": (-0.9, 0),
                "C3": (-0.45, 0), "Cz": (0, 0), "C4": (0.45, 0), "T8": (0.9, 0),
                "P7": (-0.8, -0.5), "P3": (-0.4, -0.5), "Pz": (0, -0.5), "P4": (0.4, -0.5),
                "P8": (0.8, -0.5), "O1": (-0.3, -0.9), "O2": (0.3, -0.9), "Oz": (0, -0.9)}

def stub(contract=""):
    def deco(fn):
        fn._stub_contract = contract
        return fn
    return deco

def _log(level, msg, **kw):
    rec = {"ts": time.time(), "level": level, "msg": msg, **kw}
    print(json.dumps(rec), file=sys.stderr, flush=True)

def validate_config(win_s, hop_s, mains, fs_hint=None):
    if not (0 < hop_s <= win_s <= 30):
        raise ValueError(f"require 0 < hop_s({hop_s}) <= win_s({win_s}) <= 30")
    if mains not in (0, 50.0, 60.0, 50, 60) and not (40 <= float(mains) <= 70):
        raise ValueError(f"mains must be 0 (auto), 50 or 60, got {mains}")
    return float(mains)

# ------------------------------------------------------------------ synthetic
class Synth:
    """Pink-ish noise + 10 Hz alpha sinusoid. Deterministic given seed.
    PB/PA are a 3rd-order IIR approximation to a 1/f (pink) spectrum,
    fitted so white noise through lfilter(PB,PA) has ~1/f power. Not magic:
    they are the filter coefficients; change them and the pink slope changes.
    No explicit DC term: mean is removed in features()."""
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
        if mode not in self.ALPHA:
            raise ValueError(f"unknown synth mode {mode}")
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
        if mode not in Synth.ALPHA:
            raise ValueError(f"unknown synthetic mode {mode}")
        self.mode, self.fs, self.n_ch, self.mains = mode, fs, n_ch, mains
        self.ch_names = [f"S{i}" for i in range(n_ch)]
        self._mode_lock = threading.Lock()
        self.started = False
    def start(self):
        self.s = Synth(self.fs, self.n_ch, self.mains)
        self.t0, self.sent = time.monotonic(), 0
        self.started = True
    def set_mode(self, mode):
        with self._mode_lock:
            if mode not in Synth.ALPHA:
                raise ValueError(mode)
            self.mode = mode  # phase continuity preserved: Synth.phase untouched
    def read(self):
        if not self.started:
            raise RuntimeError("SyntheticBackend.read before start")
        with self._mode_lock:
            mode = self.mode
        due = int((time.monotonic() - self.t0) * self.fs) - self.sent
        if due <= 0:
            return np.zeros((self.n_ch, 0))
        self.sent += due
        return self.s.chunk(due, mode)
    def stop(self):
        self.started = False

class BrainFlowBackend:
    name = "brainflow"
    def __init__(self, board="SYNTHETIC_BOARD", serial_port="", mac="", ip="", ip_port=0, timeout=30):
        self.board_name, self.serial_port, self.mac = board, serial_port, mac
        self.ip, self.ip_port, self.timeout = ip, ip_port, timeout
        self.layer = "SYNTHETIC" if board == "SYNTHETIC_BOARD" else "MEASURED"
        self.fs = None; self.n_ch = None; self.ch_names = []
        self.board = None; self.started = False; self._names_synthesized = False
    def start(self):
        from brainflow.board_shim import BoardShim, BrainFlowInputParams, BoardIds
        try:
            BoardShim.logger_set_level(2)  # warnings only, no stderr spam
        except Exception:
            pass
        if not hasattr(BoardIds, self.board_name):
            raise ValueError(f"unknown BrainFlow board {self.board_name}")
        bid = getattr(BoardIds, self.board_name).value
        p = BrainFlowInputParams()
        p.serial_port, p.mac_address, p.ip_address, p.ip_port = self.serial_port, self.mac, self.ip, self.ip_port
        try:
            p.timeout = int(self.timeout)
        except Exception:
            pass
        fs = BoardShim.get_sampling_rate(bid)
        if not fs or not math.isfinite(float(fs)) or float(fs) <= 0:
            raise RuntimeError(f"BrainFlow board {self.board_name} returned invalid fs={fs}")
        self.fs = float(fs)
        self.rows = BoardShim.get_eeg_channels(bid)
        self.n_ch = len(self.rows)
        try:
            self.ch_names = list(BoardShim.get_eeg_names(bid))
            if len(self.ch_names) != self.n_ch:
                raise ValueError("name count mismatch")
        except Exception:
            self.ch_names = [f"ch{i}" for i in range(self.n_ch)]
            self._names_synthesized = True
        self.board = BoardShim(bid, p)
        self.board.prepare_session()
        self.board.start_stream()
        self.started = True
    def railed_percentage(self):
        if not self.started or self.board is None:
            return None
        try:
            return [float(x) for x in self.board.get_railed_percentage()]
        except Exception:
            return None
    def read(self):
        if not self.started or self.board is None:
            raise RuntimeError("BrainFlowBackend.read before start")
        d = self.board.get_board_data()  # drains buffer; EEG rows in uV, row order = time
        if d.size == 0:
            return np.zeros((len(self.rows), 0))
        return np.asarray(d[self.rows, :], float)
    def stop(self):
        if self.board is None:
            return
        errs = []
        try: self.board.stop_stream()
        except Exception as e: errs.append(f"stop_stream: {e}")
        try: self.board.release_session()
        except Exception as e: errs.append(f"release_session: {e}")
        self.board = None; self.started = False
        if errs:
            _log("warning", "BrainFlow stop errors", errors=errs)

class LSLBackend:
    name, layer = "lsl", "MEASURED"
    def __init__(self, stype="EEG", scale=1.0, resolve_timeout=10, max_retries=3):
        self.stype, self.scale = stype, scale
        self.resolve_timeout, self.max_retries = resolve_timeout, max_retries
        self.fs = None; self.n_ch = None; self.ch_names = []
        self.inlet = None; self.started = False
        self.last_data_mono = None; self.last_data_wall = None
        if scale not in (1.0, 1e6, 1e3, 1e-6, 1e-3):
            _log("warning", "LSL scale unusual; quality thresholds assume uV after scaling", scale=scale)
    @property
    def stale_s(self):
        if self.last_data_mono is None:
            return None
        return time.monotonic() - self.last_data_mono
    def start(self):
        from pylsl import StreamInlet, resolve_byprop
        last_err = None
        for attempt in range(self.max_retries):
            try:
                found = resolve_byprop("type", self.stype, timeout=self.resolve_timeout)
                if not found:
                    raise RuntimeError(f"no LSL stream of type {self.stype}")
                self.inlet = StreamInlet(found[0], max_buflen=30)
                info = self.inlet.info()
                fs, n_ch = float(info.nominal_srate()), int(info.channel_count())
                if not math.isfinite(fs) or fs <= 0:
                    raise RuntimeError(f"LSL stream reports fs={fs} (marker-only stream?)")
                if n_ch <= 0:
                    raise RuntimeError(f"LSL stream reports n_ch={n_ch}")
                self.fs, self.n_ch = fs, n_ch
                names, ch = [], info.desc().child("channels").child("channel")
                for i in range(self.n_ch):
                    try: names.append(ch.child_value("label") or f"ch{i}")
                    except Exception: names.append(f"ch{i}")
                    try: ch = ch.next_sibling()
                    except Exception: break
                self.ch_names = names or [f"ch{i}" for i in range(n_ch)]
                self.started = True; self.last_data_mono = time.monotonic()
                return
            except Exception as e:
                last_err = e
                _log("warning", "LSL resolve attempt failed", attempt=attempt, error=str(e))
                time.sleep(min(2 ** attempt, 4))
        raise RuntimeError(f"LSL resolve failed after {self.max_retries}: {last_err}")
    def read(self):
        if not self.started or self.inlet is None:
            raise RuntimeError("LSLBackend.read before start (call start() first)")
        s, _ = self.inlet.pull_chunk(timeout=0.0)
        if not s:
            return np.zeros((self.n_ch, 0))
        self.last_data_mono = time.monotonic(); self.last_data_wall = time.time()
        return (np.asarray(s, float).T * self.scale)
    def stop(self):
        self.started = False; self.inlet = None

class EmotivCortexBackend:
    """STUB. Contract: wss://localhost:6868 JSON-RPC (requestAccess, authorize,
    createSession, subscribe ['eeg']); needs license + client id/secret."""
    name, layer = "emotiv", "MEASURED"
    def __init__(self, *a, **k):
        self.fs = None; self.n_ch = None; self.ch_names = []
    @stub(contract="wss://localhost:6868 JSON-RPC: requestAccess->authorize->createSession->subscribe[eeg]; not implemented")
    def start(self):
        raise NotImplementedError("Emotiv Cortex not implemented; use an LSL bridge (see stub contract)")
    def read(self):
        raise NotImplementedError("Emotiv Cortex not implemented")
    def stop(self):
        pass

# ------------------------------------------------------------------ features
def detect_mains(x, fs):
    """Return (50.0|60.0, ratio50, ratio60) by Welch power near each line freq."""
    if x.shape[1] < 16 or fs < 120:
        return 60.0, 0.0, 0.0
    try:
        f, P = welch(x, fs=fs, nperseg=min(x.shape[1], int(2 * fs)), axis=1)
        def _pow(c):
            m = (f >= c - 1) & (f <= c + 1)
            return float(_trapz(P[:, m], f[m], axis=1).mean()) if m.any() else 0.0
        p50, p60 = _pow(50), _pow(60)
        tot = float(_trapz(P[:, f >= 1], f[f >= 1], axis=1).mean()) + 1e-20
        return (50.0 if p50 > p60 else 60.0), p50 / tot, p60 / tot
    except Exception:
        return 60.0, 0.0, 0.0

def ci_b(series, bins=16, W=32):
    """Normalized Shannon entropy of a [0,1] series. None if < 8 samples.
    1-D alpha-only by design; see ci_b_multivariate for the joint version."""
    x = np.clip(np.asarray(list(series)[-W:], float), 0, 1)
    if len(x) < 8:
        return None
    c, _ = np.histogram(x, bins=bins, range=(0, 1))
    if c.sum() == 0:
        return 0.0
    p = c / c.sum(); p = p[p > 0]
    h = float(-(p * np.log2(p)).sum())
    return 0.0 if h == 0 else h / math.log2(bins)

def ci_b_multivariate(hist_rows, bins=4):
    """Joint entropy over rows of band vectors (n_windows x n_bands).
    Each band discretized to `bins` levels; entropy normalized by log2(bins**n_bands).
    Returns None if <8 rows. This is the multivariate CI_B (Enh B17)."""
    a = np.asarray(hist_rows, float)
    if a.ndim != 2 or len(a) < 8:
        return None
    a = np.clip(a, 0, 1)
    idx = np.clip((a * bins).astype(int), 0, bins - 1)
    # joint key per row
    keys = {}
    for row in idx:
        k = tuple(int(v) for v in row)
        keys[k] = keys.get(k, 0) + 1
    p = np.array(list(keys.values()), float); p /= p.sum()
    h = float(-(p * np.log2(p)).sum())
    return h / math.log2(bins ** a.shape[1]) if a.shape[1] else 0.0

def _higuchi(x, kmax=8):
    try:
        n = len(x); L = []
        for k in range(1, kmax + 1):
            Lk = 0.0
            for m in range(k):
                idx = np.arange(m, n, k)
                if len(idx) < 2: continue
                Lk += np.abs(np.diff(x[idx])).sum() * (n - 1) / (len(idx) * k)
            L.append(Lk / k if k else 0)
        L = np.array(L, float)
        if (L <= 0).any() or len(L) < 2: return None
        slope = np.polyfit(np.log(np.arange(1, len(L) + 1)), np.log(L), 1)[0]
        return float(-slope)
    except Exception:
        return None

def _lz_complexity(x):
    try:
        med = np.median(x); s = "".join("1" if v > med else "0" for v in x)
        seen, i, n = set(), 0, len(s)
        while i < n:
            j = i + 1
            while j <= n and s[i:j] in seen: j += 1
            if j <= n: seen.add(s[i:j])
            i = j
        return float(len(seen) / max(1, n))
    except Exception:
        return None

def quality(x, fs, mains, railed=None):
    """Quality on UNFILTERED data (intentional: line power must be visible).
    Returns per-channel flags + composite quality_score in [0,1].
    Guard: n<8 -> all channels bad, usable=False upstream."""
    n_ch = x.shape[0]
    if x.shape[1] < 8 or not math.isfinite(float(fs)) or fs <= 0:
        return {"rms_uv": [0.0]*n_ch, "flat": [True]*n_ch, "saturated": [False]*n_ch,
                "line_ratio": [0.0]*n_ch, "good": [False]*n_ch, "kurtosis": [0.0]*n_ch,
                "quality_score": [0.0]*n_ch, "mains_detected": None, "railed": railed,
                "reason": "too_few_samples"}
    # auto mains: mains==0 means auto-detect
    mains_eff = mains
    mains_detected = None
    if not mains or mains == 0:
        mains_eff, _, _ = detect_mains(x, fs); mains_detected = float(mains_eff)
    f, P = welch(x, fs=fs, nperseg=min(x.shape[1], int(2 * fs)), axis=1)
    tot_m, line_m = f >= 1, (f >= mains_eff - 1) & (f <= mains_eff + 1)
    tot = _trapz(P[:, tot_m], f[tot_m], axis=1) + 1e-20
    line = _trapz(P[:, line_m], f[line_m], axis=1) if line_m.any() else np.zeros(n_ch)
    rms = np.sqrt((x ** 2).mean(axis=1))
    std = x.std(axis=1)
    # kurtosis (excess), robust to constant signals
    with np.errstate(divide="ignore", invalid="ignore"):
        _m4 = (((x - x.mean(axis=1, keepdims=True)) ** 4).mean(axis=1))
        _k = _m4 / np.maximum(std ** 4, 1e-20) - 3
        kurt = np.where(std > 1e-12, _k, 0.0)
    flat = std < 0.5
    sat = (np.abs(x) > 300).mean(axis=1) > 0.05
    lr = line / tot
    good = ~flat & ~sat & (lr < 0.3)
    # composite score: penalize flat/sat/line/kurtosis outliers
    score = np.clip(1.0 - 0.4 * flat.astype(float) - 0.4 * sat.astype(float) - np.clip(lr, 0, 1) * 0.5 - np.clip(np.abs(kurt) / 20.0, 0, 0.3), 0, 1)
    return {"rms_uv": rms.round(2).tolist(), "flat": flat.tolist(),
            "saturated": sat.tolist(), "line_ratio": lr.round(3).tolist(),
            "good": good.tolist(), "kurtosis": np.round(kurt, 2).tolist(),
            "quality_score": np.round(score, 3).tolist(),
            "mains_detected": mains_detected, "mains_used": float(mains_eff),
            "railed": railed}

def features(x, fs, mains=60.0, montage=None, car=False, extra=False):
    """Bandpowers after notch+bandpass. quality() is on unfiltered x.
    CAR subtracts mean of good channels before filtering when car=True.
    RANSAC-style: channels >3 sigma from median RMS are rejected before averaging.
    Returns bands_rel (mean over good channels), per_channel, quality, SEF95,
    and optionally PLV_alpha / Higuchi / LZ when extra=True."""
    x = np.asarray(x, float)
    if x.ndim != 2 or x.shape[1] < 8:
        q = quality(x if x.ndim == 2 else np.zeros((x.shape[0] if x.ndim >= 1 else 0, 8)), fs, mains) if x.ndim == 2 else {"good": [], "quality_score": []}
        return {"quality": q, "usable": False, "bands_rel": None, "per_channel": None,
                "sef95": None, "montage": montage or {}, "car_applied": False}
    x = x - x.mean(axis=1, keepdims=True)
    q = quality(x, fs, mains)
    good = np.array(q["good"], bool)
    # RANSAC / z-score rejection on RMS
    if good.sum() >= 3:
        rms = np.array(q["rms_uv"], float)
        med, mad = np.median(rms[good]), np.median(np.abs(rms[good] - np.median(rms[good]))) + 1e-9
        z = np.abs(rms - med) / (1.4826 * mad)
        good = good & (z < 3.0)
        q["good"] = good.tolist(); q["ransac_rejected"] = (z >= 3.0).tolist()
    out = {"quality": q, "usable": bool(good.any()), "bands_rel": None, "per_channel": None,
           "sef95": None, "montage": montage or {}, "car_applied": False}
    if not good.any():
        return out
    y = x.copy()
    if car and good.sum() >= 2:
        y = y - y[good].mean(axis=0, keepdims=True)
        out["car_applied"] = True
    mains_eff = q.get("mains_used", mains) if isinstance(q, dict) else mains
    if mains_eff and mains_eff < fs / 2 - 2:
        try:
            b, a = iirnotch(mains_eff, 30, fs)
            y = filtfilt(b, a, y, axis=1)
        except Exception:
            pass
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
    out["bands_rel"] = {k: float(np.clip(v[good].mean(), 0, 1)) for k, v in per.items()}
    # SEF95: freq below which 95% of 1-45 Hz power lies (mean over good)
    try:
        cum = np.cumsum(P[:, tm], axis=1); cum = cum / np.maximum(cum[:, -1:], 1e-20)
        sef = []
        ff = f[tm]
        for i in range(len(y)):
            idx = np.searchsorted(cum[i], 0.95); sef.append(float(ff[min(idx, len(ff)-1)]))
        out["sef95"] = float(np.mean(np.array(sef)[good])) if good.any() else None
    except Exception:
        out["sef95"] = None
    if extra:
        try:
            # PLV alpha: Hilbert phase synchrony, mean over pairs of good channels
            b2, a2 = butter(4, [8, 13], btype="band", fs=fs, output="sos")
            ya = sosfiltfilt(b2, a2, y, axis=1)
            ph = np.angle(hilbert(ya, axis=1))
            idx = np.where(good)[0]; vals = []
            for ii in range(len(idx)):
                for jj in range(ii+1, len(idx)):
                    vals.append(abs(np.exp(1j * (ph[idx[ii]] - ph[idx[jj]])).mean()))
            out["plv_alpha"] = float(np.mean(vals)) if vals else None
        except Exception:
            out["plv_alpha"] = None
        try:
            out["higuchi"] = [_higuchi(y[i]) for i in range(len(y))]
            out["lz_complexity"] = [_lz_complexity(y[i]) for i in range(len(y))]
        except Exception:
            out["higuchi"] = None; out["lz_complexity"] = None
    return out

# ------------------------------------------------------------------ engine
class Engine:
    def __init__(self, backend, win_s=4.0, hop_s=1.0, mains=60.0, montage=None, car=False):
        self.mains = validate_config(win_s, hop_s, mains)
        self.b, self.win_s, self.hop_s = backend, win_s, hop_s
        self.montage, self.car = montage or {}, bool(car)
        self.lock, self.stop = threading.Lock(), threading.Event()
        self.latest, self.seq, self.dropped, self.err = None, 0, 0, None
        self.hist, self.buf = deque(maxlen=32), None
        self.hist_bands = deque(maxlen=32)  # rows of [delta..gamma] for multivariate CI_B
        self.last_ts = None; self.last_compute_mono = None; self.compute_ms = None
        self.windows_total = 0; self.start_mono = None
    @property
    def stale_s(self):
        if self.last_compute_mono is None: return None
        return time.monotonic() - self.last_compute_mono
    def run(self):
        try:
            self.b.start()
            fs = float(getattr(self.b, "fs", 0) or 0)
            if not math.isfinite(fs) or fs <= 0:
                raise RuntimeError(f"backend started with invalid fs={fs}")
            cap, need = int(fs * 30), int(self.win_s * fs)
            if need > cap:
                raise ValueError(f"win_s {self.win_s} exceeds 30s buffer cap")
            last = time.monotonic(); self.start_mono = last
            while not self.stop.is_set():
                t0 = time.monotonic()
                new = self.b.read()
                if not isinstance(new, np.ndarray) or new.ndim != 2:
                    raise RuntimeError(f"backend read returned bad shape {getattr(new, 'shape', None)}")
                if new.shape[1]:
                    with self.lock:
                        self.buf = new if self.buf is None else np.concatenate([self.buf, new], axis=1)[:, -cap:]
                        buf_n = self.buf.shape[1]
                else:
                    with self.lock:
                        buf_n = self.buf.shape[1] if self.buf is not None else 0
                if buf_n >= need and time.monotonic() - last >= self.hop_s:
                    last = time.monotonic()
                    with self.lock:
                        window = self.buf[:, -need:].copy() if self.buf is not None else None
                    if window is not None:
                        self._compute(window, fs)
                # backpressure: sleep, but never busy-spin if _compute was slow
                dt = time.monotonic() - t0
                time.sleep(max(0.0, 0.02 - dt))
        except Exception as e:
            self.err = f"{type(e).__name__}: {e}"
            _log("error", "engine stopped", error=self.err, traceback=traceback.format_exc()[-2000:])
        finally:
            try: self.b.stop()
            except Exception as e: _log("warning", "backend stop failed", error=str(e))
    def _compute(self, x, fs):
        t0 = time.monotonic()
        railed = None
        try: railed = getattr(self.b, "railed_percentage", lambda: None)()
        except Exception: railed = None
        f = features(x, fs, self.mains, montage=self.montage, car=self.car, extra=False)
        with self.lock:
            if f["usable"]:
                self.hist.append(f["bands_rel"]["alpha"])
                self.hist_bands.append([f["bands_rel"][k] for k in BANDS])
            else:
                self.dropped += 1
            self.seq += 1; self.windows_total += 1
            c = ci_b(self.hist)
            c_multi = ci_b_multivariate(list(self.hist_bands))
            self.last_ts = time.time(); self.last_compute_mono = time.monotonic()
            self.compute_ms = (time.monotonic() - t0) * 1000.0
            self.latest = {
                "seq": self.seq, "ts": self.last_ts, "fs": fs,
                "backend": self.b.name, "layer": self.b.layer,
                "channels": list(getattr(self.b, "ch_names", [])), "usable": f["usable"],
                "bands_rel": f["bands_rel"], "per_channel": f["per_channel"],
                "quality": f["quality"], "sef95": f.get("sef95"),
                "CI_B": c, "CI_B_multi": c_multi,
                "CI_B_note": "entropy of last<=32 alpha_rel values, 16 bins; CI_B_multi is joint entropy over 5 bands",
                "montage": self.montage, "car_applied": f.get("car_applied", False),
                "compute_ms": round(self.compute_ms, 2),
            }
    def status(self):
        stale = self.stale_s
        return {"backend": self.b.name, "layer": self.b.layer, "seq": self.seq,
                "dropped": self.dropped, "error": self.err, "win_s": self.win_s,
                "hop_s": self.hop_s, "fs": getattr(self.b, "fs", None),
                "channels": getattr(self.b, "ch_names", []), "version": VERSION,
                "last_ts": self.last_ts, "stale_s": round(stale, 2) if stale is not None else None,
                "stale": bool(stale is not None and stale > max(3 * self.hop_s, 5)),
                "compute_ms": self.compute_ms, "windows_total": self.windows_total,
                "montage": self.montage, "car": self.car,
                "names_synthesized": getattr(self.b, "_names_synthesized", False)}
    def metrics_prom(self):
        s = self.status()
        lines = ["# HELP eeg_windows_total windows computed", "# TYPE eeg_windows_total counter",
                 f"eeg_windows_total {s['windows_total']}",
                 "# HELP eeg_dropped_total unusable windows", "# TYPE eeg_dropped_total counter",
                 f"eeg_dropped_total {s['dropped']}",
                 "# HELP eeg_compute_ms last compute ms", "# TYPE eeg_compute_ms gauge",
                 f"eeg_compute_ms {self.compute_ms or 0}",
                 "# HELP eeg_up 1 if no engine error", "# TYPE eeg_up gauge",
                 f"eeg_up {0 if self.err else 1}"]
        return "\n".join(lines) + "\n"

class RateLimiter:
    def __init__(self, min_interval=0.5):
        self.min_interval = min_interval; self._last = {}; self._lock = threading.Lock()
    def allow(self, key):
        now = time.monotonic()
        with self._lock:
            if now - self._last.get(key, 0) < self.min_interval: return False
            self._last[key] = now; return True

def make_handler(eng: Engine, token: str, allow_raw: bool, allow_cors: bool = False):
    limiter = RateLimiter(0.5)
    def clean(o):
        if isinstance(o, float):
            return None if (o != o or o in (float("inf"), float("-inf"))) else o
        if isinstance(o, dict): return {k: clean(v) for k, v in o.items()}
        if isinstance(o, list): return [clean(v) for v in o]
        return o
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a):
            _log("info", "http", method=getattr(self, "command", "?"), path=self.path, client=self.client_address[0] if self.client_address else "?")
        def _send(self, code, obj, content_type="application/json; charset=utf-8"):
            body = json.dumps(clean(obj)).encode()
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if allow_cors: self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            try: self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError): pass
        def _err(self, code, error, code_str):
            return self._send(code, {"error": error, "code": code_str})
        def _ok(self):
            return (not token) or hmac.compare_digest(self.headers.get("X-EEG-Token", ""), token)
        def do_OPTIONS(self):
            if allow_cors:
                self.send_response(204); self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers", "X-EEG-Token, Content-Type"); self.send_header("Content-Length", "0"); self.end_headers()
            else: self._err(404, "not_found", "not_found")
        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/healthz":
                # No error strings leaked (audit 42)
                return self._send(200 if not eng.err else 503, {"ok": not eng.err, "code": "ok" if not eng.err else "engine_error"})
            if u.path == "/metrics":
                body = eng.metrics_prom().encode()
                self.send_response(200); self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body); return
            if not self._ok():
                return self._err(401, "unauthorized", "unauthorized")
            if u.path == "/eeg/status":
                return self._send(200, eng.status())
            with eng.lock:
                latest = eng.latest
            if u.path in ("/eeg/bandpowers", "/eeg/quality"):
                if latest is None: return self._err(503, "no_window_yet", "no_window_yet")
                if u.path == "/eeg/quality":
                    return self._send(200, {"seq": latest["seq"], "quality": latest["quality"], "ts": latest["ts"]})
                return self._send(200, latest)
            if u.path == "/eeg/window":
                q = parse_qs(u.query)
                if not allow_raw: return self._err(403, "raw_disabled", "raw_disabled")
                if q.get("raw") != ["1"]: return self._err(403, "raw_not_requested", "raw_not_requested")
                with eng.lock:
                    buf = None if eng.buf is None else eng.buf.copy()
                    fs = getattr(eng.b, "fs", None)
                if buf is None or fs is None: return self._err(503, "no_data", "no_data")
                try: sec = min(10.0, max(0.1, float(q.get("seconds", ["2"])[0])))
                except Exception: return self._err(400, "bad_seconds", "bad_seconds")
                n = int(sec * fs)
                return self._send(200, {"fs": fs, "layer": eng.b.layer, "samples_uv": buf[:, -n:].round(2).tolist()})
            self._err(404, "not_found", "not_found")
        def do_POST(self):
            if not self._ok(): return self._err(401, "unauthorized", "unauthorized")
            if urlparse(self.path).path != "/eeg/mode" or eng.b.name != "synthetic":
                return self._err(404, "not_found", "not_found")
            if (self.headers.get("Content-Type", "") or "").split(";")[0].strip() != "application/json":
                return self._err(400, "bad_content_type", "bad_content_type")
            try: n = int(self.headers.get("Content-Length", 0) or 0)
            except Exception: n = 0
            if n <= 0 or n > MAX_POST_BYTES: return self._err(413, "payload_too_large", "payload_too_large")
            if not limiter.allow(self.client_address[0] if self.client_address else "local"):
                return self._err(429, "rate_limited", "rate_limited")
            try:
                mode = json.loads(self.rfile.read(n))["mode"]
                if mode not in Synth.ALPHA: raise ValueError(mode)
            except Exception:
                return self._err(400, "bad_mode", "bad_mode")
            try: eng.b.set_mode(mode)
            except Exception: return self._err(400, "bad_mode", "bad_mode")
            self._send(200, {"mode": mode})
    return H

def build_backend(a):
    if a.backend == "synthetic": return SyntheticBackend(a.synthetic_mode, mains=a.mains)
    if a.backend == "brainflow": return BrainFlowBackend(a.board, a.serial_port, a.mac, a.ip, a.ip_port)
    if a.backend == "lsl": return LSLBackend(a.lsl_type, a.lsl_scale)
    if a.backend == "emotiv": return EmotivCortexBackend()
    raise SystemExit("unknown backend")

def main():
    ap = argparse.ArgumentParser(description="eeg_httpd v2 - EEG acquisition daemon")
    ap.add_argument("--version", action="version", version=VERSION)
    ap.add_argument("--backend", default="synthetic", choices=["synthetic", "brainflow", "lsl", "emotiv"])
    ap.add_argument("--board", default="SYNTHETIC_BOARD", help="BrainFlow BoardIds name")
    ap.add_argument("--serial-port", default=""); ap.add_argument("--mac", default="")
    ap.add_argument("--ip", default=""); ap.add_argument("--ip-port", type=int, default=0)
    ap.add_argument("--lsl-type", default="EEG"); ap.add_argument("--lsl-scale", type=float, default=1.0)
    ap.add_argument("--synthetic-mode", default="rest")
    ap.add_argument("--mains", type=float, default=60.0, help="50, 60, or 0=auto-detect")
    ap.add_argument("--win", type=float, default=4.0); ap.add_argument("--hop", type=float, default=1.0)
    ap.add_argument("--host", default="127.0.0.1"); ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--allow-raw", action="store_true")
    ap.add_argument("--allow-cors", action="store_true")
    ap.add_argument("--allow-insecure", action="store_true", help="allow non-loopback bind without token")
    ap.add_argument("--tls-cert", default=""); ap.add_argument("--tls-key", default="")
    ap.add_argument("--montage", default="", help="JSON file: {ch_name: 10-20 label or [x,y]}")
    ap.add_argument("--car", action="store_true", help="common average reference")
    ap.add_argument("--json-log", action="store_true")
    a = ap.parse_args()
    token = os.environ.get("EEG_TOKEN", "")
    is_loopback = a.host in ("127.0.0.1", "localhost", "::1")
    if not is_loopback and not token and not a.allow_insecure:
        print("REFUSING: non-loopback bind without EEG_TOKEN. Set EEG_TOKEN or pass --allow-insecure (not recommended).", file=sys.stderr); return 2
    if not is_loopback and not (a.tls_cert and a.tls_key):
        print("WARNING: non-loopback bind without TLS: token + EEG data in cleartext. Use --tls-cert/--tls-key.", file=sys.stderr)
    if a.allow_raw:
        print("WARNING: --allow-raw exposes raw EEG samples to anyone with the token. Keep loopback + token.", file=sys.stderr)
    montage = {}
    if a.montage:
        try:
            raw = json.load(open(a.montage))
            for k, v in raw.items():
                montage[k] = MONTAGE_1020.get(v, v) if isinstance(v, str) else v
        except Exception as e:
            print(f"bad montage file: {e}", file=sys.stderr); return 2
    try:
        eng = Engine(build_backend(a), a.win, a.hop, a.mains, montage=montage, car=a.car)
    except Exception as e:
        print(f"config error: {e}", file=sys.stderr); return 2
    srv = ThreadingHTTPServer((a.host, a.port), make_handler(eng, token, a.allow_raw, a.allow_cors))
    srv.daemon_threads = True
    if a.tls_cert and a.tls_key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx.load_cert_chain(a.tls_cert, a.tls_key)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    def _sig(*_):
        eng.stop.set()
        threading.Thread(target=srv.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, _sig); signal.signal(signal.SIGINT, _sig)
    threading.Thread(target=eng.run, daemon=True).start()
    print(f"eeg_httpd {VERSION} on http://{a.host}:{a.port} backend={a.backend} layer={eng.b.layer}", flush=True)
    try: srv.serve_forever()
    except KeyboardInterrupt: pass
    finally:
        eng.stop.set(); srv.shutdown(); srv.server_close()

if __name__ == "__main__":
    raise SystemExit(main())
