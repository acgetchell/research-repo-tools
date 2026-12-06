//! Control harness for the installed calibration adapter.

#[path = "support/calibration.rs"]
mod calibration; // Exported by the installed RRT command before the build.

use criterion::Criterion;
use std::{env, hint::black_box, time::Duration};

const fn answer() -> u64 {
    black_box(6) * black_box(7)
}

fn register(criterion: &mut Criterion) {
    let mut group = criterion.benchmark_group("solver");
    group
        .warm_up_time(Duration::from_millis(5))
        .measurement_time(Duration::from_millis(10))
        .sample_size(12)
        .nresamples(1000)
        .confidence_level(0.9);
    for name in ["a", "another"] {
        calibration::apply(&mut group, &format!("solver/{name}")).unwrap();
        group.bench_function(name, |b| b.iter(answer));
    }
}

fn main() {
    if env::args().nth(1).as_deref() == Some("--answer") {
        let case = env::args().nth(2).expect("exact case");
        assert!(matches!(case.as_str(), "solver/a" | "solver/another"));
        assert_eq!(answer(), 42);
        if env::var_os("FIXTURE_ORACLE").is_some() {
            println!("RESULT {case} {}", answer());
        } else {
            println!("{}", answer());
        }
        return;
    }
    register(&mut Criterion::default().configure_from_args());
}
