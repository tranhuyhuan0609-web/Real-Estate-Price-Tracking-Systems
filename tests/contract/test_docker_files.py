"""Shell scripts run inside Linux containers: CRLF line endings or a lost atomic-rename break them."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = sorted((ROOT / "docker").rglob("*.sh"))


def test_there_are_scripts_to_check() -> None:
    assert {p.name for p in SCRIPTS} >= {"backup.sh", "alertmanager-entrypoint.sh"}


def test_shell_scripts_use_lf_line_endings() -> None:
    for script in SCRIPTS:
        assert b"\r\n" not in script.read_bytes(), f"{script.name} has CRLF line endings"


def test_the_backup_script_only_publishes_complete_dumps() -> None:
    """A dump is written to *.tmp and renamed on success, so the newest file is always whole."""
    text = (ROOT / "docker" / "backup" / "backup.sh").read_text(encoding="utf-8")
    assert 'mv "$out.tmp" "$out"' in text
    assert "set -eu" in text  # a failed dump must abort before the rename
    assert "-mtime +" in text  # old dumps are pruned


def test_backup_services_mount_the_script_and_the_shared_directory() -> None:
    compose = yaml.safe_load((ROOT / "docker" / "docker-compose.yml").read_text(encoding="utf-8"))
    for name in ("pg-backup", "mongo-backup"):
        volumes = compose["services"][name]["volumes"]
        assert "./backup/backup.sh:/backup.sh:ro" in volumes
        assert any(v.endswith(":/backups") for v in volumes)
