"""Documentation links and referenced commands must point at things that exist."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DOCS = [ROOT / "README.md", ROOT / "CHANGELOG.md", *sorted((ROOT / "docs").glob("*.md"))]
DOCS = [d for d in DOCS if d.exists() and d.name != "rebuild_playbook.md"]


def relative_links(text: str) -> list[str]:
    links = re.findall(r"\]\(([^)\s]+)\)", text)
    return [link for link in links if not link.startswith(("http", "#", "mailto:"))]


@pytest.mark.parametrize("doc", DOCS, ids=lambda p: p.name)
def test_relative_links_resolve(doc: Path) -> None:
    for link in relative_links(doc.read_text(encoding="utf-8")):
        target = (doc.parent / link.split("#")[0]).resolve()
        assert target.exists(), f"{doc.name} links to missing {link}"


def make_targets() -> set[str]:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    return set(re.findall(r"^([a-z][a-z-]*):", makefile, re.M))


@pytest.mark.parametrize("doc", DOCS, ids=lambda p: p.name)
def test_documented_make_targets_exist(doc: Path) -> None:
    text = doc.read_text(encoding="utf-8")
    for target in re.findall(r"`?make ([a-z][a-z-]*)", text):
        assert target in make_targets(), (
            f"{doc.name} mentions `make {target}`, which does not exist"
        )


def test_documented_site_files_exist() -> None:
    runbook = (ROOT / "docs" / "runbook.md").read_text(encoding="utf-8")
    for path in re.findall(r"(?:configs/sites|scripts|docker/monitoring)/[\w.-]+\.\w+", runbook):
        assert (ROOT / path).exists() or "<" in path, path
