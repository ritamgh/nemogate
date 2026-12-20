"""Every shipped Python file parses under the oldest supported grammar (pyproject: >=3.11).

CI runs a 3.11 leg, but a developer on 3.12 or 3.13 would never see a PEP 695 `def f[T]()`,
a `type X = ...` statement or a 3.12 f-string until that leg failed. Parsing with
`feature_version=(3, 11)` catches the break on any interpreter.
"""

import ast
from pathlib import Path

import pytest

from nemogate.common.env import REPO_ROOT

ROOTS = ("src", "refapp", "preflight", "report", "scripts")
FILES = sorted(
    path
    for root in ROOTS
    if (REPO_ROOT / root).is_dir()
    for path in (REPO_ROOT / root).rglob("*.py")
    if ".venv" not in path.parts and "node_modules" not in path.parts
)


def test_the_scan_finds_the_files_it_is_meant_to_guard():
    # Breaks if ROOTS or the glob stops matching (the check below would pass over nothing).
    names = {path.relative_to(REPO_ROOT).as_posix() for path in FILES}
    assert "src/nemogate/proof/docker.py" in names
    assert "src/nemogate/proof/sandbox.py" in names
    assert any(name.startswith("refapp/") for name in names)


@pytest.mark.parametrize("path", FILES, ids=lambda p: Path(p).relative_to(REPO_ROOT).as_posix())
def test_a_file_parses_as_python_3_11(path):
    # Breaks if a file uses 3.12-only syntax: PEP 695 generics (`def f[T]`, `class C[T]`),
    # a `type` statement, or quote reuse inside an f-string.
    ast.parse(path.read_text(encoding="utf-8"), filename=str(path), feature_version=(3, 11))
