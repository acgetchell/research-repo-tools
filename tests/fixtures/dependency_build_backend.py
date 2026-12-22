"""Offline PEP 517 backends for prebuilt wheels and source releases."""

import subprocess
from pathlib import Path
from shutil import copyfile


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    (wheel,) = Path(__file__).parent.glob("*.whl")
    copyfile(wheel, Path(wheel_directory) / wheel.name)
    return wheel.name


build_editable = build_wheel


class UvBuild:
    """Use the runner's uv to build a real sdist and wheel without registry dependencies."""

    @staticmethod
    def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
        return subprocess.check_output(["uv", "build-backend", "build-wheel", wheel_directory], text=True).strip()

    @staticmethod
    def build_sdist(sdist_directory, config_settings=None):
        return subprocess.check_output(["uv", "build-backend", "build-sdist", sdist_directory], text=True).strip()
