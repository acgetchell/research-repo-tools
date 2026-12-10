//! Control harness for the installed calibration adapter.

#[path = "support/calibration.rs"]
mod calibration; // Exported by the installed RRT command before the build.

use criterion::Criterion;
use std::{env, error::Error, ffi::OsStr, hint::black_box, io, time::Duration};

const fn answer() -> u64 {
    black_box(6) * black_box(7)
}

fn register(criterion: &mut Criterion) -> Result<(), calibration::CalibrationError> {
    let mut group = criterion.benchmark_group("solver");
    group
        .warm_up_time(Duration::from_millis(5))
        .measurement_time(Duration::from_millis(10))
        .sample_size(12)
        .nresamples(1000)
        .confidence_level(0.9);
    for name in ["a", "another"] {
        if let Err(error) = calibration::apply(&mut group, &format!("solver/{name}")) {
            if env::var_os("FIXTURE_RECOVER_COLLISION").is_none() {
                return Err(error);
            }
            let cause = error
                .source()
                .and_then(|source| source.downcast_ref::<io::Error>());
            assert_eq!(
                cause.map(io::Error::kind),
                Some(io::ErrorKind::AlreadyExists)
            );
            eprintln!("Recovered existing settings for solver/{name}");
        }
        group.bench_function(name, |b| b.iter(answer));
    }
    Ok(())
}

fn main() -> Result<(), calibration::CalibrationError> {
    let mode = env::args_os().nth(1);
    if mode.as_deref() == Some(OsStr::new("--apply-only")) {
        // Exercise the exported adapter before Criterion parses process arguments.
        return calibration::apply(
            &mut Criterion::default().benchmark_group("solver"),
            "solver/a",
        )
        .inspect_err(|error| {
            if let Some(cause) = error.source() {
                eprintln!("Calibration cause: {cause}");
            }
        });
    }
    if mode.as_deref() == Some(OsStr::new("--answer")) {
        let case = env::args().nth(2).expect("exact case");
        assert!(matches!(case.as_str(), "solver/a" | "solver/another"));
        assert_eq!(answer(), 42);
        if env::var_os("FIXTURE_ORACLE").is_some() {
            println!("RESULT {case} {}", answer());
        } else {
            println!("{}", answer());
        }
        return Ok(());
    }
    register(&mut Criterion::default().configure_from_args())
}
