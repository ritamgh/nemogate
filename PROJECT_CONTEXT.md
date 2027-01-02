# PROJECT_CONTEXT.md

The map for agents starting a session. Rules: `AGENTS.md`. Plan: `docs/SPEC.md`. Verified library facts: `docs/FACTS.md`. Detail per area: `docs/areas/`, read only the one you work in.

NemoGate tests whether rules survive handoffs between agents in a Deep Agents system, proves any loss with forked runs in a sandbox (Docker by default, Contree optional), and writes the patch that stops it. It also ships a drop-in rule guard (`Guard`) that blocks rule-breaking tool calls. Models are NVIDIA Nemotron through Nebius Token Factory, only through `get_model(role)`, which resolves the config's `provider` through a registry.

## Status (2027-01-02)

On main (09090f4): the installable package `nemogate` under `src/nemogate/`, the guard (`from nemogate import Guard, GuardLoopError`, four rule types), and CI: tests on Python 3.11 to 3.13, plus `docker-tests`, `docker-image` and `install-legs`. Landed since the guard (#122): #123 approval fix (approve only on an explicit yes, fail closed), #124 vendor-free core (provider registry, `adapters/`), #125 sandbox seam (Docker default, Contree optional adapter, `final_image` with `contree_image` kept as a read alias), #126 Docker sandbox hardening, #128 root `Dockerfile` and those three CI jobs (all green on main). The hackathon work (sweeps, results page, repair rounds) is finished and written up in `docs/areas/history.md`. Known failing tests: 8 golden-byte tests in `report/tests/test_site*.py` (they predate this work; CI deselects them).

Open follow-ups:
- No CI job runs a live Contree or proof run (needs a credential). The Contree adapter (#125) has never run end to end; older published runs used Contree.
- The `/cso` run on main finished 2026-12-20 23:57 IST with partial coverage and one low finding (container hardening, fixed by #126). The full pre-release security audit is still pending.

## Layout

| Path | What |
| --- | --- |
| `src/nemogate/` | The package: `common` (get_model, provider registry, spend cap, env), `adapters` (vendor code: `token_factory`, `contree`), `schemas` (frozen formats), `ledger`, `oracle`, `gate`, `proof` (runner, forks, stats, audit, sandbox seam: `sandbox.py`, `docker.py`), `repair`. Imports are `from nemogate.X`. |
| `refapp/`, `preflight/`, `report/` | Reference app and tasks (test data), serving and cost probes, results page. Not in the wheel. |
| `examples/`, `tests/`, `scripts/` | Guard examples and saved runs, third-party guard test, install and spike scripts |
| `Dockerfile`, `.dockerignore` | Offline guard and audit image. The ignore file is an allow-list shared with `report/Dockerfile`: a new `COPY` needs a line there |
| `docs/` | `SPEC.md`, `FACTS.md`, `submission/`, `areas/` |
| `config.yaml`, `nemogate.yaml` | Model IDs, prices, safe config, budget; the reference ledger |
| `AGENTS.md`, `CLAUDE.md`, `.github/` | Rules, Claude Code specifics, CODEOWNERS, CI (`.github/workflows/ci.yml`) |

The gitignored runs folder holds run output; `results/` is committed.

## Commands

```
uv sync                                   # core plus dev group (nebius, proof, repair extras)
uv run pytest -q                          # stub model, offline; 8 known failures in report/
uv run pytest -m docker -rs               # live Docker tests; skip when the daemon is down
uv run ruff check . && uv run ruff format --check .
bash scripts/fresh_venv_check.sh          # wheel in a fresh venv: core-only, nebius, proof, contree legs, quickstart
uv run python -m nemogate.proof.audit examples   # re-score saved runs offline
uv run python -m nemogate.proof.budget --help    # run count before any sweep
NEMOGATE_LIVE=1 uv run python -m nemogate.proof.runner --help   # spends credit
uv run python -m report.site --help       # results page
```

## Areas (read the file for the area you touch)

| Area | File | Read when |
| --- | --- | --- |
| Guard, packaging, extras, CI, examples | `docs/areas/guard.md` | changing `Guard`, the rules file, `pyproject.toml`, CI, examples |
| schemas, common, ledger, oracle, gate | `docs/areas/core.md` | changing formats, model wrapper, spend, predicates, arms, operators |
| nemogate.proof | `docs/areas/proof.md` | changing the runner, forks, stats, audit, carriage |
| refapp and tasks | `docs/areas/refapp.md` | changing the seed repo, tasks, team, research app |
| report | `docs/areas/report.md` | changing the results page, notes, publishing |
| nemogate.repair | `docs/areas/repair.md` | changing the repair agent |
| History | `docs/areas/history.md` | you need the dated sweep results or why something is as it is |

## Conventions

- Owners: A (ritgh) edits any folder since 2026-11-23 and is the sole approver. B (Shekhar) no longer reviews, and code-owner review on main is off (`AGENTS.md` and `.github/CODEOWNERS` still name B). A PR still lists changes to `ledger`, `oracle`, `gate`, `repair`, `schemas`, `config.yaml` and the signatures of `evaluate`, `run`, `make_middleware`.
- Generality check (AGENTS.md rule 5) before a commit that touches pipeline code; its folder list uses `src/nemogate`.
- Tests: stub model only; never `NEMOGATE_LIVE=1` in tests or workers. Branches `ritgh/<component>`. No AI attribution in commits.
- Vendor-free core: everything under `src/nemogate/` except `adapters/` and `proof/` imports no vendor SDK and names no vendor (`tests/test_core_is_vendor_free.py`, CI step "Core names no vendor"). One allowed token: the legacy read alias `contree_image` in `schemas/run.py` (the field is `final_image`). The `.py` files of `proof/` are scanned too.
- Providers: `get_model(role)` uses `common/providers.py` (built-in `stub`, entry-point group `nemogate.providers`, `register_provider(name, factory)`). Config has `provider` (required) and `providers.<name>`. Vendor code goes in `src/nemogate/adapters/token_factory/`; its packages are the `nebius` extra. `tests/test_two_providers.py` runs one guarded flow on two providers. Detail: `docs/areas/guard.md`.
- Sandboxes: proof talks only to the `Sandbox`/`Session` interface (`proof/sandbox.py`; registry, entry-point group `nemogate.sandboxes`). Config `sandbox` (default `docker`) and `sandboxes`. Docker is built in (`proof/docker.py`, CLI via subprocess, no Python dependency); Contree is the `contree` extra (`adapters/contree/`). `Recording.sandbox` names the backend; a fork refuses across backends. Tests use `FakeSandbox` and `SandboxContract` in `proof/tests/`. Detail: `docs/areas/proof.md`.
- Python `>=3.11`; `tests/test_python_311_grammar.py` guards 3.11 syntax (no backslash inside f-string expressions).
- `ruff` excludes `docs/` and sets `py311`, line length 100; `refapp/ruff.toml` makes the seed's `app` first-party.

## Gotchas

- `config.yaml`, `.env`, the spend log (`~/.nemogate/spend.jsonl`) and the proof paths need a source checkout; an installed wheel finds none. `REPO_ROOT` is `parents[3]` of `src/nemogate/common/env.py`.
- Editing `safe_config` in `config.yaml` means updating its `hash` (`common.llm.safe_config_hash`), or live calls refuse to start.
- Guard rules go in the main agent's middleware AND in each `SubAgent` spec (FACTS section 13); `tool_arg_bound` is implemented and blocks before the call in every arm.
- `error_type` for a no-op mutation is `nemogate.gate.operators.NothingToMutate`; `nemogate/proof/noop.py` also accepts the pre-move spelling in old runs.
- `ConstraintId` is `C-NNN` or a lowercase slug. `repair/guards.py` protects named folders by path component and everything under `src/nemogate/`.
- Quote `outcomes.done` first: a run can break the rule and still pass the task. Details and the other gotchas: `docs/areas/core.md`.
- Docker facts (tar carries files only, containerd image store, 100-layer guard, background processes delay `exec` ~2 s, blocking `execute` raises on the loop thread): `docs/FACTS.md` section 15 and `docs/areas/proof.md`.
- Never put `heldout` in a worktree, branch, crew task or output path: `.claude/settings.json` denies reads of `*heldout*`. Use a neutral word such as `appendix`.
- The live results page was spliced, not rebuilt: `docs/areas/report.md` before touching it.
