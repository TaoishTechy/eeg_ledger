# USAGE.md

Complete usage guide for the EEG to Holographic Ledger pipeline, v2.0.0.

For the why behind each choice, see `CONTEXTUAL_INSIGHTS.md`. For the short overview, see `README.md`.

## Contents

- Install
- Start the daemon
- Backends: synthetic, BrainFlow, LSL, Emotiv stub
- Check the daemon
- Make consent
- Run the bridge
- Replay the outbox
- Validate against a ledger
- Run falsifiers
- Environment variables
- Full flag reference
- Common workflows
- Troubleshooting
- Security checklist

## Install

```bash
python3 -m pip install numpy scipy cryptography
# Optional, only if you need them:
python3 -m pip install brainflow pylsl
python3 -m py_compile eeg_httpd.py eeg_ledger_bridge.py eeg_falsifiers.py
```

No `huggingface-cli`, no model downloads, no network calls at install time.

## Start the daemon

```bash
# Synthetic, the safe default for testing
python3 eeg_httpd.py --port 8765

# With a token (recommended even on loopback if other local users exist)
EEG_TOKEN='a-long-random-token' python3 eeg_httpd.py --port 8765

# Custom window and hop, auto mains detection
python3 eeg_httpd.py --win 4 --hop 1 --mains 0

# Common average reference, with a montage file
python3 eeg_httpd.py --car --montage montage.json
```

Montage file format, JSON object from channel name to 10-20 label or `[x, y]`:

```json
{"S0": "O1", "S1": "O2", "S2": "Pz", "S3": "Cz"}
```

The daemon prints one startup line with backend and layer. All other logs go to stderr as JSON lines.

### Flags that change safety

| Flag | Effect |
| --- | --- |
| `--allow-raw` | Enables `GET /eeg/window?raw=1`, which returns raw samples. Off by default. Keep loopback plus token. |
| `--allow-cors` | Sends `Access-Control-Allow-Origin: *`. Off by default. |
| `--allow-insecure` | Allows a non-loopback bind without a token. Avoid. |
| `--tls-cert FILE --tls-key FILE` | Serve HTTPS. Required in practice for any non-loopback bind. |
| `--host 127.0.0.1` | Default. Binding `0.0.0.0` without token is refused unless `--allow-insecure` is passed, and a cleartext warning is printed without TLS. |

## Backends

### Synthetic

```bash
python3 eeg_httpd.py --backend synthetic --synthetic-mode rest
```

Modes: `rest`, `closed`, `flat`, `noise`, `mains`. Change mode live, synthetic only:

```bash
curl -s -X POST http://127.0.0.1:8765/eeg/mode \
  -H "X-EEG-Token: $EEG_TOKEN" -H "Content-Type: application/json" \
  -d '{"mode": "closed"}'
```

Rate limited to one mode change per 0.5 s per client. Phase continuity is preserved across mode changes.

### BrainFlow

```bash
python3 eeg_httpd.py --backend brainflow --board CYTON \
  --serial-port /dev/ttyUSB0
```

Notes:

- Board name must be a `BoardIds` name in your installed BrainFlow version, for example `CYTON`, `GANGLION`, `MUSE_2_BOARD`, `MUSE_S_BOARD`, `BRAINBIT`, `SYNTHETIC_BOARD`.
- `--serial-port`, `--mac`, `--ip`, `--ip-port` map to `BrainFlowInputParams`.
- `SYNTHETIC_BOARD` yields layer `SYNTHETIC`. Every other board yields `MEASURED`.
- If `get_eeg_names` fails or returns the wrong count, channel names fall back to `ch0, ch1, ...` and `names_synthesized: true` appears in `/eeg/status`.
- Railed percentage is read when the board supports it and passed into quality as `railed` when available.
- BrainFlow log level is set to warnings only.

### LSL

```bash
python3 eeg_httpd.py --backend lsl --lsl-type EEG --lsl-scale 1.0
```

Notes:

- Resolves by LSL property `type`, default `EEG`, with 3 attempts and backoff.
- `--lsl-scale` converts stream units to microvolts. Use `1.0` if the stream is already in microvolts, `1e6` if it is in volts. Quality thresholds assume microvolts after scaling, so a wrong scale will misclassify flat and saturated channels.
- If no stream is found, the daemon logs the failure and exits with an engine error visible in `/healthz` and `/eeg/status`. It does not silently serve stale data.
- Stream loss shows up as rising `stale_s` and `stale: true` in `/eeg/status` when no new compute has happened for more than `max(3 * hop, 5)` seconds.

### Emotiv Cortex

Not implemented. The backend exists as an explicit stub:

```bash
python3 eeg_httpd.py --backend emotiv
# NotImplementedError: Emotiv Cortex not implemented; use an LSL bridge
```

Contract for a future implementation: `wss://localhost:6868` JSON-RPC, `requestAccess`, `authorize`, `createSession`, `subscribe ["eeg"]`, plus license, client id, and client secret. Until then, use an LSL bridge from the Emotiv software.

## Check the daemon

```bash
# Health, no auth, no error strings leaked
curl -s http://127.0.0.1:8765/healthz

# Status, needs token if EEG_TOKEN is set
curl -s http://127.0.0.1:8765/eeg/status -H "X-EEG-Token: $EEG_TOKEN"

# Latest window
curl -s http://127.0.0.1:8765/eeg/bandpowers -H "X-EEG-Token: $EEG_TOKEN"

# Quality only
curl -s http://127.0.0.1:8765/eeg/quality -H "X-EEG-Token: $EEG_TOKEN"

# Prometheus metrics
curl -s http://127.0.0.1:8765/metrics

# Raw window, only if started with --allow-raw, max 10 s
curl -s "http://127.0.0.1:8765/eeg/window?seconds=2&raw=1" -H "X-EEG-Token: $EEG_TOKEN"
```

Error codes are machine readable: `unauthorized`, `no_window_yet`, `raw_disabled`, `raw_not_requested`, `bad_seconds`, `bad_mode`, `bad_content_type`, `payload_too_large`, `rate_limited`, `not_found`, `no_data`.

### Reading `/eeg/status`

| Field | Meaning |
| --- | --- |
| `backend`, `layer` | Which backend, `SYNTHETIC` or `MEASURED` |
| `seq` | Windows computed since start |
| `dropped` | Unusable windows |
| `error` | Engine error string, or null |
| `last_ts` | Wall time of last computed window, or null |
| `stale_s`, `stale` | Seconds since last compute, and whether that exceeds the threshold |
| `compute_ms` | Last `_compute` duration in ms |
| `windows_total` | Windows computed |
| `names_synthesized` | BrainFlow channel names fell back to `chN` |

### Reading `/eeg/bandpowers`

| Field | Meaning |
| --- | --- |
| `seq`, `ts`, `fs` | Window sequence, wall time, sampling rate |
| `backend`, `layer`, `channels` | Source metadata |
| `usable` | At least one good channel after quality plus RANSAC rejection |
| `bands_rel` | Mean relative power over good channels, keys `delta, theta, alpha, beta, gamma`, each in 0 to 1 |
| `per_channel` | Same bands per channel, not averaged |
| `quality` | Per-channel `rms_uv`, `flat`, `saturated`, `line_ratio`, `good`, `kurtosis`, `quality_score`, `mains_used`, `railed` |
| `sef95` | Spectral edge frequency, 95 percent, mean over good channels |
| `CI_B` | Normalized Shannon entropy of last up to 32 alpha values, 16 bins, null if fewer than 8 |
| `CI_B_multi` | Joint entropy over 5-band vectors, null if fewer than 8 windows |
| `montage`, `car_applied`, `compute_ms` | Config and timing for this window |

## Make consent

```bash
# Create a key (0600) and a consent object, subject stored only as salted hash
python3 eeg_ledger_bridge.py make-consent \
  --subject alice-pseudonym --days 7 \
  --key consent.key --out consent.json

# With an audit log of grants
python3 eeg_ledger_bridge.py make-consent \
  --subject alice-pseudonym --days 7 \
  --key consent.key --out consent.json --audit-log consent_grants.jsonl

# Key rotation: new key, old public key recorded in the new consent
python3 eeg_ledger_bridge.py make-consent \
  --subject alice-pseudonym --days 7 \
  --key consent2.key --out consent2.json --prev-pub <old-pub-hex>
```

`consent.json` contains `choice`, `scope`, `expires_at`, `subject_hash`, `salt_hex`, `version`, `signature`, and optionally `prev_pub`. The companion `consent.json.pub` holds the Ed25519 public key hex. Keep the `.key` file private. The `.pub` file is not secret, but do not publish it alongside anything that links the pseudonym to a real person.

Revocation list format, JSON array of `subject_hash` values:

```json
["ab12...", "cd34..."]
```

Pass it with `--revoked revoked.json`.

Consent rules enforced by the bridge:

- `choice` must be `EMBRACE`
- `expires_at` must be in the future at check time
- `scope` must contain `eeg_bandpower_hash`
- Signature must verify against the supplied public key
- `subject_hash` must not be in the revocation list

## Run the bridge

```bash
# Dry run, one batch, prints the body that would be submitted
python3 eeg_ledger_bridge.py run --batch 1 --poll 0.5 --once --dry-run

# Real run, synthetic daemon, no consent needed
python3 eeg_ledger_bridge.py run --eeg-url http://127.0.0.1:8765 \
  --ledger-url http://127.0.0.1:8080 --batch 8 --poll 1.0

# Real run, measured EEG, consent required
EEG_TOKEN=$EEG_TOKEN HLA_ADMIN_TOKEN=$HLA_ADMIN_TOKEN \
python3 eeg_ledger_bridge.py run \
  --eeg-url http://127.0.0.1:8765 --ledger-url http://127.0.0.1:8080 \
  --consent consent.json --consent-pub consent.json.pub \
  --batch 8 --poll 1.0 --chain-id my-chain-1

# With bridge health endpoint on loopback
python3 eeg_ledger_bridge.py run --health-port 18766 --batch 8

# With differential privacy noise on the payload hash
python3 eeg_ledger_bridge.py run --dp-epsilon 1.0 --batch 8

# Validate only, do not append
python3 eeg_ledger_bridge.py run --validate-only --batch 1 --once
```

Behavior:

- Polls `/eeg/bandpowers`, skips duplicate `seq`, skips unusable windows.
- Re-verifies consent at start, every `--consent-recheck-s` seconds, and before every submit.
- On submit success, clears the batch. On transient failure, queues the body to outbox and keeps the batch for the next attempt, with exponential backoff.
- On SIGTERM or SIGINT, flushes pending events to outbox before exiting.
- `--once` submits one batch and returns. Without `--once`, it runs until stopped.
- `--max-events 1000` caps in-memory events. Overflow is flushed to outbox immediately, not dropped.
- `--ledger-schema 2.1` pins schema mapping when the ledger has no `/status`.
- `--chain-id hla-test-*` refuses `MEASURED` bodies. Use a non-test chain id for real EEG.
- `--ts-source` defaults to `host_ntp`. Only use that value if the host actually runs NTP. Otherwise pass `--ts-source host_unsynced` so the label stays honest.

### Bridge health

```bash
curl -s http://127.0.0.1:18766/
# {"ok": true, "queued_events": 0, "last_submit_ok": true, "last_seq": 42}
```

Only enabled when `--health-port` is passed. Binds loopback only.

## Replay the outbox

```bash
python3 eeg_ledger_bridge.py replay-outbox \
  --ledger-url http://127.0.0.1:8080 --outbox outbox.jsonl
```

Rules:

- Each line is one body. Malformed lines are skipped, kept in the outbox, and logged.
- 400 responses move the body to `deadletter.jsonl` and do not retry.
- Transient failures keep the body in the outbox.
- The outbox is rewritten with only the still-queued lines.

Inspect deadletter before deleting it. A 400 usually means a schema mismatch, a bad `chain_id`, or a body the ledger will never accept. Fix the cause, do not just replay the same body.

## Validate against a ledger

```bash
python3 eeg_ledger_bridge.py validate --ledger-url http://127.0.0.1:8080
```

Sends one synthetic body to `POST {ledger}/validate`. Exits non-zero on failure. Use this before a long run to catch schema drift early.

## Run falsifiers

```bash
# Synthetic pipeline tests, no hardware
python3 eeg_falsifiers.py synthetic

# Bridge tests: hash, schema, idempotency, consent
python3 eeg_falsifiers.py bridge

# Live Berger protocol, needs a real headset on MEASURED layer
python3 eeg_falsifiers.py live --auto --secs 90
python3 eeg_falsifiers.py live --auto --secs 90 --order closed-first
```

Live protocol:

1. Eyes open for `secs` seconds, 5 s transition discarded.
2. Eyes closed for `secs` seconds, 5 s transition discarded.
3. Only non-overlapping windows by `seq` stride are used.
4. Verdict is `BERGER_SEEN` only if `p_perm < 0.05`, mean closed alpha is greater than mean open alpha, and `|Cohen d| >= 0.2`.
5. Output includes `p_perm` with bootstrap CI, Cliff's delta, and required n for the observed effect size.

`live` refuses `SYNTHETIC` layer with `REFUSED_SYNTHETIC`. That is a feature. A synthetic Berger effect proves nothing about a headset.

## Environment variables

| Variable | Used by | Notes |
| --- | --- | --- |
| `EEG_TOKEN` | Daemon, bridge, falsifier live | Sent as `X-EEG-Token`. Empty means no auth. |
| `HLA_ADMIN_TOKEN` | Bridge | Sent as `X-Admin-Token` to the ledger. |

Do not commit tokens. Do not pass them on the command line in shared shells if you can use env files or a secrets manager.

## Full flag reference

### `eeg_httpd.py`

```text
--backend synthetic|brainflow|lsl|emotiv
--board NAME              BrainFlow BoardIds name, default SYNTHETIC_BOARD
--serial-port STR         BrainFlow serial port
--mac STR                 BrainFlow MAC
--ip STR                  BrainFlow IP
--ip-port INT             BrainFlow IP port
--lsl-type STR            LSL stream type, default EEG
--lsl-scale FLOAT         Convert LSL units to microvolts, default 1.0
--synthetic-mode rest|closed|flat|noise|mains
--mains FLOAT             50, 60, or 0 for auto-detect, default 60.0
--win FLOAT               Window seconds, default 4.0, max 30
--hop FLOAT               Hop seconds, default 1.0, must be <= win
--host STR                Default 127.0.0.1
--port INT                Default 8765
--allow-raw               Enable /eeg/window?raw=1
--allow-cors              Send CORS wildcard headers
--allow-insecure          Allow non-loopback bind without token
--tls-cert FILE --tls-key FILE
--montage FILE            JSON channel to 10-20 label or [x, y]
--car                     Common average reference
--json-log                Reserved, logs are already JSON lines on stderr
--version
```

### `eeg_ledger_bridge.py run`

```text
--eeg-url URL             Default http://127.0.0.1:8765
--ledger-url URL          Default http://127.0.0.1:8080
--consent FILE --consent-pub FILE
--revoked FILE            JSON list of revoked subject_hash values
--batch INT               Default 8
--poll FLOAT              Default 1.0, jittered plus or minus 10 percent
--outbox FILE             Default outbox.jsonl
--deadletter FILE         Default deadletter.jsonl
--max-outbox-lines INT    Default 10000
--max-events INT          Default 1000
--dry-run                 Print body, do not submit
--validate-only           POST to /validate, do not append
--once                    Submit one batch and return
--consent-recheck-s FLOAT Default 30
--ledger-schema STR       Pin schema version, e.g. 2.1, else negotiate via /status
--chain-id STR            Ledger chain id, test chains refuse MEASURED
--ts-source STR           Default host_ntp, only if NTP actually runs
--timeout FLOAT           HTTP timeout, default 10
--health-port INT         Bridge health endpoint, default 0 means off
--dp-epsilon FLOAT        Laplace DP on payload hash, default off
```

### `eeg_ledger_bridge.py` other subcommands

```text
make-consent --subject STR --days INT --key FILE --out FILE
             --prev-pub HEX --audit-log FILE
replay-outbox --ledger-url URL --outbox FILE --deadletter FILE
validate --ledger-url URL
```

### `eeg_falsifiers.py`

```text
synthetic
bridge
live --url URL --secs INT --auto --order open-first|closed-first
```

## Common workflows

### A. Smoke test the whole pipeline with no hardware

```bash
python3 eeg_httpd.py --port 8765 &
DAEMON_PID=$!
sleep 5
python3 eeg_falsifiers.py synthetic
python3 eeg_falsifiers.py bridge
python3 eeg_ledger_bridge.py run --batch 1 --once --dry-run
kill -TERM $DAEMON_PID
```

### B. Test ledger failure handling with no real ledger

```bash
# Bridge will queue to outbox when the ledger is down
python3 eeg_ledger_bridge.py run --batch 1 --once --poll 0.5
cat outbox.jsonl
# Later, when the ledger is back:
python3 eeg_ledger_bridge.py replay-outbox
```

### C. Real headset, BrainFlow, consent, ledger

```bash
# Terminal 1
EEG_TOKEN=$EEG_TOKEN python3 eeg_httpd.py --backend brainflow \
  --board CYTON --serial-port /dev/ttyUSB0 --port 8765

# Terminal 2, create consent once
python3 eeg_ledger_bridge.py make-consent --subject <pseudonym> \
  --days 7 --key consent.key --out consent.json

# Terminal 3
EEG_TOKEN=$EEG_TOKEN HLA_ADMIN_TOKEN=$HLA_ADMIN_TOKEN \
python3 eeg_ledger_bridge.py run --consent consent.json \
  --consent-pub consent.json.pub --chain-id <non-test-chain> --batch 8
```

### D. Real headset, LSL, Berger check before any ledger submit

```bash
python3 eeg_httpd.py --backend lsl --lsl-type EEG &
python3 eeg_falsifiers.py live --auto --secs 90
# Only proceed to the bridge if the Berger check and contact look sane.
```

## Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `no_window_yet` | Daemon has not computed a window yet | Wait one window plus one hop, check `/eeg/status` for `error` |
| `unauthorized` | Missing or wrong `X-EEG-Token` | Set `EEG_TOKEN` in both daemon env and client env |
| `raw_disabled` | Daemon started without `--allow-raw` | Restart with `--allow-raw`, or do not request raw |
| `raw_not_requested` | `raw=1` missing | Add `?seconds=2&raw=1` |
| `stale: true` | No new window computed | Check headset connection, LSL stream, BrainFlow session, daemon stderr |
| All channels flat | Electrodes dry, cap loose, wrong scale | Check contact, check `--lsl-scale`, check montage |
| All channels saturated | Gain too high, movement, DC offset | Check contact, stillness, gain, cable |
| `line_ratio` near 1 | Mains contamination | Check grounding, cables, `--mains 50` vs `60` vs `0` auto |
| Bridge exits `consent invalid: expired` | Consent past `expires_at` | Make a new consent, do not edit `expires_at` by hand |
| Bridge exits `refusing: real EEG requires --consent` | `MEASURED` layer with no `--consent` | Pass `--consent` and `--consent-pub`, or use synthetic for testing |
| Bridge queues everything | Ledger down or wrong `--ledger-url` | Check ledger, check `GET {ledger}/status`, check `HLA_ADMIN_TOKEN` |
| Deadletter grows | Ledger returns 400 | Inspect deadletter reason, check schema version and `chain_id`, fix cause before replay |
| `REFUSED_SYNTHETIC` from live | Daemon is synthetic | Run live only on a real headset |
| `NOT_SEEN` from live | Weak Berger, bad contact, frontal montage | Check contact, montage, stillness, longer `secs`, more windows |
| `F-EEG2_null_control_quiet` fails rarely | Probabilistic control at `p > 0.001` | Re-run. The paired exact control is the deterministic one. See `CONTEXTUAL_INSIGHTS.md`. |
| `unknown BrainFlow board` | Board name not in installed BrainFlow | List `BoardIds` in your BrainFlow version, check spelling |
| `no LSL stream` | No outlet, wrong type, firewall | Start the outlet first, check `--lsl-type`, check LSL discovery |

## Security checklist

- [ ] Daemon on loopback unless you have token plus TLS.
- [ ] `EEG_TOKEN` is long, random, and not committed.
- [ ] `HLA_ADMIN_TOKEN` is scoped to append only if the ledger supports scoping.
- [ ] `--allow-raw` is off unless you specifically need raw samples.
- [ ] `consent.key` is 0600 and backed up separately from `consent.json`.
- [ ] No real names, session notes, or identifiers in `chain_id`, consent scope strings, or ledger free text.
- [ ] Outbox and deadletter files are treated as sensitive. They contain hashes and timestamps, not raw EEG, but they still reveal session timing.
- [ ] Logs are treated as sensitive. Daemon stderr includes client paths and engine errors.
