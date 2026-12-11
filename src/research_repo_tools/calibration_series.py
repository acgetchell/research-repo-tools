"""Declared cooldowns and host readiness checks at calibration session boundaries."""

import re
import time
from dataclasses import dataclass
from pathlib import Path

from research_repo_tools._calibration_process import capture
from research_repo_tools.command_timing import _argv, _deadline, _integer
from research_repo_tools.evidence import _object, _string
from research_repo_tools.publication_config import _table


@dataclass(frozen=True, slots=True)
class Probe:
    """A native command and the regular expression its UTF-8 output must match."""

    command: tuple[str, ...]
    pattern: re.Pattern[str]


@dataclass(frozen=True, slots=True)
class Series:
    """Cooldowns in seconds and the consecutive probe readings required before each session."""

    reference_cooldown: float
    trial_cooldown: float
    probes: tuple[Probe, ...]
    consecutive: int
    interval: float
    timeout: float

    @classmethod
    def parse(cls, raw: object) -> Series:
        """Compile readiness expressions and validate the declared polling and cooldown intervals."""
        table = _table(raw, "series", set(), {"reference-cooldown", "trial-cooldown", "readiness", "consecutive", "interval", "timeout"})

        def cooldown(key: str) -> float:
            value = table.get(key, 0)
            return 0.0 if type(value) in (int, float) and value == 0 else _deadline(value)

        probes = []
        rows = table.get("readiness", [])
        if not isinstance(rows, list):
            raise ValueError("series readiness must be an array of probes")
        for value in rows:
            row = _object(value, "readiness probe", {"command", "matches"})
            try:
                pattern = re.compile(_string(row["matches"], "readiness pattern"))
            except re.error as error:
                raise ValueError(f"invalid readiness pattern: {error}") from error
            probes.append(Probe(_argv(row["command"]), pattern))
        return cls(
            cooldown("reference-cooldown"),
            cooldown("trial-cooldown"),
            tuple(probes),
            _integer(table.get("consecutive", 1), "consecutive readings", 1, 100),
            _deadline(table.get("interval", 1)),
            _deadline(table.get("timeout", 300)),
        )

    def prepare(self, root: Path, name: str, env: dict[str, str]) -> list[list[str]]:
        """Wait for the session cooldown and return consecutive matching probe readings in declaration order.

        The first reference session skips the cooldown. An empty probe list yields
        no readings. The readiness timeout starts after the cooldown.
        """
        if name != "reference-1":
            time.sleep(self.reference_cooldown if name.startswith("reference-") else self.trial_cooldown)
        readings: list[list[str]] = []
        deadline = time.monotonic() + self.timeout
        while self.probes and len(readings) < self.consecutive:
            outputs = []
            for probe in self.probes:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError(f"host readiness timed out before {name}")
                outputs.append(capture(root, probe.command, env, remaining).decode("utf-8"))
            if self._ready(outputs):
                readings.append(outputs)
            else:
                readings.clear()
            if len(readings) < self.consecutive:
                time.sleep(min(self.interval, max(0.0, deadline - time.monotonic())))
        return readings

    def _ready(self, outputs: list[str]) -> bool:
        return len(outputs) == len(self.probes) and all(
            isinstance(output, str) and probe.pattern.search(output) for probe, output in zip(self.probes, outputs, strict=True)
        )

    def verify(self, readings: object) -> None:
        """Require exactly the declared number of consecutive matching readings, or an empty list when no probes are configured."""
        if (
            not isinstance(readings, list)
            or len(readings) != (self.consecutive if self.probes else 0)
            or not all(isinstance(row, list) and self._ready(row) for row in readings)
        ):
            raise ValueError("session lacks the declared consecutive host readiness readings")
