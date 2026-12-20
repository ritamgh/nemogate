"""RefApp: the reference coding team seen through nemogate.proof.app.App (what the runner needs)."""

from collections.abc import Sequence
from typing import Any

from langchain.agents.middleware import AgentMiddleware

from nemogate.common.env import compaction_from_env
from nemogate.proof.sandbox import Sandbox
from refapp import sandbox as workspace
from refapp.tasks import Task, load_tasks
from refapp.team import build_team


class RefApp:
    @property
    def repo_root(self) -> str:
        return workspace.REPO

    def tasks(self) -> Sequence[Task]:
        return load_tasks()

    async def base_image(self, sandbox: Sandbox) -> str:
        return await workspace.seed_image_on(sandbox)

    def build(
        self,
        backend: Any,
        *,
        middleware: Sequence[AgentMiddleware],
        subagent_middleware: Sequence[AgentMiddleware],
        checkpointer: Any,
    ) -> Any:
        return build_team(
            backend,
            middleware=middleware,
            subagent_middleware=subagent_middleware,
            checkpointer=checkpointer,
            compaction=compaction_from_env(),
        )

    async def task_success(self, sandbox: Sandbox, image: str, task: Task) -> tuple[bool, str]:
        return await workspace.task_success_on(
            sandbox, image, task.check.name, task.check.read_bytes()
        )


APP = RefApp()
