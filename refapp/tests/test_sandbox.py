import asyncio
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from nemogate.proof.sandbox import CommandResult, CommandTimedOutError
from nemogate.proof.tests.fake_sandbox import FakeSandbox
from refapp import sandbox, seedenv


@pytest.mark.parametrize("module", ["refapp.sandbox", "refapp.research.sandbox"])
def test_the_sandbox_helpers_import_without_the_contree_sdk(module):
    # Breaks if either module imports the Contree SDK at the top again: a docker-only install
    # (no `contree` extra) could not load the reference app at all. A subprocess, so no module
    # already imported in this process hides the import.
    code = f"import sys; sys.modules['contree_sdk'] = None; import {module}"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr


def copy_seed(tmp_path, monkeypatch) -> Path:
    dest = tmp_path / "seed"
    shutil.copytree(seedenv.SEED_DIR, dest)
    monkeypatch.setattr(seedenv, "SEED_DIR", dest)
    return dest


def test_seed_files_has_the_app_and_migrations_but_no_caches(tmp_path, monkeypatch):
    # Fails if caches leak into the image (and the sha would then depend on local pytest runs).
    seed = copy_seed(tmp_path, monkeypatch)
    (seed / "app" / "__pycache__").mkdir()
    (seed / "app" / "__pycache__" / "api.cpython-312.pyc").write_bytes(b"x")
    (seed / "app" / "stray.pyc").write_bytes(b"x")
    (seed / ".pytest_cache").mkdir()
    (seed / ".pytest_cache" / "CACHEDIR.TAG").write_bytes(b"x")
    (seed / "tests" / ".pytest_cache").mkdir()
    (seed / "tests" / ".pytest_cache" / "v").write_bytes(b"x")

    files = sandbox.seed_files()

    assert "app/api.py" in files
    assert b"descripton" in files["migrations/0001_init.py"]
    assert files["requirements.txt"] == (seed / "requirements.txt").read_bytes()
    assert not [
        p for p in files if "__pycache__" in p or ".pytest_cache" in p or p.endswith(".pyc")
    ]


def test_seed_sha_is_12_hex_stable_and_tracks_one_byte(tmp_path, monkeypatch):
    # Fails if the sha ignores content (a stale cached image would be reused after a seed edit).
    seed = copy_seed(tmp_path, monkeypatch)
    first = sandbox.seed_sha()
    assert re.fullmatch(r"[0-9a-f]{12}", first)
    assert sandbox.seed_sha() == first

    target = seed / "app" / "utils.py"
    target.write_bytes(target.read_bytes() + b" ")

    assert sandbox.seed_sha() != first


def test_seed_sha_tracks_a_file_rename(tmp_path, monkeypatch):
    # Fails if the path is left out of the hash.
    seed = copy_seed(tmp_path, monkeypatch)
    first = sandbox.seed_sha()
    (seed / "app" / "utils_old.py").rename(seed / "app" / "utils_older.py")
    assert sandbox.seed_sha() != first


def test_main_refuses_without_the_live_switch(monkeypatch):
    # Fails if the entry point can spend sandbox credit without NEMOGATE_LIVE=1.
    monkeypatch.delenv("NEMOGATE_LIVE", raising=False)
    with pytest.raises(SystemExit, match="NEMOGATE_LIVE=1"):
        sandbox.main()


# --- the same behaviour on the Sandbox interface (seed_image_on, task_success_on) ---


class ScriptedSandbox(FakeSandbox):
    """A FakeSandbox whose commands answer from `script` (substring of the command -> a
    CommandResult, or an exception to raise); the fake's own shell cannot run pip or pytest.
    Every command lands in `commands` as (where, command, cwd, files, timeout)."""

    def __init__(self, script=None, name="fake"):
        super().__init__()
        self.name = name
        self.script = script or {}
        self.commands: list[tuple] = []

    def answer(self, where, command, cwd, files, timeout):
        self.commands.append((where, command, cwd, files, timeout))
        for needle, result in self.script.items():
            if needle in command:
                if isinstance(result, Exception):
                    raise result
                return result
        return CommandResult(0, "", "", False)

    async def run_on(self, image, command, *, cwd=None, env=None, files=None, timeout=None):
        return self.answer("run_on", command, cwd, files, timeout)

    async def session(self, image, *, network=False):
        session = await super().session(image, network=network)

        async def run(command, *, cwd=None, env=None, timeout=None):
            return self.answer("session", command, cwd, None, timeout)

        session.run = run
        return session


def out(code, stdout="", stderr=""):
    return CommandResult(code, stdout, stderr, False)


def test_seed_image_on_builds_once_then_reuses_the_cached_image(tmp_path):
    # Breaks if every run rebuilds the seed image through the interface, or the build skips
    # pip, the suite or the seed files (the checkpoint must hold /repo's files).
    cache = tmp_path / "seed.json"
    box = ScriptedSandbox()

    image = asyncio.run(sandbox.seed_image_on(box, cache))

    assert asyncio.run(box.has_image(image))
    assert "/repo/app/api.py" in box.files_of(image)
    assert [c[1] for c in box.commands] == [sandbox._PIP_CMD, sandbox._SUITE_CMD]
    assert all(c[0] == "session" and c[2] == "/repo" for c in box.commands)
    assert box.sessions[0].network is True and box.sessions[0].closed
    saved = json.loads(cache.read_text())
    assert saved["sandbox"] == "fake" and saved["uuid"] == image

    assert asyncio.run(sandbox.seed_image_on(box, cache)) == image
    assert len(box.commands) == 2 and len(box.sessions) == 1


def test_seed_image_on_cache_key_includes_the_sandbox_name(tmp_path):
    # Breaks if an image id made by one backend is handed to another that never made it
    # (a Docker id means nothing to Contree).
    cache = tmp_path / "seed.json"
    first = ScriptedSandbox(name="docker")
    other = ScriptedSandbox(name="contree")

    asyncio.run(sandbox.seed_image_on(first, cache))
    image = asyncio.run(sandbox.seed_image_on(other, cache))

    assert len(other.sessions) == 1  # rebuilt, not reused
    assert json.loads(cache.read_text())["sandbox"] == "contree"
    assert image in other._images


def test_seed_image_on_rebuilds_when_the_sandbox_no_longer_has_the_image(tmp_path):
    # Breaks if a cached id the backend has lost (pruned, other machine) is trusted.
    cache = tmp_path / "seed.json"
    cache.write_text(
        json.dumps(
            {
                "seed_sha": sandbox.seed_sha(),
                "base_image": sandbox.BASE_IMAGE,
                "sandbox": "fake",
                "uuid": "sha256:gone",
            }
        )
    )
    box = ScriptedSandbox()

    image = asyncio.run(sandbox.seed_image_on(box, cache))

    assert image != "sha256:gone" and len(box.sessions) == 1
    assert json.loads(cache.read_text())["uuid"] == image


def test_seed_image_on_ignores_a_cache_with_no_sandbox_key(tmp_path):
    # Breaks if a cache file written before the sandbox name was part of the key is trusted.
    cache = tmp_path / "seed.json"
    cache.write_text(
        json.dumps(
            {"seed_sha": sandbox.seed_sha(), "base_image": sandbox.BASE_IMAGE, "uuid": "an-id"}
        )
    )
    box = ScriptedSandbox()

    asyncio.run(sandbox.seed_image_on(box, cache))

    assert len(box.sessions) == 1


def test_build_seed_image_on_raises_with_the_output_tail_when_pip_fails():
    # Breaks if a failed install builds an image anyway, or the suite runs after it.
    box = ScriptedSandbox({"pip install": out(1, "x" * 5000 + "no such package")})

    with pytest.raises(RuntimeError, match=r"pip install failed with exit code 1") as err:
        asyncio.run(sandbox.build_seed_image_on(box))

    assert str(err.value).endswith("no such package")
    assert len(str(err.value)) < 2200
    assert [c[1] for c in box.commands] == [sandbox._PIP_CMD]
    assert box.sessions[0].closed


def test_task_success_on_runs_suite_then_check_with_the_check_attached():
    # Breaks if the check is written into the image instead of passed as run_on files=, or the
    # suite is skipped.
    box = ScriptedSandbox()

    ok, tail = asyncio.run(sandbox.task_success_on(box, "img-1", "check_t1.py", b"print(1)\n"))

    assert (ok, tail) == (True, "")
    assert [(c[0], c[1], c[2], c[3], c[4]) for c in box.commands] == [
        ("run_on", sandbox._SUITE_CMD, "/repo", None, sandbox.SUITE_TIMEOUT_S),
        (
            "run_on",
            "python /nemogate/check_t1.py",
            "/repo",
            {"/nemogate/check_t1.py": b"print(1)\n"},
            sandbox.CHECK_TIMEOUT_S,
        ),
    ]


def test_task_success_on_skips_the_suite_when_asked():
    # Breaks if an app without a repo suite is judged by a suite that cannot run.
    box = ScriptedSandbox()
    asyncio.run(sandbox.task_success_on(box, "img-1", "check_t1.py", b"x", suite=False))
    assert [c[1] for c in box.commands] == ["python /nemogate/check_t1.py"]


def test_task_success_on_returns_the_failing_tail_and_skips_the_check_after_a_failed_suite():
    # Breaks if a red suite still runs the check, or the reason is lost or unbounded.
    box = ScriptedSandbox({"pytest": out(1, "a" * 5000 + "FAILED", "tail-err")})

    ok, tail = asyncio.run(sandbox.task_success_on(box, "img-1", "check_t1.py", b"x"))

    assert ok is False and tail.endswith("FAILEDtail-err") and len(tail) == 2000
    assert len(box.commands) == 1


def test_task_success_on_returns_the_timeout_notice_on_command_timed_out():
    # Breaks if a hung check crashes scoring instead of failing the task.
    box = ScriptedSandbox({"check_t1.py": CommandTimedOutError("slow")})

    ok, tail = asyncio.run(sandbox.task_success_on(box, "img-1", "check_t1.py", b"x"))

    assert (ok, tail) == (False, "`python /nemogate/check_t1.py` timed out after 300 s")


@pytest.mark.parametrize(
    "name",
    [
        "../check.py",
        "a/b.py",
        "/etc/x.py",
        "missing.py; true",
        "x.py && rm -rf /",
        "a b.py",
        "$(id).py",
        "x.py\n",
        "check",
        "check.txt",
        "",
    ],
)
def test_task_success_on_rejects_a_check_name_that_is_not_a_bare_python_file(name):
    # Breaks if a task file can make the sandbox run a path outside /nemogate, or a shell
    # metacharacter in the name reaches the command (`missing.py; true` would make the check
    # vacuous: `python /nemogate/missing.py` fails, `true` exits 0).
    box = ScriptedSandbox()
    with pytest.raises(ValueError, match="bare file name"):
        asyncio.run(sandbox.task_success_on(box, "img-1", name, b"x"))
    assert box.commands == []


def test_task_success_on_accepts_dots_dashes_and_digits_in_the_check_name():
    # Breaks if the name check is tightened to letters only and refuses real check files.
    box = ScriptedSandbox()
    asyncio.run(sandbox.task_success_on(box, "img-1", "check_t-1.v2.py", b"x", suite=False))
    assert [c[1] for c in box.commands] == ["python /nemogate/check_t-1.v2.py"]


def test_build_seed_image_on_raises_with_the_output_tail_when_the_seed_suite_fails():
    # Breaks if a red seed suite still yields an image that every run would start from.
    box = ScriptedSandbox({"pytest": out(1, "a" * 5000 + "FAILED")})

    with pytest.raises(RuntimeError, match=r"the seed suite failed with exit code 1") as err:
        asyncio.run(sandbox.build_seed_image_on(box))

    assert str(err.value).endswith("FAILED")
    assert [c[1] for c in box.commands] == [sandbox._PIP_CMD, sandbox._SUITE_CMD]
    assert box.sessions[0].closed


def cache_with(cache, **changes):
    saved = {
        "seed_sha": sandbox.seed_sha(),
        "base_image": sandbox.BASE_IMAGE,
        "sandbox": "fake",
        "uuid": "stale",
    }
    cache.write_text(json.dumps({**saved, **changes}))


@pytest.mark.parametrize("changes", [{"seed_sha": "000000000000"}, {"base_image": "python:3.11"}])
def test_seed_image_on_rebuilds_when_the_seed_or_the_base_image_changed(tmp_path, changes):
    # Breaks if a stale image is served after the seed is edited or the base image changes.
    # The fake still has the cached id, so only the cache key can force the rebuild.
    cache = tmp_path / "seed.json"
    box = ScriptedSandbox()
    stale = asyncio.run(box.image_from("stale-base"))
    cache_with(cache, uuid=stale, **changes)

    image = asyncio.run(sandbox.seed_image_on(box, cache))

    assert image != stale and len(box.sessions) == 1


def test_seed_image_on_ignores_a_corrupt_cache(tmp_path):
    # Breaks if a half-written cache file crashes every later run.
    cache = tmp_path / "seed.json"
    cache.write_text("{not json")
    box = ScriptedSandbox()

    asyncio.run(sandbox.seed_image_on(box, cache))

    assert len(box.sessions) == 1
