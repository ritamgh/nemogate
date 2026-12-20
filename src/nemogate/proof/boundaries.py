"""Boundary recording and fork points: where a run can be forked from, and what to restore.

The contract is in src/nemogate/proof/README.md, section "boundaries.py".
"""

import re
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from pydantic import BaseModel, PositiveInt, SerializerFunctionWrapHandler, model_serializer

from nemogate.schemas.enums import STRICT, BoundaryId, NonEmptyStr

TASK_TOOL = "task"  # Deep Agents' delegation tool (docs/FACTS.md section 4)
_AGENT = re.compile(r"[A-Za-z0-9_-]+")  # an agent name a boundary id can hold


class Crossing(BaseModel):
    """One delegation (`task` call) and its return, with the checkpoint and image at each."""

    model_config = STRICT
    tool_call_id: NonEmptyStr
    delegation: BoundaryId  # delegation:<sender>-><subagent>
    returned: BoundaryId  # return:<subagent>-><sender>
    pre_checkpoint: NonEmptyStr  # root checkpoint of the step that runs the call: the fork point
    pre_image: NonEmptyStr  # session image when the delegation crossed
    post_checkpoint: NonEmptyStr | None  # root checkpoint right after that step; None if absent
    post_image: NonEmptyStr | None  # session image when the reply crossed; None if it never did


class Recording(BaseModel):
    """`boundaries.json`: every crossing of a run, in delegation order."""

    model_config = STRICT
    base_image: NonEmptyStr  # the image the app's run started from (a fork keeps its source's)
    thread_id: NonEmptyStr  # the checkpoint thread (a fork keeps its source's)
    # the backend that made the images; None in a file written before sandboxes were named. A fork
    # then goes only to a sandbox that declares `reads_unnamed_recordings` (the one that made them).
    sandbox: NonEmptyStr | None = None
    crossings: tuple[Crossing, ...]


class ForkOrigin(BaseModel):
    """`fork.json`: the recorded run a fork continues, and the crossing it resumed before.

    `crossing_index` says which crossing of the target boundary that is when it is not the first
    (1 = the second). It is left out of the file for the first, so a fork cut there, and every
    fork.json written before forks could cut later, reads and writes as it always did.
    """

    model_config = STRICT
    source_run_id: NonEmptyStr
    crossing: Crossing
    crossing_index: PositiveInt | None = None

    @model_serializer(mode="wrap")
    def _leave_out_the_first(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        if self.crossing_index is None:
            data.pop("crossing_index", None)
        return data


def _sender(target_boundary: str) -> str:
    """The delegating agent: X in delegation:X->Y, in return:Y->X and in compaction:X."""
    kind, _, rest = target_boundary.partition(":")
    if kind == "compaction":
        return rest
    sender, _, receiver = rest.partition("->")
    return sender if kind == "delegation" else receiver


class BoundaryRecorder(AgentMiddleware):
    """Records each `task` call's checkpoint and the session's image as it crosses.

    The checkpoint is `checkpoint_map[""]` of the tool call's config, the root checkpoint the
    `tools` step runs from (`checkpoint_id` is None there; docs/FACTS.md section 5). The image is
    the session's `checkpoint()` taken before the call runs and after it returns (`acheckpoint()`
    in the async hook, which waits for a running command). The sender is the calling agent's
    `lc_agent_name`, else the sender of the run's target boundary, as the gate names it.
    """

    def __init__(self, session: Any, target_boundary: str) -> None:
        super().__init__()
        self._session = session
        self._sender = _sender(target_boundary)
        self._open: dict[str, dict[str, Any]] = {}  # tool call id -> fields; delegation order

    def _begin(self, request: Any) -> dict[str, Any] | None:
        """The fields of a crossing but its images, or None when the call crosses no boundary."""
        call = request.tool_call
        sub = call["args"].get("subagent_type")
        if call["name"] != TASK_TOOL or not isinstance(sub, str) or not _AGENT.fullmatch(sub):
            return None
        config = request.runtime.config
        agent = (config.get("metadata") or {}).get("lc_agent_name") or self._sender
        if not _AGENT.fullmatch(agent):
            return None  # no valid boundary id names this call: never let recording crash a run
        return {
            "tool_call_id": call["id"],
            "delegation": f"delegation:{agent}->{sub}",
            "returned": f"return:{sub}->{agent}",
            "pre_checkpoint": config["configurable"]["checkpoint_map"][""],
            "post_image": None,
        }

    def _enter(self, fields: dict[str, Any], image: str) -> None:
        self._open[fields["tool_call_id"]] = {**fields, "pre_image": image}

    def _leave(self, fields: dict[str, Any], image: str) -> None:
        self._open[fields["tool_call_id"]]["post_image"] = image

    def wrap_tool_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        fields = self._begin(request)
        if fields is None:
            return handler(request)
        self._enter(fields, self._session.checkpoint())
        result = handler(request)
        self._leave(fields, self._session.checkpoint())
        return result

    async def awrap_tool_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        fields = self._begin(request)
        if fields is None:
            return await handler(request)
        self._enter(fields, await self._session.acheckpoint())
        result = await handler(request)
        self._leave(fields, await self._session.acheckpoint())
        return result

    def crossings(self, children: Mapping[str, str]) -> tuple[Crossing, ...]:
        """Every crossing so far. `children` maps a root checkpoint id to the id of this run's
        checkpoint right after it; a crossing whose reply never came has no post checkpoint."""
        out = []
        for fields in self._open.values():
            replied = fields["post_image"] is not None
            post = children.get(fields["pre_checkpoint"]) if replied else None
            out.append(Crossing(**fields, post_checkpoint=post))
        return tuple(out)


def crossings_of(recording: Recording, boundary: str) -> tuple[Crossing, ...]:
    """Every crossing whose delegation or return is `boundary`, in delegation order: where a
    fork of the run can resume (the runner picks one, src/nemogate/proof/README.md "fork_one")."""
    return tuple(c for c in recording.crossings if boundary in (c.delegation, c.returned))


def fork_point(recording: Recording, boundary: str) -> Crossing | None:
    """The first crossing whose delegation or return is `boundary`, None if the run never
    crossed it. A fork resumes before it unless a later handoff of the boundary is the first to
    carry the rule (the runner's cut). A return forks before its delegation too: no root
    checkpoint lies between the subagent finishing and its reply, so the call runs again.
    """
    return next(iter(crossings_of(recording, boundary)), None)


def copy_checkpoints(src: Path, dst: Path) -> None:
    """Copy a SQLite checkpoint database, including rows still in its write-ahead log."""
    if not src.is_file():
        raise FileNotFoundError(f"no checkpoint database at {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(src)) as source, closing(sqlite3.connect(dst)) as target:
        source.backup(target)
