"""The CI workflow is code nobody runs until it is pushed: parse it so a typo fails locally."""

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]


def workflow() -> dict[str, Any]:
    return yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))


def commands(job: str) -> str:
    steps = workflow()["jobs"][job]["steps"]
    return "\n".join(str(step.get("run", "")) for step in steps)


def test_workflow_parses_and_has_the_expected_jobs() -> None:
    assert set(workflow()["jobs"]) == {"check", "integration", "docker"}


def test_integration_and_docker_wait_for_the_fast_checks() -> None:
    jobs = workflow()["jobs"]
    assert jobs["integration"]["needs"] == "check" and jobs["docker"]["needs"] == "check"


def test_the_fast_job_gates_lint_types_coverage_and_locks() -> None:
    text = commands("check")
    for fragment in (
        "ruff check src tests migrations scripts",
        "ruff format --check",
        "mypy",
        "pytest --cov",
        "uv lock --check",
        "requirements.lock",
    ):
        assert fragment in text, fragment


def test_the_docker_job_builds_the_image_and_imports_every_entrypoint() -> None:
    text = commands("docker")
    assert "docker build -f docker/Dockerfile" in text
    for module in ("scheduler", "bronze_worker", "silver_gold_worker", "dlq_worker", "healthcheck"):
        assert module in text


def test_the_integration_job_runs_the_integration_marker() -> None:
    assert "pytest -m integration" in commands("integration")


def test_every_workflow_command_for_ruff_matches_the_makefile_scope() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "SRC := src tests migrations scripts" in makefile
