"""What the tests that talk to a real Docker daemon share: the skip rule and the clean-up.

A test module marks itself with `pytestmark = DOCKER` and then reports SKIPPED, not failed, on a
machine without a running daemon. Nothing here starts, stops or prunes the daemon: clean-up
removes only containers and images that carry the label of the one sandbox a test made.
"""

import subprocess

import pytest


def docker_ready() -> bool:
    """True when `docker info` answers within 10 s; any failure (no CLI, daemon down) is False."""
    try:
        done = subprocess.run(["docker", "info"], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


DOCKER = [
    pytest.mark.docker,
    pytest.mark.skipif(not docker_ready(), reason="no Docker daemon: `docker info` failed"),
]


def labelled(kind: str, sweep: str) -> list[str]:
    """Ids of the containers (`container`) or images (`image`) labelled with this sweep token."""
    listing = ["container", "ls", "-a"] if kind == "container" else ["image", "ls", "-a"]
    done = subprocess.run(
        ["docker", *listing, "--no-trunc", "-q", "--filter", f"label=nemogate.sweep={sweep}"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return sorted(set(done.stdout.split()))


def remove_labelled(sweep: str) -> None:
    """Remove every container and image a test's sandbox left, found by its own sweep label."""
    for container in labelled("container", sweep):
        subprocess.run(["docker", "rm", "-f", container], capture_output=True, timeout=60)
    for image in labelled("image", sweep):
        subprocess.run(["docker", "image", "rm", image], capture_output=True, timeout=60)
