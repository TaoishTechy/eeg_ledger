#!/usr/bin/env python3
"""
eeg_ledger_bridge.py - Blueprint 2/3: eeg_httpd -> Holographic Ledger (HLA v2.2).

Rules enforced here:
  * Real (layer=MEASURED) EEG is refused unless a signed, unexpired consent is
    loaded. Synthetic data needs none.
  * Hash-only: each window becomes sha256(canonical(4-bit band bins, n_ch, fs)).
    No raw samples, no per-channel values, no bins are sent to the ledger.
  * No floats in hashed content (CI_B goes in as integer basis points).
  * If the ledger is down, bodies go to an outbox JSONL and can be replayed.

Ledger contract assumed (v2.2 blueprint): POST {ledger}/append with header
X-Admin-Token and a JSON body == HolographicLedger.append(**body).

SCHEMA FLAGS against the v2.2 blueprint (not silently patched):
  1. metrics.CI_B_label enum lacks "MEASURED" (local hardware). Add it.
  2. Test chains (chain_id hla-test-*) only accept SYNTHETIC blocks; a real
     EEG chain needs a non-test chain_id.
  3. timestamp_source "host_ntp" is only honest if the host runs NTP.

Subcommands: run | make-consent | replay-outbox        Deps: cryptography
"""
from __future__ import annotations
import argparse, hashlib, json, os, sys, time, urllib.request

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

BAND_ORDER = ["delta", "theta", "alpha", "beta", "gamma"]
CALIB = {"eeg_alpha_rel_bp": {"name": "eeg_alpha_rel_bp", "x_min": 0, "x_max": 10000,
                              "offset": 0, "gain": 1, "unit": "bp"}}


def canonical_json(o, _d=0) -> bytes:
    """Minimal JCS-style serializer. Floats are banned on purpose."""
    if _d > 64:
        raise ValueError("depth")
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


def eeg_payload_hash(bands_rel: dict, n_ch: int, fs: float):
    bins = {k: min(15, max(0, int(bands_rel[k] * 16))) for k in BAND_ORDER}
    obj = {"v": 1, "feed": "eeg-bandpower", "bins": bins, "n_ch": int(n_ch), "fs": int(round(fs))}
    return hashlib.sha256(canonical_json(obj)).hexdigest(), bins


# ------------------------------------------------------------------ consent
def _consent_msg(c: dict) -> bytes:
    return canonical_json({k: c[k] for k in ("choice", "scope", "expires_at", "subject_hash")})


def make_consent(key_path, subject, days, scope):
    if os.path.exists(key_path):
        seed = bytes.fromhex(open(key_path).read().strip())
    else:
        seed = os.urandom(32)
        with open(key_path, "w") as f:
            f.write(seed.hex())
        os.chmod(key_path, 0o600)
    sk = Ed25519PrivateKey.from_private_bytes(seed)
    c = {"choice": "EMBRACE", "scope": scope, "expires_at": int(time.time() + days * 86400),
         "subject_hash": hashlib.sha256(subject.encode()).hexdigest()}
    c["signature"] = sk.sign(_consent_msg(c)).hex()
    pub = sk.public_key().public_bytes_raw().hex()
    return c, pub


def verify_consent(c, pub_hex, need_scope="eeg_bandpower_hash"):
    try:
        if c.get("choice") != "EMBRACE":
            return False, "choice_not_EMBRACE"
        if c["expires_at"] <= time.time():
            return False, "expired"
        if need_scope not in c["scope"]:
            return False, "scope_missing"
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(pub_hex)).verify(
            bytes.fromhex(c["signature"]), _consent_msg(c))
        return True, "ok"
    except Exception as e:
        return False, f"invalid:{type(e).__name__}"


# ------------------------------------------------------------------ io
def http_json(url, token=None, header="X-EEG-Token", body=None, timeout=10):
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                 method="GET" if body is None else "POST")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header(header, token)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def build_body(events, ci_bp, layer, consent, ts_source="host_ntp"):
    synthetic = layer == "SYNTHETIC"
    return {
        "sensor_events": events,
        "qnvm_commitment": {"backend": "none"},
        "metrics": {"CI_B": ci_bp, "CI_B_label": layer, "window_W": 32, "bins": 16,
                    "layer_tags": {"CI_B": layer, "payload_hash": layer}},
        "calibration": CALIB,
        "timestamp_source": "synthetic" if synthetic else ts_source,
        "timestamp": int(time.time()),
        "block_type": "SYNTHETIC" if synthetic else "SENSOR",
        "consent": consent,
    }


def submit(body, a):
    if a.dry_run:
        print(json.dumps(body, indent=2))
        return True
    try:
        r = http_json(a.ledger_url.rstrip("/") + "/append", os.environ.get("HLA_ADMIN_TOKEN"),
                      "X-Admin-Token", body)
        print("appended", r)
        return True
    except Exception as e:
        with open(a.outbox, "a") as f:
            f.write(json.dumps(body) + "\n")
        print(f"ledger unavailable ({type(e).__name__}); queued to {a.outbox}", file=sys.stderr)
        return False


def cmd_run(a):
    consent = None
    if a.consent:
        consent = json.load(open(a.consent))
        pub = open(a.consent_pub).read().strip()
    last_seq, events, ci_bp, layer = -1, [], None, "SYNTHETIC"
    while True:
        if consent is not None:
            ok, why = verify_consent(consent, pub)
            if not ok:
                sys.exit(f"consent invalid: {why}")
        try:
            d = http_json(a.eeg_url.rstrip("/") + "/eeg/bandpowers", os.environ.get("EEG_TOKEN"))
        except Exception as e:
            print(f"daemon unavailable: {type(e).__name__}", file=sys.stderr)
            time.sleep(a.poll)
            continue
        layer = d["layer"]
        if layer != "SYNTHETIC" and consent is None:
            sys.exit("refusing: real EEG requires --consent (see make-consent)")
        if d["seq"] != last_seq:
            last_seq = d["seq"]
            if d["usable"]:
                n_ch = sum(d["quality"]["good"])
                h, _ = eeg_payload_hash(d["bands_rel"], n_ch, d["fs"])
                events.append({"feed": "eeg-bandpower", "layer": layer, "payload_hash": h,
                               "n_ch": n_ch, "raw_stored": False})
                ci_bp = None if d["CI_B"] is None else int(round(d["CI_B"] * 10000))
        if len(events) >= a.batch:
            submit(build_body(events, ci_bp, layer, consent), a)
            events = []
            if a.once:
                return
        time.sleep(a.poll)


def cmd_make_consent(a):
    c, pub = make_consent(a.key, a.subject, a.days, ["eeg_bandpower_hash"])
    json.dump(c, open(a.out, "w"), indent=2)
    open(a.out + ".pub", "w").write(pub)
    print(f"wrote {a.out} and {a.out}.pub (subject stored only as sha256)")


def cmd_replay(a):
    if not os.path.exists(a.outbox):
        return print("outbox empty")
    keep = []
    for line in open(a.outbox):
        if line.strip():
            body = json.loads(line)
            try:
                http_json(a.ledger_url.rstrip("/") + "/append", os.environ.get("HLA_ADMIN_TOKEN"),
                          "X-Admin-Token", body)
            except Exception:
                keep.append(line)
    open(a.outbox, "w").writelines(keep)
    print(f"replayed; {len(keep)} still queued")


def main():
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    r = sp.add_parser("run")
    r.add_argument("--eeg-url", default="http://127.0.0.1:8765")
    r.add_argument("--ledger-url", default="http://127.0.0.1:8080")
    r.add_argument("--consent"); r.add_argument("--consent-pub")
    r.add_argument("--batch", type=int, default=8)
    r.add_argument("--poll", type=float, default=1.0)
    r.add_argument("--outbox", default="outbox.jsonl")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--once", action="store_true")
    r.set_defaults(fn=cmd_run)
    m = sp.add_parser("make-consent")
    m.add_argument("--subject", required=True, help="pseudonym, stored only as sha256")
    m.add_argument("--days", type=int, default=7)
    m.add_argument("--key", default="consent.key"); m.add_argument("--out", default="consent.json")
    m.set_defaults(fn=cmd_make_consent)
    p = sp.add_parser("replay-outbox")
    p.add_argument("--ledger-url", default="http://127.0.0.1:8080")
    p.add_argument("--outbox", default="outbox.jsonl")
    p.set_defaults(fn=cmd_replay)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
