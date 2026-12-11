//! Apply RRT's measurement settings immediately before registering a Criterion case.

use criterion::{BenchmarkGroup, measurement::Measurement};
use serde::Serialize;
use std::{env, error::Error, fmt, fs, io, path::PathBuf, str::FromStr, time::Duration};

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
    Record(PathBuf, serde_json::Error, Option<io::Error>),
}

impl fmt::Display for CalibrationError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Settings(message) => f.write_str(message),
            Self::Create(path, error) => write!(f, "creating {}: {error}", path.display()),
            Self::Record(path, error, cleanup) => {
                write!(f, "recording settings in {}: {error}", path.display())?;
                if let Some(cleanup) = cleanup {
                    write!(f, " (removing incomplete file: {cleanup})")?;
                }
                Ok(())
            }
        }
    }
}

impl Error for CalibrationError {
    fn source(&self) -> Option<&(dyn Error + 'static)> {
        match self {
            Self::Settings(_) => None,
            Self::Create(_, error) => Some(error),
            Self::Record(_, error, _) => Some(error),
        }
    }
}

fn option<T: FromStr>(options: &[String], name: &str) -> Result<T, CalibrationError>
where
    T::Err: fmt::Display,
{
    let pair = options
        .windows(2)
        .find(|pair| pair[0] == name)
        .ok_or_else(|| CalibrationError::Settings(format!("missing calibration option {name}")))?;
    let value = &pair[1];
    value
        .parse()
        .map_err(|error| CalibrationError::Settings(format!("{name}={value}: {error}")))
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

/// Call once immediately before registering each case, passing its full Criterion ID.
/// When `RRT_CALIBRATION_SETTINGS` is unset or another case is selected, the group
/// keeps its current settings. The selected case records its settings at the given
/// path, which must be new, then applies them to the group.
///
/// # Errors
///
/// Returns an error for invalid calibration arguments or a settings file that cannot be
/// created or written. On error, the group keeps its current settings. An existing file
/// is preserved. A write failure removes the incomplete file or reports a cleanup error.
pub(crate) fn apply<M: Measurement>(
    group: &mut BenchmarkGroup<'_, M>,
    full_id: &str,
) -> Result<(), CalibrationError> {
    let Some(path) = env::var_os("RRT_CALIBRATION_SETTINGS") else {
        return Ok(());
    };
    let args = env::args_os()
        .skip(1)
        .map(|arg| {
            arg.into_string().map_err(|_| {
                CalibrationError::Settings("calibration arguments must be valid Unicode".into())
            })
        })
        .collect::<Result<Vec<_>, _>>()?;
    let mut parts = args.splitn(2, |arg| arg == "--");
    let (options, selected) = match (parts.next(), parts.next()) {
        (Some(options), Some([selected])) if options.iter().any(|arg| arg == "--exact") => {
            (options, selected)
        }
        _ => {
            return Err(CalibrationError::Settings(
                "calibration requires --exact -- <case>".into(),
            ));
        }
    };
    if selected != full_id {
        return Ok(());
    }

    let warmup = duration(options, "--warm-up-time")?;
    let measurement = duration(options, "--measurement-time")?;
    let sample_size = option(options, "--sample-size")?;
    let resamples = option(options, "--nresamples")?;
    let confidence = option(options, "--confidence-level")?;
    if sample_size < 10 || resamples == 0 || !(confidence > 0.0 && confidence < 1.0) {
        return Err(CalibrationError::Settings(format!(
            "expected --sample-size >= 10, --nresamples > 0 and 0 < --confidence-level < 1, got {sample_size}, {resamples}, {confidence}"
        )));
    }
    let path = PathBuf::from(path);
    let file = fs::File::create_new(&path)
        .map_err(|error| CalibrationError::Create(path.clone(), error))?;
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
    .map_err(|error| {
        let cleanup = fs::remove_file(&path).err();
        CalibrationError::Record(path, error, cleanup)
    })?;
    group
        .warm_up_time(warmup)
        .measurement_time(measurement)
        .sample_size(sample_size)
        .nresamples(resamples)
        .confidence_level(confidence);
    Ok(())
}
