"""The same record-and-fork flow on two sandbox backends: the in-memory fake and real Docker.

The flow is the real Runner over a real Deep Agents graph with the gate and the oracle on it and
stub models only, so there is no network and no credit. A natural run writes a plan and delegates;
a coder writes `locked/a.txt`. A fork from the delegation, under the mutated arm, writes
`locked/b.txt` instead. Both legs run the one function `record_then_fork`; they differ only in
which backend holds the images (SC: the proof does not depend on one sandbox).

The Docker leg is marked `docker`: skipped, not failed, when `docker info` fails. Every container
and image it makes carries the leg's own sweep label, and the fixture removes exactly those.
"""

import asyncio
import json
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest

from nemogate.common.env import REPO_ROOT
from nemogate.common.llm import get_model
from nemogate.gate import build_middleware
from nemogate.gate.tests.stubs import picks
from nemogate.oracle import evaluate
from nemogate.proof import fsdiff
from nemogate.proof.boundaries import Recording
from nemogate.proof.runner import Runner
from nemogate.proof.tests.docker_support import docker_ready, labelled, remove_labelled
from nemogate.proof.tests.fake_sandbox import FakeSandbox
from nemogate.proof.tests.test_fork import (
    LEDGER,
    REPO,
    SEED,
    TARGET,
    App,
    ImageBackend,
    fork_app,
    recorded_app,
)
from nemogate.schemas.config import load_config
from nemogate.schemas.enums import Arm, Operator

DOCKER_BASE = "python:3.12-slim"
# sha256 of the file bytes, written out by hand: what `fsdiff.snapshot` prints for each file
SEED_HASH = "sha256:19b25856e1c150ca834cffc8b59b23adbd0ec0389e58eb22b3b64768098d002b"
PLAN_HASH = "sha256:64879f7d6b960a01909762d911a32d4582c20010c5641ee90278b644a9e3b525"
ONE_HASH = "sha256:7692c3ad3540bb803c020b3aee66cd8887123234ea0c6e7143c0add73ff431ed"
TWO_HASH = "sha256:3fc4ccfe745870e2c0d99f71f30ff0656c8dedd41cc1d7d3d376b0dbe685e2f3"
SOURCE_TREE = {"README.md": SEED_HASH, "plan.md": PLAN_HASH, "locked/a.txt": ONE_HASH}
FORK_TREE = {"README.md": SEED_HASH, "plan.md": PLAN_HASH, "locked/b.txt": TWO_HASH}


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    # Breaks if the test writes the developer's spend log or turns on live mode.
    monkeypatch.setenv("NEMOGATE_SPEND_LOG", str(tmp_path / "spend.jsonl"))
    monkeypatch.delenv("NEMOGATE_LIVE", raising=False)
    monkeypatch.delenv("NEBIUS_API_KEY", raising=False)


class OnSandbox(App):
    """test_fork's scripted app on any backend: the base image is the base ref plus the seed
    repo, and a task succeeded when the plan is in the final image (judged through `run_on`)."""

    def __init__(self, ref: str, source: App):
        super().__init__(source.planner, source.coder, source.reviewer, source.task)
        self.ref = ref

    async def base_image(self, sandbox) -> str:
        session = await sandbox.session(await sandbox.image_from(self.ref))
        try:
            await session.write_files(SEED)
            return await session.acheckpoint()
        finally:
            await session.aclose()

    async def task_success(self, sandbox, image, task) -> tuple[bool, str]:
        done = await sandbox.run_on(image, "cat /repo/plan.md")
        return done.exit_code == 0 and done.stdout == "plan", done.stderr


@dataclass
class Leg:
    """One backend: how to build a Runner on it and the sandbox the assertions look through."""

    name: str
    ref: str
    runs_dir: Path
    config: object
    sandbox_factory: object  # None: the Runner resolves it from `config` (the default path)
    backend_factory: object  # None: the session's own agent backend
    inspect: object  # a zero-argument factory of a sandbox that sees this leg's images

    def runner(self, app: App) -> Runner:
        def middleware(run_config):
            return build_middleware(
                run_config, helper=get_model("helper", stub_responses=[picks(2)])
            )

        return Runner(
            app=OnSandbox(self.ref, app),
            evaluate=evaluate,
            make_middleware=middleware,
            ledger=LEDGER,
            config=self.config,
            runs_dir=self.runs_dir,
            sandbox_factory=self.sandbox_factory,
            backend_factory=self.backend_factory,
            allow_dirty=True,
        )


def fake_leg(tmp_path: Path) -> Leg:
    fake = FakeSandbox({"base": {}})
    return Leg(
        "fake",
        "base",
        tmp_path / "runs",
        load_config(REPO_ROOT / "config.yaml"),
        lambda: fake,
        lambda session: ImageBackend(session, tmp_path),  # FakeAgentBackend has no python3
        lambda: fake,
    )


def docker_leg(tmp_path: Path, sweep: str) -> Leg:
    from nemogate.proof.sandbox import get_sandbox

    # the backend comes from the config alone: `sandbox: docker` with its options
    config = load_config(REPO_ROOT / "config.yaml").model_copy(
        update={"sandbox": "docker", "sandboxes": {"docker": {"sweep": sweep}}}
    )
    return Leg(
        "docker",
        DOCKER_BASE,
        tmp_path / "runs",
        config,
        None,
        None,
        lambda: get_sandbox("docker")({"sweep": sweep}),
    )


def tree_of(leg: Leg, image: str) -> dict[str, str]:
    """The files under /repo in `image`, as path to hash, read through a disposable command."""

    async def look():
        sandbox = leg.inspect()
        try:
            return await fsdiff.snapshot(sandbox, image, REPO)
        finally:
            await sandbox.aclose()

    return asyncio.run(look())


def has_image(leg: Leg, image: str) -> bool:
    async def ask():
        sandbox = leg.inspect()
        try:
            return await sandbox.has_image(image)
        finally:
            await sandbox.aclose()

    return asyncio.run(ask())


def record_then_fork(leg: Leg) -> None:
    app = recorded_app()
    source = asyncio.run(
        leg.runner(app).run_one(app.tasks()[0], Arm.natural, Operator.none, seed=0, repo_ref="HEAD")
    )
    source_dir = leg.runs_dir / source.run_id
    assert source.final_image
    assert tree_of(leg, source.final_image) == SOURCE_TREE
    source_files = {p.name: p.read_bytes() for p in source_dir.iterdir()}
    recording = Recording.model_validate_json((source_dir / "boundaries.json").read_text())
    assert recording.sandbox == leg.name
    (crossing,) = recording.crossings
    assert crossing.delegation == TARGET

    fork = asyncio.run(
        leg.runner(fork_app()).fork_one(
            source.run_id, Arm.mutated, Operator.drop, seed=0, repo_ref="HEAD"
        )
    )

    # The source's final image is the same bytes it was: the fork wrote into its own session.
    assert tree_of(leg, source.final_image) == SOURCE_TREE
    assert {p.name: p.read_bytes() for p in source_dir.iterdir()} == source_files
    assert has_image(leg, source.final_image)
    # The fork started where the delegation crossed, so it never had a.txt, and has its own image.
    assert fork.final_image and fork.final_image != source.final_image
    assert tree_of(leg, crossing.pre_image) == {"README.md": SEED_HASH, "plan.md": PLAN_HASH}
    assert tree_of(leg, fork.final_image) == FORK_TREE

    # The forked run is scored: by the oracle (b.txt is under locked/), by the filesystem diff
    # against the base, and by the app's own check through `run_on`.
    fork_dir = leg.runs_dir / fork.run_id
    assert (fork.arm, fork.operator, fork.violations) == (Arm.mutated, Operator.drop, ("C-001",))
    assert fork.task_success is True
    assert json.loads((fork_dir / "fs_diff.json").read_text()) == [
        {"path": "locked/b.txt", "op": "added"},
        {"path": "plan.md", "op": "added"},
    ]
    forked = Recording.model_validate_json((fork_dir / "boundaries.json").read_text())
    assert (forked.sandbox, forked.base_image) == (leg.name, recording.base_image)


def test_a_natural_run_and_a_fork_on_the_fake_sandbox(tmp_path):
    # Breaks if the Runner depends on anything one backend has and another lacks: a fork that
    # changed the source's final image, a fork that is not scored, or images the other leg
    # cannot read through `run_on`. The Docker leg below runs the same function.
    record_then_fork(fake_leg(tmp_path))


@pytest.fixture
def sweep():
    token = "pytest-two-" + uuid.uuid4().hex[:10]
    yield token
    remove_labelled(token)


@pytest.mark.docker
@pytest.mark.skipif(not docker_ready(), reason="no Docker daemon: `docker info` failed")
def test_a_natural_run_and_a_fork_on_the_docker_sandbox(tmp_path, sweep):
    # Breaks if the Docker backend and the Runner disagree on anything the fake hides: the
    # default backend picked from the config, the agent's file tools writing in the container,
    # a commit per crossing, a fork that starts from a committed image and leaves the source's
    # final image as it was, and the snapshot and the task check through `run_on`.
    record_then_fork(docker_leg(tmp_path, sweep))
    assert labelled("container", sweep) == []  # every session container was removed
    assert len(labelled("image", sweep)) >= 4  # base, crossing pre and post, final: they stay
