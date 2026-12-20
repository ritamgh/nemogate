"""The core names and imports no vendor (PRD FR-023, SC-004, SC-005).

Core is src/nemogate/{common,gate,ledger,oracle,schemas,repair}. Vendor code lives in
src/nemogate/adapters/ and the optional `proof` extra (proof/ is abstracted in a later slice).
"""

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CORE_DIRS = ("common", "gate", "ledger", "oracle", "schemas", "repair")
VENDOR = re.compile(r"nebius|token.?factory|nemotron|nvidia|contree|openai|tavily", re.IGNORECASE)
SUFFIXES = {".py", ".yaml", ".txt", ".md"}
# The one exception: the run-record field `contree_image` in schemas/run.py belongs to the
# optional `proof` extra. Renaming it touches records, proof, refapp and report, so it waits for
# slice S8, which abstracts proof. Do not widen this list.
ALLOWED = {("src/nemogate/schemas/run.py", "contree_image")}

VENDOR_MODULES = {"openai", "langchain_openai", "contree_sdk", "tavily"}


# Fails if any core module imports a vendor SDK at import time (for example gate/operators.py
# importing openai error types again): that module's top-level name would be in sys.modules.
def test_importing_the_core_loads_no_vendor_sdk():
    code = (
        "import sys\n"
        "import nemogate, nemogate.gate, nemogate.common, nemogate.ledger, nemogate.oracle\n"
        "import nemogate.schemas\n"
        f"vendors = {sorted(VENDOR_MODULES)!r}\n"
        "loaded = sorted({m.split('.')[0] for m in sys.modules} & set(vendors))\n"
        "assert not loaded, loaded\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT, timeout=120
    )
    assert result.returncode == 0, result.stderr


def vendor_hits() -> list[tuple[str, int, str]]:
    """(path, line, matched text) of every vendor name in a core file, minus the allowlist."""
    hits = []
    for name in CORE_DIRS:
        for path in sorted((ROOT / "src" / "nemogate" / name).rglob("*")):
            parts = path.relative_to(ROOT / "src" / "nemogate").parts
            if path.suffix not in SUFFIXES or "tests" in parts or "fixtures" in parts:
                continue
            rel = path.relative_to(ROOT).as_posix()
            allowed = [token for file, token in ALLOWED if file == rel]
            for number, line in enumerate(path.read_text().splitlines(), 1):
                for token in allowed:
                    line = line.replace(token, "")
                hits += [(rel, number, m.group(0)) for m in VENDOR.finditer(line)]
    return hits


# Fails if a core file names a vendor in code, a comment, a docstring, a prompt or a data file
# (the `openai` mentions in gate/operators.py and the `contree` mention in common/env.py were
# such hits before this slice).
def test_no_core_file_names_a_vendor():
    assert vendor_hits() == []


# Fails if the allowlist grows beyond the one documented exception.
def test_the_allowlist_is_the_one_documented_field():
    assert ALLOWED == {("src/nemogate/schemas/run.py", "contree_image")}
    assert "contree_image" in (ROOT / "src/nemogate/schemas/run.py").read_text()
