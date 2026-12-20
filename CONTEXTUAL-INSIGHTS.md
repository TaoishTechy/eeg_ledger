# Contextual Insights and Technical Information Guide

EEG to Holographic Ledger pipeline, v2.0.0.

This guide explains what the pipeline measures, what it does not measure, how each number is computed, where it can mislead, and how to interpret a pass or a fail. It is meant to be read alongside `README.md` and `USAGE.md`, not instead of them.

## 1. What this pipeline is, and is not

It is a hash-only telemetry pipeline for coarse EEG bandpower states, with consent gating and falsifiers.

It is not:

- A brain-computer interface
- A mind-reading device
- A diagnostic, screening, or treatment tool
- A consciousness detector
- A proof of any claim about souls, identity, or post-mortem persistence
- A substitute for a clinical EEG system

The Holographic Ledger in this repo is a separate system. This pipeline only produces bodies that the ledger is expected to accept. It does not prove the ledger's own claims. Keep those two layers separate when you interpret results.

## 2. Signal path, step by step

### 2.1 Acquisition

One backend produces a 2-D array, channels by samples, in microvolts, at a fixed sampling rate `fs`.

| Backend | Units | Layer |
| --- | --- | --- |
| Synthetic | Microvolts by construction | `SYNTHETIC` |
| BrainFlow | Microvolts from the driver | `MEASURED`, except `SYNTHETIC_BOARD` |
| LSL | Whatever the stream sends, times `--lsl-scale` | `MEASURED` |
| Emotiv | Not implemented | Stub only |

The most common silent bug in EEG pipelines is a units bug. A stream in volts with scale `1.0` looks like a flatline, because 50 microvolts becomes 0.00005 in the array. A stream in microvolts with scale `1e6` looks saturated. If all channels are flat or saturated at once, check scale before checking electrodes.

### 2.2 Buffering

The engine keeps the last 30 seconds in a ring buffer. Every `hop` seconds, if at least `win` seconds are buffered, it copies the last `win` seconds and computes features. Default is 4 s window, 1 s hop, so windows overlap by 3 s.

Overlap matters for statistics. Overlapping windows are not independent samples. The live falsifier subsamples by `seq` stride to get non-overlapping windows. The synthetic falsifier uses fresh chunks per window. Do not treat 30 overlapping windows as 30 independent measurements.

### 2.3 Mean removal

`features()` subtracts the per-channel mean before any filtering. That removes DC offset, which is usually drift and amplifier offset, not brain signal. It does not remove slow drift inside the window, and it does not fix a saturating channel.

### 2.4 Quality, on unfiltered data

`quality()` runs on the mean-removed but otherwise unfiltered window. That is intentional. If quality ran after the notch filter, mains contamination would be hidden by the filter that removes it. Quality must see the problem before the pipeline cleans it.

Per channel:

- `rms_uv`: root mean square, microvolts
- `flat`: standard deviation below 0.5 microvolts
- `saturated`: more than 5 percent of samples above 300 microvolts in absolute value
- `line_ratio`: Welch power within plus or minus 1 Hz of mains, divided by power above 1 Hz
- `kurtosis`: excess kurtosis, high values suggest spikes, pops, or movement
- `quality_score`: composite in 0 to 1, penalizing flat, saturated, high line ratio, and extreme kurtosis
- `good`: not flat, not saturated, line ratio below 0.3
- `mains_used`: mains value actually used, which may be auto-detected
- `railed`: BrainFlow railed percentage when the board supports it, else null

Thresholds are heuristics for a prototype, not clinical norms. A dry-contact consumer headset will trip them more often than a gel-cap lab system. That does not mean the headset is broken, and it does not mean the thresholds are wrong. It means the thresholds are tuned for a clean signal, and you should read `quality_score` as a gradient, not a verdict.

### 2.5 RANSAC-style rejection

After quality, if at least 3 channels are good, channels whose RMS is more than 3 robust sigma from the median RMS are rejected before averaging. This catches a single loud channel, for example a loose electrode picking up movement, from dominating the mean bandpower. It is not full RANSAC, it is a one-step z-score rejection on RMS, and the code names it that way on purpose.

### 2.6 Common average reference

With `--car`, the mean across good channels is subtracted from every channel before filtering. CAR can reduce common-mode noise, including mains hum that is shared across channels. It can also smear a strong focal signal across all channels, and it can hurt when only 2 channels are good. Default is off. Turn it on when you have a multi-channel montage with shared noise, and compare `bands_rel` with and without it before trusting a session.

### 2.7 Filtering

After quality and optional CAR:

1. Notch at mains, Q 30, forward-backward `filtfilt`, only if mains is below Nyquist minus 2 Hz
2. Bandpass 1 to 45 Hz, 4th-order Butterworth, forward-backward `sosfiltfilt`

Forward-backward filtering has zero phase delay, which is good for bandpower, but it is non-causal. Do not use these filtered windows for timing claims about when an event happened. For timing, use the raw buffer and a causal filter.

`filtfilt` also has edge effects. Short windows and strong transients at the edges will leak into bandpower. That is one reason the default window is 4 s rather than 1 s.

### 2.8 Bandpowers

Welch PSD, `nperseg` of min(window samples, 2 times `fs`), then trapezoidal integration.

| Band | Range | What it loosely tracks |
| --- | --- | --- |
| Delta | 1 to 4 Hz | Sleep, slow drift, movement artifact |
| Theta | 4 to 8 Hz | Drowsiness, some tasks, also eye movement |
| Alpha | 8 to 13 Hz | Eyes-closed increase at occipital sites, Berger effect |
| Beta | 13 to 30 Hz | Active processing, muscle artifact, tension |
| Gamma | 30 to 45 Hz | High-frequency activity, also muscle, also noise |

`bands_rel` is each band divided by total power from 1 to 45 Hz, then averaged over good channels. `per_channel` is the same per channel. Because bands are relative, a rise in alpha can mean alpha went up, or everything else went down. Always check `per_channel` and `quality` before interpreting a `bands_rel` change.

Gamma in this pipeline is 30 to 45 Hz, capped by the 45 Hz bandpass. It is not a full gamma band, and it is the band most contaminated by muscle. Treat gamma claims with extra skepticism.

### 2.9 SEF95

Spectral edge frequency, 95 percent: the frequency below which 95 percent of 1 to 45 Hz power lies, averaged over good channels. A sudden SEF95 jump usually means broadband noise or muscle, not a brain state change. A slow SEF95 drift can mean drowsiness, electrode drying, or filter changes.

### 2.10 Extra metrics

Only computed when `features(..., extra=True)` is called. The daemon does not enable them by default, to keep the 1 Hz hop cheap.

- `plv_alpha`: mean pairwise phase-locking value in alpha, Hilbert phase, over good channels. High PLV can mean synchrony, or it can mean a shared artifact.
- `higuchi`: Higuchi fractal dimension per channel. Higher means more complex, more noise-like. Sensitive to filtering and window length.
- `lz_complexity`: Lempel-Ziv complexity after median binarization, per channel. Same caveats as Higuchi.

Do not compare extra metrics across different window lengths, filter settings, or montages. They are comparable only within one fixed configuration.

## 3. CI_B and CI_B_multi

### 3.1 CI_B

`CI_B` is normalized Shannon entropy of the last up to 32 alpha relative power values, 16 bins over 0 to 1, divided by `log2(16)`.

- Constant history gives 0.0
- Uniformly spread history gives near 1.0
- Fewer than 8 values gives null

That is all it is. It is a pipeline statistic about how variable recent alpha has been. It is not a consciousness index, not a coherence measure in the physics sense, and not a soul metric. The name `CI_B` comes from the ledger schema, not from a measurement claim.

Why 32 windows, 16 bins? Because the ledger body declares `window_W: 32, bins: 16`, and the daemon matches that declaration. If you change one, change the other, and note the change in the ledger entry, or the number becomes uninterpretable.

Why alpha only? Because the original blueprint defined it that way. That is a limitation, not a discovery. A single-band entropy is blind to changes in delta, theta, beta, and gamma. That is why `CI_B_multi` exists.

### 3.2 CI_B_multi

Joint entropy over rows of 5-band vectors, each band discretized to 4 levels, normalized by `log2(4^5)`. Same rules: fewer than 8 rows gives null, constant history gives 0.0, spread history gives higher values.

Joint entropy grows with the number of bands, so `CI_B` and `CI_B_multi` are not on the same scale and should not be compared directly. Compare each one to its own baseline, in the same session, with the same montage.

### 3.3 How to use them honestly

- Baseline first, then task. A single `CI_B` value without a baseline means almost nothing.
- Report the window count, the bin count, and the montage alongside the number.
- Do not average `CI_B` across sessions with different window lengths or hop sizes.
- If `usable` is false, `CI_B` is not updated. That is correct. Do not fill it by carrying the last value forward and calling it a measurement.

## 4. The Berger effect, and why the live falsifier is strict

Eyes closed usually increases alpha relative power at occipital sites, Berger effect, first described in the 1920s. The live falsifier tests that with a permutation test on alpha relative power, eyes open versus eyes closed.

Why it is a good falsifier:

- It is a known, replicable effect on real hardware
- It fails when electrodes are dry, misplaced, or the pipeline is broken
- It is cheap to run, no stimulus software needed

Why it is not a proof of anything:

- Frontal and temporal montages show a weaker effect than occipital montages. A Muse-style frontal montage can give `NOT_SEEN` on a perfectly working pipeline.
- Drowsiness, caffeine, time of day, lighting, and task all shift alpha.
- Alpha is sensitive to eye movement, blinks, and jaw tension.
- A single session with 10 windows per condition is underpowered for a small effect. The falsifier reports required n for the observed effect size so you can see that.

The live falsifier therefore requires three things at once: `p_perm < 0.05`, mean closed greater than mean open, and `|Cohen d| >= 0.2`. A p-value alone would be too easy to game with a large n and a trivial effect.

### 4.1 Why the synthetic Berger test is not a brain test

The synthetic generator adds a 10 Hz sinusoid with amplitude 2.0 in `rest` and 4.0 in `closed`. The synthetic test checks that the pipeline recovers that injected difference. It tests the code, not the brain. Passing it says the DSP and statistics work. It says nothing about whether your headset can see a Berger effect.

The live falsifier refuses `SYNTHETIC` layer for exactly this reason. If it ran on synthetic data, it would pass trivially and look like a hardware validation. It is not.

### 4.2 The paired null control

The old null control compared two different random rest runs and required `p > 0.01`. That is a probabilistic test. It will fail about 1 percent of the time even when the code is correct, because that is what a p-value means.

The new deterministic control uses the same seed twice and requires identical output and `p = 1.0`. That test has no flake rate. The probabilistic control is kept at n=60, threshold `p > 0.001`, as a smoke check, not as a gate. If the probabilistic control fails once and the paired control passes, re-run. If the paired control fails, the code is broken.

## 5. Hashing, quantization, and privacy

### 5.1 What is hashed

v2 payload hash input, in canonical JSON:

```json
{"bins": {"alpha": 76, "beta": 51, "delta": 25, "gamma": 12, "theta": 25},
 "feed": "eeg-bandpower", "fs": 256, "n_ch": 4,
 "prev_hash": "<previous window hash or empty>", "v": 2}
```

Then `sha256(canonical_json(...))`. v1 used 4-bit bins and no `prev_hash` field unless passed. v1 is kept as a legacy function for compat, not for new submissions.

### 5.2 Quantization

8-bit bins mean each band is rounded to one of 256 levels. Two nearby bandpowers in the same bin give the same hash. Two bandpowers in adjacent bins give a completely different hash, because SHA-256 has an avalanche effect. That is expected. The hash is not a similarity measure. Do not compare hashes by Hamming distance and call that a brain similarity.

The 4-bit v1 hash had the same property, coarser. The move to 8-bit gives finer state resolution, at the cost of more hash changes per small bandpower drift. If your ledger treats every new hash as a new state, 8-bit will create more states than 4-bit. That is a ledger design choice, not a bug.

### 5.3 Hash chain

Each event carries `prev_hash`, the hash of the previous window. The chain lets a verifier check ordering and detect a missing or reordered window, as long as the verifier actually checks the chain. The bridge does not verify the chain on read, and the ledger is not assumed to verify it either. A chain that nobody checks is a label, not a guarantee.

The chain also links windows in time. If you need unlinkability between sessions, start a new chain per session, which the bridge does by starting with empty `prev_hash`, and do not reuse a `chain_id` across sessions that should not be linked.

### 5.4 Differential privacy, optional

`--dp-epsilon` adds Laplace noise with scale `1/epsilon` to each band before quantization. Smaller epsilon means more noise, more privacy, less utility. Default is off, so falsifiers stay deterministic.

DP here is per-window, per-band, with no composition accounting across windows. A long session with many windows leaks more than a single window, because an attacker can average out independent noise. Do not claim a formal DP guarantee for a whole session based on a per-window epsilon. If you need a session-level guarantee, you need composition accounting, and that is not implemented.

### 5.5 What the hash does not hide

About 40 bits of quantized bandpower is brute-forceable. An attacker who knows the pipeline, the montage, and the plausible bandpower range can enumerate plausible bins, hash them, and match a ledger entry. The hash hides the exact float, but it does not hide the coarse state.

Practical consequences:

- Do not use the ledger hash as a password or identifier.
- Do not assume a ledger entry is anonymous just because it is a hash.
- If a session must be unlinkable, use a fresh `chain_id`, fresh consent pseudonym, and do not publish session timing alongside the ledger entry.
- The bridge sends `timestamp`, `seq`, and `n_ch` in cleartext in the body. Those are metadata, and they can fingerprint a session.

### 5.6 Canonical JSON

`canonical_json` bans floats, sorts keys by UTF-16-BE byte order, and uses minimal separators. Floats are banned because float formatting is not canonical across languages and runtimes. `CI_B` therefore goes into the ledger as integer basis points, `int(round(CI_B * 10000))`, or null.

If you add a field to a hashed object, you must keep it int, string, bool, null, list, or dict, and you must keep it float-free. A single float will raise `TypeError` and fail the submit, by design.

## 6. Ledger body, field by field

```json
{
  "sensor_events": [...],
  "qnvm_commitment": {"backend": "none"},
  "metrics": {"CI_B": 5000, "CI_B_label": "SYNTHETIC",
              "window_W": 32, "bins": 16,
              "layer_tags": {"CI_B": "SYNTHETIC", "payload_hash": "SYNTHETIC"},
              "payload_hash_version": 2},
  "calibration": {"eeg_alpha_rel_bp": {"name": "eeg_alpha_rel_bp",
                  "x_min": 0, "x_max": 10000, "offset": 0, "gain": 1, "unit": "bp"}},
  "timestamp_source": "synthetic",
  "timestamp": 1730000000,
  "block_type": "SYNTHETIC",
  "consent": null,
  "nonce": "<random hex>",
  "request_id": "<sha256 of body without request_id>",
  "chain_id": "<optional>"
}
```

Notes:

- `qnvm_commitment.backend: none` is an honest admission. There is no quantum or QNVM commitment in this pipeline. Do not read more into that field.
- `calibration` declares the scale for `CI_B`. It is not a device calibration. It does not calibrate the headset, the electrodes, or the subject.
- `timestamp_source: host_ntp` is only honest if the host runs NTP. If it does not, pass `--ts-source host_unsynced` or a value that matches reality. A wrong timestamp source label is worse than an imprecise timestamp.
- `timestamp` for a batch is the daemon `ts` of the latest window in the batch, or host time if the daemon gave none. It is not the timestamp of every window in the batch. Each event carries its own `seq`, not its own timestamp. If per-event timestamps matter to your ledger, add them explicitly and update the schema.
- `request_id` is deterministic for a given body and nonce. Same nonce plus same body gives same `request_id`. Different nonce gives different `request_id`, even for the same events. That means replay after a crash with a new nonce will look like a new body unless the ledger dedups on event hashes as well. The bridge reuses one nonce per run session, so a crash and restart will generate a new nonce and a new `request_id` for the same events. The ledger should dedup on `payload_hash` plus `seq`, not only on `request_id`, if it wants crash-safe idempotency.

## 7. Consent, in depth

Consent here is a signed statement, not a legal opinion. It proves that whoever held the private key signed this scope, this subject hash, and this expiry. It does not prove that the person wearing the headset is the subject, that the subject understood the study, or that the consent complies with any law or IRB rule. Human consent process still matters, and this file does not replace it.

Threats the consent object does and does not handle:

- Replay of an old consent after expiry: handled, expiry is checked.
- Replay of a consent for a different scope: handled, scope is checked.
- Tampering with expiry or scope: handled, signature covers those fields.
- Stolen private key: not handled. Anyone with the key can mint consent. Keep the key private, rotate with `--prev-pub` if you suspect compromise.
- Revoked consent still in use: handled only if you pass `--revoked` and keep the revocation list current. The bridge does not fetch revocation from the ledger.
- Consent for one subject used for another subject: handled only as far as `subject_hash` is checked. The bridge does not know who is wearing the headset. Do not assume it does.

Audit log: `--audit-log` appends one JSON line per grant, with `subject_hash`, `expires_at`, `scope`, and `ts`. It does not log the subject string. Keep the audit log with the same care as the outbox.

## 8. Failure modes and what to do about them

### 8.1 Ledger down

Bridge queues to outbox with `fsync`. No data loss for that batch, as long as the disk survives. The bridge keeps the batch in memory for the next attempt, so a bridge crash before the next successful submit will leave the batch in outbox only if the flush on shutdown or on max-events ran. Test this by killing the bridge with SIGTERM, not SIGKILL, and checking the outbox.

### 8.2 Ledger returns 400

The body is malformed for that ledger, or the ledger rejects the chain, the label, or the schema. Retrying the same body will fail again. Deadletter is the correct destination. Read the reason, fix the cause, and if the body is still valid, resubmit a corrected body, not the deadlettered one verbatim.

### 8.3 Duplicate submits

`request_id` helps the ledger dedup, but only if the ledger implements dedup. The bridge does not check the ledger for duplicates before submitting. If you replay an outbox that was partially submitted before a crash, you may get duplicates unless the ledger dedups. That is a ledger-side requirement, and it should be tested against your ledger, not assumed.

### 8.4 Clock skew

If the daemon host and the ledger host disagree on time, timestamps will be inconsistent. The bridge uses daemon `ts` when available, else host time. Neither is validated against NTP. For any claim that depends on ordering across hosts, use the ledger's own timestamp, not the bridge's.

### 8.5 Headset disconnect mid-session

The daemon will go stale, `stale: true`, and stop producing new windows. The bridge will keep polling the same `seq` and submit nothing new. That is correct. Do not restart the bridge to fix a headset problem. Fix the headset, then check that `seq` advances.

### 8.6 Electrode pop or movement

A pop shows as a spike in kurtosis, a jump in RMS, and often a saturated flag. The RANSAC step may reject that channel for that window, which is correct. If pops are frequent, the session is not clean, and no amount of filtering will make it clean. Re-seat the electrode and re-run.

## 9. Interpretation checklist

Before you claim anything from a session, check:

1. `usable` was true for most windows, and `dropped` is low.
2. `quality_score` is high for the channels you care about, not just on average.
3. `line_ratio` is low. If it is high, your bands are contaminated.
4. `per_channel` agrees with `bands_rel`. A mean can hide a single bad channel.
5. `montage`, `car`, `win`, `hop`, `mains`, and `fs` are the same as baseline, or you note the change.
6. `layer` is `MEASURED` for any hardware claim, `SYNTHETIC` for code tests.
7. `CI_B` has at least 8 windows of history, and you report the history length.
8. You have a baseline, and you are comparing task to baseline, not a single value to zero.
9. The live Berger check passed, or you have a stated reason why it should not be expected for this montage.
10. Consent was valid for the whole session, not just at the start.

If any of those fail, the session is not evidence for a claim, even if the numbers look interesting.

## 10. What a passing falsifier suite proves

- The DSP recovers an injected 10 Hz difference.
- Flat and flat-ish inputs are rejected.
- Pure and mixed mains are flagged.
- Hashes are deterministic, change across bins, and chain correctly.
- Canonical JSON rejects floats and survives fuzz.
- The bridge maps schema labels correctly, keeps `request_id` stable for the same body, refuses test chains for measured data, and enforces consent expiry, scope, and revocation.
- The ledger body has no raw series and no float lists.

What it does not prove:

- That your headset works.
- That your montage is correct.
- That your subject was still, awake, or compliant.
- That any ledger entry corresponds to a real brain state.
- That the ledger stored, ordered, or deduplicated correctly.
- That the pipeline is safe for clinical use.

## 11. Extending the pipeline

If you add a backend, implement `start`, `read`, `stop`, `name`, `layer`, `fs`, `n_ch`, and `ch_names`, and make `stop` idempotent. If your backend can produce a timestamp per sample, use it. The current engine uses wall time for `ts`, not device timestamps, which is a known limitation for timing-sensitive work.

If you add a metric, keep it float-free in any hashed object, add it to `CALIB` or to a new calibration entry with units and range, and add a falsifier that checks it on synthetic data before you trust it on real data.

If you change quantization, bump `payload_hash_version`, update the falsifier bin tests, and note the change in the ledger entry. A silent quantization change makes old and new hashes incomparable.

If you add a ledger, implement `GET /status` with a `version` field, `POST /append`, and `POST /validate`, and test the 400 path with a fake ledger before you test the happy path with a real one.
