"""Inspect native virtual environment paths and configuration without running the interpreter."""

import io
import os
import platform
import re
import sys
from pathlib import Path

from packaging.version import InvalidVersion, Version


def environment_scripts(environment: Path) -> Path:
    """Return the native virtual environment's executable directory."""
    return environment / ("Scripts" if os.name == "nt" else "bin")


def environment_python(environment: Path) -> Path:
    """Locate the interpreter inside the environment without following its symlink."""
    return environment_scripts(environment) / ("python.exe" if os.name == "nt" else "python")


def environment_site_packages(environment: Path) -> Path:
    """Locate the single native package directory without running the project's interpreter."""
    candidates = [environment / "Lib/site-packages"] if os.name == "nt" else (environment / "lib").glob("python*/site-packages")
    sites = [site for site in candidates if site.is_dir()]
    if len(sites) != 1:
        raise ValueError(f"expected one native site-packages directory at {environment}; recreate the environment from its declared lock")
    return sites[0]


def configuration_fields(configuration: str) -> dict[str, str]:
    """Normalize native keys and reject ambiguous repeated settings."""
    fields: dict[str, str] = {}
    # Match site.py's universal newlines and lower(), not Unicode casefolding
    # or splitlines(), which recognize extra keys or line boundaries.
    for line in io.StringIO(configuration, newline=None):
        key, separator, value = line.partition("=")
        if separator:
            key, value = key.strip().lower(), value.strip()
            if key in fields:
                raise ValueError("pyvenv.cfg contains duplicate settings")
            fields[key] = value
    return fields


def isolated_configuration(configuration: str) -> dict[str, str]:
    """Parse virtual environment settings and require explicit isolation from system site packages."""
    fields = configuration_fields(configuration)
    if fields.get("include-system-site-packages", "").lower() != "false":
        raise ValueError("pyvenv.cfg requires include-system-site-packages explicitly set to false")
    return fields


def configuration_version(value: str) -> Version:
    """Parse PEP 440 versions and virtualenv's dotted sys.version_info tuple."""
    if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+\.(alpha|beta|candidate|final)\.[0-9]+", value):
        release, level, serial = value.rsplit(".", 2)
        if level == "final" and serial != "0":
            raise ValueError("invalid final Python version in pyvenv.cfg")
        value = release if level == "final" else release + {"alpha": "a", "beta": "b", "candidate": "rc"}[level] + serial
    try:
        return Version(value)
    except InvalidVersion as error:
        raise ValueError("invalid Python version in pyvenv.cfg") from error


def matches_running_python(fields: dict[str, str], *, require_base: bool = False) -> bool:
    """Compare static venv fields with the trusted interpreter without running project code."""
    base_home = Path(getattr(sys, "_base_executable", sys.executable)).resolve().parent
    home = Path(fields.get("home", ""))
    shared = home.is_absolute() and home.is_dir() and home.samefile(base_home)
    if require_base and (not shared or fields.get("implementation", platform.python_implementation()).lower() != platform.python_implementation().lower()):
        return False
    versions = [fields[key] for key in ("version_info", "version") if key in fields]
    # uv can record major.minor even when the managed interpreter has a patch release.
    return bool(versions) and all(
        configuration_version(value) == Version(platform.python_version()) or shared and value == f"{sys.version_info.major}.{sys.version_info.minor}"
        for value in versions
    )
