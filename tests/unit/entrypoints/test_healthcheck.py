import os
import time
from pathlib import Path

import pytest

from real_estate_price_tracking_systems.entrypoints.healthcheck import main
from real_estate_price_tracking_systems.infrastructure.config import load_settings
from real_estate_price_tracking_systems.infrastructure.observability.metrics import Heartbeat


@pytest.fixture(autouse=True)
def heartbeat_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HEARTBEAT_DIR", str(tmp_path))
    load_settings.cache_clear()
    yield tmp_path
    load_settings.cache_clear()


def test_a_fresh_heartbeat_is_healthy(
    heartbeat_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    Heartbeat("scheduler", str(heartbeat_dir), min_interval=0).beat()

    assert main(["scheduler"]) == 0
    assert "scheduler: ok" in capsys.readouterr().out


def test_a_process_that_never_beat_is_unhealthy(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["bronze"]) == 1
    assert "no heartbeat yet" in capsys.readouterr().err


def test_a_stale_heartbeat_is_unhealthy(
    heartbeat_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    Heartbeat("dlq", str(heartbeat_dir), min_interval=0).beat()
    old = time.time() - 600
    os.utime(heartbeat_dir / "realestate-dlq.heartbeat", (old, old))

    assert main(["dlq"]) == 1
    assert "(> 120s)" in capsys.readouterr().err
    assert main(["dlq", "--max-age", "900"]) == 0  # the threshold is configurable
