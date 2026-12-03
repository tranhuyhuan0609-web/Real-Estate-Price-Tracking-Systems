"""The Docker image installs requirements.lock; it must not drift from the project's dependencies."""

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def normalise(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def locked_packages() -> set[str]:
    text = (ROOT / "requirements.lock").read_text(encoding="utf-8")
    return {normalise(m) for m in re.findall(r"^([A-Za-z0-9._-]+)==", text, re.M)}


def declared_dependencies() -> set[str]:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    names = set()
    for spec in pyproject["project"]["dependencies"]:
        names.add(normalise(re.split(r"[\[<>=!~ ;]", spec, maxsplit=1)[0]))
    return names


def test_every_runtime_dependency_is_in_requirements_lock() -> None:
    """`uv add` updates uv.lock but not requirements.lock: run `make lock` after adding one."""
    missing = declared_dependencies() - locked_packages()
    assert not missing, f"missing from requirements.lock (run `make lock`): {sorted(missing)}"


def test_requirements_lock_is_hashed() -> None:
    """--require-hashes in the Dockerfile rejects a package without a hash."""
    text = (ROOT / "requirements.lock").read_text(encoding="utf-8")
    assert text.count("--hash=sha256:") >= len(locked_packages())


def test_no_dev_tools_in_the_image() -> None:
    assert not {"pytest", "ruff", "mypy", "testcontainers"} & locked_packages()
