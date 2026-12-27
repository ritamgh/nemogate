"""`docker gc`: what it lists and removes, against an argv fake and against a real daemon.

The fake tests pin the rules without a daemon: only what carries the `nemogate.owner` label is a
candidate, an image a recorded run still names is kept, a container whose owner may still be
alive is kept, and a dry-run issues no removal. The `docker`-marked tests at the end do one real
clean-up of containers and images made (and labelled) by the test itself.
"""

import asyncio
import json
import os
import socket
import subprocess
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from nemogate.proof import docker as docker_module
from nemogate.proof.docker import _Done, _fail, gc, main
from nemogate.proof.runner import _stops_the_sweep
from nemogate.proof.sandbox import SandboxUnavailableError

from .docker_support import docker_ready, labelled, remove_labelled
from .fake_docker import FakeDocker, Reply

HOST = socket.gethostname()
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def sha(letter: str) -> str:
    return "sha256:" + letter * 64


def cid(letter: str) -> str:
    return letter * 64


def created(hours_ago: float) -> str:
    return (NOW - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")


OLD_FREE, OLD_BASE, OLD_PRE, OLD_POST, OLD_FINAL = (sha(c) for c in "12345")
YOUNG, UNLABELLED, LIVE_OWNED, FOREIGN, GARBLED = (sha(c) for c in "6789a")
# `main` asks the real process table, so the live owner must really exist and the dead one never can
# (Linux hands out pids below 2**22).
ALIVE, DEAD, OTHER_HOST = os.getpid(), 2**22, 4444

IMAGES = {  # id -> (hours old, labels)
    OLD_FREE: (48, {"nemogate.owner": f"{HOST}:{DEAD}", "nemogate.sweep": "s"}),
    OLD_BASE: (48, {"nemogate.owner": f"{HOST}:{DEAD}"}),
    OLD_PRE: (48, {"nemogate.owner": f"{HOST}:{DEAD}"}),
    OLD_POST: (48, {"nemogate.owner": f"{HOST}:{DEAD}"}),
    OLD_FINAL: (48, {"nemogate.owner": f"{HOST}:{DEAD}"}),
    YOUNG: (1, {"nemogate.owner": f"{HOST}:{DEAD}"}),
    UNLABELLED: (480, {"maintainer": "someone else"}),  # the listing filter let it through
    # old and unreferenced, but its run may still be going: checkpoints reach boundaries.json
    # only when a run finishes
    LIVE_OWNED: (48, {"nemogate.owner": f"{HOST}:{ALIVE}"}),
    FOREIGN: (48, {"nemogate.owner": f"another-host:{DEAD}"}),
    GARBLED: (48, {"nemogate.owner": "garbled"}),
}
CONTAINERS = {  # id -> owner label
    cid("a"): f"{HOST}:{DEAD}",
    cid("b"): f"{HOST}:{ALIVE}",
    cid("c"): f"another-host:{DEAD}",
    cid("d"): "garbled",
}


def alive(pid: int) -> bool:
    return pid == ALIVE


def write_runs(root):
    """A runs folder whose records name OLD_BASE, OLD_PRE, OLD_POST (boundaries.json) and
    OLD_FINAL (record.json, written under the legacy key too)."""
    one = root / "run-one"
    one.mkdir(parents=True)
    crossing = {
        "tool_call_id": "t1",
        "delegation": "delegation:planner->coder",
        "returned": "return:coder->planner",
        "pre_checkpoint": "ck1",
        "pre_image": OLD_PRE,
        "post_checkpoint": "ck2",
        "post_image": OLD_POST,
    }
    recording = {"base_image": OLD_BASE, "thread_id": "run-one", "crossings": [crossing]}
    (one / "boundaries.json").write_text(json.dumps(recording))
    (one / "record.json").write_text(json.dumps({"run_id": "run-one", "final_image": OLD_FINAL}))
    return root


@pytest.fixture
def fake(monkeypatch):
    cli = FakeDocker()
    monkeypatch.setattr(docker_module, "_spawn", cli)

    def containers(argv):
        rows = [f"{c}\t{owner}\ts" for c, owner in CONTAINERS.items()]
        return Reply(out="\n".join(rows) + "\n")

    def inspect(argv):
        hours, labels = IMAGES[argv[-1]]
        info = {"Id": argv[-1], "Created": created(hours), "Config": {"Labels": labels}}
        return Reply(out=json.dumps([info]))

    cli.when(("container", "ls"), containers)
    cli.when(("image", "ls"), lambda argv: Reply(out="\n".join(IMAGES) + "\n"))
    cli.when(("image", "inspect"), inspect)
    return cli


def run_gc(runs, **kw):
    kw.setdefault("older_than", 24 * 3600.0)
    return asyncio.run(gc([runs], now=NOW.timestamp, alive=alive, **kw))


def removals(cli: FakeDocker) -> list[list[str]]:
    return [call for call in cli.calls if call[0] == "rm" or call[:2] == ["image", "rm"]]


def test_a_dry_run_lists_what_it_would_remove_and_removes_nothing(fake, tmp_path):
    # Breaks if a dry-run issues any removal, lists an image that no longer-lived record needs
    # to keep, or lists a container whose owner process may still be running.
    report = run_gc(write_runs(tmp_path / "runs"), dry_run=True)

    assert [item.id for item in report.containers] == [cid("a")]
    assert [item.id for item in report.images] == [OLD_FREE]
    assert removals(fake) == []
    assert report.failed == []


def test_an_image_a_recorded_run_names_is_kept_and_so_is_one_that_is_too_young(fake, tmp_path):
    # Breaks if the base, a crossing's pre and post image or a record's final image can be
    # removed while a boundaries.json or record.json still points at it (a later fork would
    # refuse with "image gone"), or if the age floor is ignored.
    report = run_gc(write_runs(tmp_path / "runs"), dry_run=True)

    kept = {item.id: item.reason for item in report.kept}
    assert "referenced" in kept[OLD_BASE]
    assert "referenced" in kept[OLD_PRE]
    assert "referenced" in kept[OLD_POST]
    assert "referenced" in kept[OLD_FINAL]
    assert "younger" in kept[YOUNG]


def test_an_old_unreferenced_image_whose_owner_may_still_run_is_kept(fake, tmp_path):
    # Breaks if image gc skips the owner check that container gc has: a live run's checkpoints
    # are in no boundaries.json yet, so a 48h-old image it still needs would be removed under
    # it. A dead owner (OLD_FREE) is still selected; another host's or an unreadable owner is
    # kept, as for containers.
    report = run_gc(write_runs(tmp_path / "runs"), dry_run=False)

    kept = {item.id: item.reason for item in report.kept}
    assert "still running" in kept[LIVE_OWNED]
    assert "another host" in kept[FOREIGN]
    assert "unreadable" in kept[GARBLED]
    assert [item.id for item in report.images] == [OLD_FREE]
    assert removals(fake)[1:] == [["image", "rm", OLD_FREE]]


def test_an_image_without_the_owner_label_is_never_touched_even_if_it_is_listed(fake, tmp_path):
    # Breaks if gc trusts the listing filter alone: an image whose own config lacks
    # nemogate.owner (someone else's, 480 hours old and unreferenced) must be left alone.
    report = run_gc(write_runs(tmp_path / "runs"), dry_run=False)

    assert UNLABELLED in {item.id for item in report.kept}
    assert UNLABELLED not in " ".join(" ".join(call) for call in removals(fake))
    assert "unlabelled" in {i.id: i.reason for i in report.kept}[UNLABELLED]


def test_a_real_run_removes_the_dead_owners_container_and_the_free_image_only(fake, tmp_path):
    # Breaks if removal widens (a prune, a name pattern, a forced image removal that could take
    # an image a container uses) or hits a container whose owner is alive, on another host or
    # unreadable.
    run_gc(write_runs(tmp_path / "runs"))

    assert removals(fake) == [["rm", "-f", cid("a")], ["image", "rm", OLD_FREE]]
    # nothing but `version`, the two listings, one inspect per listed image and the two removals
    assert {call[0] for call in fake.calls} == {"version", "container", "image", "rm"}
    assert [call for call in fake.calls if call[0] == "container"] == fake.named("container", "ls")


def test_every_listing_filters_on_the_owner_label_and_a_sweep_narrows_it(fake, tmp_path):
    # Breaks if the listing could return an unlabelled container or image (no filter), or if a
    # sweep token does not narrow it (a test's clean-up would take another sweep's leftovers).
    run_gc(write_runs(tmp_path / "runs"), dry_run=True)
    run_gc(write_runs(tmp_path / "again"), dry_run=True, sweep="tok")

    listings = [c for c in fake.calls if c[:2] in (["container", "ls"], ["image", "ls"])]
    wide, narrow = listings[:2], listings[2:]
    assert all("label=nemogate.owner" in call for call in wide)
    assert all("label=nemogate.sweep=tok" in call for call in narrow)
    assert all("--no-trunc" in call for call in listings)


@pytest.mark.parametrize(
    "stderr",
    [
        # Docker 29.9.2, `DOCKER_HOST=unix:///nonexistent.sock docker version` (FACTS 15)
        "failed to connect to the docker API at unix:///nonexistent.sock; check if the path is "
        "correct and if the daemon is running: dial unix /nonexistent.sock: connect: no such "
        "file or directory",
        # Docker 29.9.2, `DOCKER_HOST=tcp://127.0.0.1:1 docker version` (FACTS 15)
        "Cannot connect to the Docker daemon at tcp://127.0.0.1:1. Is the docker daemon running?",
    ],
)
def test_a_lost_daemon_is_unavailable_in_both_failure_texts_of_this_client(stderr):
    # Breaks if `_daemon_down` knows only the older "Cannot connect" text: on Docker 29 a unix
    # socket outage then raises a plain SandboxError and the sweep goes on failing run by run.
    assert docker_module._daemon_down(stderr)
    with pytest.raises(SandboxUnavailableError) as raised:
        _fail(_Done(1, b"", stderr.encode(), False), "exec")
    assert _stops_the_sweep(raised.value)


def test_a_failure_that_only_mentions_the_daemon_in_passing_is_not_an_outage():
    # Breaks if the match is so loose that an ordinary refusal stops the whole sweep.
    assert not docker_module._daemon_down("Error response from daemon: No such container: abc")
    assert not docker_module._daemon_down("exec: no such file or directory")


def test_a_removal_that_docker_refuses_is_reported_and_the_rest_still_go(fake, tmp_path):
    # Breaks if one refused removal (an image a container still uses) stops the clean-up, or is
    # swallowed so the caller thinks it worked.
    fake.when(("rm", "-f"), Reply(1, "", "Error response from daemon: removal in progress"))

    report = run_gc(write_runs(tmp_path / "runs"))

    assert removals(fake)[-1] == ["image", "rm", OLD_FREE]
    assert [(item.id, "removal in progress" in item.reason) for item in report.failed] == [
        (cid("a"), True)
    ]
    assert [item.id for item in report.images] == [OLD_FREE]
    assert report.containers == []


def test_a_runs_folder_that_does_not_exist_is_refused_before_docker_is_asked(fake, tmp_path):
    # Breaks if a typo in --runs-dir reads as "no run references anything" and every old image
    # becomes removable.
    with pytest.raises(ValueError, match="nope"):
        run_gc(tmp_path / "nope")
    assert fake.calls == []
    with pytest.raises(ValueError, match="at least one"):
        asyncio.run(gc([]))
    assert fake.calls == []


def test_the_command_prints_each_decision_and_exits_zero(fake, tmp_path, capsys):
    # Breaks if `python -m nemogate.proof.docker gc --dry-run` prints nothing to act on or
    # reports failure for a clean listing.
    runs = write_runs(tmp_path / "runs")
    assert main(["gc", "--dry-run", "--runs-dir", str(runs), "--older-than", "24h"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert f"would remove container {cid('a')}" in lines[0]
    assert any(line.startswith(f"would remove image {OLD_FREE}") for line in lines)
    assert any(line.startswith(f"keep image {OLD_BASE}") for line in lines)
    assert removals(fake) == []


@pytest.mark.parametrize(
    ("text", "seconds"), [("24h", 86400.0), ("90m", 5400.0), ("2d", 172800.0), ("0", 0.0)]
)
def test_the_age_floor_reads_hours_minutes_and_days(text, seconds):
    # Breaks if `--older-than 24h` is read as seconds (every image would be old enough).
    assert docker_module.parse_age(text) == seconds


def test_a_bad_age_is_an_error():
    with pytest.raises(ValueError, match="12x"):
        docker_module.parse_age("12x")


# ---- one real clean-up on a real daemon ------------------------------------------------------

BASE = "python:3.12-slim"


@pytest.fixture
def sweep():
    token = "pytest-gc-" + uuid.uuid4().hex[:10]
    yield token
    remove_labelled(token)


def docker_out(*argv: str) -> str:
    done = subprocess.run(["docker", *argv], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def dead_pid() -> int:
    child = subprocess.Popen(["true"])
    child.wait()
    return child.pid  # reaped: no process has it now


def made(owner_pid: int, sweep: str, name: str) -> tuple[str, str]:
    """A stopped container (owner label `host:pid`, sweep label) that wrote one file, and the
    image of its filesystem: both labelled, neither used by another container."""
    container = docker_out(
        *("run", "-d", "--network", "none"),
        *("--label", f"nemogate.owner={HOST}:{owner_pid}", "--label", f"nemogate.sweep={sweep}"),
        *("--entrypoint", "sh", BASE, "-c", f"echo {name} > /{name}"),
    )
    docker_out("wait", container)
    image = docker_out("commit", "--pause=false", container).splitlines()[-1]
    return container, image


@pytest.mark.docker
@pytest.mark.skipif(not docker_ready(), reason="no Docker daemon: `docker info` failed")
def test_gc_on_a_real_daemon_removes_only_the_dead_owners_leftovers(sweep, tmp_path):
    # Breaks if the real CLI answers differ from what the fake assumes (listing format, the
    # image `Created` field, `Config.Labels`) so that gc removes nothing, or removes the live
    # owner's container, an image a boundaries.json names, or the unlabelled base image.
    dead_container, dead_image = made(dead_pid(), sweep, "dead")
    live_container, live_image = made(os.getpid(), sweep, "live")
    runs = tmp_path / "runs"
    run = runs / "run-one"
    run.mkdir(parents=True)
    recording = {"base_image": live_image, "thread_id": "run-one", "crossings": []}
    (run / "boundaries.json").write_text(json.dumps(recording))
    base_id = json.loads(docker_out("image", "inspect", BASE))[0]["Id"]
    assert sorted(labelled("container", sweep)) == sorted([dead_container, live_container])

    dry = asyncio.run(gc([runs], older_than=0, dry_run=True, sweep=sweep))
    assert [i.id for i in dry.containers] == [dead_container]
    assert [i.id for i in dry.images] == [dead_image]
    assert sorted(labelled("container", sweep)) == sorted([dead_container, live_container])
    assert sorted(labelled("image", sweep)) == sorted([dead_image, live_image])

    done = asyncio.run(gc([runs], older_than=0, sweep=sweep))

    assert done.failed == []
    assert [i.id for i in done.containers] == [dead_container]
    assert [i.id for i in done.images] == [dead_image]
    assert labelled("container", sweep) == [live_container]
    assert labelled("image", sweep) == [live_image]
    assert json.loads(docker_out("image", "inspect", BASE))[0]["Id"] == base_id
