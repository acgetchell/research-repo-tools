"""Supply controlled calibration samples and inject process faults for CLI tests."""

import json
import os
import subprocess
import sys
from itertools import batched
from pathlib import Path


def record_sample(arm: str, args: list[str]) -> None:
    assert args[:2] == ["--bench", "--noplot"] and args[-3:-1] == ["--exact", "--"]
    case = args[-1]
    options = dict(batched(args[2:-3], 2, strict=True))
    count = int(options["--sample-size"])
    window = float(options["--measurement-time"])
    warmup = float(options["--warm-up-time"])
    confidence = float(options["--confidence-level"])
    assert warmup > 0 and options["--nresamples"] == "1000"
    with Path("calls").open("a", encoding="utf-8", newline="\n") as log:
        print(case, arm, window, file=log)
    if Path("next-input").is_file():
        Path("next-input").replace("workload.dat")
    if Path("interrupt").exists():
        sys.exit(5)
    if not Path("missing-settings").exists():
        # Model a group-level measurement override applied after CLI configuration.
        actual = 10 if Path("fixed-window").exists() else window
        settings = dict(
            case=case,
            measurement_ns=round(actual * 1e9),
            warmup_ns=round(warmup * 1e9),
            sample_size=count,
            resamples=1000,
            confidence=confidence,
        )
        Path(os.environ["RRT_CALIBRATION_SETTINGS"]).write_bytes(json.dumps(settings).encode())
    sample = json.loads(Path("samples.json").read_bytes())[case][arm]
    median = sample.pop("median")
    assert len(sample["iters"]) == count
    interval = dict(confidence_level=confidence, lower_bound=median, upper_bound=median)
    out = Path(os.environ["CRITERION_HOME"], "safe-storage", "new")
    out.mkdir(parents=True)
    (out / "benchmark.json").write_bytes(json.dumps({"full_id": case}).encode())
    (out / "sample.json").write_bytes(json.dumps(sample).encode())
    (out / "estimates.json").write_bytes(json.dumps({"median": dict(point_estimate=median, confidence_interval=interval)}).encode())


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["limit-file", executable, *args] if sys.platform != "win32":
            import resource
            import signal

            resource.setrlimit(resource.RLIMIT_FSIZE, (16, 16))
            signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
            os.execv(executable, [executable, *args])
        case ["check", case, command]:
            result = subprocess.check_output([*json.loads(command), "--answer", case])
            assert result.strip() == b"42"
            sys.stdout.buffer.write(result)
        case [arm, "--answer", _]:
            sys.stdout.buffer.write(Path(arm + ".answer").read_bytes())
        case [arm, *args]:
            record_sample(arm, args)
        case _:
            raise SystemExit("Expected a calibration workload")
