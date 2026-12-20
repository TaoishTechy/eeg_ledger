#!/usr/bin/env python3
"""
eeg_falsifiers.py - Blueprint 3/3: falsifiers for the EEG -> ledger pipeline.

  synthetic : deterministic pipeline tests (fixed seeds, no hardware). These
              test the CODE, not the brain. Passing says nothing about a headset.
  live      : Berger-effect protocol on a real headset via eeg_httpd: eyes open
              vs eyes closed; alpha relative power should rise with eyes closed.
              If it does not, suspect electrode contact / montage / pipeline.

Honest limits: Berger effect is clearest at occipital sites. Frontal/temporal
montages (e.g. Muse) show a weaker effect, so a live FAIL is evidence of a
problem, not proof of one. Live windows are subsampled to non-overlapping ones.
Deps: numpy scipy (same dir: eeg_httpd.py, eeg_ledger_bridge.py)
"""
from __future__ import annotations
import argparse, json, math, sys, time
import numpy as np
from scipy.stats import norm

from eeg_httpd import Synth, features, ci_b
from eeg_ledger_bridge import canonical_json, eeg_payload_hash, build_body


def perm_p(a, b, n=5000, seed=0):
    rng = np.random.default_rng(seed)
    a, b = np.asarray(a), np.asarray(b)
    obs = abs(a.mean() - b.mean())
    pool, k, c = np.concatenate([a, b]), len(a), 0
    for _ in range(n):
        rng.shuffle(pool)
        c += abs(pool[:k].mean() - pool[k:].mean()) >= obs
    return (c + 1) / (n + 1)


def cohens_d(a, b):
    a, b = np.asarray(a), np.asarray(b)
    s = math.sqrt(((len(a) - 1) * a.var(ddof=1) + (len(b) - 1) * b.var(ddof=1)) / (len(a) + len(b) - 2))
    return (a.mean() - b.mean()) / s if s else float("inf")


def required_n(d, alpha=0.05, power=0.8):
    """Per-group n for a two-sample comparison (normal approximation)."""
    return math.ceil(2 * ((norm.ppf(1 - alpha / 2) + norm.ppf(power)) / abs(d)) ** 2)


def alpha_windows(mode, n_win, seed, fs=256, win_s=4):
    s = Synth(fs=fs, seed=seed)
    return [features(s.chunk(fs * win_s, mode), fs)["bands_rel"]["alpha"] for _ in range(n_win)]


def has_float_list(o, depth=0):
    if isinstance(o, list):
        if len(o) > 8 and all(isinstance(v, (int, float)) for v in o):
            return True
        return any(has_float_list(v) for v in o)
    if isinstance(o, dict):
        return any(has_float_list(v) for v in o.values())
    return False


def run_synthetic():
    fs, res = 256, {}
    # F-EEG1 flat electrode must be rejected by the quality gate
    s = Synth(fs=fs, seed=1)
    res["F-EEG1_flat_rejected"] = not features(s.chunk(fs * 4, "flat"), fs)["usable"]
    # F-EEG3 mains contamination must be flagged
    s = Synth(fs=fs, seed=2)
    f = features(s.chunk(fs * 4, "mains"), fs)
    res["F-EEG3_mains_flagged"] = (not f["usable"]) or max(f["quality"]["line_ratio"]) >= 0.3
    # F-EEG2 Berger effect (positive) + negative control
    op, cl = alpha_windows("rest", 30, 3), alpha_windows("closed", 30, 4)
    op2 = alpha_windows("rest", 30, 5)
    p_pos, p_ctl = perm_p(cl, op), perm_p(op2, op)
    d = cohens_d(cl, op)
    res["F-EEG2_berger_detected"] = bool(p_pos < 0.01 and np.mean(cl) > np.mean(op))
    res["F-EEG2_null_control_quiet"] = bool(p_ctl > 0.01)
    res["_detail"] = {"p_pos": round(p_pos, 4), "p_null": round(p_ctl, 4),
                      "cohens_d": round(float(d), 2),
                      "n_per_group_for_d0.8": required_n(0.8),
                      "alpha_rest_mean": round(float(np.mean(op)), 4),
                      "alpha_closed_mean": round(float(np.mean(cl)), 4)}
    # CI_B behaves: constant history -> 0 ; mixed-state history -> > 0
    res["CI_B_constant_is_zero"] = ci_b([0.2] * 32) == 0.0
    res["CI_B_mixed_gt_zero"] = ci_b(op[:16] + cl[:16]) > 0.3
    res["CI_B_short_is_None"] = ci_b([0.2] * 5) is None
    # F-EEG4 hash determinism + 4-bit quantization behavior
    b0 = {"delta": .1, "theta": .1, "alpha": .30, "beta": .2, "gamma": .05}
    h0 = eeg_payload_hash(b0, 4, 256)[0]
    res["hash_deterministic"] = h0 == eeg_payload_hash(dict(b0), 4, 256)[0]
    res["hash_same_within_bin"] = h0 == eeg_payload_hash({**b0, "alpha": .31}, 4, 256)[0]
    res["hash_changes_across_bin"] = h0 != eeg_payload_hash({**b0, "alpha": .40}, 4, 256)[0]
    # F-EEG5 privacy: body must carry no raw/per-channel series
    d_fake = {"seq": 1, "usable": True, "layer": "SYNTHETIC", "bands_rel": b0}
    ev = [{"feed": "eeg-bandpower", "layer": "SYNTHETIC", "payload_hash": h0, "n_ch": 4,
           "raw_stored": False}]
    body = build_body(ev, 5000, "SYNTHETIC", None)
    res["F-EEG5_no_raw_in_body"] = not has_float_list(body) and "samples" not in json.dumps(body)
    try:
        canonical_json(body["metrics"]); canonical_json(body["sensor_events"])
        res["hashed_content_float_free"] = True
    except TypeError:
        res["hashed_content_float_free"] = False
    return res


def run_live(url, secs):
    import urllib.request
    def get(path):
        with urllib.request.urlopen(url.rstrip("/") + path, timeout=10) as r:
            return json.loads(r.read())
    st = get("/eeg/status")
    stride = max(1, math.ceil(st["win_s"] / st["hop_s"]))   # non-overlapping windows
    def collect(label):
        input(f"\nEyes {label}. Press Enter, keep still for {secs}s...")
        t_end, seen, vals, i = time.time() + secs, -1, [], 0
        time.sleep(5)   # discard transition
        while time.time() < t_end:
            d = get("/eeg/bandpowers")
            if d["seq"] != seen:
                seen = d["seq"]
                if d["usable"]:
                    i += 1
                    if i % stride == 0:
                        vals.append(d["bands_rel"]["alpha"])
            time.sleep(0.25)
        return vals
    op, cl = collect("OPEN"), collect("CLOSED")
    if len(op) < 5 or len(cl) < 5:
        return {"verdict": "INSUFFICIENT_DATA", "n_open": len(op), "n_closed": len(cl)}
    d, p = cohens_d(cl, op), perm_p(cl, op)
    return {"n_open": len(op), "n_closed": len(cl), "cohens_d": round(float(d), 2),
            "p_perm": round(p, 4), "alpha_open": round(float(np.mean(op)), 4),
            "alpha_closed": round(float(np.mean(cl)), 4),
            "layer": st["layer"],
            "verdict": "BERGER_SEEN" if (p < 0.05 and np.mean(cl) > np.mean(op)) else "NOT_SEEN",
            "note": "NOT_SEEN is a flag to check contact/montage, not proof of failure"}


def main():
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("synthetic")
    l = sp.add_parser("live")
    l.add_argument("--url", default="http://127.0.0.1:8765")
    l.add_argument("--secs", type=int, default=90)
    a = ap.parse_args()
    if a.cmd == "synthetic":
        r = run_synthetic()
        print(json.dumps(r, indent=2, default=str))
        ok = all(v for k, v in r.items() if not k.startswith("_"))
        print("ALL_PASS" if ok else "FAILURES")
        sys.exit(0 if ok else 1)
    print(json.dumps(run_live(a.url, a.secs), indent=2))


if __name__ == "__main__":
    main()
