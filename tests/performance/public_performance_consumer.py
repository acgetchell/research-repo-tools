"""Public-only consumer checks, also run from isolated installed distributions."""

import importlib
import io
import json
import math
import os
import random
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import zipfile
from contextlib import ExitStack
from dataclasses import replace
from email.message import Message
from pathlib import Path
from typing import Any, cast

import pytest

from research_repo_tools.archives import ArchiveLimits, download_asset, extract_archive
from research_repo_tools.criterion import (
    COMPARISON_SCHEMA,
    ConfidenceInterval,
    Estimate,
    Sample,
    collect_sample,
    compare_samples,
    parse_comparison,
    parse_estimate,
    parse_sample,
    render_comparison,
    serialize_comparison,
    serialize_sample,
)
from research_repo_tools.evidence import (
    Evidence,
    Provenance,
    compare_provenance,
    deterministic_json,
    fingerprint_files,
    load_evidence,
    parse_evidence,
    publish_evidence,
    serialize_evidence,
    sha256,
    verify_sha256,
)
from research_repo_tools.measurement import MeasurementConfig, measure_checkout
from research_repo_tools.publication import plan_outputs
from tests.doubles import Recorder, attribute, expected_call, raises, returns, scripted, substitute
from tests.fixtures.archives import zip_asset


class TestPerformanceConsumer:
    def test_confidence_interval_is_complete_and_survives_sample_restoration(self, subtests):
        interval = ConfidenceInterval(11, 12, 0.95)
        estimate = Estimate(10, interval)
        assert (estimate.lower, estimate.upper, estimate.confidence_level) == (11, 12, 0.95)
        sample = Sample((("case", estimate),))
        payload = serialize_sample(sample)
        assert parse_sample(payload) == sample
        row = json.loads(payload)["estimates"][0]
        assert row == {"benchmark": "case", "point": 10.0, "lower": 11.0, "upper": 12.0, "confidence_level": 0.95}
        assert replace(estimate, interval=None).lower is None
        for fields in ({"lower": 13}, {"upper": 0}, {"confidence_level": 1}, {"lower": float("nan")}, {"upper": True}):
            with subtests.test(fields=fields), pytest.raises(ValueError):
                replace(interval, **fields)
        with pytest.raises(TypeError, match="ConfidenceInterval"):
            replace(estimate, interval=(11, 12))
        for lower, upper, level in ((11, None, 0.95), (None, 12, None), (None, None, 0.95), (13, 12, None)):
            document = json.loads(payload)
            document["estimates"][0].update(lower=lower, upper=upper, confidence_level=level)
            with subtests.test(lower=lower, upper=upper, level=level), pytest.raises(ValueError):
                parse_sample(deterministic_json(document))

    def test_failed_download_closes_error_response_and_can_retry(self):
        url = "https://example.invalid/asset.zip"
        payload = b"verified asset\r\n"

        class Response(io.BytesIO):
            def geturl(self):
                return url

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "asset.zip"
            target.write_bytes(b"previous asset\r\n")
            body = io.BytesIO(b"service unavailable")
            error = urllib.error.HTTPError(url, 503, "unavailable", Message(), body)
            response = Response(payload)
            with substitute("urllib.request.OpenerDirector.open", Recorder(scripted([error, response]))) as transport:
                with pytest.raises(urllib.error.HTTPError) as caught:
                    download_asset(url, target, expected_sha256=sha256(payload))
                assert caught.value is error
                assert body.closed
                assert target.read_bytes() == b"previous asset\r\n"
                assert len(transport.calls) == 1
                download_asset(url, target, expected_sha256=sha256(payload))
                assert len(transport.calls) == 2
            assert response.closed
            assert target.read_bytes() == payload
            assert list(target.parent.iterdir()) == [target]

    def test_download_preserves_http_and_cleanup_failures(self):
        with tempfile.TemporaryDirectory() as directory, io.BytesIO(b"unavailable") as body:
            target = Path(directory) / "asset.zip"
            target.write_bytes(b"previous asset\r\n")
            error = urllib.error.HTTPError("https://example.invalid/asset.zip", 503, "unavailable", Message(), body)
            cleanup = OSError("response close failed")
            with (
                substitute("urllib.request.OpenerDirector.open", raises(error)),
                attribute(error, "close", Recorder(raises(cleanup))) as close,
                pytest.raises(ExceptionGroup, match="HTTP request and response cleanup failed") as caught,
            ):
                download_asset(error.url, target, expected_sha256="0" * 64)
            assert caught.value.exceptions == (error, cleanup)
            assert close.calls == [expected_call()]
            assert target.read_bytes() == b"previous asset\r\n"
            assert list(target.parent.iterdir()) == [target]

    def test_descriptive_comparisons_are_invariant_under_exact_unit_scaling(self, subtests) -> None:
        # Hand-derived times: 100 -> 80 is a 20% reduction and a 1.25 ratio;
        # reversing them is a 25% increase and a 0.8 ratio. Powers of two
        # preserve these inputs exactly, including subnormal timing values.
        for exponent in (-1070, -500, 0, 500, 1000):
            for baseline, current, ratio, reduction in ((100, 80, 1.25, 20.0), (80, 100, 0.8, -25.0), (100, 100, 1.0, 0.0)):
                with subtests.test(exponent=exponent, baseline=baseline, current=current):
                    samples = [Sample((("case", Estimate(math.ldexp(point, exponent))),)) for point in (baseline, current)]
                    comparison = compare_samples(*samples)
                    (row,) = comparison.comparisons
                    assert (row.speedup, row.percent_reduction) == (ratio, reduction)
                    assert parse_comparison(serialize_comparison(comparison)) == comparison

    def test_comparison_and_retained_rendering(self) -> None:
        # Reduced Criterion median shapes used by MCMC and la-stack:
        # complete intervals, optional standard error, plus incomplete coverage.
        baseline = parse_estimate(b'{"median":{"point_estimate":100,"confidence_interval":{"lower_bound":90,"upper_bound":110,"confidence_level":0.95}}}')
        current = parse_estimate(b'{"median":{"point_estimate":80,"standard_error":2}}')
        result = compare_samples(Sample((("gone", Estimate(1)), ("step/2", baseline))), Sample((("step/2", current), ("added", Estimate(3)))))
        (row,) = result.comparisons
        assert (row.speedup, row.percent_reduction) == (1.25, 20.0)
        assert result.missing_baseline == ("added",)
        assert result.missing_current == ("gone",)
        encoded = serialize_comparison(result)
        assert parse_comparison(encoded) == result
        assert serialize_comparison(parse_comparison(encoded)) == encoded
        rendered = render_comparison(parse_comparison(encoded))
        assert "| step/2 | common |" in rendered
        assert "| 1.25 | 20 |" in rendered
        assert "| added | added |" in rendered
        assert "| gone | missing |" in rendered

    def test_report_preserves_distinct_timing_bounds(self) -> None:
        low = math.nextafter(1.0, 0.0)
        high = math.nextafter(1.0, 2.0)
        sample = Sample((("case", Estimate(1.0, ConfidenceInterval(low, high, 0.95))),))
        table = render_comparison(compare_samples(sample, sample))
        assert "1.0 ns [0.9999999999999999, 1.0000000000000002] (0.95 confidence)" in table

    def test_exact_byte_envelope_and_promotion(self) -> None:
        # Consumer schemas remain opaque, including legacy CSV and CRLF.
        payload = b"benchmark,point_ns\r\nstep,100\r\n"
        source = Provenance("a" * 40, "b" * 64, "c" * 64, (("os", "Linux"), ("scope", "release-signal")))
        artifact = Evidence(payload, "consumer/retained-csv/v1", (("current", source),))
        data, sidecar = serialize_evidence(artifact)
        assert data == payload
        assert json.loads(sidecar)["payload_sha256"] == sha256(payload)
        assert parse_evidence(data, sidecar) == artifact
        # A readable, noncanonical manifest must survive promotion byte for byte.
        retained_sidecar = json.dumps(json.loads(sidecar), indent=4).replace("\n", "\r\n").encode()
        retained = parse_evidence(payload, retained_sidecar)
        assert serialize_evidence(retained) == (payload, retained_sidecar)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data_path, manifest_path = root / "archive.csv", root / "archive.json"
            report = root / "PERFORMANCE.md"
            publish_evidence(retained, data_path, manifest_path, reports={report: b"retained report\n"}, immutable=(data_path, manifest_path))
            assert load_evidence(data_path, manifest_path) == retained
            assert manifest_path.read_bytes() == retained_sidecar
            original = manifest_path.stat()
            publish_evidence(retained, data_path, manifest_path, immutable=(data_path, manifest_path))
            assert os.path.samestat(original, manifest_path.stat())
            with pytest.raises(ValueError, match="immutable"):
                publish_evidence(
                    Evidence(b"changed", retained.payload_schema, retained.sources), data_path, manifest_path, immutable=iter((data_path, manifest_path))
                )
            assert data_path.read_bytes() == payload
            assert report.read_bytes() == b"retained report\n"

    @pytest.mark.parametrize("mutable_report", [False, True])
    def test_competing_immutable_manifest_preserves_the_winner_and_rolls_back_companions(self, tmp_path, mutable_report):
        data, manifest, report = tmp_path / "new/data", tmp_path / "manifest", tmp_path / "report"
        retained = Evidence(b"payload", "consumer/v1", (("current", Provenance("a" * 40)),))
        if mutable_report:
            report.write_bytes(b"original")

        def competing_writer():
            manifest.write_bytes(b"other writer")

        with pytest.raises(FileExistsError):
            publish_evidence(
                retained,
                data,
                manifest,
                reports={report: b"updated"},
                immutable=(data, manifest) if mutable_report else (data, manifest, report),
                verify=competing_writer,
            )
        assert manifest.read_bytes() == b"other writer"
        assert set(tmp_path.iterdir()) == ({manifest, report} if mutable_report else {manifest})
        if mutable_report:
            assert report.read_bytes() == b"original"

    @pytest.mark.parametrize("mutable_report", [False, True])
    def test_interrupted_cleanup_rolls_back_the_entire_immutable_pair(self, tmp_path, mutable_report):
        data, manifest, report = tmp_path / "data", tmp_path / "manifest", tmp_path / "report"
        retained = Evidence(b"payload", "consumer/v1", (("current", Provenance("a" * 40)),))
        if mutable_report:
            report.write_bytes(b"original")
        unlink = Path.unlink

        def interrupt(path, *, missing_ok=False):
            unlink(path, missing_ok=missing_ok)
            if path.parent == tmp_path and path.suffix == ".tmp" and data.exists() and manifest.exists():
                raise KeyboardInterrupt("interrupted after both files were published")

        with attribute(Path, "unlink", interrupt), pytest.raises(KeyboardInterrupt, match="after both files"):
            publish_evidence(retained, data, manifest, reports={report: b"updated"} if mutable_report else None, immutable=(data, manifest))
        assert set(tmp_path.iterdir()) == ({report} if mutable_report else set())
        if mutable_report:
            assert report.read_bytes() == b"original"

    @pytest.mark.parametrize("competing_writer", [False, True])
    def test_interrupt_at_staging_exit_rolls_back_only_owned_evidence(self, tmp_path, competing_writer):
        data, manifest, report = tmp_path / "data", tmp_path / "manifest", tmp_path / "report"
        retained = Evidence(b"payload", "consumer/v1", (("current", Provenance("a" * 40)),))
        report.write_bytes(b"original")
        finish = ExitStack.__exit__

        def interrupt(stack, *exc):
            result = finish(stack, *exc)
            if report.read_bytes() == b"updated" and data.exists() and manifest.exists():
                if competing_writer:
                    other = tmp_path / "other"
                    other.write_bytes(b"other writer")
                    other.replace(manifest)
                raise KeyboardInterrupt("leaving staging")
            return result

        with attribute(ExitStack, "__exit__", interrupt), pytest.raises(KeyboardInterrupt, match="leaving staging"):
            publish_evidence(retained, data, manifest, reports={report: b"updated"}, immutable=(data, manifest))
        assert report.read_bytes() == b"original"
        assert set(tmp_path.iterdir()) == ({manifest, report} if competing_writer else {report})
        if competing_writer:
            assert manifest.read_bytes() == b"other writer"

    def test_interrupt_after_report_backup_removal_preserves_the_complete_publication(self, tmp_path):
        data, manifest, report = tmp_path / "data", tmp_path / "manifest", tmp_path / "report"
        retained = Evidence(b"payload", "consumer/v1", (("current", Provenance("a" * 40)),))
        report.write_bytes(b"original")
        unlink = Path.unlink

        def interrupt(path, *, missing_ok=False):
            unlink(path, missing_ok=missing_ok)
            if path.parent == tmp_path and path.suffix == ".bak":
                raise KeyboardInterrupt("report backup removed")

        with attribute(Path, "unlink", interrupt), pytest.raises(KeyboardInterrupt, match="report backup removed"):
            publish_evidence(retained, data, manifest, reports={report: b"updated"}, immutable=(data, manifest))
        assert set(tmp_path.iterdir()) == {data, manifest, report}
        assert load_evidence(data, manifest) == retained
        assert report.read_bytes() == b"updated"

    def test_provenance_is_explicit_and_missing_is_not_compatible(self) -> None:
        baseline = Provenance("a" * 40, harness_sha256="b" * 64, context=(("cpu", "test CPU"),))
        current = Provenance("c" * 40, harness_sha256="b" * 64, context=(("cpu", "test CPU"),))
        assert compare_provenance(baseline, current, fields=("harness_sha256", "context.cpu")).compatible
        assert not compare_provenance(baseline, current, fields=("revision",)).compatible
        missing = compare_provenance(baseline, current, fields=("context.rustc", "source_sha256"))
        assert tuple(row.field for row in missing.differences) == ("context.rustc", "source_sha256")
        assert not missing.compatible
        selected = compare_provenance(baseline, current, fields=iter(["revision", "context.cpu"]))
        assert selected.fields == ("context.cpu", "revision")
        assert tuple(difference.field for difference in selected.differences) == ("revision",)
        with pytest.raises(ValueError, match="key/value pairs"):
            Provenance("a" * 40, context=cast(tuple[tuple[str, str], ...], ("ab",)))

    def test_publication_aliases_cannot_replace_immutable_evidence(self, subtests) -> None:
        artifact = Evidence(b"retained\r\n\xff", "consumer/v1", (("current", Provenance("a" * 40)),))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            payload, manifest = root / "data", root / "manifest"
            publish_evidence(artifact, payload, manifest)
            before = {path: path.read_bytes() for path in root.iterdir()}
            for sidecar, reports in ((root / "DATA", {}), (manifest, {root / "DATA": b"report"})):
                with subtests.test(sidecar=sidecar, reports=reports), pytest.raises(ValueError, match="duplicate"):
                    publish_evidence(artifact, payload, sidecar, reports=reports, immutable=(payload,))
                assert {path: path.read_bytes() for path in root.iterdir()} == before
            # The protection itself can name a case alias, including on hosts
            # where that spelling would otherwise refer to a missing file.
            publish_evidence(artifact, payload, manifest, immutable=(root / "DATA",))
            with pytest.raises(ValueError, match="immutable"):
                publish_evidence(Evidence(b"changed", artifact.payload_schema, artifact.sources), payload, manifest, immutable=(root / "DATA",))
            assert {path: path.read_bytes() for path in root.iterdir()} == before

    def test_mutable_envelope_buffers_are_rejected(self, tmp_path) -> None:
        artifact = Evidence(b"retained", "consumer/v1", (("current", Provenance("a" * 40)),))
        payload, manifest = serialize_evidence(artifact)
        with pytest.raises(TypeError, match="manifest must be bytes"):
            parse_evidence(payload, bytearray(manifest))  # ty: ignore[invalid-argument-type]
        with pytest.raises(TypeError, match="payload must be bytes"):
            parse_evidence(bytearray(payload), manifest)  # ty: ignore[invalid-argument-type]
        report = tmp_path / "report"
        with pytest.raises(TypeError, match="payloads must be bytes"):
            publish_evidence(artifact, tmp_path / "data", tmp_path / "manifest", reports={report: cast(Any, bytearray(b"mutable"))}, immutable=(report,))
        assert not list(tmp_path.iterdir())

    def test_hashing_and_fingerprints_preserve_source_bytes(self) -> None:
        assert sha256(b"abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        assert deterministic_json({"z": 1, "a": "é"}) == b'{\n  "a": "\xc3\xa9",\n  "z": 1\n}\n'
        with pytest.raises(ValueError, match="SHA-256"):
            verify_sha256(b"a\r\n", sha256(b"a\n"))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "source.rs").write_bytes(b"a\r\n\x00\xff")
            (root / "harness.rs").write_bytes(b"harness")
            first = fingerprint_files(root, (Path("source.rs"), Path("harness.rs")))
            assert first == fingerprint_files(root, (Path("harness.rs"), Path("source.rs")))
            (root / "source.rs").write_bytes(b"a\n\x00\xff")
            assert first != fingerprint_files(root, (Path("source.rs"), Path("harness.rs")))

    def test_archive_to_sample_to_artifact(self) -> None:
        estimates = b'{"median":{"point_estimate":42}}'
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for extension in ("tar.gz", "zip"):
                asset = root / f"release.{extension}"
                name = "./criterion/step/2/new/estimates.json"
                if extension == "tar.gz":
                    with tarfile.open(asset, "w:gz") as archive:
                        member = tarfile.TarInfo(name)
                        member.size = len(estimates)
                        archive.addfile(member, io.BytesIO(estimates))
                else:
                    with zipfile.ZipFile(asset, "w") as archive:
                        archive.writestr(name, estimates)
                # The extraction transaction must also fit beside a long destination.
                output = root / ("x" * 248 + extension)
                extract_archive(asset, output, limits=ArchiveLimits(content_bytes=1024), expected_sha256=sha256(asset.read_bytes()))
                sample = collect_sample(output / "criterion", "new")
                assert sample.estimates == (("step/2", Estimate(42)),)
                comparison = compare_samples(sample, sample)
                artifact = Evidence(serialize_comparison(comparison), COMPARISON_SCHEMA, (("current", Provenance("a" * 40)),))
                assert parse_comparison(parse_evidence(*serialize_evidence(artifact)).payload) == comparison

    def test_directory_links_cannot_enter_source_and_criterion_inventories(self, subtests) -> None:
        # Model junction detection on every host, then exercise its native link
        # kind. Windows directory junctions need no symlink privilege.
        for native in (False, True):
            with subtests.test(native=native), tempfile.TemporaryDirectory() as temporary:
                parent = Path(temporary).resolve()
                root, external = parent / "project", parent / "external"
                root.mkdir()
                external.mkdir()
                criterion = root / "criterion"
                criterion.mkdir()
                linked = criterion / "linked"
                if native:
                    target = external
                    if os.name == "nt":
                        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(linked), str(target)], check=True, capture_output=True, timeout=30)
                        assert linked.is_junction()
                        assert not linked.is_symlink()
                    else:
                        linked.symlink_to(target, target_is_directory=True)
                        assert linked.is_symlink()
                else:
                    target = linked
                    target.mkdir()
                    assert not linked.is_symlink()
                source = target / "source.rs"
                source.write_bytes(b"source\r\n")
                estimates = target / "benchmark/new/estimates.json"
                estimates.parent.mkdir(parents=True)
                estimates.write_bytes(b'{"median":{"point_estimate":42}}')
                (root / "source.rs").write_bytes(b"source\r\n")
                config = MeasurementConfig(
                    (sys.executable, "-c", "from pathlib import Path; Path('launched').write_bytes(b'launched')"),
                    ("source.rs",),
                    ("source.rs",),
                    criterion_dir="criterion/linked/measurement",
                )
                original_junction = Path.is_junction
                with (
                    attribute(Path, "is_junction", lambda path: (not native and path == linked) or original_junction(path)),
                    substitute("research_repo_tools.measurement.resolve_revision", returns("a" * 40)),
                    substitute("research_repo_tools.criterion.read_estimate", raises(AssertionError("linked estimates must not be read"))),
                ):
                    for name, inspect in (
                        ("fingerprint", lambda: fingerprint_files(root, (Path("criterion/linked/source.rs"),))),
                        ("Criterion", lambda: collect_sample(criterion, "new")),
                        ("Criterion root", lambda: collect_sample(linked, "new")),
                        ("publication", lambda: plan_outputs(root, {"report.md": b"report"}, inputs={"criterion/linked/source.rs": b"source\r\n"})),
                        ("measurement", lambda: measure_checkout(root, config, "v1.0.0", mode="tag")),
                    ):
                        with subtests.test(api=name), pytest.raises(ValueError, match="symlink|junction"):
                            inspect()
                assert source.read_bytes() == b"source\r\n"
                assert not (root / "report.md").exists()
                assert not (root / "launched").exists()

    def test_zip_rejects_original_names_under_windows_normalization(self) -> None:
        # Model only zipfile's Windows separator conversion, without changing
        # the host filesystem or claiming a native Windows run.
        normalize = getattr(zipfile, "_sanitize_filename")

        def windows_name(name: str) -> str:
            return cast(str, normalize(name.replace("\\", "/")))

        with tempfile.TemporaryDirectory() as temporary, attribute(zipfile, "_sanitize_filename", windows_name):
            root = Path(temporary)
            asset = root / "asset.zip"
            zip_asset(asset, [("valid/first", b"valid"), ("folder\\escape", b"unsafe")])
            with zipfile.ZipFile(asset) as archive:
                member = archive.infolist()[1]
                assert member.orig_filename == "folder\\escape"
                assert member.filename == "folder/escape"
            with pytest.raises(ValueError, match="path"):
                extract_archive(asset, root / "output")
            assert list(root.iterdir()) == [asset]

    def test_tar_rejects_surrogateescaped_member_names(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            asset = root / "asset.tar"
            names = ["valid/first", "unsafe-\udcff/file"]
            # USTAR can retain non-UTF-8 name bytes. Verify the reader returns
            # the intended surrogate rather than letting fixture encoding hide it.
            with tarfile.open(asset, "w", format=tarfile.USTAR_FORMAT, encoding="utf-8", errors="surrogateescape") as archive:
                for name in names:
                    member = tarfile.TarInfo(name)
                    member.size = 1
                    archive.addfile(member, io.BytesIO(b"x"))
            with tarfile.open(asset, "r", encoding="utf-8") as archive:
                assert archive.getnames() == names
            with pytest.raises(ValueError, match="unsafe.*path"):
                extract_archive(asset, root / "output")
            assert list(root.iterdir()) == [asset]

    def test_compare_outputs_cannot_change_either_input_tree(self, subtests) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for label, point in (("baseline", 100), ("currént", 80)):
                estimates = root / label / "bench/new/estimates.json"
                estimates.parent.mkdir(parents=True)
                estimates.write_bytes(deterministic_json({"median": {"point_estimate": point}}))
            before = {path: path.read_bytes() if path.is_file() else None for path in root.rglob("*")}
            command = [sys.executable, "-I", "-m", "research_repo_tools", "--root", str(root), "performance", "compare", "baseline", "currént"]
            for output in (
                "baseline",
                "currént",
                "baseline/bench/new/estimates.json",
                "currént/bench/new/estimates.json",
                "BASELINE/new/report.json",
                "curre\u0301nt/new/report.json",
                "baseline/../currént/new/report.json",
            ):
                with subtests.test(output=output):
                    result = subprocess.run([*command, "--output", output], capture_output=True, check=False, timeout=30)
                    assert result.returncode == 1
                    assert b"outside both Criterion input roots" in result.stderr
                    assert {path: path.read_bytes() if path.is_file() else None for path in root.rglob("*")} == before
            result = subprocess.run([*command, "--output", "baseline-report/comparison.json"], capture_output=True, check=False, timeout=30)
            assert result.returncode == 0, result.stderr
            assert parse_comparison((root / "baseline-report/comparison.json").read_bytes()).comparisons[0].speedup == 1.25
            result = subprocess.run(command, capture_output=True, check=False, timeout=30)
            assert result.returncode == 0, result.stderr
            assert parse_comparison(result.stdout).comparisons[0].speedup == 1.25

    def _assert_corrupt_compressed_tar(self, module_name: str) -> None:
        try:
            codec = importlib.import_module(module_name)
        except ImportError:
            pytest.skip(f"Python was built without {module_name}")
        stream = io.BytesIO()
        generator = random.Random(28)
        with tarfile.open(fileobj=stream, mode="w") as archive:
            for index in range(3):
                data = generator.randbytes(100_000)
                member = tarfile.TarInfo(f"file{index}")
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
        options = {} if module_name == "lzma" else {"options": {codec.CompressionParameter.checksum_flag: 1}}
        corrupted = bytearray(codec.compress(stream.getvalue(), **options))
        corrupted[40_000] ^= 128
        # The first header is valid; only subsequent decoding detects corruption.
        with tarfile.open(fileobj=io.BytesIO(corrupted), mode="r:*") as archive:
            first = archive.next()
            assert first is not None
            assert first.name == "file0"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            asset = root / "asset"
            asset.write_bytes(corrupted)
            with pytest.raises(ValueError, match="invalid release archive"):
                extract_archive(asset, root / "output")
            result = subprocess.run(
                [sys.executable, "-I", "-m", "research_repo_tools", "--root", str(root), "performance", "extract", "asset", "output"],
                capture_output=True,
                check=False,
                timeout=30,
            )
            assert result.returncode == 1
            assert b"invalid release archive" in result.stderr
            assert b"Traceback" not in result.stderr
            assert result.stdout == b""
            assert list(root.iterdir()) == [asset]

    def test_corrupt_xz_has_a_normal_archive_error(self) -> None:
        self._assert_corrupt_compressed_tar("lzma")

    def test_corrupt_zstd_has_a_normal_archive_error(self) -> None:
        self._assert_corrupt_compressed_tar("compression.zstd")
