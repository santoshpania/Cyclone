"""Hand work to the queue, or run it in-process when RUN_TASKS_INLINE=true (tests, simple dev)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from uuid import UUID

from app.settings import get_settings

log = logging.getLogger(__name__)


async def _dispatch(
    inline: Callable[[UUID, UUID], Awaitable[object]],
    task_name: str,
    workspace_id: UUID,
    obj_id: UUID,
    arg: str,
) -> None:
    if get_settings().run_tasks_inline:
        try:
            await inline(workspace_id, obj_id)
        except Exception:  # the failure is also recorded on the job/run/plan row
            log.exception("inline task %s failed for %s", task_name, obj_id)
        return
    from app.workers import tasks

    await getattr(tasks, task_name).defer_async(workspace_id=str(workspace_id), **{arg: str(obj_id)})


async def dispatch_import(workspace_id: UUID, job_id: UUID) -> None:
    from app.services.import_runner import run_import

    await _dispatch(run_import, "run_import_task", workspace_id, job_id, "job_id")


async def dispatch_discovery(workspace_id: UUID, run_id: UUID) -> None:
    from app.services.discovery import run_discovery

    await _dispatch(run_discovery, "run_discovery_task", workspace_id, run_id, "run_id")


async def dispatch_plan(workspace_id: UUID, plan_id: UUID) -> None:
    from app.services.plans import run_plan

    await _dispatch(run_plan, "run_plan_task", workspace_id, plan_id, "plan_id")
