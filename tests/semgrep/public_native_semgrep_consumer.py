"""Locked native Semgrep regressions, run from source and installed distributions."""

import collections
import contextlib
import io
import json
import os
import shutil
import sys
import sysconfig
import tempfile
from dataclasses import replace
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import unquote

import pytest

from research_repo_tools import cli, config, security, semgrep_scan, semgrep_tool
from research_repo_tools.process import run_command_bytes
from tests.doubles import Recorder, attribute, returns, temporary_mapping
from tests.fixtures import FIXTURES

SHA_PIN = "rrt.github-actions.external-action-sha-pinned"
VERSION_COMMENT = "rrt.github-actions.external-action-version-comment"


class TestNativeSemgrepConsumer:
    @pytest.fixture(scope="class", autouse=True)
    @classmethod
    def prepare_class(cls):
        semgrep_tool.verify(Path.cwd())

    @pytest.fixture(autouse=True)
    def prepare_native_semgrep_consumer(self, resources):
        self.temporary = tempfile.TemporaryDirectory(prefix="native semgrep café ")
        resources.callback(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()

    def test_semgrep_resource_exports_spans_with_propagated_trace_context(self, resources):
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        from opentelemetry.sdk.trace.sampling import ALWAYS_ON
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
        from semgrep.telemetry import Telemetry

        with temporary_mapping(os.environ, {"OTEL_SDK_DISABLED": "false"}):
            telemetry = Telemetry()
            telemetry.configure(False, None, attributes={"rrt.test": "span-export"})
            assert telemetry.resource is not None
            provider = TracerProvider(resource=telemetry.resource, sampler=ALWAYS_ON, shutdown_on_exit=False)
        resources.callback(provider.shutdown)
        exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer(__name__)
        propagator = TraceContextTextMapPropagator()
        carrier: dict[str, str] = {}
        with tracer.start_as_current_span("parent") as parent:
            propagator.inject(carrier)
            parent_context = parent.get_span_context()
        assert "traceparent" in carrier
        with tracer.start_as_current_span("child", context=propagator.extract(carrier)) as child:
            assert child.get_span_context().trace_id == parent_context.trace_id
        parent_span, child_span = exporter.get_finished_spans()
        assert (parent_span.name, child_span.name) == ("parent", "child")
        assert parent_span.resource.attributes["rrt.test"] == "span-export"
        assert child_span.parent is not None
        assert child_span.parent.span_id == parent_context.span_id

    def test_shared_scanner_runs_offline_and_ignores_ambient_scanner_and_project_redirects(self):
        assert sys.version_info[:2] == (3, 15)
        assert semgrep_tool.verify(self.root).path.parent == Path(sysconfig.get_path("scripts")).resolve()
        ambient = self.root / "ambient tools"
        ambient.mkdir()
        fake = ambient / ("semgrep.cmd" if os.name == "nt" else "semgrep")
        fake.write_bytes(b"@echo ambient scanner invoked\r\n@exit /b 92\r\n" if os.name == "nt" else b"#!/bin/sh\necho ambient scanner invoked\nexit 92\n")
        fake.chmod(0o755)
        self.write("uv.toml", "invalid = [\n")
        self.write(".python-version", "0.0.0\n")
        source = self.write("example.py", 'print("native")\n')
        settings = self.settings([{"id": "python.print", "languages": ["python"], "pattern": "print(...)", "message": "print", "severity": "WARNING"}])
        with temporary_mapping(
            os.environ,
            {
                "PATH": str(ambient) + os.pathsep + os.environ.get("PATH", ""),
                "UV_OFFLINE": "1",
                "UV_CONFIG_FILE": str(self.root / "missing.toml"),
                "UV_PROJECT": str(self.root / "missing-project"),
                "UV_PYTHON": "0.0.0",
                "UV_OVERRIDE": str(self.root / "missing-overrides.txt"),
                "VIRTUAL_ENV": str(self.root / "missing-environment"),
                "PYTHONPATH": str(self.root),
                "COVERAGE_PROCESS_CONFIG": "scanner must not deserialize caller instrumentation",
                "COVERAGE_FILE": str(self.root / ".coverage.unwanted"),
                "coverage_process_start": str(self.root / "missing-coverage.ini"),
            },
        ):
            # uv's disposable tool environments can change paths, including on
            # Windows. Offline native execution proves warm-cache reuse without
            # depending on the cache's internal environment identity.
            with (
                attribute(semgrep_scan, "security_inventory", returns(("example.py",))),
                attribute(security, "run_command_bytes", Recorder(security.run_command_bytes)) as native,
            ):
                assert semgrep_scan.scan(settings, include=("*.py",)) == 1
            assert len(native.calls) == 1
            assert [key for key in native.calls[-1].kwargs["env"] if key.upper().startswith("COVERAGE_")] == []
            assert os.environ["COVERAGE_PROCESS_CONFIG"] == "scanner must not deserialize caller instrumentation"
        report = json.loads((self.root / "target/security/semgrep/semgrep.json").read_bytes())
        assert [(item["check_id"], Path(item["path"]), item["start"]["line"]) for item in report["results"]] == [("python.print", source, 1)]
        assert not (self.root / "uv.lock").exists()
        assert not (self.root / ".venv").exists()
        assert list(self.root.glob(".coverage*")) == []

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        return path

    def test_validate_reports_native_diagnostics_and_ignores_pythonpath(self, monkeypatch, capfd):
        # The scanner requests its metacheck pack during validation. Supply it
        # locally so the installed CLI regression also runs offline.
        rule = {"id": "fixture", "languages": ["python"], "pattern": "print(...)", "severity": "WARNING", "message": "fixture"}
        self.write("registry/c/p/semgrep-rule-lints", json.dumps({"rules": [rule]}))
        handler = partial(SimpleHTTPRequestHandler, directory=str(self.root / "registry"))
        self.write("rrt.toml", '[semgrep]\nconfig="policy/consumer.yaml"\n')
        rules = self.write("policy/consumer.yaml", json.dumps({"rules": [rule]}))
        shadow = self.root / "shadow/semgrep/__init__.py"
        shadow.parent.mkdir(parents=True)
        shutil.copyfile(FIXTURES / "must_not_run.py", shadow)
        monkeypatch.setenv("PYTHONPATH", str(self.root / "shadow"))
        args = ["--root", str(self.root), "--config", str(self.root / "rrt.toml"), "semgrep", "validate"]
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as registry:
            monkeypatch.setenv("SEMGREP_URL", f"http://127.0.0.1:{registry.server_port}")
            server = Thread(target=registry.serve_forever)
            server.start()
            try:
                assert cli.main(args) == 0
                capfd.readouterr()
                rules.write_bytes(b"rules: [\n")
                status = cli.main(args)
                output = capfd.readouterr()
                assert status != 0
                assert "consumer.yaml" in output.out + output.err
                assert "yaml" in (output.out + output.err).lower().replace("consumer.yaml", "")
                rules.write_bytes(json.dumps({"rules": [rule]}).encode())
                names = [SHA_PIN, VERSION_COMMENT, "rrt.github-actions.no-pull-request-target"]
                self.write("rrt.toml", f'[semgrep]\nconfig="policy/consumer.yaml"\nshared-rules={json.dumps(names)}\n')
                assert cli.main(args) == 0
                capfd.readouterr()
                rules.write_bytes(json.dumps({"rules": [rule | {"severity": "INVALID"}]}).encode())
                assert cli.main(args) != 0
                output = capfd.readouterr()
                assert "consumer.yaml" in output.out + output.err
            finally:
                registry.shutdown()
                server.join()
        assert not shadow.with_suffix(".executed").exists()
        assert os.environ["PYTHONPATH"] == str(self.root / "shadow")

    def settings(self, rules):
        self.write("rules.json", json.dumps({"rules": rules}))
        return config.parse({"semgrep": {"config": "rules.json", "batch-size": 2, "jobs": 1, "inline-suppressions": True}}, root=self.root)

    def test_all_packaged_workflow_fixtures_run_without_consumer_files(self):
        names = [
            "rrt.github-actions.checkout-persist-credentials-false",
            SHA_PIN,
            VERSION_COMMENT,
            "rrt.github-actions.github-script-no-expression-interpolation",
            "rrt.github-actions.no-pull-request-target",
            "rrt.github-actions.uv-sync-locked-in-workflows",
        ]
        policy = self.write("rrt.toml", f"[semgrep]\nshared-rules={json.dumps(names)}\n")
        assert cli.main(["--root", str(self.root), "--config", str(policy), "semgrep", "check-fixtures"]) == 0

    def test_external_action_rules_scan_workflows_and_composites_with_local_policy(self):
        self.settings([{"id": "local.marker", "languages": ["regex"], "pattern-regex": "LOCAL_MARKER", "severity": "WARNING", "message": "local"}])
        policy = self.write("rrt.toml", f'[semgrep]\nconfig="rules.json"\nshared-rules=["{SHA_PIN}", "{VERSION_COMMENT}"]\n')
        sha = "1234abcDEF" * 4
        workflow = (
            "jobs:\n  reuse:\n    uses: 'org/repo/.github/workflows/build.yaml@main'\n"
            f'  test:\n    steps:\n      - uses: "org/test@{sha}" # pending\n      - uses: $/local\n'
            "    strategy:\n      matrix:\n        include:\n          - steps:\n"
            f"              - uses: org/data@main\n              - uses: org/data@{sha}\n"
        )
        action = (
            f"runs:\n  using: composite\n  steps:\n    - uses: org/name/path@abc1234 # v1\n    - uses: 'org/action@{sha}'\n"
            f"    - uses: org/test@{sha} # v1.2.3\n    - uses: docker://org/name@sha256:abcdef\n"
        )
        paths = {
            ".github/workflows/build.yml": workflow,
            ".github/workflows/events.yaml": workflow,
            ".github/actions/setup/action.yml": action,
            ".github/actions/test/action.yaml": action,
            "action.yml": action,
            "tools/custom/action.yaml": action,
            "examples/other.yml": "# LOCAL_MARKER\n" + workflow,
        }
        for name, source in paths.items():
            self.write(name, source.replace("\n", "\r\n"))
        args = ["--root", str(self.root), "--config", str(policy), "semgrep"]
        with attribute(semgrep_scan, "security_inventory", returns(tuple(paths))):
            assert cli.main([*args, "scan", "--include", "**"]) == 1
        assert cli.main([*args, "check-reports"]) == 0
        output = self.root / "target/security/semgrep"
        results = json.loads((output / "semgrep.json").read_bytes())["results"]
        expected = {("examples/other.yml", "local.marker", 1)}
        for path, content in paths.items():
            if content in (workflow, action):
                expected.add((path, SHA_PIN, 3 if content == workflow else 4))
                expected.add((path, VERSION_COMMENT, 6 if content == workflow else 5))
        assert sorted((Path(item["path"]).relative_to(self.root).as_posix(), item["check_id"], item["start"]["line"]) for item in results) == sorted(expected)
        sarif = json.loads((output / "semgrep.sarif").read_bytes())
        assert collections.Counter(item["ruleId"] for item in sarif["runs"][0]["results"]) == collections.Counter(rule for _, rule, _ in expected)

    def test_selected_workflow_rule_runs_alongside_local_rules(self):
        shared = "rrt.github-actions.no-pull-request-target"
        rule = {"id": "local.marker", "languages": ["regex"], "pattern-regex": "LOCAL_MARKER", "severity": "WARNING", "message": "local marker"}
        self.settings([rule])
        policy = self.write("rrt.toml", f'[semgrep]\nconfig="rules.json"\nnamespace="local."\nfixtures="fixtures"\nshared-rules=["{shared}"]\n')
        workflow = f"on:\n  # ruleid: {shared}\n  pull_request_target:\n# ruleid: local.marker\nname: LOCAL_MARKER\n"
        self.write("fixtures/workflow.yml", workflow)
        # The opted-out uv rule would flag the last line. The trigger outside
        # .github/workflows must be ignored even when explicitly inventoried.
        paths = (".github/workflows/dependabot-auto-merge.yml", "examples/workflow.yaml")
        for path in paths:
            self.write(path, workflow + "jobs:\n  example:\n    steps:\n      - name: Sync\n        run: uv sync\n")
        args = ["--root", str(self.root), "--config", str(policy), "semgrep"]
        assert cli.main([*args, "check-fixtures", "--rust-docs"]) == 0
        with attribute(semgrep_scan, "security_inventory", returns(paths)):
            assert cli.main([*args, "scan", "--include", "**"]) == 1
        report = json.loads((self.root / "target/security/semgrep/semgrep.json").read_bytes())
        assert sorted((Path(item["path"]).relative_to(self.root).as_posix(), item["check_id"]) for item in report["results"]) == [
            (paths[0], "local.marker"),
            (paths[0], shared),
            (paths[1], "local.marker"),
        ]

    def test_native_engine_reports_a_finding_with_the_shared_dependencies(self):
        """Expose engine startup failures without logging real consumer inputs."""
        binary = semgrep_tool.verify(self.root).path
        invocation = semgrep_tool.command(binary)
        self.settings([{"id": "native.probe", "languages": ["rust"], "pattern": "println!(...)", "message": "native probe", "severity": "WARNING"}])
        source = self.write("probe.rs", 'fn main() { println!("native probe"); }\n')
        report = self.root / "report.json"
        result = run_command_bytes(
            invocation[0],
            [
                *invocation[1:],
                "scan",
                "--config",
                str(self.root / "rules.json"),
                "--metrics",
                "off",
                "--disable-version-check",
                "--strict",
                "--no-rewrite-rule-ids",
                "--jobs",
                "1",
                "--error",
                "--json",
                "--output",
                str(report),
                str(source),
            ],
            cwd=self.root,
            env={**semgrep_tool._environment(), "SEMGREP_SETTINGS_FILE": str(self.root / "settings.yml"), "SEMGREP_LOG_FILE": str(self.root / "scanner.log")},
            timeout=60,
            check=False,
        )
        payload = report.read_bytes() if report.is_file() else result.stdout
        diagnostic = (payload + b"\n" + result.stderr).decode("utf-8", errors="replace")[:12000]
        assert result.returncode == 1, diagnostic
        data = json.loads(payload)
        assert data["errors"] == [], diagnostic
        assert [(item["check_id"], Path(item["path"]).resolve(), item["start"]["line"]) for item in data["results"]] == [("native.probe", source, 1)]

    def scoped_rules(self):
        def rule(name, pattern, representations, **extra):
            return {
                "id": name,
                "languages": ["rust"],
                "message": name,
                "severity": "WARNING",
                "pattern": pattern,
                "metadata": {"research-repo-tools": {"representations": representations, **extra}},
            }

        return [
            rule("production.print", "println!(...)", ["source"]),
            {
                **rule("example.panic", "panic!(...)", ["rust-block"], **{"rust-block-paths": {"include": ["/src/**/*.rs", "/docs/**/*.md"]}}),
                "paths": {"include": ["/src/**/*.rs"]},
            },
            {"id": "prose.bad", "languages": ["generic"], "pattern-regex": "PROSE_BAD", "message": "prose", "severity": "WARNING"},
        ]

    def test_representation_rules_and_explicit_extraction_scope_preserve_original_prose(self):
        settings = self.settings(self.scoped_rules())
        settings = replace(settings, semgrep=replace(settings.semgrep, rustdoc_include=("src/**", "docs/**"), rustdoc_exclude=("docs/archive/**",)))
        sources = [
            self.write(
                "src/lib.rs",
                'fn main() { println!("production"); }\r\n/// ```rust\r\n/// println!("allowed example");\r\n/// ```\r\n/// ```rust\r\n/// # panic!("later");\r\n/// ```\r\n',
            ),
            self.write("docs/guide café 100%.md", '```rust\nprintln!("allowed");\n```\n```rust\npanic!("later");\n```\n'),
            self.write("docs/archive/sketch.md", "PROSE_BAD\n```rust\nnot valid Rust ...\n"),
        ]
        original = {path: path.read_bytes() for path in sources}
        with attribute(semgrep_scan, "security_inventory", returns(tuple(path.relative_to(self.root).as_posix() for path in sources))):
            assert semgrep_scan.scan(settings, include=("*.rs", "*.md"), rust_docs=True, batch_size=1) == 1
        output = self.root / "target/security/semgrep"
        semgrep_scan.require_current_reports(output)
        data = json.loads((output / "semgrep.json").read_bytes())
        assert collections.Counter(
            (item["check_id"], Path(item["path"]).relative_to(self.root).as_posix(), item["start"]["line"]) for item in data["results"]
        ) == collections.Counter(
            {
                ("production.print", "src/lib.rs", 1): 1,
                ("example.panic", "src/lib.rs", 6): 1,
                ("example.panic", "docs/guide café 100%.md", 5): 1,
                ("prose.bad", "docs/archive/sketch.md", 1): 1,
            }
        )
        assert len(data["batches"]) == 7
        assert [(item["path"], item["block"]) for item in data["input_coverage"] if item["representation"] == "rust-block"] == [
            ("src/lib.rs", 1),
            ("docs/guide café 100%.md", 1),
            ("src/lib.rs", 2),
            ("docs/guide café 100%.md", 2),
        ]
        assert data["extraction_scope"] == {
            "enabled": True,
            "include": ["src/**", "docs/**"],
            "exclude": ["docs/archive/**"],
            "selected_paths": ["src/lib.rs", "docs/guide café 100%.md"],
            "excluded_paths": ["docs/archive/sketch.md"],
        }
        sarif = json.loads((output / "semgrep.sarif").read_bytes())
        assert len(sarif["runs"]) == 1
        assert len(sarif["runs"][0]["results"]) == 4
        for item in sarif["runs"][0]["results"]:
            if "ruleIndex" in item:
                assert sarif["runs"][0]["tool"]["driver"]["rules"][item["ruleIndex"]]["id"] == item["ruleId"]
        assert {path: path.read_bytes() for path in sources} == original

    def test_source_comment_and_extracted_fixture_ownership_share_representation_policy(self):
        rules = self.scoped_rules()
        rules.append(
            {
                "id": "comment.import",
                "languages": ["rust"],
                "pattern-regex": r"(?m)^/// use forbidden::",
                "message": "raw comment",
                "severity": "WARNING",
                "metadata": {"research-repo-tools": {"representations": ["source"]}},
            }
        )
        settings = self.settings(rules)
        settings = replace(settings, semgrep=replace(settings.semgrep, fixtures="fixtures"))
        path = self.write(
            "fixtures/mixed.rs",
            '/// ```rust\n/// // ruleid: comment.import\n/// use forbidden::Thing;\n/// // ruleid: example.panic\n/// panic!("example");\n/// // ok: example.panic\n/// println!("allowed");\n/// ```\n// ruleid: production.print\nfn main() { println!("native"); }\n',
        )
        prose = self.write(
            "fixtures/guide.md",
            '<!-- ruleid: prose.bad -->\nPROSE_BAD\n```rust\n// ruleid: example.panic\npanic!("later");\n// ok: example.panic\nprintln!("allowed");\n```\n',
        )
        original = {item: item.read_bytes() for item in (path, prose)}
        assert semgrep_scan.check_documentation_fixtures(settings) == 0
        assert {item: item.read_bytes() for item in (path, prose)} == original
        path.write_bytes(original[path].replace(b'println!("allowed");', b'panic!("unannotated");'))
        with pytest.raises(ValueError, match="unexpected finding"):
            semgrep_scan.check_documentation_fixtures(settings)

    def test_retention_after_real_later_block_parse_error_preserves_pair_but_invalidates_upload(self):
        rules = self.scoped_rules()
        # Force native parsing even when the malformed block contains no tokens
        # from the finding rules. Semgrep's token prefilter otherwise omits it.
        rules.append(
            {
                "id": "rust.parse",
                "languages": ["rust"],
                "patterns": [{"pattern": "$X"}, {"metavariable-regex": {"metavariable": "$X", "regex": "NEVER_MATCH_PARSE_PROBE"}}],
                "message": "parse",
                "severity": "WARNING",
            }
        )
        settings = self.settings(rules)
        source = self.write("src/lib.rs", 'fn main() {}\n/// ```rust\n/// println!("allowed");\n/// ```\n/// ```rust\n/// fn later() {}\n/// ```\n')
        output = self.root / "target/security/semgrep"
        with attribute(semgrep_scan, "security_inventory", returns(("src/lib.rs",))):
            assert semgrep_scan.scan(settings, include=("*.rs",), rust_docs=True, failure_reports="retain") == 0
            previous = {path: path.read_bytes() for path in semgrep_scan.require_current_reports(output)}
            source.write_bytes(source.read_bytes().replace(b"fn later() {}", b"fn later( {"))
            error = io.StringIO()
            with contextlib.redirect_stderr(error):
                assert semgrep_scan.scan(settings, include=("*.rs",), rust_docs=True, failure_reports="retain") != 0
        assert "Rust block 2" in error.getvalue()
        assert "native Semgrep errors" in error.getvalue()
        assert {path: path.read_bytes() for path in output.iterdir()} == previous
        with pytest.raises(ValueError, match="not current"):
            semgrep_scan.require_current_reports(output)

    def test_shared_dependency_overrides_support_native_fixture_autofix_validation(self):
        from research_repo_tools import semgrep

        settings = self.settings(
            [{"id": "python.print", "languages": ["python"], "pattern": "print(...)", "fix": "pass", "message": "print", "severity": "WARNING"}]
        )
        settings = replace(settings, semgrep=replace(settings.semgrep, fixtures="fixtures"))
        path = self.write("fixtures/print.py", '# ruleid: python.print\nprint("example")\n')
        fixed = self.write("fixtures/print.fixed.py", "# ruleid: python.print\npass\n")
        original = {item: item.read_bytes() for item in (path, fixed)}
        assert semgrep.check(settings) == 0
        assert {item: item.read_bytes() for item in (path, fixed)} == original

    def test_plain_fixture_annotations_preserve_native_line_numbers(self):
        from research_repo_tools import semgrep

        settings = self.settings([{"id": "rust.print", "languages": ["rust"], "pattern": "println!(...)", "message": "print", "severity": "WARNING"}])
        settings = replace(settings, semgrep=replace(settings.semgrep, fixtures="fixtures"))
        source = self.write("fixtures/print.rs", '// before\x85\u2028\u2029after\r\n// ruleid: rust.print\r\nfn main() { println!("fixture"); }\r\n')
        original = source.read_bytes()
        assert semgrep.check(settings) == 0
        assert source.read_bytes() == original

    def test_fixture_and_production_scan_verify_the_managed_lock(self):
        from research_repo_tools import semgrep

        project_files = ("pyproject.toml", "uv.lock", ".python-version")
        original = {name: (Path.cwd() / name).read_bytes() for name in project_files}
        for name, payload in original.items():
            (self.root / name).write_bytes(payload)
        settings = self.settings([{"id": "python.print", "languages": ["python"], "pattern": "print(...)", "message": "print", "severity": "WARNING"}])
        settings = replace(settings, semgrep=replace(settings.semgrep, fixtures="fixtures"))
        self.write("fixtures/print.py", '# ruleid: python.print\nprint("fixture")\n')
        source = self.write("production.py", 'print("production")\n')
        assert semgrep.check(settings) == 0
        with attribute(semgrep_scan, "security_inventory", returns(("production.py",))):
            assert semgrep_scan.scan(settings, include=("*.py",)) == 1
        report = json.loads((self.root / "target/security/semgrep/semgrep.json").read_bytes())
        assert [(item["check_id"], Path(item["path"])) for item in report["results"]] == [("python.print", source)]
        assert {name: (self.root / name).read_bytes() for name in project_files} == original

        manifest = self.root / "pyproject.toml"
        manifest.write_bytes(original["pyproject.toml"].replace(b'">=3.15"', b'">=3.16"', 1))
        assert manifest.read_bytes() != original["pyproject.toml"]
        # uv rejects the incompatible manifest before dependency resolution.
        with pytest.raises(RuntimeError, match="incompatible with the project's Python requirement: `>=3.16`") as failure:
            semgrep.check(settings)
        assert "lock --check --offline" in str(failure.value)
        assert (self.root / "uv.lock").read_bytes() == original["uv.lock"]

    def test_logical_filters_and_independent_blocks_keep_native_prose_and_suppression(self):
        rust_scope = {"include": ["/src/**/*.rs", "/docs/**/*.md"]}
        rules = [
            {
                "id": "rust.println",
                "languages": ["rust"],
                "pattern": "println!(...)",
                "message": "print",
                "severity": "WARNING",
                "paths": {**rust_scope, "exclude": ["/src/excluded.rs"]},
            },
            {
                "id": "rust.coverage",
                "languages": ["rust"],
                "pattern": "unreachable_marker!(...)",
                "message": "coverage",
                "severity": "WARNING",
                "paths": rust_scope,
            },
            {
                "id": "prose.bad",
                "languages": ["generic"],
                "pattern-regex": "PROSE_BAD",
                "message": "prose",
                "severity": "WARNING",
                "paths": {"include": ["/docs/**/*.md"], "exclude": ["/docs/excluded.md"]},
            },
            {
                "id": "prose.coverage",
                "languages": ["generic"],
                "pattern-regex": "UNREACHABLE_PROSE",
                "message": "coverage",
                "severity": "WARNING",
                "paths": {"include": ["/docs/**/*.md"]},
            },
        ]
        settings = self.settings(rules)
        paths = [
            self.write(
                "src/lib.rs",
                'fn main() { println!("native"); }\r\n/// ```rust\r\n/// fn first() {}\r\n/// ```\r\n/// ```rust\r\n/// fn later() { let café = 1; println!("{café}"); }\r\n/// ```\r\n',
            ),
            self.write("src/excluded.rs", 'fn main() { println!("excluded"); }\n/// ```rust\n/// fn example() { println!("excluded"); }\n/// ```\n'),
            self.write(
                "docs/guide café 100%.md", 'PROSE_BAD\n```rust\n// PROSE_BAD\nfn example() { println!("suppressed"); } // nosemgrep: rust.println\n```\n'
            ),
            self.write("docs/prose.md", "PROSE_BAD\n"),
            self.write("docs/excluded.md", "PROSE_BAD\n"),
        ]
        originals = {path: path.read_bytes() for path in paths}
        # Only Git discovery is supplied by the fixture. The scanner, rule
        # filters, extraction, batching, reports and publication are real.
        with (
            attribute(semgrep_scan, "security_inventory", returns(tuple(path.relative_to(self.root).as_posix() for path in paths))),
            attribute(security, "run_command_bytes", Recorder(security.run_command_bytes)) as native,
        ):
            assert semgrep_scan.scan(settings, include=("*.rs", "*.md"), rust_docs=True) == 1
        for call in native.calls:
            if call.kwargs["cwd"] != self.root:
                assert not call.kwargs["cwd"].exists()
        output = self.root / "target/security/semgrep"
        assert {path.name for path in output.iterdir()} == {"semgrep.json", "semgrep.sarif"}
        data = json.loads((output / "semgrep.json").read_bytes())
        sarif = json.loads((output / "semgrep.sarif").read_bytes())
        expected = collections.Counter(
            {
                ("rust.println", "src/lib.rs", 1): 1,
                ("rust.println", "src/lib.rs", 6): 1,
                ("prose.bad", "docs/guide café 100%.md", 1): 1,
                ("prose.bad", "docs/guide café 100%.md", 3): 1,
                ("prose.bad", "docs/prose.md", 1): 1,
            }
        )
        actual = collections.Counter(
            (item["check_id"], Path(item["path"]).relative_to(self.root).as_posix(), item["start"]["line"])
            for item in data["results"]
            if not item.get("extra", {}).get("is_ignored", False)
        )
        assert actual == expected
        for item in data["results"]:
            if item["check_id"] == "rust.println":
                assert originals[Path(item["path"])][item["start"]["offset"] : item["end"]["offset"]].startswith(b"println!")
        assert len(data["batches"]) == 6
        assert len(data["input_coverage"]) == 9
        blocks = {
            (item["path"], item["block"], item["start_line"], item["end_line"]) for item in data["input_coverage"] if item["representation"] == "rust-block"
        }
        assert blocks == {("src/lib.rs", 1, 3, 3), ("src/lib.rs", 2, 6, 6), ("src/excluded.rs", 1, 3, 3), ("docs/guide café 100%.md", 1, 3, 4)}
        assert len(sarif["runs"]) == 1
        run = sarif["runs"][0]
        assert run["automationDetails"]["id"] == "semgrep/"
        sarif_actual = collections.Counter()
        suppressed = 0
        for finding in run["results"]:
            rule = finding["ruleId"]
            assert rule in {descriptor["id"] for descriptor in run["tool"]["driver"]["rules"]}
            if "ruleIndex" in finding:
                assert run["tool"]["driver"]["rules"][finding["ruleIndex"]]["id"] == rule
            if finding.get("suppressions"):
                suppressed += 1
                continue
            location = finding["locations"][0]["physicalLocation"]
            path = Path(unquote(location["artifactLocation"]["uri"]))
            sarif_actual[rule, path.relative_to(self.root).as_posix(), location["region"]["startLine"]] += 1
        assert sarif_actual == expected
        assert suppressed == 1
        assert {path: path.read_bytes() for path in paths} == originals
        assert "research-semgrep-scan-" not in json.dumps(data)
        assert "research-semgrep-scan-" not in json.dumps(sarif)

    def test_prose_only_markdown_still_runs_without_rust_rules_or_fences(self):
        source = self.write("docs/guide.md", "PROSE_BAD\n")
        settings = self.settings(
            [
                {
                    "id": "prose.bad",
                    "languages": ["generic"],
                    "pattern-regex": "PROSE_BAD",
                    "message": "prose",
                    "severity": "WARNING",
                    "paths": {"include": ["/docs/**/*.md"]},
                }
            ]
        )
        with attribute(semgrep_scan, "security_inventory", returns(("docs/guide.md",))):
            assert semgrep_scan.scan(settings, include=("*.md",), rust_docs=True) == 1
        report = json.loads((self.root / "target/security/semgrep/semgrep.json").read_bytes())
        assert [(item["check_id"], Path(item["path"]), item["start"]["line"]) for item in report["results"]] == [("prose.bad", source, 1)]

    def test_unicode_and_control_separators_do_not_shift_native_source_lines(self):
        settings = self.settings(
            [
                {"id": "rust.print", "languages": ["rust"], "pattern": "println!(...)", "message": "print", "severity": "WARNING"},
                {"id": "prose.coverage", "languages": ["generic"], "pattern-regex": "UNREACHABLE", "message": "coverage", "severity": "WARNING"},
            ]
        )
        source = self.write("docs/guide.md", 'before\v\f\x1c\x1d\x1e\x85\u2028\u2029\rafter\r\n```rust\r\nprintln!("example");\r\n```\r\n')
        original = source.read_bytes()
        with attribute(semgrep_scan, "security_inventory", returns(("docs/guide.md",))):
            assert semgrep_scan.scan(settings, include=("*.md",), rust_docs=True) == 1
        output = self.root / "target/security/semgrep"
        data = json.loads((output / "semgrep.json").read_bytes())
        assert len(data["results"]) == 1
        finding = data["results"][0]
        assert finding["start"] == {"line": 3, "col": 1, "offset": original.index(b"println!")}
        assert original[finding["start"]["offset"] : finding["end"]["offset"]].startswith(b"println!")
        sarif = json.loads((output / "semgrep.sarif").read_bytes())
        assert len(sarif["runs"][0]["results"]) == 1
        region = sarif["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["region"]
        assert (region["startLine"], region["startColumn"]) == (3, 1)
        assert source.read_bytes() == original

    def test_overlapping_regex_findings_keep_distinct_spans_and_source_byte_positions(self):
        rules = [{"id": "rust.regex", "languages": ["rust"], "pattern-regex": "println!", "message": "print", "severity": "WARNING"}]
        settings = self.settings(rules)
        source = self.write("src/lib.rs", '//! café\r\n//! ```rust\r\n//! # println!("one"); println!("two");\r\n//! ```\r\n')
        original = source.read_bytes()
        with attribute(semgrep_scan, "security_inventory", returns(("src/lib.rs",))):
            assert semgrep_scan.scan(settings, include=("*.rs",), rust_docs=True) == 1
        output = self.root / "target/security/semgrep"
        data = json.loads((output / "semgrep.json").read_bytes())
        sarif = json.loads((output / "semgrep.sarif").read_bytes())
        expected = [(3, 7, 15), (3, 24, 32)]
        assert [(item["start"]["line"], item["start"]["col"], item["end"]["col"]) for item in data["results"]] == expected
        assert [len(batch["results"]) for batch in data["batches"]] == [2, 0]
        assert len(data["input_coverage"]) == 2
        for finding in data["results"]:
            assert original[finding["start"]["offset"] : finding["end"]["offset"]] == b"println!"
        regions = [item["locations"][0]["physicalLocation"]["region"] for item in sarif["runs"][0]["results"]]
        assert [(item["startLine"], item["startColumn"], item["endColumn"]) for item in regions] == expected
        assert source.read_bytes() == original

    def test_native_filtered_block_fails_with_its_identity_and_removes_stale_reports(self):
        settings = self.settings(
            [
                {
                    "id": "rust.print",
                    "languages": ["rust"],
                    "pattern": "println!(...)",
                    "message": "print",
                    "severity": "WARNING",
                    "paths": {"include": ["/src/**/*.rs"]},
                },
                {"id": "prose.coverage", "languages": ["generic"], "pattern-regex": "UNREACHABLE", "message": "coverage", "severity": "WARNING"},
            ]
        )
        source = self.write("docs/guide.md", '```rust\nfn example() { println!("missed"); }\n```\n')
        original = source.read_bytes()
        stale = self.write("target/security/semgrep/old.sarif", "stale")
        error = io.StringIO()
        with attribute(semgrep_scan, "security_inventory", returns(("docs/guide.md",))), contextlib.redirect_stderr(error):
            assert semgrep_scan.scan(settings, include=("*.md",), rust_docs=True) == 1
        assert "missing: 'docs/guide.md (Rust block 1, lines 2-2)'" in error.getvalue()
        assert "research-semgrep-scan-" not in error.getvalue()
        assert list(stale.parent.iterdir()) == []
        assert source.read_bytes() == original

    def test_regex_anchors_scan_code_without_artificial_padding_and_restore_source_positions(self):
        settings = self.settings(
            [
                {"id": "rust.anchored", "languages": ["rust"], "pattern-regex": r"(?m)^\s*println!", "message": "print", "severity": "WARNING"},
                {"id": "rust.padding", "languages": ["rust"], "pattern-regex": r"\A\n", "message": "padding", "severity": "WARNING"},
                {"id": "rust.argument", "languages": ["rust"], "pattern": "println!($MESSAGE)", "message": "print", "severity": "WARNING"},
            ]
        )
        source = self.write("src/lib.rs", '//! Example\r\n//! ```rust\r\n//! println!("example");\r\n//! ```\r\n')
        original = source.read_bytes()
        with attribute(semgrep_scan, "security_inventory", returns(("src/lib.rs",))):
            assert semgrep_scan.scan(settings, include=("*.rs",), rust_docs=True) == 1
        output = self.root / "target/security/semgrep"
        data = json.loads((output / "semgrep.json").read_bytes())
        results = {item["check_id"]: item for item in data["results"]}
        assert set(results) == {"rust.anchored", "rust.argument"}
        for finding in results.values():
            assert finding["start"] == {"line": 3, "col": 5, "offset": original.index(b"println!")}
        sarif = json.loads((output / "semgrep.sarif").read_bytes())
        assert {item["ruleId"] for item in sarif["runs"][0]["results"]} == set(results)
        for item in sarif["runs"][0]["results"]:
            region = item["locations"][0]["physicalLocation"]["region"]
            assert (region["startLine"], region["startColumn"]) == (3, 5)
        assert source.read_bytes() == original

    def test_rustdoc_only_annotations_still_reject_unannotated_native_matches(self, subtests):
        rules = [
            {"id": "rust.println", "languages": ["rust"], "pattern": "println!(...)", "message": "print", "severity": "WARNING"},
            {"id": "rust.regex", "languages": ["rust"], "pattern-regex": "println!", "message": "print", "severity": "WARNING"},
        ]
        self.settings(rules)
        settings = config.parse({"semgrep": {"config": "rules.json", "fixtures": "fixtures"}}, root=self.root)
        for native in ("", "// ok: rust.regex\nfn clean() {}\n"):
            with subtests.test(native=native):
                source = self.write(
                    "fixtures/example.rs",
                    native + '//! ```rust\n//! // ruleid: rust.println, rust.regex\n//! println!("doc");\n//! ```\nfn main() {}\n',
                )
                original = source.read_bytes()
                assert semgrep_scan.check_documentation_fixtures(settings) == 0
                assert source.read_bytes() == original
                changed = original.replace(b"fn main() {}", b'fn main() { println!("unexpected"); }')
                source.write_bytes(changed)
                with pytest.raises(ValueError, match=r"example.rs: .*rust.println.*unexpected finding.*rust.regex.*unexpected finding"):
                    semgrep_scan.check_documentation_fixtures(settings)
                assert source.read_bytes() == changed

    def test_mixed_fixture_annotations_belong_to_native_prose_or_one_rust_block(self):
        rules = [
            {
                "id": "rust.println",
                "languages": ["rust"],
                "pattern": "println!(...)",
                "message": "print",
                "severity": "WARNING",
                "paths": {"exclude": ["fixtures/**"]},
            },
            {"id": "prose.bad", "languages": ["generic"], "pattern-regex": "PROSE_BAD", "message": "prose", "severity": "WARNING"},
            {"id": "python.print", "languages": ["python"], "pattern": "print(...)", "message": "print", "severity": "WARNING"},
            {"id": "rust.regex", "languages": ["rust"], "pattern-regex": "println!", "message": "print", "severity": "WARNING"},
        ]
        self.settings(rules)
        settings = config.parse({"semgrep": {"config": "rules.json", "fixtures": "fixtures"}}, root=self.root)
        paths = [
            self.write(
                "fixtures/example.rs",
                '// ruleid: rust.println, rust.regex\nfn main() { println!("native"); }\n/// // ruleid: rust.println, rust.regex\n/// ```rust\n/// fn example() { println!("doc"); }\n/// ```\n',
            ),
            self.write(
                "fixtures/guide.md",
                '<!-- ruleid: prose.bad -->\nPROSE_BAD\n<!-- ruleid: rust.println, rust.regex -->\n```rust\nfn example() { println!("doc"); }\n```\n```rust\n// ok: rust.println, rust.regex\nfn clean() {}\n```\n',
            ),
            self.write("fixtures/prose-only.md", "<!-- ruleid: prose.bad -->\nPROSE_BAD\n<!-- ok: prose.bad -->\nclean\n"),
            self.write("fixtures/native.py", '# ruleid: python.print\nprint("native")\n# ok: python.print\npass\n'),
        ]
        originals = {path: path.read_bytes() for path in paths}
        assert semgrep_scan.check_documentation_fixtures(settings) == 0
        assert {path: path.read_bytes() for path in paths} == originals
        guide = self.root / "fixtures/guide.md"
        guide.write_bytes(originals[guide].replace(b"fn clean() {}", b'fn clean() { println!("unexpected"); }'))
        with pytest.raises(ValueError, match=r"guide.md \(Rust block 2.*rust.println.*unexpected finding"):
            semgrep_scan.check_documentation_fixtures(settings)
