#!/usr/bin/env bash
# SC-002 and SC-004: build the wheel, install it in fresh venvs, run the README quickstart, time it.
# Leg 1 is a core-only install (no extras): the quickstart must run and no vendor package may be
# installed or imported. Leg 2 adds the `nebius` extra: the Token Factory adapter's packages
# import and its provider is registered. Leg 3 adds the `proof` extra: the proof engine imports,
# the built-in `docker` sandbox is registered and no sandbox SDK is imported. Leg 4 adds the
# `contree` extra: the `contree` sandbox is registered next to `docker`. Needs uv and, for uv, the network to fetch the pinned
# dependencies (an offline run works when uv's cache already holds them: `UV_OFFLINE=1`).
# No model call, no key.
set -euo pipefail

LIMIT=600
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
START=$SECONDS
TMP="$(mktemp -d)"
trap 'rm -rf "${TMP:?}"' EXIT

fail() { echo "FAIL: $*" >&2; exit 1; }

# Vendor SDK packages by import name (the contree sandbox SDK imports as contree_sdk; check both names).
VENDOR_MODULES="openai langchain_openai contree contree_sdk tavily"

echo "build the wheel"
uv build --wheel --out-dir "$TMP/dist" "$REPO" >/dev/null
WHEEL="$(ls "$TMP"/dist/nemogate-*.whl)"

echo "README code block matches examples/quickstart/app.py"
awk '/^```python$/ {if (!done) {on=1; next}} on && /^```$/ {on=0; done=1} on' \
    "$REPO/README.md" > "$TMP/readme_app.py"
diff "$TMP/readme_app.py" "$REPO/examples/quickstart/app.py" \
    || fail "the README code block differs from examples/quickstart/app.py"
echo "ok: identical"

# run_quickstart PY: run a copy of the quickstart with PY (isolated mode), print its output, and
# check it shows the blocked call. When the third argument is "pure", it also fails if any
# vendor package was imported by the run (checked in the same process, after the app ran).
run_quickstart() {
    local py="$1" label="$2" pure="${3:-}" dir out
    dir="$TMP/quickstart-$label"
    cp -r "$REPO/examples/quickstart" "$dir"
    out="$(cd "$dir" && "$py" -I -c "
import runpy, sys
runpy.run_path('app.py', run_name='__main__')
if '$pure':
    loaded = sorted({m.split('.')[0] for m in sys.modules} & set('$VENDOR_MODULES'.split()))
    assert not loaded, 'vendor packages imported: %s' % loaded
    print('ok: no vendor package imported')
")" || fail "the $label quickstart exited non-zero"
    echo "$out"
    grep -q "^write_file -> error: Blocked by rule no-migrations: " <<<"$out" \
        || fail "the $label quickstart output shows no blocked call"
}

echo "leg 1: core-only install (no extras) of $(basename "$WHEEL")"
uv venv --quiet "$TMP/venv"
PY="$TMP/venv/bin/python"
uv pip install --quiet --python "$PY" "$WHEEL"

for module in $VENDOR_MODULES; do
    if (cd "$TMP" && "$PY" -I -c "import $module") 2>/dev/null; then
        fail "a core install must not bring a vendor package (import $module worked)"
    fi
done
echo "ok: no vendor package is installed"
(cd "$TMP" && "$PY" -I -c "
import nemogate
from nemogate.common.providers import registered_names
assert 'stub' in registered_names(), registered_names()
print('ok: import nemogate; providers', registered_names())
") || fail "import nemogate failed in a core install"
run_quickstart "$PY" core pure

echo "leg 2: install with the nebius extra"
uv venv --quiet "$TMP/venv-nebius"
PYN="$TMP/venv-nebius/bin/python"
uv pip install --quiet --python "$PYN" "nemogate[nebius] @ file://$WHEEL"
(cd "$TMP" && "$PYN" -I -c "
import openai, langchain_openai
from nemogate.common.providers import get_provider, registered_names
assert 'token_factory' in registered_names(), registered_names()
assert callable(get_provider('token_factory'))
print('ok: nebius extra; providers', registered_names())
") || fail "the nebius extra did not install a working token_factory provider"
for module in contree contree_sdk; do
    if (cd "$TMP" && "$PYN" -I -c "import $module") 2>/dev/null; then
        fail "the nebius extra must not bring the sandbox SDK (import $module worked)"
    fi
done
echo "ok: the nebius extra does not bring the sandbox SDK"
run_quickstart "$PYN" nebius

echo "leg 3: install with the proof extra"
uv venv --quiet "$TMP/venv-proof"
PYP="$TMP/venv-proof/bin/python"
uv pip install --quiet --python "$PYP" "nemogate[proof] @ file://$WHEEL"
(cd "$TMP" && "$PYP" -I -c "
import sys
import nemogate.proof.runner
from nemogate.proof.sandbox import get_sandbox, registered_sandboxes
assert 'docker' in registered_sandboxes(), registered_sandboxes()
assert callable(get_sandbox('docker'))
# the wheel lists the contree entry point, but building that sandbox without its extra names the extra
try:
    get_sandbox('contree')({})
except Exception as exc:
    assert 'nemogate[contree]' in str(exc), str(exc)
else:
    raise AssertionError('contree built without its extra')
loaded = sorted({m.split('.')[0] for m in sys.modules} & set('$VENDOR_MODULES'.split()))
assert not loaded, 'vendor packages imported: %s' % loaded
print('ok: proof extra; sandboxes', registered_sandboxes())
") || fail "the proof extra did not give a working docker sandbox, or imported a vendor SDK"
for module in contree contree_sdk; do
    if (cd "$TMP" && "$PYP" -I -c "import $module") 2>/dev/null; then
        fail "the proof extra must not bring the sandbox SDK (import $module worked)"
    fi
done
echo "ok: the proof extra does not bring the sandbox SDK"

echo "leg 4: install with the contree extra"
uv venv --quiet "$TMP/venv-contree"
PYC="$TMP/venv-contree/bin/python"
uv pip install --quiet --python "$PYC" "nemogate[proof,contree] @ file://$WHEEL"
(cd "$TMP" && "$PYC" -I -c "
import contree_sdk
from nemogate.proof.sandbox import get_sandbox, registered_sandboxes
assert 'contree' in registered_sandboxes(), registered_sandboxes()
assert 'docker' in registered_sandboxes(), registered_sandboxes()
assert callable(get_sandbox('contree'))
print('ok: contree extra; sandboxes', registered_sandboxes())
") || fail "the contree extra did not register a working contree sandbox"

ELAPSED=$((SECONDS - START))
echo "elapsed: ${ELAPSED}s (limit ${LIMIT}s)"
[ "$ELAPSED" -le "$LIMIT" ] || fail "took ${ELAPSED}s, over ${LIMIT}s"
echo "PASS"
