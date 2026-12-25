"""Owned-installation cleanup and conservative retention on every supported host."""

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from research_repo_tools import cleanup, cli, config, review_clean, toolchain, toolchain_config
from research_repo_tools import toolchain_clean as clean


def consumer(root, *, cargo="2.14.1", rust="1.98.0", python="3.15"):
    root.mkdir(exist_ok=True)
    (root / "pyproject.toml").write_text(
        '[tool.uv]\nrequired-version="==0.12.19"\n'
        f'[tool.research-repo-tools.toolchain.cargo]\ngit-cliff="{cargo}"\n'
        '[tool.research-repo-tools.toolchain.binaries]\ngitleaks="8.30.1"\n',
        encoding="utf-8",
        newline="\n",
    )
    (root / ".python-version").write_bytes(python.encode() + b"\r\n")
    (root / "rust-toolchain.toml").write_text(f'[toolchain]\nchannel="{rust}"\n', encoding="utf-8", newline="\n")
    return config.load(root=root)


@pytest.fixture
def owned(tmp_path, monkeypatch):
    # Resolve macOS's /var alias before checking the no-link ownership boundary.
    tmp_path = tmp_path.resolve()
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv cache"))
    monkeypatch.setenv("RESEARCH_REPO_TOOLS_HOME", str(tmp_path / "owned tools"))
    for name in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "UV_PYTHON_INSTALL_DIR"):
        monkeypatch.delenv(name, raising=False)
    settings = consumer(tmp_path / "consumer")
    runtime = toolchain.Runtime(toolchain_config.load(settings))
    return settings, runtime


def install(path):
    path.mkdir(parents=True, exist_ok=True)
    (path / "sentinel").write_bytes(b"fixture\r\n")
    return path


def test_aggregate_cleanup_shares_preview_apply_and_retention(owned, tmp_path, capsys, monkeypatch):
    pruned = []
    monkeypatch.setattr(cleanup, "_prune", lambda config: pruned.append(config.root))
    settings, runtime = owned
    obsolete = install(runtime.cargo_root(runtime.plan.cargo[0]).with_name("2.13.0"))
    retained = consumer(tmp_path / "retained", cargo="2.13.0")
    shard = settings.root / ".coverage.worker"
    shard.write_bytes(b"old data")
    arguments = ["--root", str(settings.root), "clean", "--keep-root", str(retained.root)]
    assert cli.main([*arguments, "--dry-run"]) == 0
    assert not pruned
    assert shard.read_bytes() == b"old data" and obsolete.is_dir()
    assert "Preview only" in capsys.readouterr().out
    assert cli.main(arguments) == 0
    assert pruned == [settings.root]
    assert not shard.exists() and obsolete.is_dir()
    shard.write_bytes(b"more data")
    assert cli.main(["--root", str(settings.root), "clean", "--apply"]) == 0
    assert not shard.exists() and not obsolete.exists()


def test_aggregate_cleanup_stops_before_deletion_if_coverage_changes(owned, monkeypatch, capsys):
    settings, runtime = owned
    obsolete = install(runtime.cargo_root(runtime.plan.cargo[0]).with_name("2.13.0"))
    shard = settings.root / ".coverage.worker"
    shard.write_bytes(b"old data")
    monkeypatch.setattr(cleanup.coverage_clean, "print_plan", lambda _: shard.write_bytes(b"new coverage data"))
    assert cli.main(["--root", str(settings.root), "clean"]) == 1
    assert "coverage inventory changed" in capsys.readouterr().err
    assert shard.read_bytes() == b"new coverage data"
    assert (obsolete / "sentinel").read_bytes() == b"fixture\r\n"


def test_aggregate_invalid_tool_plan_does_not_remove_coverage(owned, tmp_path):
    settings, _ = owned
    shard = settings.root / ".coverage.worker"
    shard.write_bytes(b"data")
    assert cli.main(["--root", str(settings.root), "clean", "--apply", "--keep-root", str(tmp_path / "missing")]) == 1
    assert shard.read_bytes() == b"data"


def test_aggregate_invalid_coverage_plan_does_not_remove_tools(owned):
    settings, runtime = owned
    obsolete = install(runtime.cargo_root(runtime.plan.cargo[0]).with_name("2.13.0"))
    (settings.root / "coverage").write_bytes(b"not a directory")
    assert cli.main(["--root", str(settings.root), "clean", "--apply"]) == 1
    assert obsolete.is_dir()


def test_retained_roots_versions_compilers_and_unknown_entries(owned, tmp_path):
    settings, runtime = owned
    cargo = runtime.cargo_root(runtime.plan.cargo[0])
    older = install(cargo.with_name("2.13.0"))
    compiler = install(runtime.base / "cargo" / runtime.host / "1.97.0" / "git-cliff" / "2.14.1")
    for path in [
        cargo,
        cargo.with_name("2.14.1-beta.1"),
        cargo.with_name("2.14.1+build"),
        cargo.with_name("2.15.0"),
        cargo.with_name("unrecognized"),
        cargo.parent.parent / "undeclared" / "1.0.0",
        runtime.base / "cargo" / "other-host" / "1.96.0" / "git-cliff" / "2.12.0",
    ]:
        install(path)
    assert {entry.path for entry in clean.plan_clean(settings).removals} == {older, compiler}
    retained = consumer(tmp_path / "retained", cargo="2.13.0", rust="1.97.0")
    assert clean.plan_clean(settings, keep_roots=(retained.root,)).removals == ()


@pytest.mark.parametrize("change", ["declaration", "replacement", "inventory"])
def test_stale_plan_refuses_before_deleting_anything(owned, change):
    settings, runtime = owned
    stale = install(runtime.cargo_root(runtime.plan.cargo[0]).with_name("2.13.0"))
    plan = clean.plan_clean(settings)
    if change == "declaration":
        (settings.root / ".python-version").write_bytes(b"3.15.1\n")
    elif change == "replacement":
        # Keep the original inode allocated so inode reuse cannot mask replacement.
        stale.rename(stale.with_name("retired"))
        install(stale)
    else:
        install(stale.with_name("2.12.0"))
    with pytest.raises(ValueError, match="changed"):
        clean.apply_clean(plan, settings)
    assert stale.is_dir()


@pytest.mark.parametrize("link_type", ["is_symlink", "is_junction"])
def test_linked_installation_boundary_refused(owned, monkeypatch, link_type):
    settings, runtime = owned
    stale = install(runtime.cargo_root(runtime.plan.cargo[0]).with_name("2.13.0"))
    original = getattr(Path, link_type)
    monkeypatch.setattr(Path, link_type, lambda path: path == stale or original(path))
    with pytest.raises(ValueError, match="links or junctions"):
        clean.plan_clean(settings)
    assert stale.is_dir()


def test_locked_windows_directory_reports_partial_progress(owned, monkeypatch):
    settings, runtime = owned
    stale = install(runtime.cargo_root(runtime.plan.cargo[0]).with_name("2.13.0"))
    plan = clean.plan_clean(settings)

    def locked(_path):
        raise PermissionError("file is being used by another process")

    monkeypatch.setattr(clean.shutil, "rmtree", locked)
    with pytest.raises(RuntimeError, match="earlier removals remain applied; close processes"):
        clean.apply_clean(plan, settings)
    assert stale.is_dir()


def test_rust_uses_private_manager_and_preserves_default_and_other_hosts(owned, monkeypatch):
    settings, runtime = owned
    home = runtime.manager / "toolchains"
    old = install(home / "toolchains" / f"1.96.0-{runtime.host}")
    default = install(home / "toolchains" / f"1.97.0-{runtime.host}")
    for name in (f"1.98.0-{runtime.host}", f"1.99.0-{runtime.host}", "1.95.0-other-host", "nightly"):
        install(home / "toolchains" / name)
    (home / "settings.toml").write_text(f'default_toolchain="{default.name}"\n', encoding="utf-8", newline="\n")
    runtime.rustup.parent.mkdir(parents=True)
    runtime.rustup.write_bytes(b"mock manager")
    calls = []

    def uninstall(command, args, **kwargs):
        calls.append(args)
        assert Path(command) == runtime.rustup
        assert args == ["toolchain", "uninstall", old.name]
        assert kwargs["env"]["RUSTUP_HOME"] == str(home)
        assert kwargs["env"]["CARGO_HOME"] == str(runtime.manager / "cargo")
        assert "RUSTUP_TOOLCHAIN" not in kwargs["env"]
        shutil.rmtree(old)

    monkeypatch.setattr(clean, "run_safe_command", uninstall)
    monkeypatch.setenv("RUSTUP_TOOLCHAIN", "unrelated")
    plan = clean.plan_clean(settings)
    assert [entry.path for entry in plan.removals] == [old]
    assert calls == []
    clean.apply_clean(plan, settings)
    assert not old.exists() and default.is_dir() and len(calls) == 1


@pytest.fixture
def python_inventory(owned, tmp_path, monkeypatch):
    settings, runtime = owned
    host_os = {"apple-darwin": "macos", "unknown-linux-gnu": "linux", "pc-windows-msvc": "windows"}
    system = next(value for suffix, value in host_os.items() if runtime.host.endswith(suffix))
    arch = runtime.host.split("-", 1)[0]
    entries = []
    for version in ("3.13.7", "3.15.1", "3.16.0"):
        key = f"cpython-{version}-{system}-{arch}-none"
        directory = install(runtime.base / "python" / key)
        entries.append(dict(key=key, version=version, path=str(directory / "sentinel"), os=system, arch=arch, implementation="cpython", variant="default"))
    tools = tmp_path.resolve() / "uv tools"
    tools.mkdir()
    calls = []
    monkeypatch.setattr(toolchain.Runtime, "uv_status", lambda self: toolchain.Status("uv", "0.12.19", "0.12.19", "mock-uv", True))

    def uv(command, args, **kwargs):
        assert command == "mock-uv"
        calls.append((args, kwargs))
        if args[:2] == ["python", "list"]:
            assert kwargs["env"]["UV_PYTHON_INSTALL_DIR"] == str(runtime.base / "python")
            output = json.dumps(entries)
        elif args[:2] == ["tool", "dir"]:
            output = str(tools)
        else:
            raise AssertionError(args)
        return subprocess.CompletedProcess([], 0, output, "")

    monkeypatch.setattr(clean, "run_safe_command", uv)
    return settings, runtime, entries, tools, calls


def test_python_private_inventory_and_removal_without_global_uv_uninstall(python_inventory):
    settings, runtime, entries, _, calls = python_inventory
    old = runtime.base / "python" / entries[0]["key"]
    plan = clean.plan_clean(settings)
    assert [entry.path for entry in plan.removals] == [old]
    assert not any("uninstall" in args for args, _ in calls)
    clean.apply_clean(plan, settings)
    assert not old.exists()
    assert clean.plan_clean(settings).removals == ()
    assert not any("uninstall" in args for args, _ in calls)


@pytest.mark.parametrize("protection", ["project", "active", "override", "tool", "running", "outside", "variant", "architecture"])
def test_python_references_and_nonowned_interpreters_preserved(python_inventory, monkeypatch, protection):
    settings, runtime, entries, tools, _ = python_inventory
    interpreter = Path(entries[0]["path"])
    if protection in {"project", "active", "override", "tool"}:
        environment = settings.root / ".venv" if protection == "project" else (tools if protection == "tool" else settings.root) / "using old python"
        environment.mkdir()
        (environment / "pyvenv.cfg").write_text(f"home = {interpreter.parent}\r\n", encoding="utf-8", newline="")
        if protection in {"active", "override"}:
            monkeypatch.setenv("VIRTUAL_ENV" if protection == "active" else "UV_PROJECT_ENVIRONMENT", str(environment))
    elif protection == "running":
        monkeypatch.setattr(clean.sys, "base_prefix", str(interpreter.parent))
    elif protection == "outside":
        entries[0]["path"] = str(settings.root / "user-owned-python")
    elif protection == "variant":
        entries[0]["variant"] = "freethreaded"
    else:
        entries[0]["arch"] = "other"
    assert clean.plan_clean(settings).removals == ()
    assert interpreter.exists()


@pytest.mark.parametrize("malformation", ["relative", "key", "metadata", "array"])
def test_python_ambiguous_inventory_refuses_cleanup(python_inventory, malformation):
    settings, _, entries, tools, _ = python_inventory
    if malformation == "relative":
        entries[0]["path"] = "relative/python"
    elif malformation == "key":
        entries[0]["key"] = "../escape"
    elif malformation == "metadata":
        environment = tools / "unidentifiable"
        environment.mkdir()
        (environment / "pyvenv.cfg").write_bytes(b"home = relative\n")
    else:
        entries.append("invalid entry")
    with pytest.raises(ValueError):
        clean.plan_clean(settings)


def test_new_python_install_default_and_explicit_override(owned, monkeypatch):
    _, runtime = owned
    monkeypatch.setattr(runtime, "uv_status", lambda: toolchain.Status("uv", "", "missing", "", False))
    assert runtime._environment()["UV_PYTHON_INSTALL_DIR"] == str(runtime.base / "python")
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", str(runtime.plan.root / "user Python"))
    assert runtime._environment()["UV_PYTHON_INSTALL_DIR"] == str(runtime.plan.root / "user Python")


def test_python_minor_retains_newest_patch_and_other_consumers_exact_pin(python_inventory, tmp_path):
    settings, runtime, entries, _, _ = python_inventory
    latest = dict(entries[1], version="3.15.7", key=entries[1]["key"].replace("3.15.1", "3.15.7"))
    latest["path"] = str(install(runtime.base / "python" / latest["key"]) / "sentinel")
    entries.append(latest)
    assert {entry.path for entry in clean.plan_clean(settings).removals} == {Path(item["path"]).parent for item in entries[:2]}
    retained = consumer(tmp_path / "retained", python="3.15.1")
    assert {entry.path for entry in clean.plan_clean(settings, keep_roots=(retained.root,)).removals} == {Path(entries[0]["path"]).parent}


@pytest.mark.parametrize("link_type", ["is_symlink", "is_junction"])
def test_python_unrecognized_alias_target_is_preserved(python_inventory, monkeypatch, link_type):
    settings, runtime, entries, _, _ = python_inventory
    old = Path(entries[0]["path"]).parent
    alias = install(runtime.base / "python" / "minor alias")
    original_link = getattr(Path, link_type)
    original_resolve = Path.resolve
    monkeypatch.setattr(Path, link_type, lambda path: path == alias or original_link(path))
    monkeypatch.setattr(Path, "resolve", lambda path, **kwargs: old if path == alias else original_resolve(path, **kwargs))
    assert clean.plan_clean(settings).removals == ()


def _review(home, root, index, **overrides):
    run = home / "review-runs" / f"{index:032x}"
    install(run / "proof" / "nested")
    record = {
        "schema": "research-repo-tools/finished-review/v1",
        "run": run.name,
        "checkout": str(root),
        "commit": "a" * 40,
        "handoff": None,
        **overrides,
    }
    (run / "finished.json").write_bytes(json.dumps(record).encode())
    return run


def test_proof_checkout_cannot_authorize_deletion_through_aliased_home(owned, monkeypatch):
    _, runtime = owned
    hop = runtime.base / "hop"
    hop.mkdir(parents=True)
    home = hop / ".."
    checkout = runtime.base / "review-runs" / f"{1:032x}" / "proof/nested"
    run = _review(home, checkout, 1)
    assert checkout.samefile(run / "proof/nested")
    monkeypatch.setattr(review_clean, "_head", lambda _: "b" * 40)
    plan = review_clean.plan_clean(home)
    assert plan == ()
    review_clean.apply_clean(plan)
    assert (run / "finished.json").is_file()
    assert (checkout / "sentinel").read_bytes() == b"fixture\r\n"


def test_review_cleanup_requires_the_git_toplevel(owned, monkeypatch, capsys):
    settings, runtime = owned
    nested = settings.root / "nested"
    nested.mkdir()
    stale = _review(runtime.base, settings.root, 1)
    retained = _review(runtime.base, nested, 2)
    monkeypatch.setattr(review_clean, "git_context", lambda root: (root / "git", {}))

    def head(git, args, *, cwd, **kwargs):
        assert cwd in (settings.root, nested)
        assert "--show-toplevel" in args
        return subprocess.CompletedProcess(args, 0, os.fsencode(settings.root) + b"\n" + b"b" * 40 + b"\n")

    monkeypatch.setattr(review_clean, "run_command_bytes", head)
    review_clean.apply_clean(review_clean.plan_clean(runtime.base))
    assert "not the repository root" in capsys.readouterr().out
    assert not stale.exists()
    assert (retained / "finished.json").is_file()
    assert (retained / "proof/nested/sentinel").is_file()


def test_shared_review_store_uses_each_checkout_and_verified_handoff(owned, monkeypatch, capsys):
    settings, runtime = owned
    other = consumer(settings.root.parent / "other repo").root
    heads = {settings.root: "b" * 40, other: "a" * 40}
    monkeypatch.setattr(review_clean, "_head", heads.__getitem__)
    monkeypatch.setattr(cleanup, "_prune", lambda _: None)
    stale = _review(runtime.base, settings.root, 0)
    current = _review(runtime.base, other, 1)
    handoff = {"from": "a" * 40, "to": heads[settings.root], "verified": True}
    transferred = _review(runtime.base, settings.root, 2, handoff=handoff)
    held = _review(runtime.base, settings.root, 3)
    (held / "lease").mkdir()
    args = ["--root", str(settings.root), "clean"]
    assert cli.main([*args, "--dry-run"]) == 0
    preview = capsys.readouterr().out
    assert f"Would remove review: {stale}" in preview and stale.exists()
    assert "Shared uv cache" in preview and "uv cache prune" in preview
    assert cli.main(args) == 0
    assert f"Removed review: {stale}" in capsys.readouterr().out
    assert not stale.exists() and current.exists() and held.exists() and transferred.exists()
    assert cli.main(args) == 0
    assert current.exists() and held.exists() and transferred.exists()
    heads[settings.root] = "c" * 40
    heads[other] = "b" * 40
    assert cli.main(args) == 0
    assert not current.exists() and not transferred.exists() and held.exists()


@pytest.mark.parametrize("change", ["lease", "head", "file", "marker", "deleted", "unreadable", "replaced"])
def test_review_rechecks_before_deletion(owned, monkeypatch, change):
    settings, runtime = owned
    run = _review(runtime.base, settings.root, 1)
    proof = run / "proof/nested/sentinel"
    marker = run / "finished.json"
    monkeypatch.setattr(review_clean, "_head", lambda _: "b" * 40)
    plan = review_clean.plan_clean(runtime.base)
    assert [item.path for item in plan] == [run]
    if change == "lease":
        (run / "lease").mkdir()
    elif change == "head":
        monkeypatch.setattr(review_clean, "_head", lambda _: "c" * 40)
    elif change == "file":
        proof.write_bytes(b"new proof")
    elif change == "marker":
        marker.write_bytes(marker.read_bytes() + b" ")
    elif change == "deleted":
        marker.unlink()
    elif change == "replaced":
        run.rename(run.with_name("original"))
        _review(runtime.base, settings.root, 1)
    else:

        def unavailable(_):
            raise PermissionError

        monkeypatch.setattr(review_clean, "_head", unavailable)
    review_clean.apply_clean(plan)
    assert proof.is_file()
    assert (run / "lease").exists() == (change == "lease")


def test_review_cleanup_preserves_proof_changed_after_lease(owned, monkeypatch):
    settings, runtime = owned
    run = _review(runtime.base, settings.root, 1)
    monkeypatch.setattr(review_clean, "_head", lambda _: "b" * 40)
    plan = review_clean.plan_clean(runtime.base)
    marker = run / "finished.json"
    proof = run / "proof/nested/sentinel"
    unlink = Path.unlink

    def change_proof(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if path == marker:
            assert (run / "lease").is_dir()
            proof.write_bytes(b"new proof after lease")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", change_proof)
        with pytest.raises(ValueError, match="review file changed during cleanup"):
            review_clean.apply_clean(plan)
    assert proof.read_bytes() == b"new proof after lease"
    assert not marker.exists() and not (run / "lease").exists()


@pytest.mark.parametrize("relative", ["proof/nested/sentinel", "finished.json"])
def test_read_only_review_entries_are_removable_after_revalidation(owned, monkeypatch, relative):
    settings, runtime = owned
    run = _review(runtime.base, settings.root, 1)
    monkeypatch.setattr(review_clean, "_head", lambda _: "b" * 40)
    target = run / relative
    target.chmod(stat.S_IREAD)
    plan = review_clean.plan_clean(runtime.base)
    assert len(plan) == 1 and not target.stat().st_mode & stat.S_IWRITE
    unlink = Path.unlink

    def windows_unlink(path, *args, **kwargs):
        if path == target and not path.stat().st_mode & stat.S_IWRITE:
            raise PermissionError("cannot delete a read-only file")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", windows_unlink)
        review_clean.apply_clean(plan)
    assert not run.exists()


@pytest.mark.parametrize("fail_marker", [True, False])
def test_failed_review_deletion_preserves_permissions_and_completion_state(owned, monkeypatch, fail_marker):
    settings, runtime = owned
    run = _review(runtime.base, settings.root, 1)
    monkeypatch.setattr(review_clean, "_head", lambda _: "b" * 40)
    marker = run / "finished.json"
    proof = run / "proof/nested/sentinel"
    earlier = proof.with_name("first")
    earlier.write_bytes(b"original")
    target = marker if fail_marker else proof
    target.chmod(stat.S_IREAD)
    plan = review_clean.plan_clean(runtime.base)
    assert len(plan) == 1
    unlink = Path.unlink

    def locked(path, *args, **kwargs):
        if path == target:
            raise PermissionError("file in use")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", locked)
        with pytest.raises(PermissionError, match="file in use"):
            review_clean.apply_clean(plan)
    assert marker.exists() == earlier.exists() == fail_marker
    assert proof.is_file() and not (run / "lease").exists()
    assert not target.stat().st_mode & stat.S_IWRITE
    if not fail_marker:
        assert review_clean.plan_clean(runtime.base) == ()


@pytest.mark.parametrize("interrupt_at", ["chmod", "unlink"])
def test_interrupted_review_cleanup_restores_read_only_file(owned, monkeypatch, interrupt_at):
    settings, runtime = owned
    run = _review(runtime.base, settings.root, 1)
    monkeypatch.setattr(review_clean, "_head", lambda _: "b" * 40)
    marker = run / "finished.json"
    marker.chmod(stat.S_IREAD)
    plan = review_clean.plan_clean(runtime.base)
    chmod = Path.chmod

    def change_mode(path, mode, **kwargs):
        chmod(path, mode, **kwargs)
        if mode & stat.S_IWRITE and interrupt_at == "chmod":
            raise KeyboardInterrupt

    def interrupt(path):
        assert path == marker and path.stat().st_mode & stat.S_IWRITE
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(Path, "chmod", change_mode)
        patch.setattr(Path, "unlink", interrupt)
        with pytest.raises(KeyboardInterrupt):
            review_clean.apply_clean(plan)
    assert not marker.stat().st_mode & stat.S_IWRITE
    assert not (run / "lease").exists()


def test_review_cleanup_preserves_primary_error_when_recovery_fails(owned, monkeypatch):
    settings, runtime = owned
    run = _review(runtime.base, settings.root, 1)
    monkeypatch.setattr(review_clean, "_head", lambda _: "b" * 40)
    marker = run / "finished.json"
    marker.chmod(stat.S_IREAD)
    plan = review_clean.plan_clean(runtime.base)
    chmod = Path.chmod

    def change_mode(path, mode, **kwargs):
        if not mode & stat.S_IWRITE:
            raise PermissionError("restore denied")
        chmod(path, mode, **kwargs)

    def blocked(path):
        raise PermissionError("unlink denied" if path == marker else "lease busy")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "chmod", change_mode)
        patch.setattr(Path, "unlink", blocked)
        patch.setattr(Path, "rmdir", blocked)
        with pytest.raises(PermissionError, match="unlink denied") as caught:
            review_clean.apply_clean(plan)
    assert any("restore denied" in note for note in caught.value.__notes__)
    assert any("lease busy" in note for note in caught.value.__notes__)
    assert marker.is_file() and (run / "lease").is_dir()


def test_review_and_cache_diagnostics_redact_credentials(owned, capsys, monkeypatch):
    settings, runtime = owned
    token = "ghp_exampleCredential"
    _review(runtime.base, settings.root, 1, **{token: True})
    assert review_clean.plan_clean(runtime.base) == ()
    diagnostic = capsys.readouterr().out
    assert "Skip review" in diagnostic and token not in diagnostic

    def prune(*args, **kwargs):
        return subprocess.CompletedProcess(args, 0, f"pruned {token}\n", "warning https://user:pass@example.org/cache\n")

    monkeypatch.setattr(cleanup, "run_command", prune)
    cleanup._prune(settings)
    output = capsys.readouterr()
    assert "pruned" in output.out and token not in output.out
    assert "warning" in output.err and "user:pass" not in output.err


def test_incomplete_or_inconsistent_review_ownership_never_confers_deletion(owned, monkeypatch):
    settings, runtime = owned
    monkeypatch.setattr(review_clean, "_head", lambda _: "b" * 40)
    for index, fields in enumerate(
        [
            {"run": "0" * 31 + "1"},
            {"checkout": str(settings.root / "missing")},
            {"checkout": "relative"},
            {"schema": "unknown"},
            {"commit": "not a commit"},
            {"commit": "a" * 64, "handoff": {"from": "a" * 64, "to": "c" * 40, "verified": True}},
            {"handoff": {"from": "a" * 40, "to": "c" * 40, "verified": 1}},
            {"handoff": {"from": "c" * 40, "to": "b" * 40, "verified": True}},
            {"active": True},
        ]
    ):
        _review(runtime.base, settings.root, index, **fields)
    oversized = _review(runtime.base, settings.root, 10) / "finished.json"
    oversized.write_bytes(oversized.read_bytes().ljust(16385))
    active = _review(runtime.base, settings.root, 11)
    (active / "finished.json").unlink()
    marker = _review(runtime.base, settings.root, 12) / "finished.json"
    marker.write_bytes(b'{"commit":"x",' + marker.read_bytes()[1:])
    assert review_clean.plan_clean(runtime.base) == ()


def test_review_cleanup_rejects_directory_aliases(owned, monkeypatch):
    from tests.fixtures import link_directory

    settings, runtime = owned
    alias = settings.root.parent / "alias"
    monkeypatch.setattr(review_clean, "_head", lambda _: "b" * 40)
    link_directory(alias, settings.root)
    _review(runtime.base, alias, 1)
    run = _review(runtime.base, settings.root, 2)
    link_directory(run / "proof/alias", settings.root)
    assert review_clean.plan_clean(runtime.base) == ()


def test_cache_pruning_uses_the_configured_uv_under_the_consumer_root(owned, monkeypatch):
    settings, _ = owned
    manifest = settings.root / "pyproject.toml"
    manifest.write_bytes(manifest.read_bytes() + b'[tool.research-repo-tools.deps]\nuv="custom tools/uv"\n')
    calls = []

    def prune(command, args, *, cwd, **kwargs):
        calls.append((command, args, cwd))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(cleanup, "run_command", prune)
    assert cli.main(["--root", str(settings.root), "clean"]) == 0
    assert calls == [(str(settings.root / "custom tools/uv"), ["cache", "prune"], settings.root)]


@pytest.mark.parametrize("failure", [True, False])
def test_uv_busy_and_unavailable_fail_clearly(owned, monkeypatch, capsys, failure):
    settings, _ = owned

    def prune(command, args, *, cwd, env, **kwargs):
        assert command == "uv" and args == ["cache", "prune"] and cwd == settings.root
        assert env["UV_CACHE_DIR"] == str(settings.root.parent / "uv cache")
        if failure:
            raise FileNotFoundError("uv")
        return subprocess.CompletedProcess(args, 1, "", "cache lock timed out")

    monkeypatch.setattr(cleanup, "run_command", prune)
    assert cli.main(["--root", str(settings.root), "clean"]) == 1
    diagnostic = capsys.readouterr().err
    assert "Shared uv cache" in diagnostic
    assert "unavailable" in diagnostic if failure else "cache lock timed out" in diagnostic
