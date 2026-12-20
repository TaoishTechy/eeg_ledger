# EEG to Holographic Ledger Pipeline

---
<img width="2048" height="1152" alt="image" src="https://github.com/user-attachments/assets/3f00836b-454d-4ad1-8632-01e641af7b4c" />
---

Version 2.0.0. Three small Python programs that turn EEG bandpower windows into hash-only ledger entries, with falsifiers that check the pipeline itself.

This is a prototype and an honest skeleton. It does not read minds, diagnose anything, or prove anything about the brain. It proves things about code: whether a flat electrode is rejected, whether mains noise is flagged, whether hashes are deterministic, whether consent is enforced, and whether a ledger body contains no raw samples.

## What it does

1. `eeg_httpd.py` acquires EEG from a headset, computes bandpowers and quality per window, and serves derived features over HTTP on loopback.
2. `eeg_ledger_bridge.py` polls the daemon, turns each usable window into a quantized payload hash, batches events, and submits hash-only bodies to a Holographic Ledger. It refuses real EEG without signed, unexpired consent.
3. `eeg_falsifiers.py` runs synthetic tests, bridge tests, and an optional live Berger-effect protocol to try to falsify the pipeline.

## What it never sends to the ledger

No raw samples. No per-channel time series. No per-channel bandpowers. Only:

- A SHA-256 hash of quantized band bins, channel count, sampling rate, and previous hash
- `CI_B` as integer basis points, or null when history is too short
- Counts, labels, timestamps, consent object, `request_id`, and a random nonce

See `CONTEXTUAL_INSIGHTS.md` for why the 8-bit hash is still not a privacy proof on its own.

## Files

| File | Role |
| --- | --- |
| `eeg_httpd.py` | Acquisition daemon, DSP, HTTP API |
| `eeg_ledger_bridge.py` | Consent, hashing, ledger submit, outbox, replay |
| `eeg_falsifiers.py` | Synthetic, bridge, and live falsifiers |
| `USAGE.md` | Commands, configuration, examples, troubleshooting |
| `CONTEXTUAL_INSIGHTS.md` | Technical guide, interpretation, limits, failure modes |

## Quickstart

Requirements: Python 3.9+, `numpy`, `scipy`. Bridge also needs `cryptography`. Optional: `brainflow` for BrainFlow boards, `pylsl` for LSL streams.

```bash
# 1. Start the daemon in synthetic mode
python3 eeg_httpd.py --port 8765

# 2. In another terminal, check it
curl -s http://127.0.0.1:8765/eeg/status

# 3. Run the falsifiers
python3 eeg_falsifiers.py synthetic
python3 eeg_falsifiers.py bridge

# 4. Dry-run the bridge against no ledger, one batch
python3 eeg_ledger_bridge.py run --batch 1 --poll 0.5 --once --dry-run
```

For real hardware and consent, see `USAGE.md`.

## Architecture

```text
Headset / Synth
    |
    v
eeg_httpd.py  (windows: 4 s win, 1 s hop by default)
    |  GET /eeg/bandpowers  (derived features only)
    v
eeg_ledger_bridge.py  (consent check, hash, batch, submit)
    |  POST {ledger}/append  (hash-only body)
    v
Holographic Ledger (HLA v2.2 assumed, pre-2.2 handled)
    |
    +-- down? -> outbox.jsonl (fsync, capped)
    +-- 400?  -> deadletter.jsonl (never retried)
```

## Layers and labels

`layer` is honesty metadata, not a claim about quality:

| Layer | Meaning |
| --- | --- |
| `SYNTHETIC` | Deterministic generator in `eeg_httpd.py`, or BrainFlow `SYNTHETIC_BOARD` |
| `MEASURED` | Real hardware via BrainFlow, LSL, or a future Emotiv implementation |

The daemon emits `layer` as-is. The bridge maps it to `CI_B_label` for the ledger:

| Ledger schema | `SYNTHETIC` | `MEASURED` |
| --- | --- | --- |
| v2.2+ | `SYNTHETIC` | `MEASURED` |
| Pre-2.2 | `SYNTHETIC` | `SENSOR` (only label old schemas accept, logged as a warning) |

The bridge negotiates this with `GET {ledger}/status`. Pass `--ledger-schema 2.1` to pin it when the ledger has no `/status`.

## Endpoints

Daemon binds `127.0.0.1:8765` by default. Optional auth with `EEG_TOKEN` in env, sent as `X-EEG-Token`.

| Endpoint | Auth | Notes |
| --- | --- | --- |
| `GET /healthz` | No | `{"ok": true}` or 503, no error strings leaked |
| `GET /metrics` | No | Prometheus text |
| `GET /eeg/status` | Yes | Backend, seq, dropped, stale, compute time, version |
| `GET /eeg/bandpowers` | Yes | Latest window: bands, per-channel, quality, `CI_B`, `CI_B_multi` |
| `GET /eeg/quality` | Yes | Latest window quality only |
| `GET /eeg/window?seconds=2&raw=1` | Yes | Only with `--allow-raw`, max 10 s, raw samples in microvolts |
| `POST /eeg/mode` | Yes | Synthetic only, `{"mode": "rest\|closed\|flat\|noise\|mains"}`, rate limited |

## Consent model

Real EEG is refused unless a signed, unexpired consent object is loaded:

- Ed25519 signature over `choice`, `scope`, `expires_at`, `subject_hash`, `salt_hex`
- `choice` must be `EMBRACE`
- `scope` must contain `eeg_bandpower_hash`
- `subject_hash = sha256(salt || subject)`, salt stored in the consent so the subject string itself is never stored
- Checked at start, every `--consent-recheck-s` seconds (default 30), and immediately before every submit
- Optional revocation list of `subject_hash` values with `--revoked`

Synthetic data needs no consent. That is intentional: synthetic data is not a person.

```bash
python3 eeg_ledger_bridge.py make-consent --subject alice-pseudonym --days 7 \
  --key consent.key --out consent.json
```

Keep `consent.key` at mode 0600. The bridge fixes loose permissions with a warning, but do not rely on that.

## Privacy model, in one paragraph

The ledger gets quantized hashes, not signals. Quantization is lossy, and 8-bit bins across 5 bands carry about 40 bits, which is brute-forceable by anyone who can guess the plausible bandpower range. The optional `--dp-epsilon` Laplace noise makes exact recovery harder, but it does not make the hash a cryptographic commitment to nothing. Treat the ledger entry as a fingerprint of a coarse state, not as encrypted EEG. Do not put identifiable subjects, session notes, or raw values in `chain_id`, consent scope strings, or any free-text field that reaches the ledger.

## Testing

```bash
python3 eeg_falsifiers.py synthetic
python3 eeg_falsifiers.py bridge
python3 eeg_falsifiers.py live --auto --secs 90
```

`synthetic` and `bridge` need no hardware and must pass before any live claim is taken seriously. `live` refuses to run on a `SYNTHETIC` layer, because a synthetic Berger effect would prove nothing about a headset. A live `NOT_SEEN` verdict is a flag to check contact and montage, not proof of failure. Frontal and temporal montages show a weaker Berger effect than occipital montages.

## Configuration at a glance

| Setting | Daemon default | Bridge default |
| --- | --- | --- |
| Port / URL | `--port 8765` | `--eeg-url http://127.0.0.1:8765`, `--ledger-url http://127.0.0.1:8080` |
| Window / hop | `--win 4.0`, `--hop 1.0` | Poll `--poll 1.0` |
| Mains | `--mains 60.0`, `0` means auto-detect 50/60 | N/A |
| Batch | N/A | `--batch 8` |
| Outbox | N/A | `outbox.jsonl`, max 10000 lines |
| Deadletter | N/A | `deadletter.jsonl` |

Full flags, env vars, and examples are in `USAGE.md`.

## Failure modes that are handled on purpose

- Ledger down: bodies go to outbox with `fsync`, replayed later with `replay-outbox`
- Ledger returns 400: body goes to deadletter, never retried, because retrying a malformed body will not fix it
- Daemon down: bridge backs off exponentially with jitter, does not crash
- Consent expires mid-run: bridge stops, flushes pending events to outbox
- Outbox full: oldest lines dropped, with the cap documented, not silently unbounded
- Malformed outbox line on replay: skipped and kept, does not abort the whole replay
- Duplicate submit after a crash: same body has the same `request_id`, so the ledger can deduplicate

## Limits

- Not medical software. No diagnosis, no treatment, no screening claim.
- `CI_B` here is normalized Shannon entropy of recent alpha relative power, not a consciousness measure. `CI_B_multi` is joint entropy over 5 bands. Both are pipeline statistics.
- BrainFlow board support depends on the installed BrainFlow version. Anything without a BrainFlow driver or an LSL outlet needs its own backend.
- Emotiv Cortex is a stub with an explicit contract, not an implementation.
- The ledger is assumed to implement HLA v2.2 `POST /append`, `GET /status`, and optionally `POST /validate`. If your ledger differs, the bridge will fail loudly rather than silently sending the wrong shape.
- The daemon is local-only by default. Do not bind it to `0.0.0.0` without a token and TLS. See `USAGE.md` for the exact flags.

## Version

`eeg_httpd-2`, `eeg_ledger_bridge-2`, `eeg_falsifiers-2`. Run any of them with `--version` where supported, or check `GET /eeg/status` for the daemon version.
