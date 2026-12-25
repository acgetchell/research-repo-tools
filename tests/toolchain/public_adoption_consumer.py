"""Public toolchain adoption, setup consistency and rollback across installed distributions."""

import contextlib
import io
import subprocess
import tomllib
import venv
import zipfile

import pytest

from research_repo_tools import cli, config, dependency_sources, files, process, python_adoption, semgrep_tool, supplier_workflows, toolchain, toolchain_config
from research_repo_tools._venv_config import environment_python, environment_site_packages
from research_repo_tools.dependency_policy import InputSnapshot
from research_repo_tools.toml_source import string_literal
from tests.doubles import returns
from tests.fixtures import snapshot, supplier
from tests.fixtures.archives import fixture_wheel, write_site_packages
from tests.toolchain.adoption_support import consumer as consumer


@pytest.fixture
def workflow_consumer(consumer, monkeypatch):
    root, _ = consumer
    manifest = root / "pyproject.toml"
    manifest.write_bytes(manifest.read_bytes() + (supplier.CALLER_POLICY + supplier.SIGNER_POLICY).encode())
    caller, signer = root / supplier.CALLER, root / supplier.SIGNER
    caller.parent.mkdir(parents=True)
    caller.write_bytes(supplier.caller())
    signer.write_bytes(supplier.signer())
    inventory = (*python_adoption.select_files(root), supplier.CALLER, supplier.SIGNER)
    monkeypatch.setattr(python_adoption, "select_files", returns(inventory))
    records = supplier.release("0.1.7")
    monkeypatch.setattr(dependency_sources.HttpSourceProvider, "read", lambda self, url: records[url])
    return root, caller, signer


@pytest.mark.parametrize("shell", [False, True])
def test_supplier_workflows_preview_drift_review_and_recovery(workflow_consumer, monkeypatch, capsys, shell):
    root, caller, signer = workflow_consumer
    original = supplier.signer(shell=shell)
    signer.write_bytes(original)
    before = snapshot(root)
    monkeypatch.setenv("UV_INDEX_URL", "https://invalid.example")
    monkeypatch.setenv("PYTHONPATH", str(root))
    probes = []

    def execute(uv, args, *, cwd, env, timeout):
        assert not cwd.is_relative_to(root)
        assert "UV_INDEX_URL" not in env and "PYTHONPATH" not in env
        if args == ["--version"]:
            return subprocess.CompletedProcess(args, 0, "uv 0.12.19\n", "")
        assert args[:2] == ["tool", "run"]
        assert {"--no-config", "--isolated", "--managed-python", "-I", "-B", "-X", "utf8"} <= set(args)
        assert args[-2:] == ["distribution", "research-repo-tools"]
        assert args[args.index("--exclude-newer") + 1] == "2026-12-12T02:47:02Z"
        assert args[args.index("--from") + 1] == "research-repo-tools==0.1.7"
        assert ("--python" in args) == shell
        assert "never execute" not in str(args)
        probes.append(args)
        return subprocess.CompletedProcess(args, 0, "0.1.7\n", "")

    monkeypatch.setattr(supplier_workflows, "run_command", execute)
    command = ["--root", str(root), "toolchain"]
    check = [*command, "supplier-workflows-check"]
    assert cli.main([*command, "adopt", "--dry-run"]) == 0
    preview = capsys.readouterr().out
    assert probes and supplier.COMMIT in preview and "02:47:02Z" in preview and 'version: "0.12.19"' in preview
    assert snapshot(root) == before
    apply = [*command, "adopt", "--apply-plan", preview.split("Plan ID: ")[1].splitlines()[0]]
    assert cli.main([*command, "adopt", "--apply"]) == 1
    assert "--apply-plan" in capsys.readouterr().err
    assert snapshot(root) == before
    signer.write_bytes(original + b"# later edit\n")
    assert cli.main(apply) == 1
    assert "changed since preview" in capsys.readouterr().err
    assert snapshot(root) == before | {supplier.SIGNER: original + b"# later edit\n"}
    signer.write_bytes(original)
    plan = python_adoption.plan_python_adoption(config.load(root=root))
    with monkeypatch.context() as failure:

        def fail_sync(*args, **kwargs):
            assert caller.read_bytes() == supplier.caller("0.1.7", supplier.COMMIT)
            raise RuntimeError("failed after workflow publication")

        failure.setattr(python_adoption, "_sync", fail_sync)
        with pytest.raises(RuntimeError, match="failed after workflow publication"):
            python_adoption.apply_python_adoption(plan)
    assert snapshot(root) == before
    assert cli.main(apply) == 0
    expected = original.replace(b"0.12.10", b"0.12.19").replace(b"==0.1.6", b"==0.1.7").replace(b"02:47:01Z", b"02:47:02Z")
    assert signer.read_bytes() == expected and caller.read_bytes() == supplier.caller("0.1.7", supplier.COMMIT)
    assert cli.main(check) == 0
    assert not python_adoption.plan_python_adoption(config.load(root=root)).changed_paths
    signer.write_bytes(original)
    stale = snapshot(root)
    assert cli.main(check) == 1
    assert supplier.SIGNER in capsys.readouterr().out
    assert snapshot(root) == stale


@pytest.mark.parametrize("shell", [False, True])
def test_supplier_workflows_keep_python_body_opaque(workflow_consumer, monkeypatch, shell):
    root, _, signer = workflow_consumer
    body = b'print("uvx", "research-repo-tools==0.1.6")'
    signer.write_bytes(supplier.signer(shell=shell).replace(b"print('never execute 0.1.6')", body))
    assert body in signer.read_bytes()
    monkeypatch.setattr(supplier_workflows, "_probe", returns(None))
    plan = python_adoption.plan_python_adoption(config.load(root=root))
    assert body in dict(plan.replacements)[supplier.SIGNER]


@pytest.mark.parametrize(
    ("shell", "suffix"),
    [
        (True, b'-c "pass" "{0}"'),
        (True, b'-S "{0}"'),
        (True, b'"{0}" "{0}"'),
        (False, b"-S - <<'PY'"),
        (False, b"-m ignored <<'PY'"),
    ],
)
def test_supplier_workflows_reject_alternate_interpreter_arguments(workflow_consumer, monkeypatch, shell, suffix):
    root, _, signer = workflow_consumer
    original = supplier.signer(shell=shell)
    ending = b'"{0}"' if shell else b"- <<'PY'"
    assert original.count(ending) == 1
    signer.write_bytes(original.replace(ending, suffix))
    monkeypatch.setattr(supplier_workflows, "_probe", returns(None))
    with pytest.raises(ValueError, match="python -I"):
        python_adoption.plan_python_adoption(config.load(root=root))


def test_supplier_workflows_preview_on_ascii_stream_without_final_newline(workflow_consumer, monkeypatch):
    root, caller, _ = workflow_consumer
    caller.write_bytes(caller.read_bytes().rstrip(b"\r\n"))
    before = snapshot(root)
    monkeypatch.setattr(supplier_workflows, "_probe", returns(None))
    with io.TextIOWrapper(io.BytesIO(), encoding="ascii", newline="\n", write_through=True) as stream, contextlib.redirect_stdout(stream):
        assert cli.main(["--root", str(root), "toolchain", "adopt", "--dry-run"]) == 0
        preview = stream.buffer.getvalue().decode("ascii")
    assert preview.count("caf\\xe9\n\\ No newline at end of file\n") == 2
    assert "\nPlan ID: " in preview
    assert snapshot(root) == before


def test_supplier_workflows_require_declarations(consumer, capsys):
    root, _ = consumer
    before = snapshot(root)
    command = ["--root", str(root), "toolchain"]
    assert cli.main([*command, "supplier-workflows-check"]) == 1
    assert "declare toolchain.supplier-workflows" in capsys.readouterr().err
    assert cli.main([*command, "adopt", "--apply-plan", "obsolete"]) == 1
    assert "changed since preview" in capsys.readouterr().err
    assert snapshot(root) == before


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        (b"[tool.uv]", b'[tool.uv.sources]\nresearch-repo-tools={path="tools"}\n[tool.uv]', "published registry"),
        (b"==0.1.6", b"==0.1.6rc1", "exact stable"),
    ],
)
def test_supplier_workflows_check_requires_stable_registry_version(workflow_consumer, old, new, message, capsys):
    root, _, _ = workflow_consumer
    manifest = root / "pyproject.toml"
    assert old in manifest.read_bytes()
    manifest.write_bytes(manifest.read_bytes().replace(old, new))
    before = snapshot(root)
    assert cli.main(["--root", str(root), "toolchain", "supplier-workflows-check"]) == 1
    assert message in capsys.readouterr().err
    assert snapshot(root) == before


def test_supplier_workflows_reject_checkout_uv(workflow_consumer, monkeypatch):
    root, _, _ = workflow_consumer
    before = snapshot(root)
    monkeypatch.setattr(supplier_workflows, "resolve_executable", returns(root / "uv"))
    monkeypatch.setattr(supplier_workflows, "run_command", lambda *args, **kwargs: pytest.fail("ran uv from checkout"))
    with pytest.raises(ValueError, match="outside the checkout"):
        python_adoption.plan_python_adoption(config.load(root=root))
    assert snapshot(root) == before


def test_supplier_workflows_check_rejects_missing_file(workflow_consumer, capsys):
    root, caller, _ = workflow_consumer
    caller.rename(caller.with_name("renamed.yml"))
    before = snapshot(root)
    assert cli.main(["--root", str(root), "toolchain", "supplier-workflows-check"]) == 1
    assert "expected a regular supplier workflow" in capsys.readouterr().err
    assert snapshot(root) == before


def test_supplier_workflows_check_requires_the_selected_manifest(workflow_consumer):
    root, _, _ = workflow_consumer
    settings = config.load(root=root)
    (root / "pyproject.toml").rename(root / "moved.toml")
    before = snapshot(root)
    with pytest.raises(ValueError, match="missing supplier manifest"):
        supplier_workflows.check(settings)
    assert snapshot(root) == before


@pytest.mark.parametrize(("name", "message"), [("pyproject.toml", "missing supplier manifest"), (supplier.CALLER, "missing captured supplier workflow")])
def test_managed_supplier_cannot_adopt_files_created_after_capture(workflow_consumer, name, message):
    root, caller, signer = workflow_consumer
    settings = config.load(root=root)
    manifest = root / "pyproject.toml"
    path = root / name
    moved = path.rename(root / "held")
    captured = InputSnapshot.capture((manifest, caller, signer))
    assert dict(captured.files)[path] is None
    moved.rename(path)
    before = snapshot(root)
    with pytest.raises(ValueError, match=message):
        supplier_workflows.managed_changes(settings, captured, manifest, None, source="tooling", dry_run=True, apply_plan=None)
    assert snapshot(root) == before


def test_supplier_workflows_exact_path_spelling(workflow_consumer, monkeypatch):
    root, caller, _ = workflow_consumer
    # Model a case-insensitive filesystem by returning a differently cased
    # directory entry even though the declared path still opens.
    iterdir = type(caller).iterdir

    def entries(path):
        for entry in iterdir(path):
            yield entry.with_name("Deps.yml") if entry == caller else entry

    monkeypatch.setattr(type(caller), "iterdir", entries)
    assert caller.is_file()
    with pytest.raises(ValueError, match="spelling"):
        supplier_workflows.paths(config.load(root=root))


@pytest.mark.parametrize("timestamp", ["9999-12-31T23:59:59Z", "9999-12-31T23:59:59-01:00", "2026-12-12T02:47:01"])
def test_supplier_workflows_reject_unrepresentable_cutoff(workflow_consumer, monkeypatch, timestamp, capsys):
    root, _, _ = workflow_consumer
    before = snapshot(root)
    records = supplier.release("0.1.7")
    monkeypatch.setattr(
        dependency_sources.HttpSourceProvider, "read", lambda self, url: records[url].replace(b"2026-12-12T02:47:01.123456Z", timestamp.encode())
    )
    assert cli.main(["--root", str(root), "toolchain", "adopt", "--dry-run"]) == 1
    assert "upload_time_iso_8601" in capsys.readouterr().err
    assert snapshot(root) == before


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        (b'"draft": false', b'"draft": true', "published stable"),
        (b"c" * 40 + b'", "object"', b"d" * 40 + b'", "object"', "annotated tag object identity changed"),
        (b'version="0.1.7"', b'version="0.1.6"', "release commit does not supply"),
        (b"on: workflow_call", b"on: {push: {}}", "does not declare workflow_call"),
    ],
)
def test_supplier_workflows_reject_inconsistent_release_evidence(workflow_consumer, monkeypatch, old, new, message):
    root, _, _ = workflow_consumer
    before = snapshot(root)
    records = supplier.release("0.1.7")
    assert sum(payload.count(old) for payload in records.values()) == 1
    monkeypatch.setattr(dependency_sources.HttpSourceProvider, "read", lambda self, url: records[url].replace(old, new))
    with pytest.raises(ValueError, match=message):
        python_adoption.plan_python_adoption(config.load(root=root))
    assert snapshot(root) == before


def test_supplier_workflows_probe_real_distribution_offline(workflow_consumer, monkeypatch, tmp_path):
    root, _, _ = workflow_consumer
    before = snapshot(root)
    environment = tmp_path / "isolated café"
    venv.EnvBuilder(with_pip=False).create(environment)
    site = environment_site_packages(environment)
    wheel = fixture_wheel("research-repo-tools", "0.1.7", "py3-none-any")
    with zipfile.ZipFile(io.BytesIO(wheel)) as archive:
        write_site_packages(site, {item: archive.read(item) for item in archive.namelist()})

    def execute(uv, args, **kwargs):
        if args == ["--version"]:
            return subprocess.CompletedProcess(args, 0, "uv 0.12.19\n", "")
        assert args[:2] == ["tool", "run"]
        return process.run_command(environment_python(environment), args[args.index("python") + 1 :], **kwargs)

    monkeypatch.setattr(supplier_workflows, "run_command", execute)
    settings = config.load(root=root)
    assert supplier.SIGNER in python_adoption.plan_python_adoption(settings).changed_paths
    (site / "research_repo_tools-0.1.7.dist-info/direct_url.json").write_bytes(b'{"url":"file:///local","dir_info":{}}')
    with pytest.raises(ValueError, match="isolated.*0.1.7"):
        python_adoption.plan_python_adoption(settings)
    assert snapshot(root) == before


def test_supplier_workflows_resolution_failure_preserves_checkout(workflow_consumer, monkeypatch, capsys):
    root, _, _ = workflow_consumer
    before = snapshot(root)

    def execute(uv, args, **kwargs):
        if args == ["--version"]:
            return subprocess.CompletedProcess(args, 0, "uv 0.12.19\n", "")
        assert args[:2] == ["tool", "run"]
        raise subprocess.CalledProcessError(1, [uv, *args], stderr=b"supplier unavailable offline")

    monkeypatch.setattr(supplier_workflows, "run_command", execute)
    assert cli.main(["--root", str(root), "toolchain", "adopt", "--apply"]) == 1
    assert "supplier unavailable offline" in capsys.readouterr().err
    assert snapshot(root) == before


def test_adoption_interrupt_during_publication_cleanup(consumer, monkeypatch):
    root, _ = consumer
    (root / ".venv").mkdir()
    (root / ".venv/pyvenv.cfg").write_bytes(b"old environment\n")
    before = snapshot(root)
    plan = python_adoption.plan_python_adoption(config.load(root=root))
    cleanup = files._cleanup_temporary_paths

    def interrupt(paths, preserved=None):
        cleanup(paths, preserved)
        if (root / "uv.lock").read_bytes() != before["uv.lock"]:
            monkeypatch.setattr(files, "_cleanup_temporary_paths", cleanup)
            assert all((root / name).read_bytes() == payload for name, payload in plan.replacements)
            raise KeyboardInterrupt

    monkeypatch.setattr(files, "_cleanup_temporary_paths", interrupt)
    with pytest.raises(KeyboardInterrupt):
        python_adoption.apply_python_adoption(plan)
    assert snapshot(root) == before


@pytest.mark.parametrize(
    "container",
    [
        b"python:3.15",
        b"{image: 'python:3.15', env: {LANG: C.UTF-8}}",
        b"{image: 'python:3.15', options: '--cpus 2 --env LANG=C.UTF-8'}",
        b"""{image: 'python:3.15', options: "--label owner=O'Reilly"}""",
        b"""{image: 'python:3.15', options: '--label "--env-file" -l -eUV_INDEX_URL=audit'}""",
        b"""{image: 'python:3.15', options: '--label "note=one ""quoted"" --env-file"'}""",
        rb"""{image: 'python:3.15', options: '--label "note=one \"quoted\" --env-file"'}""",
    ],
)
def test_supplier_workflows_preserve_compatible_job_containers(workflow_consumer, monkeypatch, container):
    root, _, signer = workflow_consumer
    original = signer.read_bytes()
    assert original.count(b"  sign:\r\n") == 1
    declaration = b"    container: " + container + b"\r\n"
    signer.write_bytes(original.replace(b"  sign:\r\n", b"  sign:\r\n" + declaration))
    monkeypatch.setattr(supplier_workflows, "_probe", returns(None))
    plan = python_adoption.plan_python_adoption(config.load(root=root))
    assert declaration in dict(plan.replacements)[supplier.SIGNER]


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ("--env UV_INDEX_URL=https://example.invalid", "UV_INDEX_URL"),
        ("--cpus 2 --env=PYTHONPATH=/project", "PYTHONPATH"),
        ('-e "UV_PYTHON=3.14"', "UV_PYTHON"),
        ("-eVIRTUAL_ENV=/project", "VIRTUAL_ENV"),
        ("-e=CONDA_PREFIX=/project", "CONDA_PREFIX"),
        ("-iteUV_INDEX_URL=https://example.invalid", "UV_INDEX_URL"),
        ("-qe UV_INDEX_URL=https://example.invalid", "UV_INDEX_URL"),
        ("-qeUV_INDEX_URL=https://example.invalid", "UV_INDEX_URL"),
        ("--label a=' --env UV_INDEX_URL=https://example.invalid --label b='", "UV_INDEX_URL"),
        ("--read-only --env-file=settings.env", "env-file"),
        (r"--label value=one\ --env-file=settings.env", "env-file"),
        ("--env", "environment variable name"),
        ("--env-file settings.env", "env-file"),
        ("--env-file=settings.env", "env-file"),
        ("${{ matrix.options }}", "literal"),
    ],
)
def test_supplier_workflows_reject_container_resolution_options(workflow_consumer, monkeypatch, options, message):
    root, _, signer = workflow_consumer
    original = signer.read_bytes()
    assert original.count(b"  sign:\r\n") == 1
    quoted = options.replace("'", "''")
    container = f"    container:\r\n      image: python:3.15\r\n      options: '{quoted}'\r\n".encode()
    signer.write_bytes(original.replace(b"  sign:\r\n", b"  sign:\r\n" + container))
    before = snapshot(root)
    monkeypatch.setattr(supplier_workflows, "_probe", lambda *args, **kwargs: pytest.fail("unsafe container reached resolution"))
    with pytest.raises(ValueError, match=message):
        python_adoption.plan_python_adoption(config.load(root=root))
    assert snapshot(root) == before


@pytest.mark.parametrize(
    ("target", "old", "new", "message"),
    [
        ("signer", b"--isolated", b"--offline", "isolated"),
        ("signer", b"--managed-python", b"", "require isolated uvx"),
        ("signer", b"--isolated", b"--isolated --python latest", "literal managed Python"),
        ("signer", b"02:47:01Z", b"02:47:01", "literal UTC"),
        ("signer", b"==0.1.6", b"==0.1.6rc1", "exact research-repo-tools"),
        ("signer", b"          PY\r\n", b"          OTHER\r\n", "isolated"),
        ("signer", b"--from", b"--from research-repo-tools==0.1.6 --from", "ambiguous"),
        ("signer", b"          PY\r\n", b"          PY\r\n          uvx other\r\n", "isolated"),
        ("signer", b"astral-sh/setup-uv", b"actions/checkout", "checkout"),
        ("signer", b"astral-sh/setup-uv", b"org/other", "after setup-uv"),
        ("signer", b"uvx --no-config", b"python", "missing isolated uvx"),
        ("signer", b"uvx --no-config", b"echo uvx --no-config", "ambiguous isolated uvx"),
        ("signer", b"    steps:", b"    other:", "checkout-free runner steps"),
        ("signer", b"setup-uv@" + b"a" * 40, b"setup-uv@v10", "SHA-pinned"),
        ("signer", b'"0.12.10"', b'"latest"', "exact setup-uv"),
        ("signer", b'"0.12.10"', b'"0.12.1\\x30"', "ordinary literal"),
        ("signer", b"version:", b"version-file:", "version"),
        ("signer", b"version:", b'python-version: "3.14"\r\n          version:', "python-version"),
        ("signer", b"version:", b"python-arch: aarch64\r\n          version:", "python-arch"),
        ("signer", b"  sign:", b"  sign:\n    env: {UV_INDEX_URL: 'https://example.invalid'}", "UV_INDEX_URL"),
        ("signer", b"  sign:", b"  sign:\r\n    container: {image: 'python:3.15', env: {UV_INDEX_URL: 'https://example.invalid'}}", "UV_INDEX_URL"),
        ("signer", b"  sign:", b"  sign: &shared\n    name: sign", "unaliased"),
        ("signer", b"  sign:", b"  missing:", "missing"),
        ("caller", b"approve.yml@", b"other.yml@", "approve.yml"),
        ("caller", b"a" * 40, b"v0.1.6", "full commit SHAs"),
        ("caller", b"# v0.1.6", b"# v0.1.7", "different commit"),
        ("caller", b"# v0.1.6", b"# 0.1.7", "different commit"),
        ("caller", b"uses: '", b"uses: &target '", "anchors"),
    ],
)
def test_supplier_workflows_reject_unsafe_targets(workflow_consumer, target, old, new, message, monkeypatch):
    root, caller, signer = workflow_consumer
    monkeypatch.setattr(supplier_workflows, "_probe", lambda *args, **kwargs: pytest.fail("unsafe target reached resolution"))
    path = caller if target == "caller" else signer
    assert old in path.read_bytes()
    path.write_bytes(path.read_bytes().replace(old, new))
    if b"&shared" in new:
        path.write_bytes(path.read_bytes() + b"  another: *shared\r\n")
    before = snapshot(root)
    with pytest.raises(ValueError, match=message):
        python_adoption.plan_python_adoption(config.load(root=root))
    assert snapshot(root) == before


@pytest.mark.parametrize(
    "override",
    [
        {"runner": "uvx", "reusable": "approve.yml"},
        {"runner": "uvx", "path": "../ci.yaml"},
        {"runner": "uvx", "path": "docs/ci.yaml"},
        {"runner": "uvx", "job": "sign*"},
        {"reusable": "sub/approve.yml"},
        {"runner": "uvx"},
    ],
)
def test_supplier_workflow_declarations_are_exact_and_unique(tmp_path, override):
    target = {"path": supplier.SIGNER, "job": "sign"}
    with pytest.raises(ValueError, match="supplier-workflows|relative path"):
        config.parse({"toolchain": {"supplier-workflows": [target | {"runner": "uvx"}, target | override]}}, root=tmp_path)


def test_supplier_workflows_require_uv_pin(workflow_consumer):
    root, _, _ = workflow_consumer
    manifest = root / "pyproject.toml"
    original = manifest.read_bytes()
    assert b"required-version =" in original
    manifest.write_bytes(original.replace(b"required-version =", b"# required-version ="))
    before = snapshot(root)
    with pytest.raises(ValueError, match="required-version"):
        python_adoption.plan_python_adoption(config.load(root=root))
    assert snapshot(root) == before


@pytest.mark.parametrize(("uv_version", "message"), [("0.12.19", "isolated.*0.1.7"), ("0.12.10", "requires uv 0.12.19")])
def test_supplier_workflows_reject_wrong_isolated_resolution(workflow_consumer, monkeypatch, uv_version, message):
    root, _, _ = workflow_consumer
    before = snapshot(root)

    def execute(uv, args, **kwargs):
        return subprocess.CompletedProcess(args, 0, f"uv {uv_version}\n" if args == ["--version"] else "0.1.6\n", "")

    monkeypatch.setattr(supplier_workflows, "run_command", execute)
    with pytest.raises(ValueError, match=message):
        python_adoption.plan_python_adoption(config.load(root=root))
    assert snapshot(root) == before


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("multiline, trailing", [(False, False), (False, True), (True, False), (True, True)])
def test_semgrep_adoption_preserves_override_layout(consumer, capsys, newline, multiline, trailing):
    root, _ = consumer
    manifest = root / "pyproject.toml"
    text = manifest.read_text(encoding="utf-8").replace('"ruff==0.16.9"', '"research-repo-tools[semgrep]==0.1.6"')
    missing = [string_literal(item) for item in semgrep_tool.constraints() if not item.startswith(("wcmatch==", "mcp=="))]
    entries = [
        "'WCMatch == 13.0.2'",
        "\"wheel==0.48.0 ; sys_platform == 'win32'\"",
        "'PyJWT>=2.10'",
        '"mcp==1.30.0"',
    ]
    comma = "," if trailing else ""
    if multiline:
        entries[0] += ",  # advisory [retain] until upstream lifts its pin"
        prefix = "[\n\t" + entries[0] + "\n\t" + ",\n\t".join(entries[1:])
        original = prefix + comma + " # last item\n]"
        expected = prefix + ", # last item\n\t" + ",\n\t".join(missing) + comma + "\n]"
    else:
        prefix = "[ " + ", ".join(entries)
        original = prefix + comma + " ]"
        expected = prefix + ", " + ", ".join(missing) + comma + " ]"
    text = text.replace("package = false", f"package = false\noverride-dependencies = {original} # policy")
    manifest.write_bytes(text.replace("\n", newline).encode())
    before = snapshot(root)
    command = ["--root", str(root), "toolchain", "adopt"]
    assert cli.main([*command, "--dry-run"]) == 0
    preview = capsys.readouterr().out
    assert snapshot(root) == before
    if multiline:
        assert all(f"+\t{item}" in preview for item in missing)
        assert "-\t'WCMatch" not in preview
    else:
        assert f"+override-dependencies = {expected} # policy" in preview
    assert cli.main([*command, "--apply"]) == 0
    assert f"override-dependencies = {expected} # policy\n".replace("\n", newline).encode() in manifest.read_bytes()
    groups = tomllib.loads(manifest.read_bytes().decode())["dependency-groups"]
    assert groups["tooling"] == ["research-repo-tools==0.1.7"]
    assert groups["dev"] == [{"include-group": "tooling"}, "research-repo-tools[semgrep]==0.1.7"]
    after = snapshot(root)
    capsys.readouterr()
    assert cli.main([*command, "--dry-run"]) == 0
    assert "Would update" not in capsys.readouterr().out
    assert cli.main([*command, "--apply"]) == 0
    assert snapshot(root) == after


@pytest.mark.parametrize("first", ["", "'WCMatch == 13.0.2'"])
def test_semgrep_adoption_preserves_an_inline_opening_and_comment(first):
    header = '[dependency-groups]\r\ndev = ["research-repo-tools[semgrep]==0.1.6"]\r\n[tool.uv]\r\n'
    original = f"{header}override-dependencies = [{first}  # keep\r\n]\r\n"
    result = semgrep_tool.adopt_manifest(original)
    prefix = first + "," if first else ""
    assert result.startswith(f"{header}override-dependencies = [{prefix}  # keep\r\n    ")
    assert "\n" not in result.replace("\r\n", "")
    assert semgrep_tool.adopt_manifest(result) == result


def test_semgrep_conflict_rejects_before_resolution(consumer, capsys):
    root, calls = consumer
    manifest = root / "pyproject.toml"
    text = manifest.read_bytes().replace(b"ruff==0.16.9", b"research-repo-tools[semgrep]==0.1.6")
    manifest.write_bytes(text.replace(b"package = false", b'package = false\r\noverride-dependencies=["wcmatch==1"]'))
    before = snapshot(root)
    assert cli.main(["--root", str(root), "toolchain", "adopt", "--apply"]) == 1
    assert "wcmatch==1 conflicts with the shared Semgrep override" in capsys.readouterr().err
    assert not calls and snapshot(root) == before


@pytest.mark.parametrize(
    "command",
    [
        ["setup"],
        ["toolchain", "check"],
        ["toolchain", "python-check"],
        ["python", "check"],
        ["toolchain", "adopt", "--dry-run"],
        ["toolchain", "adopt", "--apply"],
    ],
)
def test_missing_tooling_include_rejects_before_sync(consumer, monkeypatch, capsys, command):
    root, calls = consumer
    manifest = root / "pyproject.toml"
    manifest.write_bytes(
        b'[project]\nname="consumer"\nrequires-python=">=3.15"\n[tool.uv]\nrequired-version="==0.12.19"\n'
        b'[dependency-groups]\ntooling=["research-repo-tools[python-tools]==0.1.7"]\ndev=["research-repo-tools[python-tools,semgrep]==0.1.7"]\n'
    )
    (root / ".python-version").write_bytes(b"3.15\n")
    monkeypatch.setattr(toolchain.Runtime, "inspect", returns([]))
    before = snapshot(root)
    assert cli.main(["--root", str(root), *command]) == 1
    assert '{include-group = "tooling"}' in capsys.readouterr().err
    assert not calls and snapshot(root) == before


def test_dev_only_consumer_can_adopt_and_check(consumer, monkeypatch):
    root, _ = consumer
    manifest = root / "pyproject.toml"
    text = manifest.read_bytes().replace(b'tooling = ["research-repo-tools==0.1.6"]', b"")
    manifest.write_bytes(text.replace(b'{include-group="tooling"}', b'"research-repo-tools[semgrep]==0.1.6"'))
    command = ["--root", str(root), "toolchain"]
    assert cli.main([*command, "adopt", "--apply"]) == 0
    monkeypatch.setattr(toolchain.Runtime, "inspect", returns([]))
    assert cli.main([*command, "check"]) == 0
    assert "tooling" not in tomllib.loads(manifest.read_bytes().decode())["dependency-groups"]


def _write_rust_inputs(root, monkeypatch, sources):
    for name, payload in sources.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    inventory = (*python_adoption.select_files(root), *sources)
    monkeypatch.setattr(python_adoption, "select_files", lambda *_args, **_kwargs: inventory)
    monkeypatch.setattr(toolchain_config, "shared_rust_channel", lambda: "1.101.0")


def test_rust_adoption_trims_root_profiles_independently_of_msrv(consumer, monkeypatch, capsys):
    root, _ = consumer
    manifest = root / "pyproject.toml"
    manifest.write_bytes(manifest.read_bytes().replace(b"inherit-python = true", b"inherit-rust = true"))
    original = (
        b"[package]\r\nrust-version='1.78'\r\n[package.metadata]\r\ntrim-paths='object'\r\n"
        b"[profile.'dev'] # local settings\r\ntrim-paths = 'object' # keep\r\nopt-level=1\r\n"
        b'[profile.release]\r\nlto=true\r\n[profile.bench]\r\ntrim-paths="object"\r\n'
    )
    sources = {"rust-toolchain.toml": b"[toolchain]\nchannel='1.101.0'\n", "Cargo.toml": original, "member/Cargo.toml": b"[package]\n"}
    _write_rust_inputs(root, monkeypatch, sources)
    command = ["--root", str(root), "toolchain", "adopt"]
    before = snapshot(root)
    for mode in ("--dry-run", "--apply"):
        assert cli.main([*command, mode]) == 1
        assert "inherit-rust-msrv = true" in capsys.readouterr().err
        assert snapshot(root) == before

    original = original.replace(b"'1.78'", b"'1.101'")
    (root / "Cargo.toml").write_bytes(original)
    before = snapshot(root)
    assert cli.main([*command, "--dry-run"]) == 0
    preview = capsys.readouterr().out
    assert "Would update: Cargo.toml" in preview and "Would update: rust-toolchain.toml" not in preview
    assert snapshot(root) == before
    assert cli.main([*command, "--apply"]) == 0
    expected = original.replace(b"'object' # keep", b"'all' # keep").replace(b"lto=true", b'trim-paths = "all"\r\nlto=true')
    assert {name: (root / name).read_bytes() for name in sources} == sources | {"Cargo.toml": expected}
    capsys.readouterr()
    assert cli.main([*command, "--dry-run"]) == 0
    assert "Would update" not in capsys.readouterr().out


@pytest.fixture
def helper_project(consumer, monkeypatch):
    root, _ = consumer
    manifest = root / "pyproject.toml"
    manifest.write_bytes(manifest.read_bytes().replace(b"inherit-python = true", b'inherit-rust=true\ninherit-rust-msrv=true\nrust-msrv-projects=["helper"]'))
    _write_rust_inputs(
        root,
        monkeypatch,
        {
            "rust-toolchain.toml": b"[toolchain]\nchannel='1.97.0'\n",
            "dependency-sources.toml": b'schema=1\n[projects.helper]\necosystem="cargo"\ndirectory="helper"\n',
            "Cargo.toml": b"[package]\nrust-version='1.97'\n",
            "helper/Cargo.toml": b"[package]\nrust-version='1.97'\n[workspace]\n",
        },
    )
    return consumer


@pytest.mark.parametrize("mirror", ["clippy.toml", ".clippy.toml", "helper/clippy.toml", "helper/.clippy.toml"])
def test_adoption_rejects_non_file_clippy_inputs_before_resolution(helper_project, capsys, mirror):
    root, calls = helper_project
    (root / mirror).mkdir()
    before = snapshot(root)
    assert cli.main(["--root", str(root), "toolchain", "adopt", "--dry-run"]) == 1
    assert f"requires a regular {mirror} without links" in capsys.readouterr().err
    assert not calls and (root / mirror).is_dir() and snapshot(root) == before


@pytest.mark.parametrize("mirror", ["clippy.toml", "helper/.clippy.toml"])
def test_adoption_checks_ignored_clippy_settings(helper_project, capsys, mirror):
    root, calls = helper_project
    path = root / mirror
    path.write_bytes(b"msrv='1.78'\r\n")
    assert mirror not in python_adoption.select_files(root)
    before = snapshot(root)
    command = ["--root", str(root), "toolchain", "adopt", "--apply"]
    assert cli.main(command) == 1
    assert f"{mirror} msrv='1.78' conflicts with Rust 1.101.0" in capsys.readouterr().err
    assert not calls and snapshot(root) == before

    aligned = b"msrv='1.101' # local\r\n"
    path.write_bytes(aligned)
    assert cli.main(command) == 0
    assert path.read_bytes() == aligned
    assert b"rust-version='1.101.0'" in (root / "helper/Cargo.toml").read_bytes()


@pytest.mark.parametrize(
    "name, phase",
    [
        ("helper/Cargo.toml", "install"),
        ("helper/Cargo.toml", "stage"),
        ("helper/.clippy.toml", "install"),
        ("clippy.toml", "install"),
        ("new.py", "install"),
    ],
)
def test_adoption_preserves_edits_before_publication(helper_project, monkeypatch, capsys, name, phase):
    root, calls = helper_project
    (root / ".venv").mkdir()
    (root / ".venv/pyvenv.cfg").write_bytes(b"previous interpreter\n")
    (root / "clippy.toml").write_bytes(b"msrv='1.101'\n")
    inventory = python_adoption.select_files(root)
    assert "clippy.toml" not in inventory and "helper/.clippy.toml" not in inventory
    before = snapshot(root)
    edit = before.get(name, b"") + b"# local change\r\n"

    def edit_input():
        (root / name).write_bytes(edit)
        if name == "new.py":
            monkeypatch.setattr(python_adoption, "select_files", returns((*inventory, name)))

    if phase == "install":
        monkeypatch.setattr(toolchain.Runtime, "sync", lambda _: edit_input())
    else:
        stage = files._stage_writes

        def stage_then_edit(writes):
            result = stage(writes)
            edit_input()
            return result

        monkeypatch.setattr(files, "_stage_writes", stage_then_edit)

    assert cli.main(["--root", str(root), "toolchain", "adopt", "--apply"]) == 1
    expected = "source inventory changed" if name == "new.py" else f"{name}: source changed"
    assert expected in capsys.readouterr().err
    assert snapshot(root) == {**before, name: edit}
    assert all(cwd != root for _, _, cwd, _ in calls)


def test_secondary_msrv_adoption_and_rollback(consumer, monkeypatch, capsys):
    root, _ = consumer
    manifest = root / "pyproject.toml"
    manifest.write_bytes(
        manifest.read_bytes().replace(
            b"inherit-python = true", b'inherit-python = true\r\ninherit-rust=true\r\ninherit-rust-msrv=true\r\nrust-msrv-projects=["diagnostic","member"]'
        )
    )
    sources = {
        "dependency-sources.toml": (
            b'schema=1\n[projects.root]\necosystem="cargo"\n'
            b'[projects.diagnostic]\necosystem="cargo"\ndirectory="tools/diagnostic"\ncargo-owner="root"\n'
            b'[projects.member]\necosystem="cargo"\ndirectory="member"\n'
            b'[projects.legacy]\necosystem="cargo"\ndirectory="legacy"\ncargo-owner="root"\n'
        ),
        "rust-toolchain.toml": b"[toolchain]\nchannel='1.97.0'\n",
        "Cargo.toml": b"[package]\nrust-version.workspace=true\n[workspace]\nmembers=['member']\n[workspace.package]\nrust-version='1.78' # minimum\n",
        "member/Cargo.toml": b"[package]\nrust-version.workspace = true # inherited\n",
        "tools/diagnostic/Cargo.toml": b'[package]\r\nrust-version = "1.78" # keep\r\n[workspace]\r\n',
        "tools/diagnostic/clippy.toml": b"too-many-arguments-threshold = 8\n",
        "legacy/Cargo.toml": b"[package]\nrust-version='1.70'\n[workspace]\n",
    }
    _write_rust_inputs(root, monkeypatch, sources)
    command = ["--root", str(root), "toolchain", "adopt"]
    before = snapshot(root)
    assert cli.main([*command, "--dry-run"]) == 0
    preview = capsys.readouterr().out
    assert preview.count("Would update: Cargo.toml") == 1
    assert "Would update: tools/diagnostic/Cargo.toml" in preview
    assert '+rust-version = "1.101.0" # keep' in preview
    assert "Would update: legacy/" not in preview and "Would update: member/" not in preview
    assert snapshot(root) == before
    expected = {name: data.replace(b"1.78", b"1.101.0").replace(b"1.97.0", b"1.101.0") for name, data in sources.items()}
    expected["Cargo.toml"] += b'\n[profile.dev]\ntrim-paths = "all"\n\n[profile.release]\ntrim-paths = "all"\n'
    sync = python_adoption._sync

    def fail_after_publication(uv, cwd, *args, **kwargs):
        if cwd == root:
            assert {name: (root / name).read_bytes() for name in sources} == expected
            raise ValueError("failed environment sync")
        return sync(uv, cwd, *args, **kwargs)

    with monkeypatch.context() as failure:
        failure.setattr(python_adoption, "_sync", fail_after_publication)
        assert cli.main([*command, "--apply"]) == 1
        assert "failed environment sync" in capsys.readouterr().err
    assert snapshot(root) == before
    assert cli.main([*command, "--apply"]) == 0
    assert {name: (root / name).read_bytes() for name in sources} == expected
    assert cli.main([*command, "--dry-run"]) == 0
    assert "Would update" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "settings, expected",
    [
        ('rust-msrv-projects=["helper"]', "requires inherit-rust-msrv"),
        ('inherit-rust-msrv=true\nrust-msrv-projects=["helper","helper"]', "distinct, nonempty project names"),
        ('inherit-rust-msrv=true\nrust-msrv-projects=[" "]', "distinct, nonempty project names"),
        ('inherit-rust-msrv=true\nrust-msrv-projects=["helper"]', "requires a tracked dependency-sources.toml"),
    ],
)
def test_secondary_msrv_requires_opt_in_and_declared_projects(consumer, monkeypatch, capsys, settings, expected):
    root, calls = consumer
    manifest = root / "pyproject.toml"
    manifest.write_bytes(manifest.read_bytes().replace(b"inherit-python = true", f"inherit-rust=true\n{settings}".encode()))
    _write_rust_inputs(root, monkeypatch, {"rust-toolchain.toml": b"[toolchain]\nchannel='1.97.0'\n"})
    before = snapshot(root)
    assert cli.main(["--root", str(root), "toolchain", "adopt", "--apply"]) == 1
    assert expected in capsys.readouterr().err
    assert not calls and snapshot(root) == before


@pytest.mark.parametrize(
    "project, expected",
    [
        ("absent", "secondary Cargo project"),
        ("python", "secondary Cargo project"),
        ("root", "secondary Cargo project"),
        ("missing", "missing/Cargo.toml"),
        ("member", "workspace.package.rust-version"),
        ("helper", "helper/clippy.toml msrv"),
        ("invalid", "invalid/.clippy.toml msrv must be a string"),
    ],
)
def test_invalid_msrv_selection_and_clippy_conflict_fail_before_resolution(consumer, monkeypatch, capsys, project, expected):
    root, calls = consumer
    manifest = root / "pyproject.toml"
    manifest.write_bytes(
        manifest.read_bytes().replace(b"inherit-python = true", f'inherit-rust=true\ninherit-rust-msrv=true\nrust-msrv-projects=["{project}"]'.encode())
    )
    sources = {
        "dependency-sources.toml": (
            b'schema=1\n[projects.root]\necosystem="cargo"\n[projects.python]\necosystem="python"\n'
            b'[projects.member]\necosystem="cargo"\ndirectory="member"\n'
            b'[projects.missing]\necosystem="cargo"\ndirectory="missing"\n'
            b'[projects.helper]\necosystem="cargo"\ndirectory="helper"\n'
            b'[projects.invalid]\necosystem="cargo"\ndirectory="invalid"\n'
        ),
        "rust-toolchain.toml": b"[toolchain]\nchannel='1.97.0'\n",
        "Cargo.toml": b"[package]\nrust-version='1.97'\n[workspace]\nmembers=['member']\n",
        "member/Cargo.toml": b"[package]\nrust-version.workspace = true\n",
        "helper/Cargo.toml": b"[package]\nrust-version='1.97'\n[workspace]\n",
        "helper/clippy.toml": b"msrv='1.97' # keep\n",
        "invalid/Cargo.toml": b"[package]\nrust-version='1.97'\n[workspace]\n",
        "invalid/.clippy.toml": b"msrv=197\n",
    }
    _write_rust_inputs(root, monkeypatch, sources)
    before = snapshot(root)
    assert cli.main(["--root", str(root), "toolchain", "adopt", "--apply"]) == 1
    assert expected in capsys.readouterr().err
    assert not calls and snapshot(root) == before
