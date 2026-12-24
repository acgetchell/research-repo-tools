"""Run exported and prepared Criterion harnesses with reproducible samples."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Iterable
from pathlib import Path

RESULTS = Path("target/criterion")


def list_cases(names: Iterable[str], *, private: bool = False) -> None:
    if private:
        assert Path.cwd().name == os.environ["PHASE"]
        (Path(os.environ["CRITERION_HOME"]) / "private-list-output").write_bytes(b"discovery")
        sys.stdout.buffer.write(b"noise\r\n")
        sys.stderr.buffer.write("warning café\r\n".encode())
    for name in names:
        sys.stdout.buffer.write(f"{name}: benchmark".encode() + (b"\r\n" if private else b"\n"))


def sample_data(
    name: str, iterations: list[int], point: float, bounds: tuple[float, float] | None = None, *, mean_offset: float = 0, confidence_level: float = 0.95
) -> dict[str, dict[str, object]]:
    """Build fixed Criterion observations independently of the on-disk JSON formatting."""
    estimates = {}
    for stat, value in (("mean", point + mean_offset), ("median", point)):
        lower, upper = bounds or (value * 0.9, value * 1.1)
        interval = {"lower_bound": lower, "upper_bound": upper, "confidence_level": confidence_level}
        estimates[stat] = {"point_estimate": value, "confidence_interval": interval}
    return {
        "benchmark.json": {"full_id": name},
        "sample.json": {"iters": iterations, "times": [point * i for i in iterations]},
        "estimates.json": estimates,
    }


def sample_files(name: str, iterations: list[int], point: float, bounds: tuple[float, float], *, tukey: bool = True) -> dict[str, bytes]:
    data = sample_data(name, iterations, point, bounds)
    files = {filename: (json.dumps(value, ensure_ascii=False) + "\r\n").encode() for filename, value in data.items()}
    if tukey:
        files["tukey.json"] = b"[1, 2, 3, 4]\r\n"
    return files


def write_sample(directory: Path, files: dict[str, bytes], *, saved: str | None = None) -> None:
    target = directory / "new"
    target.mkdir(parents=True)
    for filename, data in files.items():
        (target / filename).write_bytes(data)
    if saved is not None:
        shutil.copytree(target, directory / saved)


def run_suite(suite: str, action: str, log: str) -> None:
    supported = json.loads(Path("apis.json").read_bytes())
    assert suite in supported, "unsupported API was compiled/invoked"
    revision = Path("revision").read_text(encoding="utf-8")
    with Path(log).open("ab") as output:
        output.write(f"{suite} {action} {revision}\n".encode())
    case = suite + "/case"
    options = supported[suite] if isinstance(supported, dict) else {}
    if action == "compile" and Path("bench.rs").exists():
        subprocess.run(["rustc", "--cfg", revision, "--emit=dep-info=inputs.d", "bench.rs"], check=True)
        dependencies = Path("inputs.d").read_text(encoding="utf-8")
        assert "revision" in dependencies
        assert ("README.md" in dependencies) == (revision == "old")
    elif action == "list":
        list_cases([case, *options.get("extra_cases", [])])
    elif action == "measure":
        point = options.get("estimate", 5)
        write_sample(RESULTS / suite, sample_files(case, [1, 1], point, (point - 1, point + 1)))


def run_prepared() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("saved", nargs="?")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--list-private", action="store_true")
    parser.add_argument("--path")
    parser.add_argument("--counts", type=json.loads)
    parser.add_argument("--cases", type=Path)
    parser.add_argument("--gate", action="store_true")
    parser.add_argument("--fail", action="store_true")
    parser.add_argument("--mkdir", type=Path)
    parser.add_argument("--overwrite", nargs=2, metavar=("FILE", "DATA"))
    args = parser.parse_args()
    if args.path is not None:
        assert os.environ["PATH"] == args.path
        if args.list:
            subprocess.run([Path(sys.executable).name, "-I", "-V"], check=True, timeout=30, stdout=subprocess.DEVNULL)
    phase = os.environ.get("PHASE", Path.cwd().name)
    counts = args.counts
    if args.cases:
        counts = json.loads(args.cases.read_bytes())
        expected = Path("bench-expected").read_bytes()
        assert Path("marker").read_bytes() == expected
        if args.gate and expected == b"baseline":
            assert Path("bench-baseline-only").read_bytes() == b"original"
    elif counts is None:
        counts = {"library / 2": 3}
        if phase == "baseline":
            counts["reference / 2"] = 3

    if args.list or args.list_private:
        list_cases(counts, private=args.list_private)
    elif args.gate:
        if not args.cases:
            assert phase in {"baseline", "current"}
            assert tomllib.loads(Path("rust-toolchain.toml").read_text(encoding="utf-8"))["toolchain"]["channel"] == "1.90.0"
            assert tomllib.loads(Path("Cargo.lock").read_text(encoding="utf-8"))["package"][0]["version"] == "2.0.0"
            assert float(Path("src/point.txt").read_bytes()) > 0
    else:
        point = 5 if args.cases else float(Path("src/point.txt").read_bytes())
        bounds = (4, 6) if args.cases else (point * 0.9, point * 1.1)
        for identity, count in counts.items():
            directory = RESULTS / identity.replace(" / ", "_")
            iterations = [1] * count if args.cases else list(range(1, count + 1))
            files = sample_files(identity, iterations, point, bounds, tukey=args.saved is not None)
            write_sample(directory, files, saved=args.saved)

    if args.fail:
        raise SystemExit(7)
    if args.mkdir:
        assert args.mkdir.resolve().is_relative_to(Path.cwd().parent)
        args.mkdir.mkdir(parents=True)
    if args.overwrite:
        path, data = args.overwrite
        target = Path(path).resolve(strict=True)
        assert target.is_relative_to(Path.cwd().parent) and target.is_file()
        target.write_bytes(data.encode())


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["compile"]:
            for name in ("fixture", "check"):
                subprocess.run(["rustc", "bench.rs", "--crate-name", name, "--out-dir", "bin"], check=True)
        case [suite, ("compile" | "gate" | "measure" | "list") as action, log, *_]:
            run_suite(suite, action, log)
        case _:
            run_prepared()
