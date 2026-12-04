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
qualification = "family"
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

## Register native Criterion cases

Export the adapter from the installed RRT package. The example places the
module under `benches/support` so Cargo will discover only the bench targets.

```sh
just templates criterion-calibration.rs --output benches/support/calibration.rs
```

The adapter uses Criterion 0.8, Serde 1 with the `derive` feature, and
`serde_json` 1. Declare them as dev-dependencies for the benchmark target.
Apply the adapter after ordinary group settings and immediately before each
case registration. The private module exposes a concrete `CalibrationError` that
identifies the failing option or settings-file path. Pass the full ID that Criterion prints with `--list`.

```rust
#[path = "support/calibration.rs"]
mod calibration;

fn bench_solve(c: &mut criterion::Criterion) {
    let mut group = c.benchmark_group("solve");
    group.sample_size(150);
    calibration::apply(&mut group, "solve/dense").expect("apply calibration settings");
    group.bench_function("dense", |b| b.iter(solve_dense));
}
```

When RRT sets `RRT_CALIBRATION_SETTINGS`, the adapter applies the measurement
options to the final group for the exact selected case. It writes that case ID,
both durations in whole nanoseconds, sample count, resamples and confidence to
the specified file. RRT verifies the record and raw Criterion output during
acquisition and replay. Ordinary discovery, test mode and measurements keep the
harness's own settings. Keep the exported module, benchmark source and lockfile
in the study's declared inputs.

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
tolerance for every case in a family in every reference session. All of its
reference arms must also meet the stability limit. With `qualification = "family"`,
trial sessions run only the families that passed. Their pairs retain their
relative positions and arm order from the full seeded schedule. With
`qualification = "study"` (the default), every family must pass before trials
can begin. Both modes retain every reference and use the original plan and
supplier when resuming. An interruption retries the incomplete session.
Accepted sessions retain ordered arguments, timestamps, binary and input hashes,
toolchain and host identity, wall times, and original Criterion JSON.

If the first reference fails after the checkpoint is created, retry it with
`just performance calibrate study.toml --checkpoint scratch/study --resume --session reference-1`.

```sh
just performance calibrate study.toml --checkpoint scratch/study --report
```

The report reads the original checkpoint and writes JSON to stdout.
`reference_verified` means every family passed. Each entry in `families`
reports its reference verdict, trial eligibility and failed checks with the
case, session, observed slowdown and worst arm drift. Before the last reference
completes, all families are ineligible. A family excluded from trials has an
inconclusive decision and zero sessions in each rate denominator. A pair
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
