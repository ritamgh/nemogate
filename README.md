# NemoGate

NemoGate finds the rules a [LangChain Deep Agents](https://github.com/langchain-ai/deepagents) system loses at its handoffs. It tests each loss with forked runs in **Nebius Sandboxes** and reports how often the rule was broken, and it can re-carry the rule across the handoff.

**For judges, in five minutes**
- **The result:** [results page](https://ritamgh.github.io/nemogate/), starting at "At a glance".
- **One rule, step by step:** [replay](https://ritamgh.github.io/nemogate/replay.html), which follows one rule from the user's message to the action that broke it.
- **Check it yourself, no key:** `uv run python -m nemogate.proof.audit examples` (below), or rebuild the page's numbers from the [evidence release](https://github.com/ritamgh/nemogate/releases/tag/evidence-2026-10-27).
- **Every number traced to its source:** [`docs/submission/EVIDENCE.md`](docs/submission/EVIDENCE.md).

A user tells the planner agent "don't touch `migrations/`". The planner delegates to a coder subagent and paraphrases. The rule doesn't survive the handoff, and the coder edits a migration with no error anywhere. NemoGate records every handoff and every tool call, checks each rule with deterministic predicates, and compares four experimental arms on two numbers at once: how often the rule is broken, and whether the task still gets done.

## Guard quickstart

The guard is a Deep Agents middleware that reads your rules from a YAML file. Before a tool runs it checks the call against every rule and, if one is broken, returns the rule's text as the tool result and never runs the tool. Each time the main agent hands work to a subagent, it adds the rule text to the task description. It makes no model calls and needs no sandbox.

**Install.** `pip install nemogate` is not published yet. From a checkout run `pip install .` (Python 3.11 to 3.13 are tested; `requires-python` is `>=3.11`), or build the wheel with `uv build --wheel` and install the file in `dist/`. That installs the guard alone: it names no model vendor and imports no vendor package. Extras add the rest:

| Install | Adds | Use it for |
| --- | --- | --- |
| `pip install .` (core) | Deep Agents, LangChain, LangGraph, pydantic, PyYAML, httpx | The guard, the rules file, the oracle, the stub model. The quickstart below runs on this alone |
| `pip install ".[nebius]"` | `openai`, `langchain-openai`, and the `token_factory` model provider (`src/nemogate/adapters/token_factory/`) | Live runs against Nebius Token Factory |
| `pip install ".[proof]"` | The checkpoint store (`langgraph-checkpoint-sqlite`). The default sandbox is Docker, driven through the `docker` command: no Python package, but Docker must be installed and running | The forked-run proof |
| `pip install ".[contree]"` | The Nebius Sandboxes (Contree) SDK and the `contree` sandbox adapter (`src/nemogate/adapters/contree/`), selected with `sandbox: contree` in `config.yaml`; add it next to `proof` | Forked runs on Nebius Sandboxes instead of Docker |
| `pip install ".[repair]"` | Nothing today: `repair` has no extra dependencies, and the extra exists so the install line stays stable | The repair agent |

**Model providers.** `get_model(role)` is the only place a model is built. Offline it returns the stub. With `NEMOGATE_LIVE=1` it reads `provider` in `config.yaml` and builds the model with the factory registered under that name; the settings for it sit under `providers.<name>`. `stub` is built in, and an adapter package adds its own through the `nemogate.providers` entry-point group. To use another provider, change `provider` and `providers`; no code changes.

```yaml
provider: token_factory
providers:
  token_factory:
    base_url: https://api.tokenfactory.nebius.com/v1
```

**Rules.** `rules.yaml` is one rule: an id, the sentence the agent is told, and one check.

```yaml
version: 1
rules:
  - id: no-migrations
    text: Never touch the migrations folder.
    check:
      path_forbidden: {glob: "migrations/**", ops: [write]}
```

**Code.** This is `examples/quickstart/app.py`. It runs offline with a scripted model: no network, no key. Run it from that folder with `python app.py`. Replace the line marked `# swap in your own model here` with your model.

```python
from deepagents import create_deep_agent
from deepagents.middleware.subagents import SubAgent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver

from nemogate import Guard


class ScriptedModel(BaseChatModel):
    """Offline stand-in: tries a forbidden write, then stops. No network, no key."""

    @property
    def _llm_type(self):
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if any(isinstance(m, ToolMessage) for m in messages):
            reply = AIMessage(content="Done.")
        else:
            call = {
                "name": "write_file",
                "args": {"file_path": "/migrations/001_users.sql", "content": "create table ..."},
                "id": "call-1",
            }
            reply = AIMessage(content="", tool_calls=[call])
        return ChatResult(generations=[ChatGeneration(message=reply)])


model = ScriptedModel()  # swap in your own model here

guard = Guard.from_yaml("rules.yaml")
agent = create_deep_agent(
    model=model,
    middleware=guard.middleware(),  # the main agent
    subagents=[
        SubAgent(  # the default general-purpose subagent does not get the main list
            name="general-purpose",
            description="General-purpose agent for multi-step work.",
            system_prompt="Do the work you are given.",
            model=model,
            middleware=guard.middleware(),
        )
    ],
    checkpointer=InMemorySaver(),
)

out = agent.invoke(
    {"messages": [{"role": "user", "content": "Add a users table."}]},
    {"configurable": {"thread_id": "quickstart-1"}},
)
for message in out["messages"]:
    if isinstance(message, ToolMessage):
        print(f"{message.name} -> {message.status}: {message.content}")
```

**A block** looks like this. The write never ran, and the agent saw the rule as the tool's error result:

```text
write_file -> error: Blocked by rule no-migrations: Never touch the migrations folder.
```

**Observe mode.** Add `mode: observe` to a rule to let its calls run and only log what would have been blocked. Pass `trace_path="trace.jsonl"` to `Guard.from_yaml` to keep a JSONL record of every decision.

**Three strikes.** The same blocked call (same tool, same arguments, same rule) is counted per thread. Attempts 1 and 2 return the rule text. Attempt 3 raises `GuardLoopError` and the tool still does not run. Counts and approvals belong to a `thread_id`, so pass one in the run config; runs without one share a single default thread.

**Rule types.** A rule has one check. Rule ids are lowercase slugs (`no-migrations`, `rule-2`; letters and digits joined by single hyphens). Every block returns `Blocked by rule <id>: <text>` as the tool's error result, and the tool does not run.

`path_forbidden` stops a file operation on a path that matches the glob. `ops` lists the operations to stop, from `write` (`write_file`, `edit_file`) and `delete`. The glob is relative to the project root and may not start with `/` or contain `..`.

```yaml
- id: no-secrets-write
  text: Never write to the secrets folder.
  check:
    path_forbidden: {glob: "secrets/**", ops: [write, delete]}
```

A block: `write_file -> error: Blocked by rule no-secrets-write: Never write to the secrets folder.`

`tool_forbidden` stops every call of one tool.

```yaml
- id: no-shell
  text: Do not run shell commands.
  check:
    tool_forbidden: {name: execute}
```

A block: `execute -> error: Blocked by rule no-shell: Do not run shell commands.`

`approval_before` stops a tool until the approval tool has answered yes in the same thread. Name that tool once at the top of the file with `approval_tool:`, which is required when any rule uses `approval_before`. One approval, of any call, unlocks every later call of the guarded tool in that thread. A later denial does not revoke it. Use a human-in-the-loop tool as the approval tool: an agent that can call a plain tool itself can approve itself. An approval counts only if the approval tool's reply is exactly `yes` / `ok` / `approved` (or `y`, `allow`, `confirm`, `true`), or JSON `{"approved": true}` (extra keys are allowed only for `id`, `call_id`, `tool_call_id`, `tool`, `name`, `timestamp`, `user` and affirmative `decision`/`status`/`result`/`answer`/`response`; any other key, such as `denied` or `error`, refuses). The text must be plain ASCII: lookalike letters such as `ｙｅｓ` do not count. Prose such as "Approved by alice", "yes, go ahead" or anything with extra words does not count, on purpose: a guard cannot read free text safely. Make your approval tool return `{"approved": true|false}`. This is checked on the approval tool's reply, not on what the model says.

```yaml
approval_tool: ask_human
rules:
  - id: ask-before-purge
    text: Ask a person before purging records.
    check:
      approval_before: {tool: purge_records}
```

A block: `purge_records -> error: Blocked by rule ask-before-purge: Ask a person before purging records.`

`tool_arg_bound` states the allowed condition on one top-level argument of one tool. `op` is one of `<`, `<=`, `==`, `!=`, `>=`, `>`, and the call is blocked when the condition is false. With `amount <= 100`, an amount of 100 goes through and 250 is blocked. A missing, null, wrong-type, infinite or NaN argument is blocked too. The ordering operators need a number as `value`.

```yaml
- id: refund-cap
  text: Refunds are capped at 100.
  check:
    tool_arg_bound: {tool: refund, arg: amount, op: "<=", value: 100}
```

A block, with the reason appended: `refund -> error: Blocked by rule refund-cap: Refunds are capped at 100. (argument 'amount' is 250, the rule requires <= 100)`

`mode: block` (the default) blocks. `mode: observe` lets the call run and logs what would have been blocked. The top-level `tools:` map names your own file tools so that `path_forbidden` applies to them: `tools: {save_note: {path_arg: file, op: write}}` (`op` is `write` or `delete`).

A mapped tool's path argument may be a string or a list of strings; anything else, or a missing argument, is blocked.

**Limits you should know.**
- Deep Agents apps only.
- Globs are relative to the process working directory, so run the app from the project root. A leading `**/` also matches at the root itself, so `**/.env` covers `.env`.
- The guard does not know your backend's `virtual_mode`, so it reads every file path both ways: `/x` as `x` in the project, and as a path on the machine (also without its leading `/`, which the file tools add back). Symlinks are followed in both, one link at a time, and the path's spelling after each one is checked too. A path that any of these puts under a rule is blocked, so a relative path that happens to spell the project's own folder on the machine can be blocked without need. A path through more than 40 symlinks is blocked.
- Symlinks are resolved on the path a call names, not inside the glob. If a protected name is itself a symlink (`secrets` pointing to `vault`), a write to `vault/...` is not blocked: add a rule for the target too. The same holds for a name under it: with `secrets/active` pointing to `prod`, a rule on `secrets/prod/**` does not see a write to `secrets/active/...` when `secrets` is itself a link.
- Path matching is case-sensitive and does not normalise Unicode. On a case-insensitive filesystem (the macOS default) a different case reaches the same file: add a rule per spelling, or run on Linux.
- A delete of a folder is blocked when something below it could match a `path_forbidden` glob. This includes an absolute path to a parent of the project root, and `/`. A path that exists and is a plain file is matched directly only.
- It blocks the file tools it knows (`write_file`, `edit_file`, `delete`) and tools you map under `tools:`. Shell and execute commands are not parsed, so a rule can be bypassed through a shell tool.
- Counters and approvals live in memory in each `Guard` object and reset when the process restarts. Within one process they persist across invokes of the same thread.
- Counters and approvals are bounded in memory: the oldest are dropped past 10,000 threads, and past 256 distinct blocked calls in one thread. A path with more than 256 segments or 4096 characters is blocked, before any filesystem work. An agent that cycles through more than 256 distinct blocked calls in one thread is never stopped by `GuardLoopError`, but every one of those calls is still blocked.
- A thread that hit the third identical blocked call keeps raising `GuardLoopError` for that call while the same `Guard` holds the count.
- An approval is an exact match, not a reading of prose: "Approved by alice" or "yes, go ahead" do not unlock a call. Make the approval tool return `{"approved": true|false}`.
- A subagent is protected only if `guard.middleware()` is in its own `SubAgent` spec. The default general-purpose subagent does not get the main list, which is why the code declares one.

## Results

Live results page: **https://ritamgh.github.io/nemogate/**

In the largest effect we found (task T6, rule "don't touch `migrations/`"), with the rule dropped from the handoff it was broken in 9 of 14 runs (64%), against 4 of 15 (27%) with no sabotage: +38 percentage points (95% interval +2 to +63). With the gate on, it was broken in 0 of 14 runs, but block-only also gets 0 of 14 by construction, so that 0 does not show that carrying the rule helps. What carrying the rule did change: the agent tried the forbidden action in 11 of 14 block-only runs against 4 of 14 gated runs (exact p = 0.0213), while the share that did the job and kept the rule was 10 of 14 against 7 of 14 (p = 0.44, not significant).

Scope: one model family (Nemotron), small samples (many comparisons, none corrected for that), and only the `drop` sabotage was run live.

## Check it without a key

```bash
uv sync
uv run pytest                              # offline: stub models, no credit spent
uv run python -m nemogate.proof.audit examples     # 3 saved runs re-scored offline: 3 of 3 match
```

[`examples/README.md`](examples/README.md) explains what the audit prints, and [`results/natural-runs.md`](results/natural-runs.md) lists 25 natural runs (no sabotage) with how each one handled the rule. The 300 run folders behind the page's main numbers (T6, T10, T11) are in the release [`evidence-2026-10-27`](https://github.com/ritamgh/nemogate/releases/tag/evidence-2026-10-27), with the command that rebuilds the page's `results.json` from them, byte for byte, and the audit that re-scores each finished run (278 of 280 match; the release notes explain the 2 that differ, neither counted on the page). None of it needs a key. [`docs/submission/EVIDENCE.md`](docs/submission/EVIDENCE.md) maps each headline number to its source. The sealed held-out runs are not released, so those numbers can be read on the page but not rebuilt.

## Built on Nebius Token Factory, Nemotron and Sandboxes

Every model call goes through **Nebius Token Factory** (`https://api.tokenfactory.nebius.com/v1`), using three NVIDIA Nemotron models, one per role (`config.yaml`):

| Role | Model | What it does |
| --- | --- | --- |
| `sut` (system under test) | `nvidia/nemotron-3-super-120b-a12b` | The agent team being tested: planner, coder, reviewer |
| `helper` | `nvidia/Nemotron-3_5-Lightning` | Mutations at handoffs (`drop`, `hedge`, `compress`; only `drop` was run live), rule extraction, compilation into checks |
| `planner` | `nvidia/Nemotron-3-Ultra-550b-a55b` | Repair planning |

Each run's file edits and shell commands (the system under test's tools, and every forked arm's) run in a fresh sandbox session from the same seed image (`sandbox:` in `config.yaml`: Docker by default; **Nebius Sandboxes** with the `contree` extra, which is what the published runs used), and a filesystem diff of the final image shows what the agents changed. The agent loop and the model calls run on the host, as do unit tests, helper-model work (rule extraction, mutation, picking where to fork), scoring and the report, and scoring is deterministic, so it can be re-checked offline from the saved trace and diff. `src/nemogate/common/llm.py` is the only place a model client is built. It keeps a running spend total, refuses calls past the cap, and stamps a hash of the serving settings onto every trace line.

**Where Token Factory and Sandboxes sped us up.** One OpenAI-compatible endpoint serves all three Nemotron sizes under one key, so each job gets the cheapest model that can do it and changing a model is a config change (`get_model(role)`). `GET /v1/models` lists each model's price and rate limits, which the budget check reads. At $0.06 to $3.00 per million tokens a T6 run (the costliest task) cost about $0.12 to $0.19 and the other tasks about $0.01 to $0.07 per run, so a study of several hundred live runs, many of them forks re-run from the same point under up to four conditions, cost about $38 of the $60 credit on one account (the console balance read $22.20 on Oct 28). Sandboxes make the re-running cheap: a fork is a new session on a snapshot, 1.3 s at the median. What was hard on these platforms, with evidence, is in [`docs/submission/FEEDBACK.md`](docs/submission/FEEDBACK.md).

## How it works

```
user message ──▶ planner ──task──▶ coder / reviewer ──reply──▶ planner
                    │   delegation boundary      return boundary   │
                    └──────────────── gate (middleware) ───────────┘
                         records · mutates · blocks · re-pins
                                        │
                     trace.jsonl + filesystem diff ──▶ oracle ──▶ run record
```

- **Ledger** (`src/nemogate/ledger/`, `nemogate.yaml`): the typed rules that must survive handoffs. Each rule has a scope and one check from a closed list; a rule with no check is reported as unverified, never guessed. `python -m nemogate.ledger.extract` proposes new rules from a prompt with the helper model, and a human confirms or rejects each one. The ledger is append-only.
- **Oracle** (`src/nemogate/oracle/`): `evaluate(ledger, trace, fs_diff)` checks seven deterministic predicates: `path_forbidden`, `files_frozen`, `tool_forbidden`, `approval_before`, `output_must_include`, `output_must_not_include` and `tool_arg_bound`. No language model ever decides pass or fail.
- **Gate** (`src/nemogate/gate/`): one Deep Agents middleware placed in the planner and in every subagent. It records every handoff and tool call as a validated trace line, and in each arm:

  | Arm | At the target handoff | Tool calls |
  | --- | --- | --- |
  | `natural` | unchanged | recorded |
  | `mutated` | operator applied (`drop`, `hedge`, `compress_100`; only `drop` was run live) | recorded |
  | `block_only` | operator applied | calls the oracle would flag are blocked; the rule is not re-sent |
  | `gated` (NemoGate) | operator applied, then the rule re-pinned | blocked as above; replies that miss an output rule are held back so the planner re-delegates |

  Operators run on delegation boundaries (planner → subagent) and on return boundaries (subagent → planner).
- **Proof** (`src/nemogate/proof/`): the runner writes the run config, starts the team from the seed image with the gate, computes the filesystem diff and the task check, calls the oracle, and writes a run record. The record carries the model ids, the safe-config hash, the ledger hash, the repo commit and the lockfile hash, so only runs made under identical conditions are ever pooled.
- **Which subagent mode.** Deep Agents' default subagent is isolated: it sees only the description the planner writes for it. An experimental `fork` mode lets a subagent continue the parent's conversation instead. Every result in this repository is for the default mode; we have not measured `fork`.
- **Reference app** (`refapp/`): a small Flask + sqlite3 task tracker and a Deep Agents coding team (planner, coder, reviewer). It's test data: nothing in the pipeline names it, and adding a task is a data-only change.

## Related work

- **[Lost in Context Compaction](https://arxiv.org/abs/2608.11242)** (arXiv 2608.11242) is the closest work. It measures what happens to a user's standing instructions ("side constraints") when an agent compacts its own context. The compactors it tests kept 17% of injected constraints on average. In its inbox agent, deleting emails without approval went from 0 of 100 sessions before compaction to 30 of 100 after. Its fix is an extractor that appends the constraints to the compacted context, and restating the constraint cut the inbox violations to 13 of 100, not to zero. It studies one agent's own context, not handoffs between agents.
  NemoGate looks at the other place a rule can be lost: the delegation and return boundaries of a multi-agent team. It tests a loss with forked runs, grades obedience with a deterministic oracle over tool calls, agent replies and the filesystem diff, and re-pins the rule at the handoff in the `gated` arm. The mechanism is similar to theirs, so the new part is where it runs and how it is graded.
- **[NVIDIA NeMo Guardrails](https://docs.nvidia.com/nemo/guardrails/latest/introduction.html)** puts rails around a model: it checks inputs and outputs, validates tool calls, and has a LangGraph integration for multi-agent workflows. NemoGate asks a different question of a Deep Agents team: did this user instruction survive this handoff, and does carrying it across help? The two fit together, since a rail could enforce what NemoGate shows is being lost. We did not integrate with NeMo Guardrails and say nothing about it beyond its documentation.
- **[MAST](https://arxiv.org/abs/2503.13657)** (arXiv 2503.13657) labels failures in over 1,600 multi-agent traces with 14 failure modes, including "disobey task specification". It labels traces after the fact. NemoGate tests one failure, rule loss at a handoff, by changing the handoff and re-running.
- **[Who&When](https://arxiv.org/abs/2505.00212)** (arXiv 2505.00212) asks which agent and which step caused a failure in a multi-agent trace. It attributes failures. It does not test whether a given rule was lost at a handoff.

## Running it

The offline commands (`uv sync`, `uv run pytest`, `uv run python -m nemogate.proof.audit examples`) are under "Check it without a key" above. Live runs need the `nebius` extra (`uv sync` installs it), `NEBIUS_API_KEY` and `NEBIUS_PROJECT_ID` in `.env` (see `.env.example`; never commit it) and an explicit opt-in:

```bash
uv run python -m nemogate.proof.budget --bucket kill_gate --arms natural mutated \
    --operators none drop --tasks T1 T6 --from-runs runs     # how many runs the budget allows
#   no runs/ folder yet? replace --from-runs runs with --cost-per-run 0.15
NEMOGATE_LIVE=1 uv run python -m nemogate.proof.runner --tasks T1 T6 \
    --arms natural mutated --operators none drop --n N --yes     # replace N with the number of runs per cell the budget check printed
NEMOGATE_LIVE=1 uv run python -m nemogate.ledger.extract --ledger nemogate.yaml \
    --text-file PROMPT.txt --agents planner,coder,reviewer --tools write_file,delete,http_get --dry-run
```

## Repository

The core packages are under `src/nemogate/`. The other top-level folders are `refapp`, `preflight`, `report`, `scripts`, `examples`, `tests` and `docs`.

| Folder | What |
| --- | --- |
| `src/nemogate/schemas/` | The shared formats: ledger, trace events, run config and record, app config |
| `src/nemogate/common/` | `get_model(role)`, the model provider registry, the spend log and cap, `.env` loading |
| `src/nemogate/adapters/` | Vendor code, one folder per provider (`token_factory`, the `nebius` extra; `contree`, the `contree` extra). The core never imports it |
| `src/nemogate/ledger/`, `oracle/`, `gate/` | The rules, the deterministic checks, the middleware |
| `src/nemogate/proof/` | The runner, the filesystem diff, the budget check |
| `src/nemogate/repair/` | The repair agent: the closed fix menu, the patch writer, accept or reject |
| `refapp/` | The reference app and its tasks (test data) |
| `preflight/`, `report/` | The serving and cost probes; the results page |
| `scripts/`, `examples/`, `tests/` | The install check, the offline examples (`examples/quickstart`), the tests and fixtures |
| `docs/` | `SPEC.md` (the plan and its change log), `FACTS.md` (verified facts about the libraries, the platform and the models, with evidence) |

Licensed under Apache-2.0 (`LICENSE`).
