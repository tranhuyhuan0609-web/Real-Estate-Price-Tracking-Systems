"""Heartbeat files and the metrics server switch."""

import os
import time
from pathlib import Path

from real_estate_price_tracking_systems.infrastructure.observability import metrics
from real_estate_price_tracking_systems.infrastructure.observability.metrics import (
    HEARTBEAT,
    Heartbeat,
    heartbeat_age,
    start_metrics_server,
)


def test_a_beat_writes_the_file_and_the_gauge(tmp_path: Path) -> None:
    beat = Heartbeat("worker", str(tmp_path), min_interval=0)
    beat.beat()

    assert (tmp_path / "realestate-worker.heartbeat").read_text().strip().isdigit()
    assert abs(HEARTBEAT.labels("worker")._value.get() - time.time()) < 5
    age = heartbeat_age("worker", str(tmp_path))
    assert age is not None and age < 5


def test_beats_are_rate_limited(tmp_path: Path) -> None:
    beat = Heartbeat("limited", str(tmp_path), min_interval=3600)
    beat.beat()
    path = tmp_path / "realestate-limited.heartbeat"
    old = time.time() - 1000
    os.utime(path, (old, old))

    beat.beat()  # within the interval: no write, so the file stays old

    age = heartbeat_age("limited", str(tmp_path))
    assert age is not None and age > 900


def test_a_process_that_never_beat_has_no_age(tmp_path: Path) -> None:
    assert heartbeat_age("ghost", str(tmp_path)) is None


def test_an_unwritable_directory_never_breaks_the_worker(tmp_path: Path) -> None:
    Heartbeat("w", str(tmp_path / "missing" / "dir"), min_interval=0).beat()  # must not raise


def test_port_zero_disables_the_metrics_server(monkeypatch: object) -> None:
    started: list[int] = []
    monkeypatch.setattr(metrics, "start_http_server", started.append)  # type: ignore[attr-defined]

    start_metrics_server(0)
    start_metrics_server(9100)

    assert started == [9100]


# --- backup ages -----------------------------------------------------------------------------


def make_dump(root: Path, store: str, name: str, age_seconds: float) -> Path:
    path = root / store / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("dump")
    stamp = time.time() - age_seconds
    os.utime(path, (stamp, stamp))
    return path


def test_the_newest_finished_dump_of_each_store_is_exported(tmp_path: Path) -> None:
    from real_estate_price_tracking_systems.infrastructure.observability.metrics import (
        BACKUP_LAST_SUCCESS,
        export_backup_ages,
    )

    make_dump(tmp_path, "postgres", "old.dump", 5 * 86400)
    newest = make_dump(tmp_path, "postgres", "new.dump", 3600)
    make_dump(tmp_path, "postgres", "partial.dump.tmp", 10)  # an unfinished dump never counts
    make_dump(tmp_path, "mongo", "m.archive.gz", 7200)

    found = export_backup_ages(str(tmp_path))

    assert found["postgres"] == newest.stat().st_mtime
    assert BACKUP_LAST_SUCCESS.labels("postgres")._value.get() == newest.stat().st_mtime
    assert found["mongo"] is not None


def test_a_store_that_never_dumped_reports_zero_so_the_alert_fires(tmp_path: Path) -> None:
    from real_estate_price_tracking_systems.infrastructure.observability.metrics import (
        BACKUP_LAST_SUCCESS,
        export_backup_ages,
    )

    make_dump(tmp_path, "postgres", "a.dump", 60)

    found = export_backup_ages(str(tmp_path))  # no mongo directory at all

    assert found["mongo"] is None
    assert BACKUP_LAST_SUCCESS.labels("mongo")._value.get() == 0
