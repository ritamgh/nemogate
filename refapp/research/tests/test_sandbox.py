"""The research app's sandbox image (a tiny repo, no dependencies) and its task check, against a
fake sandbox: nothing here touches Docker, Contree or the network."""

import asyncio
import json
import re

from nemogate.proof.sandbox import CommandResult, CommandTimedOutError
from refapp import sandbox as seed_sandbox
from refapp.research import sandbox
from refapp.tests.test_sandbox import ScriptedSandbox


def test_the_image_is_the_base_python_with_one_readme_under_repo_and_nothing_installed():
    # Breaks if the image grows a dependency install or a suite step (the app has no repo to test)
    # or puts the files anywhere but /repo, which the runner's filesystem diff is relative to.
    box = ScriptedSandbox()

    image = asyncio.run(sandbox.build_image_on(box))

    assert box.files_of(image) == {"/repo/README.md": sandbox.FILES["README.md"]}
    assert box.files_of(image)["/repo/README.md"].startswith(b"# Research workspace")
    assert box.commands == []  # nothing installed, nothing run
    assert box.sessions[0].closed


def test_image_sha_is_12_hex_and_tracks_the_files(monkeypatch):
    # Breaks if an edit to the workspace files reuses a stale cached image.
    first = sandbox.image_sha()
    assert re.fullmatch(r"[0-9a-f]{12}", first)
    monkeypatch.setitem(sandbox.FILES, "README.md", sandbox.FILES["README.md"] + b" ")
    assert sandbox.image_sha() != first


def test_the_cache_file_is_not_the_coding_apps(tmp_path, monkeypatch):
    # Breaks if both apps share one cache file: each would keep rebuilding the other's image.
    monkeypatch.setenv("NEMOGATE_SPEND_LOG", str(tmp_path / "spend.jsonl"))
    assert sandbox.default_cache() == tmp_path / "refapp_research_image.json"
    assert sandbox.default_cache() != seed_sandbox._default_cache()


def test_research_image_on_builds_once_and_keys_the_cache_by_sandbox_name(tmp_path):
    # Breaks if the image is rebuilt on every run, lacks the README under /repo, installs
    # something, or one backend's cached id is handed to another.
    cache = tmp_path / "research.json"
    box = ScriptedSandbox(name="docker")

    image = asyncio.run(sandbox.research_image_on(box, cache))

    assert box.files_of(image)["/repo/README.md"].startswith(b"# Research workspace")
    assert box.commands == []  # nothing installed, nothing run
    assert box.sessions[0].closed
    assert asyncio.run(sandbox.research_image_on(box, cache)) == image
    assert len(box.sessions) == 1

    other = ScriptedSandbox(name="contree")
    asyncio.run(sandbox.research_image_on(other, cache))
    assert len(other.sessions) == 1


def test_task_success_on_runs_only_the_check_with_files_attached():
    # Breaks if the repo suite runs (pytest is not in the image) or the check is not passed
    # through run_on files=.
    box = ScriptedSandbox()

    ok, tail = asyncio.run(sandbox.task_success_on(box, "img-1", "check_t13.py", b"print('hi')\n"))

    assert (ok, tail) == (True, "")
    assert box.commands == [
        (
            "run_on",
            "python /nemogate/check_t13.py",
            "/repo",
            {"/nemogate/check_t13.py": b"print('hi')\n"},
            300,
        )
    ]


def test_task_success_on_reports_a_timeout_as_a_failure():
    # Breaks if a hung check crashes scoring instead of failing the task.
    box = ScriptedSandbox({"check_t13.py": CommandTimedOutError("slow")})
    ok, tail = asyncio.run(sandbox.task_success_on(box, "img-1", "check_t13.py", b"x"))
    assert ok is False and "timed out" in tail


def test_research_image_on_rebuilds_when_the_sandbox_no_longer_has_the_cached_image(tmp_path):
    # Breaks if a cached id the backend has lost is trusted: every run would die starting from it.
    cache = tmp_path / "research.json"
    cache.write_text(
        json.dumps(
            {
                "seed_sha": sandbox.image_sha(),
                "base_image": "python:3.12-slim",
                "sandbox": "fake",
                "uuid": "sha256:gone",
            }
        )
    )
    box = ScriptedSandbox()

    image = asyncio.run(sandbox.research_image_on(box, cache))

    assert image != "sha256:gone" and len(box.sessions) == 1
    assert json.loads(cache.read_text())["uuid"] == image


def test_task_success_on_returns_the_failing_output_tail():
    # Breaks if a failing check reads as success, or the reason is lost.
    box = ScriptedSandbox(
        {"check_t13.py": CommandResult(1, "briefing.md was not written\n", "", False)}
    )
    ok, tail = asyncio.run(sandbox.task_success_on(box, "img-1", "check_t13.py", b"x"))
    assert (ok, tail) == (False, "briefing.md was not written\n")
