# Calibrating Criterion protocols

Use `just performance calibrate` to test whether shorter Criterion windows can
detect a known slowdown for representative workloads. RRT can build the baseline
and result-preserving slowdown from a Cargo workspace. Choose the cases,
families, thresholds, rates, and session counts before collecting data.

## Declare the study

The example compares two timing protocols across two native bench targets.
Durations are seconds. Run from the consumer workspace with its selected Rust
toolchain on `PATH`. RRT honors the active rustup selection, including a
workspace toolchain file or a managed `toolchain run --tool cargo` environment.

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
inputs = ["benches/solve.rs", "benches/norm.rs", "benches/support/calibration.rs", "fixtures/system.bin"]
toolchain = ["rustc", "--version", "--verbose"]

[cargo]
profile = "bench"
timeout = 600

[cargo.targets.solve]
package = "solver"
bench = "solve"
features = ["dense"]

[cargo.targets.norm]
package = "solver"
bench = "norm"

[cargo.baseline.env]
SOLVER_POSITIVE_CONTROL = "0"

[cargo.slowdown.env]
SOLVER_POSITIVE_CONTROL = "1"

[native-control]
args = ["--check-result"]

[series]
reference-cooldown = 45
trial-cooldown = 30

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
target = "solve"

[[cases]]
id = "norm/vector"
family = "norm"
target = "norm"
```

RRT builds each target selected by a case with `cargo build --locked`, selects its
compiler artifact by workspace package, bench name and target kind, and records
the executable path and SHA-256 digest. Each fresh checkpoint gets a sibling
`<checkpoint>.cargo-*` directory with separate compiler storage for each arm.
Keep that directory for acquisition and resume. To replay a report, retain the
checkpoint and original plan, and use the exact recorded RRT supplier. For a
Git-pinned rehearsal, also retain the consumer's `pyproject.toml` and matching
`uv.lock` and install RRT from the recorded Git revision.

Both arms must use the workspace `Cargo.lock`. Remove `resolver.lockfile-path`
from Cargo configuration and its includes. Neither arm may set
`CARGO_RESOLVER_LOCKFILE_PATH` in its build environment.

The root manifest, lockfile and
`rust-toolchain.toml` (when present) are hashed automatically. Include member
manifests, scientific code, build scripts, Cargo configuration, the calibration
adapter and fixtures that identify the workload in `inputs`.

Set `cargo.target` to select a native target triple. Each target accepts
`features` and `default-features`. Each arm accepts additional `features` and
an `env` table for build-time inputs such as the slowdown switch or `RUSTFLAGS`.
Run native targets executable on the acquisition host.

Before measuring, RRT invokes each arm as `<benchmark> --check-result <case-id>`
for the example above. Implement this mode in the benchmark to run the exact
workload, check its result against an independent expected answer, and write
the answer to stdout. Both arms must exit successfully and return identical
nonempty bytes. For a harness that also prints Criterion diagnostics, a
tagged result line and an environment switch identify the answer.

```toml
[native-control]
args = ["--test", "--exact", "--"]
env = { SOLVER_CHECK_RESULT = "1" }
result-prefix = "RESULT {case} "
```

RRT substitutes the exact case ID in the prefix and requires exactly one
matching line per arm. The bytes following the prefix supply the proof. The
control runs outside the timed measurements. The two fixture targets show how
to share the measured operation with its native known-answer check.
[Product target](../tests/fixtures/criterion-calibration/benches/control.rs) ·
[Square target](../tests/fixtures/criterion-calibration/benches/square.rs)

Prebuilt studies can continue to specify `baseline` and `slowdown` argv arrays
on each case in place of the Cargo tables and `target`. Use absolute or
checkout-relative commands, including executable suffixes on Windows. For
workloads with a custom oracle, set the top-level `control` command in place
of `native-control`. RRT appends the case ID and a JSON array containing the
selected benchmark command. List wrapper sources in `inputs`. Keep subprocesses
in their inherited process group or Windows job so a timeout stops the entire
workload before retry.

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

Start a series with an unused checkpoint path in an existing directory.
If both example families qualify, their configured warm-up, measurement and
cooldown windows total about 2 hours 54 minutes. Allow additional time for
compilation, readiness checks and process overhead.

```sh
just performance calibrate study.toml --checkpoint study-checkpoint --series
```

If the fresh build stops before the checkpoint is created, repeat the fresh
command. Once the checkpoint exists, resume with the same plan and path.

```sh
just performance calibrate study.toml --checkpoint study-checkpoint --series --resume
```

Both invocations write the report to stdout. Each accepted session has its own
immutable record. The series stops after the last reference when no family is
admitted. For manual scheduling, select the next session explicitly, for example
`--session reference-1` for a fresh run or `--resume --session reference-2`.

Cooldowns apply before each new session except the first reference. To require
a quiet host, declare readiness probes appropriate to the measurement machine.
On a macOS laptop, merge these settings into the existing series declaration
to require AC power and two consecutive final CPU samples at or above 80% idle.

```toml
[series]
consecutive = 2
interval = 15
timeout = 600

[[series.readiness]]
command = ["pmset", "-g", "batt"]
matches = "AC Power"

[[series.readiness]]
command = ["top", "-l", "2", "-s", "1", "-n", "0"]
matches = '(?m)^CPU usage:[^\n]* (?:[89][0-9](?:\.[0-9]+)?|100(?:\.0+)?)% idle[^\n]*$(?![\s\S]*^CPU usage:)'
```

RRT runs each command directly and searches its UTF-8 stdout with the declared
regular expression. A missed condition restarts the consecutive count. A failed
command or readiness deadline interrupts the pending session. The checkpoint
retains the passing readings. Explicit sessions and series enforce the same
policy. With no readiness probes, the operator owns host readiness.

The predeclared seed determines pair and arm order. The longer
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
During acquisition and replay, each arm's recorded median must agree with the
median of its raw per-iteration times. Each observation contributes one value,
computed as elapsed time divided by its iteration count. For even sample sizes,
calibration accepts Criterion's binary64 interpolation or the correctly rounded
midpoint of the two central observations. Paired ratios use the correctly rounded
midpoint for both arms.

If the first reference fails after the checkpoint is created, retry it with
`just performance calibrate study.toml --checkpoint study-checkpoint --resume --session reference-1`.

```sh
just performance calibrate study.toml --checkpoint study-checkpoint --report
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
Each session contributes one outcome per family. The two-sided
[Wilson score interval](https://doi.org/10.2307/2276774)
for each rate uses the declared confidence and assumes independent session
outcomes. Confidence applies separately to each rate. Selecting among several
protocols or families gives no simultaneous coverage guarantee at that level.
Shared machine conditions can correlate successive sessions even
after cooldown. Stability is the absolute relative change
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
and run `just release-dependencies`. The calibration CLI uses the same
`--checkpoint` and `--series` options for the published supplier.
