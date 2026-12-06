//! Independent known-answer check and measured case for the second Cargo target.

#[path = "support/calibration.rs"]
mod calibration;

use criterion::Criterion;
use std::{env, hint::black_box, path::Path};

fn square() -> u64 {
    let input = black_box(7_u64);
    let value = input.pow(2);
    if option_env!("FIXTURE_ARM") == Some("slow") {
        black_box(black_box(input).pow(2));
    }
    value
}

fn main() {
    let case = "square/seven";
    if env::args().nth(1).as_deref() == Some("--answer") {
        assert_eq!(env::args().nth(2).as_deref(), Some(case));
        assert_eq!(env::var("FIXTURE_ORACLE").as_deref(), Ok("1"));
        assert_eq!(square(), 49);
        let divergent = option_env!("FIXTURE_ARM") == Some("slow") && Path::new("mismatch").exists();
        println!("RESULT {case} {}", square() + u64::from(divergent));
        return;
    }
    let mut criterion = Criterion::default().configure_from_args();
    let mut group = criterion.benchmark_group("square");
    calibration::apply(&mut group, case).unwrap();
    group.bench_function("seven", |b| b.iter(square));
}
