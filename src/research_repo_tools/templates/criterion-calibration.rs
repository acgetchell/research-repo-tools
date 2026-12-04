//! Apply RRT's measurement settings immediately before registering a Criterion case.

use criterion::{BenchmarkGroup, measurement::Measurement};
use serde::Serialize;
use std::{env, fmt, fs::File, io, path::PathBuf, str::FromStr, time::Duration};

#[derive(Serialize)]
struct EffectiveSettings<'a> {
    case: &'a str,
    warmup_ns: u128,
    measurement_ns: u128,
    sample_size: usize,
    resamples: usize,
    confidence: f64,
}

#[derive(Debug)]
pub(crate) enum CalibrationError {
    Settings(String),
    Create(PathBuf, io::Error),
    Record(PathBuf, serde_json::Error),
}

impl fmt::Display for CalibrationError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Settings(message) => f.write_str(message),
            Self::Create(path, error) => write!(f, "creating {}: {error}", path.display()),
            Self::Record(path, error) => {
                write!(f, "recording settings in {}: {error}", path.display())
            }
        }
    }
}

impl std::error::Error for CalibrationError {}

fn option<T: FromStr>(options: &[String], name: &str) -> Result<T, CalibrationError>
where
    T::Err: fmt::Display,
{
    let value = options
        .windows(2)
        .find(|pair| pair[0] == name)
        .ok_or_else(|| CalibrationError::Settings(format!("missing calibration option {name}")))?;
    value[1]
        .parse()
        .map_err(|error| CalibrationError::Settings(format!("{name}={}: {error}", value[1])))
}

fn duration(options: &[String], name: &str) -> Result<Duration, CalibrationError> {
    let value = Duration::try_from_secs_f64(option(options, name)?)
        .map_err(|error| CalibrationError::Settings(format!("{name}: {error}")))?;
    if value.is_zero() {
        return Err(CalibrationError::Settings(format!(
            "{name} must be at least one nanosecond"
        )));
    }
    Ok(value)
}

/// Override and record settings for the exact selected case.
/// Without `RRT_CALIBRATION_SETTINGS`, calls leave the group untouched.
///
/// # Errors
///
/// Returns an error for invalid calibration arguments or a settings file that cannot be created or written.
pub(crate) fn apply<M: Measurement>(
    group: &mut BenchmarkGroup<'_, M>,
    full_id: &str,
) -> Result<(), CalibrationError> {
    let Some(path) = env::var_os("RRT_CALIBRATION_SETTINGS") else {
        return Ok(());
    };
    let mut args = env::args().skip(1);
    let options: Vec<_> = args.by_ref().take_while(|arg| arg != "--").collect();
    let selected = args
        .next()
        .ok_or_else(|| CalibrationError::Settings("missing exact calibration case".into()))?;
    if args.next().is_some() || !options.iter().any(|arg| arg == "--exact") {
        return Err(CalibrationError::Settings(
            "calibration requires --exact -- <case>".into(),
        ));
    }
    if selected != full_id {
        return Ok(());
    }

    let warmup = duration(&options, "--warm-up-time")?;
    let measurement = duration(&options, "--measurement-time")?;
    let sample_size = option(&options, "--sample-size")?;
    let resamples = option(&options, "--nresamples")?;
    let confidence = option(&options, "--confidence-level")?;
    if sample_size < 10 || resamples == 0 || !(confidence > 0.0 && confidence < 1.0) {
        return Err(CalibrationError::Settings(format!(
            "expected --sample-size >= 10, --nresamples > 0 and 0 < --confidence-level < 1, got {sample_size}, {resamples}, {confidence}"
        )));
    }
    group
        .warm_up_time(warmup)
        .measurement_time(measurement)
        .sample_size(sample_size)
        .nresamples(resamples)
        .confidence_level(confidence);
    let path = PathBuf::from(path);
    let file =
        File::create_new(&path).map_err(|error| CalibrationError::Create(path.clone(), error))?;
    serde_json::to_writer(
        file,
        &EffectiveSettings {
            case: full_id,
            warmup_ns: warmup.as_nanos(),
            measurement_ns: measurement.as_nanos(),
            sample_size,
            resamples,
            confidence,
        },
    )
    .map_err(|error| CalibrationError::Record(path, error))
}
