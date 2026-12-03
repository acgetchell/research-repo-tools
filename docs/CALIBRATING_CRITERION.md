# Calibrating Criterion protocols

Use `just performance calibrate` to test whether shorter Criterion windows can
detect a known slowdown for representative workloads. Build the baseline and
result-preserving slowed binaries with the same toolchain. Choose the cases,
families, thresholds, rates, and session counts before collecting data.

## Declare the study

The example compares two protocols. Durations are seconds. Executables may have
absolute or checkout-relative paths. Include executable suffixes on Windows.

```toml
schema = 1
seed = 52
reference-sessions = 3
trial-sessions = 80
sample-size = 50
resamples = 10000
confidence = 0.95
target-slowdown = 0.05
reference-tolerance = 0.01
decision-threshold = 0.03
max-drift = 0.05
max-false-alarm = 0.05
min-detection = 0.90
timeout = 180
inputs = ["Cargo.lock", "fixtures/system.bin", "tools/check-result.py"]
toolchain = ["rustc", "--version", "--verbose"]
control = ["python", "tools/check-result.py"]

[protocols.current]
warmup = 3
measurement = 5

[protocols.short]
warmup = 1
measurement = 3

[reference]
warmup = 5
measurement = 15

[[cases]]
id = "solve/dense"
family = "solve"
baseline = ["./target/release/bench-base"]
slowdown = ["./target/release/bench-slow"]
```

Each benchmark command must accept Criterion's measurement flags, exact case ID
and `CRITERION_HOME`. List every fixture, wrapper, and build declaration needed
to identify the workload in `inputs`. For each arm the tool appends the case ID
and a JSON array containing the benchmark command to the control command. The
consumer's control must exercise that workload, verify the expected scientific
result, and write its stable nonempty result to stdout. A nonzero exit or
different output invalidates the session. Keep subprocesses in their inherited
process group or Windows job so a timeout stops the entire workload before retry.

Criterion groups can override command-line defaults. In the calibration harness,
write the **effective settings** for the selected case to the file named by
`RRT_CALIBRATION_SETTINGS`. Use the same values passed to the final Criterion
group setters, immediately before registering that case. The runner verifies the
case ID, both durations in whole nanoseconds, sample count, resamples and
confidence against the plan on acquisition and again on replay. A group-level
override must appear in this record. A launcher that echoes its arguments cannot
observe the group configuration.

For example, a Rust harness using `serde_json` can bind a group's settings and
record them together. Here `warmup` and `measurement` are the effective
`Duration` values and `case_id` is the full Criterion ID.

```rust
group.warm_up_time(warmup)
    .measurement_time(measurement)
    .sample_size(sample_size)
    .nresamples(resamples)
    .confidence_level(confidence);
if let Some(path) = std::env::var_os("RRT_CALIBRATION_SETTINGS") {
    let settings = serde_json::json!({
        "case": case_id,
        "warmup_ns": warmup.as_nanos(),
        "measurement_ns": measurement.as_nanos(),
        "sample_size": sample_size,
        "resamples": resamples,
        "confidence": confidence,
    });
    std::fs::write(path, serde_json::to_vec(&settings)?)?;
}
```

## Acquire and score

```sh
mkdir -p scratch
just performance calibrate study.toml --checkpoint scratch/study --session reference-1
just performance calibrate study.toml --checkpoint scratch/study --resume --session reference-2
just performance calibrate study.toml --checkpoint scratch/study --resume --session reference-3
just performance calibrate study.toml --checkpoint scratch/study --resume --session trial-1
```

Schedule the remaining trial invocations as independent sessions under comparable
host conditions. The predeclared seed determines pair and arm order. The longer
references must reproduce the target median slowdown within the absolute
tolerance for every case in every reference session. All reference arms must
also meet the stability limit. An interruption retries the incomplete session.
Accepted sessions retain ordered arguments, timestamps, binary and input hashes,
toolchain and host identity, wall times, and original Criterion JSON.

If the first reference fails after the checkpoint is created, retry it with
`just performance calibrate study.toml --checkpoint scratch/study --resume --session reference-1`.

```sh
just performance calibrate study.toml --checkpoint scratch/study --report
```

The report reads the original checkpoint and writes JSON to stdout. A pair
detects a slowdown when the comparison-to-baseline median ratio reaches
`1 + decision-threshold`. A family records a false alarm if **any** same-binary
case triggers, and a detection if **every** slowed case triggers in that session.
The denominator counts independent sessions. The two-sided Wilson interval for
each rate uses the declared confidence. Stability is the absolute relative change
between the medians of the first and last halves of post-warm-up per-iteration
times. The report gives the worst arm drift and total measured command time per
pair, and identifies the raw session file.

A protocol meets the family targets only after all planned sessions complete,
all arms meet the drift limit, the false-alarm upper bound meets the maximum,
and the detection lower bound meets the minimum. An inconclusive result leaves
the consumer with its existing protocol and release inventory.

A pre-publication rehearsal may use an exact Git supplier pin. The command
checks its declaration, uv lock and installed provenance and records its commit.
Before canonical acquisition, adopt the published version containing that commit
and run `just release-dependencies`. Use `--release-intent` for the release run.
