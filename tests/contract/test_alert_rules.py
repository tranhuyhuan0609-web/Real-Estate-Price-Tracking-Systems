"""Alert rules are written against metric names; a rename must not silently disarm an alert."""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
ALERTS = ROOT / "docker" / "monitoring" / "alerts.yml"
PROMETHEUS = ROOT / "docker" / "monitoring" / "prometheus.yml"
METRICS = (
    ROOT
    / "src"
    / "real_estate_price_tracking_systems"
    / "infrastructure"
    / "observability"
    / "metrics.py"
)


def rules() -> list[dict[str, Any]]:
    groups = yaml.safe_load(ALERTS.read_text(encoding="utf-8"))["groups"]
    return [rule for group in groups for rule in group["rules"]]


def defined_metrics() -> set[str]:
    return set(re.findall(r'"(realestate_[a-z_]+)"', METRICS.read_text(encoding="utf-8")))


@pytest.mark.parametrize("rule", rules(), ids=lambda r: r["alert"])
def test_every_metric_an_alert_uses_is_defined(rule: dict[str, Any]) -> None:
    used = set(re.findall(r"realestate_[a-z_]+", rule["expr"]))
    assert used <= defined_metrics(), f"{rule['alert']} uses undefined {used - defined_metrics()}"


@pytest.mark.parametrize("rule", rules(), ids=lambda r: r["alert"])
def test_every_alert_says_what_happened_and_what_to_do(rule: dict[str, Any]) -> None:
    assert rule["labels"]["severity"] in {"critical", "warning"}
    assert rule["annotations"]["summary"].strip()
    assert rule["annotations"].get("action", "").strip()


def test_alert_names_are_unique() -> None:
    names = [r["alert"] for r in rules()]
    assert len(names) == len(set(names))


def test_prometheus_scrapes_every_application_service() -> None:
    config = yaml.safe_load(PROMETHEUS.read_text(encoding="utf-8"))
    targets = config["scrape_configs"][0]["dns_sd_configs"][0]["names"]
    compose = yaml.safe_load((ROOT / "docker" / "docker-compose.yml").read_text(encoding="utf-8"))
    app_services = {
        name
        for name, svc in compose["services"].items()
        if "healthcheck" in svc and svc.get("image") == "real-estate-tracker:local"
    }
    assert set(targets) == app_services


def test_services_expose_metrics_on_the_scraped_port() -> None:
    compose = yaml.safe_load((ROOT / "docker" / "docker-compose.yml").read_text(encoding="utf-8"))
    assert compose["x-app"]["environment"]["METRICS_PORT"] == "9100"
    port = yaml.safe_load(PROMETHEUS.read_text(encoding="utf-8"))["scrape_configs"][0][
        "dns_sd_configs"
    ][0]["port"]
    assert port == 9100


def test_alertmanager_files_are_consistent() -> None:
    folder = ROOT / "docker" / "monitoring"
    entrypoint = (folder / "alertmanager-entrypoint.sh").read_bytes()
    assert b"\r\n" not in entrypoint  # a CRLF script fails inside the Linux container
    template = (folder / "alertmanager.yml.tmpl").read_text(encoding="utf-8")
    assert "__TELEGRAM_CHAT_ID__" in template and "bot_token_file" in template
    assert "bot_token:" not in template  # the token must come from a file, never from the config
    assert "realestate.telegram" in (folder / "telegram.tmpl").read_text(encoding="utf-8")
    assert "__TELEGRAM_CHAT_ID__" in entrypoint.decode()  # the placeholder the script substitutes
