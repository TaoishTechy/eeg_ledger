#!/usr/bin/env python3
"""
eeg_ledger_bridge.py - Blueprint 2/3 v2.0.0: eeg_httpd -> Holographic Ledger (HLA v2.2).

Fixes vs v1 (audit):
  * Schema (1/73/83/141): negotiates ledger version via GET /status.
    v>=2.2 -> CI_B_label = MEASURED/SYNTHETIC. v<2.2 -> MEASURED maps to
    SENSOR (the only label old schemas accept) and a warning is logged.
    Never sends a label the ledger will reject without knowing.
  * Consent re-check mid-run (90/91): verified at start, before every submit,
    and every --consent-recheck-s seconds; expiry kills the run.
  * Idempotency (124, Enh C36/E79): request_id = sha256(canonical(body
    without request_id)) sent in every body; ledger dedups on replay.
  * Hash-chain (Enh C40): each event carries prev_hash = previous event hash.
  * Privacy (127): payload hash upgraded to v2 = 8-bit bins (40 bits) +
    optional Laplace DP (Enh C39, --dp-epsilon, default off = exact, so
    falsifiers stay deterministic). v1 4-bit kept as legacy function.
    8-bit is still lossy/quantized, NOT cryptographic hiding: anyone with
    the ledger can brute-force ~40 bits. Documented, not oversold.
  * Salted subject_hash (126): sha256(salt || subject); salt stored in consent.
  * 400 vs 5xx (80): 400 -> deadletter.jsonl with reason, never retried.
    Transient -> outbox with fsync (79). Replay per-line try/except (122).
  * Outbox unbounded (121): --max-outbox-lines (default 10000); oldest dropped
    with counter. Events in memory capped --max-events (77/120): overflow
    goes to outbox WAL immediately, not lost on crash.
  * Duplicate / replay (124): request_id + prev_hash.
  * Timestamp (81): uses daemon ts when available, else host time; ts_source
    honest about NTP (flag 3 kept: set --ts-source host_ntp only if NTP runs).
  * Consent: scope parameterized (75), subject binding via salted hash (76),
    rotation chain prev_pub (Enh C35), revocation list check (Enh C44),
    audit grant log (125, Enh C43) via --audit-log.
  * Ledger version / chain (72/140): --chain-id passed through; test chains
    (hla-test-*) refuse MEASURED (flag 2 enforced client-side).
  * Ops: SIGTERM graceful (134), bridge /healthz (135, Enh E76),
    exponential backoff (Enh E78), backpressure drop counter (Enh E77),
    --validate dry-run against /validate (Enh E75), --version (137),
    structured JSON logs, User-Agent (123), timeout handling.
  * build_body now takes daemon ts, request_id, prev_hash, chain_id,
    schema version, dp + nonce (Enh C41 per-session nonce).
Subcommands: run | make-consent | replay-outbox | validate | health
Deps: cryptography
"""
from __future__ import annotations
import argparse, hashlib, hmac, json, math, os, random, signal, sys, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

__version__ = "2.0.0"
VERSION = "eeg_ledger_bridge-2"
BAND_ORDER = ["delta", "theta", "alpha", "beta", "gamma"]
CALIB = {"eeg_alpha_rel_bp": {"name": "eeg_alpha_rel_bp", "x_min": 0, "x_max": 10000, "offset": 0, "gain": 1, "unit": "bp"}}
USER_AGENT = "eeg_ledger_bridge/2.0.0"

def _log(level, msg, **kw):
    print(json.dumps({"ts": time.time(), "level": level, "msg": msg, **kw}), file=sys.stderr, flush=True)

def canonical_json(o, _d=0) -> bytes:
    """Minimal JCS-style serializer. Floats banned on purpose."""
    if _d > 64: raise ValueError("depth")
    def ser(o):
        if o is None: return "null"
        if isinstance(o, bool): return "true" if o else "false"
        if isinstance(o, int):
            if abs(o) >= 2 ** 53: raise ValueError("int range")
            return str(o)
        if isinstance(o, float): raise TypeError("float in hashed content")
        if isinstance(o, str): return json.dumps(o, ensure_ascii=False)
        if isinstance(o, list): return "[" + ",".join(ser(v) for v in o) + "]"
        if isinstance(o, dict):
            ks = sorted(o, key=lambda s: s.encode("utf-16-be"))
            return "{" + ",".join(f"{json.dumps(k, ensure_ascii=False)}:{ser(o[k])}" for k in ks) + "}"
        raise TypeError(type(o).__name__)
    return ser(o).encode()

# --- payload hash: v1 legacy (4-bit, kept for compat) + v2 (8-bit, chained, DP) ---
def eeg_payload_hash(bands_rel: dict, n_ch: int, fs: float, prev_hash: str = ""):
    """v1 legacy: 4-bit bins. Kept so old falsifier expectations still hold."""
    bins = {k: min(15, max(0, int(bands_rel[k] * 16))) for k in BAND_ORDER}
    obj = {"v": 1, "feed": "eeg-bandpower", "bins": bins, "n_ch": int(n_ch), "fs": int(round(fs))}
    if prev_hash: obj["prev_hash"] = prev_hash
    return hashlib.sha256(canonical_json(obj)).hexdigest(), bins

def eeg_payload_hash_v2(bands_rel: dict, n_ch: int, fs: float, prev_hash: str = "", dp_epsilon=None, rng=None):
    """v2: 8-bit bins (40 bits across 5 bands), chained to prev_hash.
    dp_epsilon: if set, Laplace noise scale 1/epsilon added before quantization.
    Deterministic when dp_epsilon is None."""
    vals = {}
    for k in BAND_ORDER:
        v = float(bands_rel[k])
        if dp_epsilon:
            r = rng or random
            # Laplace via inverse CDF
            u = r.random() - 0.5
            v = v - (1.0 / dp_epsilon) * math.copysign(math.log(1 - 2 * abs(u)), u) if u != 0 else v
        vals[k] = min(255, max(0, int(v * 256)))
    obj = {"v": 2, "feed": "eeg-bandpower", "bins": vals, "n_ch": int(n_ch), "fs": int(round(fs)), "prev_hash": prev_hash or ""}
    return hashlib.sha256(canonical_json(obj)).hexdigest(), vals

# ------------------------------------------------------------------ consent
def _consent_msg(c: dict) -> bytes:
    return canonical_json({k: c[k] for k in ("choice", "scope", "expires_at", "subject_hash", "salt_hex")})

def make_consent(key_path, subject, days, scope, prev_pub=None):
    if os.path.exists(key_path):
        st = os.stat(key_path)
        if st.st_mode & 0o077:
            _log("warning", "consent key has loose permissions; fixing to 0600", path=key_path)
            os.chmod(key_path, 0o600)
        seed = bytes.fromhex(open(key_path).read().strip())
    else:
        seed = os.urandom(32)
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f: f.write(seed.hex())
    sk = Ed25519PrivateKey.from_private_bytes(seed)
    salt = os.urandom(16)
    c = {"choice": "EMBRACE", "scope": list(scope),
         "expires_at": int(time.time() + days * 86400),
         "subject_hash": hashlib.sha256(salt + subject.encode()).hexdigest(),
         "salt_hex": salt.hex(), "version": 2}
    if prev_pub: c["prev_pub"] = prev_pub
    c["signature"] = sk.sign(_consent_msg(c)).hex()
    pub = sk.public_key().public_bytes_raw().hex()
    return c, pub

def verify_consent(c, pub_hex, need_scope="eeg_bandpower_hash", revoked_hashes=None):
    try:
        if not isinstance(c, dict): return False, "not_a_dict"
        if c.get("choice") != "EMBRACE": return False, "choice_not_EMBRACE"
        if int(c["expires_at"]) <= time.time(): return False, "expired"
        if need_scope not in (c.get("scope") or []): return False, "scope_missing"
        if (revoked_hashes or set()) and c.get("subject_hash") in revoked_hashes: return False, "revoked"
        if "salt_hex" not in c or "subject_hash" not in c: return False, "missing_salt_or_subject"
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(pub_hex)).verify(bytes.fromhex(c["signature"]), _consent_msg(c))
        return True, "ok"
    except Exception as e:
        return False, f"invalid:{type(e).__name__}"

def load_revoked(path):
    if not path or not os.path.exists(path): return set()
    try: return set(json.load(open(path)))
    except Exception: return set()

# ------------------------------------------------------------------ io
class LedgerError(Exception):
    def __init__(self, status, body=""):
        self.status, self.body = status, body
        super().__init__(f"ledger HTTP {status}: {body[:300]}")

def http_json(url, token=None, header="X-EEG-Token", body=None, timeout=10):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="GET" if body is None else "POST")
    req.add_header("User-Agent", USER_AGENT)
    req.add_header("Accept", "application/json")
    if body is not None: req.add_header("Content-Type", "application/json")
    if token: req.add_header(header, token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise LedgerError(e.code, e.read().decode(errors="replace")[:500])
    except Exception as e:
        raise

def ledger_schema_version(ledger_url, timeout=5):
    """GET /status -> (major.minor float, raw dict). Defaults to 2.2 on failure with warning."""
    try:
        st = http_json(ledger_url.rstrip("/") + "/status", timeout=timeout)
        v = str(st.get("version", st.get("schema_version", "2.2")))
        parts = v.strip().lstrip("v").split(".")
        return float(f"{parts[0]}.{parts[1] if len(parts) > 1 else 0}"), st
    except Exception as e:
        _log("warning", "ledger /status unreachable, assuming 2.2; set --ledger-schema to pin", error=str(e))
        return 2.2, {}

def ci_b_label_for(layer, schema_version):
    if layer == "SYNTHETIC": return "SYNTHETIC"
    if schema_version >= 2.2: return "MEASURED"
    _log("warning", "ledger schema <2.2 lacks MEASURED; mapping to SENSOR", schema=schema_version)
    return "SENSOR"

def build_body(events, ci_bp, layer, consent, ts_source="host_ntp", daemon_ts=None,
               schema_version=2.2, chain_id=None, prev_hash="", nonce=None, bridge_pub=None):
    synthetic = layer == "SYNTHETIC"
    if not synthetic and chain_id and str(chain_id).startswith("hla-test-"):
        raise ValueError("test chain hla-test-* only accepts SYNTHETIC blocks (flag 2)")
    label = ci_b_label_for(layer, schema_version)
    body = {
        "sensor_events": events,
        "qnvm_commitment": {"backend": "none"},
        "metrics": {"CI_B": ci_bp, "CI_B_label": label, "window_W": 32, "bins": 16,
                    "layer_tags": {"CI_B": label, "payload_hash": label},
                    "payload_hash_version": 2},
        "calibration": CALIB,
        "timestamp_source": "synthetic" if synthetic else ts_source,
        "timestamp": int(daemon_ts) if daemon_ts else int(time.time()),
        "block_type": "SYNTHETIC" if synthetic else "SENSOR",
        "consent": consent,
        "nonce": nonce or hashlib.sha256(os.urandom(32)).hexdigest(),
    }
    if chain_id: body["chain_id"] = chain_id
    if bridge_pub: body["bridge_pub"] = bridge_pub
    # idempotency: hash of body WITHOUT request_id
    body["request_id"] = hashlib.sha256(canonical_json(body)).hexdigest()
    return body

def _fsync_append(path, line):
    with open(path, "a") as f:
        f.write(line + "\n"); f.flush(); os.fsync(f.fileno())

def _trim_outbox(path, max_lines):
    try:
        lines = open(path).read().splitlines()
        if len(lines) > max_lines:
            open(path, "w").write("\n".join(lines[-max_lines:]) + "\n")
            return len(lines) - max_lines
    except FileNotFoundError: pass
    return 0

def submit(body, a, schema_version=2.2):
    """Returns (ok, fatal). Fatal (400) -> deadletter, never retried."""
    if getattr(a, "dry_run", False):
        print(json.dumps(body, indent=2)); return True, False
    if getattr(a, "validate_only", False):
        try:
            r = http_json(a.ledger_url.rstrip("/") + "/validate", os.environ.get("HLA_ADMIN_TOKEN"), "X-Admin-Token", body)
            print("validate ok", r); return True, False
        except Exception as e:
            print(f"validate failed: {e}", file=sys.stderr); return False, isinstance(e, LedgerError) and e.status == 400
    try:
        r = http_json(a.ledger_url.rstrip("/") + "/append", os.environ.get("HLA_ADMIN_TOKEN"), "X-Admin-Token", body, timeout=getattr(a, "timeout", 10))
        print("appended", r); return True, False
    except LedgerError as e:
        if e.status == 400:
            _fsync_append(getattr(a, "deadletter", "deadletter.jsonl"), json.dumps({"reason": f"400 {e.body}", "body": body}))
            _log("error", "ledger rejected body (400) -> deadletter, will NOT retry", body_preview=str(e.body)[:200])
            return False, True
        _fsync_append(a.outbox, json.dumps(body)); _trim_outbox(a.outbox, getattr(a, "max_outbox_lines", 10000))
        _log("warning", f"ledger transient {e.status}; queued to outbox", error=str(e)); return False, False
    except Exception as e:
        _fsync_append(a.outbox, json.dumps(body)); _trim_outbox(a.outbox, getattr(a, "max_outbox_lines", 10000))
        _log("warning", "ledger unavailable; queued to outbox", error=f"{type(e).__name__}: {e}"); return False, False

def start_health_server(port, state):
    if not port: return None
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            body = json.dumps({"ok": True, "queued_events": len(state.get("events", [])), "last_submit_ok": state.get("last_submit_ok"), "last_seq": state.get("last_seq")}).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    srv = ThreadingHTTPServer(("127.0.0.1", port), H); srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv

def cmd_run(a):
    consent, pub, revoked = None, None, set()
    if a.consent:
        consent = json.load(open(a.consent)); pub = open(a.consent_pub).read().strip()
        revoked = load_revoked(getattr(a, "revoked", None))
        ok, why = verify_consent(consent, pub, revoked_hashes=revoked)
        if not ok: sys.exit(f"consent invalid: {why}")
    schema_version, _ = ledger_schema_version(a.ledger_url) if not getattr(a, "ledger_schema", None) else (float(a.ledger_schema), {})
    _log("info", "bridge starting", ledger_schema=schema_version, chain_id=getattr(a, "chain_id", None))
    state = {"events": [], "last_submit_ok": None, "last_seq": -1}
    health = start_health_server(getattr(a, "health_port", 0), state)
    stop = threading.Event()
    def _sig(*_): stop.set()
    signal.signal(signal.SIGTERM, _sig); signal.signal(signal.SIGINT, _sig)
    last_seq, events, ci_bp, layer = -1, [], None, "SYNTHETIC"
    prev_hash, last_consent_check, backoff, consecutive_fail = "", 0.0, float(a.poll), 0
    nonce_session = hashlib.sha256(os.urandom(32)).hexdigest()
    while not stop.is_set():
        now = time.monotonic()
        if consent is not None and now - last_consent_check >= getattr(a, "consent_recheck_s", 30):
            last_consent_check = now
            revoked = load_revoked(getattr(a, "revoked", None))
            ok, why = verify_consent(consent, pub, revoked_hashes=revoked)
            if not ok: _log("error", "consent became invalid mid-run, stopping", reason=why); break
        try:
            d = http_json(a.eeg_url.rstrip("/") + "/eeg/bandpowers", os.environ.get("EEG_TOKEN"), timeout=getattr(a, "timeout", 10))
        except Exception as e:
            _log("warning", "daemon unavailable", error=f"{type(e).__name__}: {e}")
            time.sleep(backoff); backoff = min(backoff * 2, 30); continue
        backoff = float(a.poll); consecutive_fail = 0
        layer = d.get("layer", "SYNTHETIC")
        if layer not in ("SYNTHETIC", "MEASURED"):
            _log("error", "unknown layer from daemon, refusing", layer=layer); break
        if layer != "SYNTHETIC" and consent is None:
            sys.exit("refusing: real EEG requires --consent (see make-consent)")
        if d.get("seq") != last_seq:
            last_seq = d["seq"]; state["last_seq"] = last_seq
            if d.get("usable"):
                n_ch = sum(d["quality"]["good"]) if d.get("quality") else 0
                _prev = prev_hash  # chain to PREVIOUS window, not self
                h, _ = eeg_payload_hash_v2(d["bands_rel"], n_ch, d["fs"], prev_hash=_prev,
                                            dp_epsilon=getattr(a, "dp_epsilon", None))
                prev_hash = h
                events.append({"feed": "eeg-bandpower", "layer": layer, "payload_hash": h,
                               "n_ch": int(n_ch), "raw_stored": False, "prev_hash": _prev,
                               "seq": int(d["seq"])})
                state["events"] = events
                ci_bp = None if d.get("CI_B") is None else int(round(d["CI_B"] * 10000))
                if len(events) >= getattr(a, "max_events", 1000):
                    # WAL: flush oldest to outbox instead of losing on crash
                    _fsync_append(a.outbox, json.dumps(build_body(events, ci_bp, layer, consent, daemon_ts=d.get("ts"), schema_version=schema_version, chain_id=getattr(a, "chain_id", None), nonce=nonce_session)))
                    _log("warning", "max_events reached, flushed to outbox WAL", n=len(events)); events = []; state["events"] = events
        if len(events) >= a.batch:
            # re-verify consent immediately before submit (90)
            if consent is not None:
                ok, why = verify_consent(consent, pub, revoked_hashes=load_revoked(getattr(a, "revoked", None)))
                if not ok: _log("error", "consent invalid before submit, stopping", reason=why); break
            try:
                body = build_body(events, ci_bp, layer, consent, daemon_ts=d.get("ts"), schema_version=schema_version, chain_id=getattr(a, "chain_id", None), nonce=nonce_session)
            except ValueError as e:
                _log("error", "build_body refused", error=str(e)); break
            ok, fatal = submit(body, a, schema_version)
            state["last_submit_ok"] = ok
            if ok or fatal: events = []; state["events"] = events
            else: consecutive_fail += 1; backoff = min(float(a.poll) * (2 ** consecutive_fail), 30)
            if a.once: return
        # jittered poll (78)
        time.sleep(float(a.poll) * (1 + random.uniform(-0.1, 0.1)))
    # graceful: flush remaining events to outbox WAL on shutdown
    if events:
        try:
            _fsync_append(a.outbox, json.dumps(build_body(events, ci_bp, layer, consent, schema_version=schema_version, chain_id=getattr(a, "chain_id", None), nonce=nonce_session)))
            _log("info", "flushed remaining events to outbox on shutdown", n=len(events))
        except Exception as e: _log("error", "flush on shutdown failed", error=str(e))
    if health: health.shutdown()

def cmd_make_consent(a):
    c, pub = make_consent(a.key, a.subject, a.days, ["eeg_bandpower_hash"], prev_pub=getattr(a, "prev_pub", None))
    with open(a.out, "w") as f: json.dump(c, f, indent=2)
    open(a.out + ".pub", "w").write(pub)
    if getattr(a, "audit_log", None):
        _fsync_append(a.audit_log, json.dumps({"event": "consent_grant", "subject_hash": c["subject_hash"], "expires_at": c["expires_at"], "scope": c["scope"], "ts": int(time.time())}))
    print(f"wrote {a.out} and {a.out}.pub (subject stored only as salted sha256; salt in consent)")

def cmd_replay(a):
    if not os.path.exists(a.outbox): return print("outbox empty")
    keep = []
    for line in open(a.outbox):
        if not line.strip(): continue
        try: body = json.loads(line)
        except Exception as e:
            _log("warning", "skipping malformed outbox line", error=str(e)); keep.append(line); continue
        try: http_json(a.ledger_url.rstrip("/") + "/append", os.environ.get("HLA_ADMIN_TOKEN"), "X-Admin-Token", body)
        except LedgerError as e:
            if e.status == 400:
                _fsync_append(getattr(a, "deadletter", "deadletter.jsonl"), json.dumps({"reason": f"400 {e.body}", "body": body})); continue
            keep.append(line)
        except Exception: keep.append(line)
    open(a.outbox, "w").writelines(keep)
    print(f"replayed; {len(keep)} still queued")

def cmd_validate(a):
    schema_version, _ = ledger_schema_version(a.ledger_url)
    b0 = {"delta": .1, "theta": .1, "alpha": .30, "beta": .2, "gamma": .05}
    h, _ = eeg_payload_hash_v2(b0, 4, 256)
    body = build_body([{"feed": "eeg-bandpower", "layer": "SYNTHETIC", "payload_hash": h, "n_ch": 4, "raw_stored": False, "prev_hash": "", "seq": 1}], 5000, "SYNTHETIC", None, schema_version=schema_version)
    try:
        r = http_json(a.ledger_url.rstrip("/") + "/validate", os.environ.get("HLA_ADMIN_TOKEN"), "X-Admin-Token", body)
        print("validate ok", r)
    except Exception as e: print(f"validate failed: {e}", file=sys.stderr); sys.exit(1)

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--version", action="version", version=VERSION)
    sp = ap.add_subparsers(dest="cmd", required=True)
    r = sp.add_parser("run")
    r.add_argument("--eeg-url", default="http://127.0.0.1:8765"); r.add_argument("--ledger-url", default="http://127.0.0.1:8080")
    r.add_argument("--consent"); r.add_argument("--consent-pub"); r.add_argument("--revoked")
    r.add_argument("--batch", type=int, default=8); r.add_argument("--poll", type=float, default=1.0)
    r.add_argument("--outbox", default="outbox.jsonl"); r.add_argument("--deadletter", default="deadletter.jsonl")
    r.add_argument("--max-outbox-lines", type=int, default=10000); r.add_argument("--max-events", type=int, default=1000)
    r.add_argument("--dry-run", action="store_true"); r.add_argument("--validate-only", action="store_true")
    r.add_argument("--once", action="store_true"); r.add_argument("--consent-recheck-s", type=float, default=30)
    r.add_argument("--ledger-schema", default=""); r.add_argument("--chain-id", default="")
    r.add_argument("--ts-source", default="host_ntp"); r.add_argument("--timeout", type=float, default=10)
    r.add_argument("--health-port", type=int, default=0); r.add_argument("--dp-epsilon", type=float, default=None)
    r.set_defaults(fn=cmd_run)
    m = sp.add_parser("make-consent")
    m.add_argument("--subject", required=True, help="pseudonym, stored only as salted sha256")
    m.add_argument("--days", type=int, default=7); m.add_argument("--key", default="consent.key"); m.add_argument("--out", default="consent.json")
    m.add_argument("--prev-pub", default=""); m.add_argument("--audit-log", default="")
    m.set_defaults(fn=cmd_make_consent)
    p = sp.add_parser("replay-outbox")
    p.add_argument("--ledger-url", default="http://127.0.0.1:8080"); p.add_argument("--outbox", default="outbox.jsonl"); p.add_argument("--deadletter", default="deadletter.jsonl")
    p.set_defaults(fn=cmd_replay)
    v = sp.add_parser("validate"); v.add_argument("--ledger-url", default="http://127.0.0.1:8080"); v.set_defaults(fn=cmd_validate)
    a = ap.parse_args()
    if getattr(a, "batch", 0) is not None and getattr(a, "batch", 1) < 1: ap.error("--batch >= 1")
    if getattr(a, "poll", 1) is not None and getattr(a, "poll", 1) <= 0: ap.error("--poll > 0")
    a.fn(a)

if __name__ == "__main__":
    main()
