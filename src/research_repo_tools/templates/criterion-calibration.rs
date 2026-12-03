//! Apply RRT's measurement settings immediately before registering a Criterion case.

use criterion::{BenchmarkGroup, measurement::Measurement};
use serde::Serialize;
use std::{env, error::Error, fs::File, str::FromStr, time::Duration};

#[derive(Serialize)]
struct EffectiveSettings<'a> {
    case: &'a str,
    warmup_ns: u128,
    measurement_ns: u128,
    sample_size: usize,
    resamples: usize,
    confidence: f64,
}

fn option<T: FromStr>(options: &[String], name: &str) -> Result<T, Box<dyn Error>>
where
    T::Err: Error + 'static,
{
    let value = options
        .windows(2)
        .find(|pair| pair[0] == name)
        .ok_or_else(|| format!("missing calibration option {name}"))?;
    Ok(value[1].parse()?)
}

/// Override the group's ordinary settings and record them for the exact selected ID.
/// Without RRT_CALIBRATION_SETTINGS, discovery, test and benchmark calls are no-ops here.
pub fn apply<M: Measurement>(
    group: &mut BenchmarkGroup<'_, M>,
    full_id: &str,
) -> Result<(), Box<dyn Error>> {
    let Some(path) = env::var_os("RRT_CALIBRATION_SETTINGS") else {
        return Ok(());
    };
    let mut args = env::args().skip(1);
    let options: Vec<_> = args.by_ref().take_while(|arg| arg != "--").collect();
    let selected = args.next().ok_or("missing exact calibration case")?;
    if args.next().is_some() || !options.iter().any(|arg| arg == "--exact") {
        return Err("calibration requires --exact -- <case>".into());
    }
    if selected != full_id {
        return Ok(());
    }

    let warmup = Duration::try_from_secs_f64(option(&options, "--warm-up-time")?)?;
    let measurement = Duration::try_from_secs_f64(option(&options, "--measurement-time")?)?;
    let sample_size = option(&options, "--sample-size")?;
    let resamples = option(&options, "--nresamples")?;
    let confidence = option(&options, "--confidence-level")?;
    group
        .warm_up_time(warmup)
        .measurement_time(measurement)
        .sample_size(sample_size)
        .nresamples(resamples)
        .confidence_level(confidence);
    serde_json::to_writer(
        File::create_new(path)?,
        &EffectiveSettings {
            case: full_id,
            warmup_ns: warmup.as_nanos(),
            measurement_ns: measurement.as_nanos(),
            sample_size,
            resamples,
            confidence,
        },
    )?;
    Ok(())
}
