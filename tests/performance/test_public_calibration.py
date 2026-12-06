"""Run the installed calibration contracts in the source suite."""

from unittest.mock import call, patch

import pytest

from research_repo_tools.calibration_series import Series
from tests.performance.public_calibration_consumer import TestCalibration as TestCalibration


def test_session_cooldown_and_consecutive_readiness(tmp_path):
    policy = Series.parse(
        {
            "reference-cooldown": 45,
            "trial-cooldown": 30,
            "interval": 2,
            "consecutive": 2,
            "readiness": [{"command": ["sensor"], "matches": "^quiet$"}],
        }
    )
    for name, cooldown in (("reference-1", []), ("reference-2", [call(45)]), ("trial-1", [call(30)])):
        with (
            patch("research_repo_tools.calibration_series.capture", side_effect=[b"quiet", b"busy", b"quiet", b"quiet"]) as probe,
            patch("research_repo_tools.calibration_series.time.sleep") as sleep,
        ):
            readings = policy.prepare(tmp_path, name, {})
            assert probe.call_count == 4
            assert sleep.call_args_list == [*cooldown, call(2), call(2), call(2)]
            assert readings == [["quiet"], ["quiet"]]
            policy.verify(readings)
            with pytest.raises(ValueError, match="host readiness"):
                policy.verify([["busy"], ["quiet"]])
