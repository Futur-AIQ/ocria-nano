"""The documentation must agree with the code."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
DOCUMENTS = sorted(ROOT.glob("*.md"))


def _read(name: str) -> str:
    return (ROOT / name).read_text()


def _anchors(text: str) -> set[str]:
    headings = re.findall(r"^#+ (.+)$", re.sub(r"```.*?```", "", text, flags=re.S), re.M)
    return {re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-") for heading in headings}


@pytest.mark.parametrize("document", DOCUMENTS, ids=lambda path: path.name)
def test_links_lead_somewhere(document: Path) -> None:
    for link in re.findall(r"\]\(([^)\s]+)\)", document.read_text()):
        if link.startswith("http"):
            continue
        path, _, anchor = link.partition("#")
        target = ROOT / path if path else document
        assert target.exists(), link
        if anchor:
            assert anchor in _anchors(target.read_text()), link


def test_every_setting_is_documented_with_its_default() -> None:
    defaults = dict(re.findall(r"^([A-Z][A-Z0-9_]+)=(.*)$", _read(".env.example"), re.M))
    used = set(re.findall(r"\$\{([A-Z0-9_]+)", _read("docker-compose.yml")))
    assert defaults.keys() == used

    documented: dict[str, str] = {}
    for line in _read("CONFIGURATION.md").splitlines():
        cells = [re.findall(r"`([^`]*)`", cell) for cell in line.split("|")[1:3]]
        if len(cells) == 2 and cells[0] and cells[0][0].isupper():
            names, values = cells
            documented |= dict(zip(names, values or [""] * len(names), strict=True))
    assert documented == defaults

    compose = dict(re.findall(r"\$\{([A-Z0-9_]+):-([^}]*)\}", _read("docker-compose.yml")))
    assert compose == {name: defaults[name] for name in compose}


def test_every_error_code_is_documented() -> None:
    source = "\n".join(path.read_text() for path in (ROOT / "app").rglob("*.py"))
    codes = set(
        re.findall(
            r'(?:AppError|DocumentError|_response)\(\s*(?:request,\s*\d+,\s*)?"([A-Z_]+)"', source
        )
    )
    codes |= set(re.findall(r'(?:"error_code": |code=)"([A-Z_]+)"', source))
    assert len(codes) > 25  # the search above still finds them
    documented = set(re.findall(r"`([A-Z]+(?:_[A-Z]+)*)`", _read("API_DOCUMENTATION.md")))
    assert codes <= documented
    unknown = {code for code in documented if "_" in code} - codes
    assert unknown <= {"BAD_REQUEST"}  # named by the framework
