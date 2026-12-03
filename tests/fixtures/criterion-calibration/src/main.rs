mod calibration; // Exported by the installed RRT command before the build.

use criterion::Criterion;
use std::{env, hint::black_box, time::Duration};

fn answer() -> u64 {
    black_box(6) * black_box(7)
}

fn main() {
    if env::args().nth(1).as_deref() == Some("--answer") {
        println!("{}", answer());
        return;
    }
    let mut criterion = Criterion::default().configure_from_args();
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
