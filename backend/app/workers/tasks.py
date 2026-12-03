from __future__ import annotations

from uuid import UUID

from app.services.discovery import run_discovery
from app.services.import_runner import run_import
from app.services.plans import run_plan
from app.workers.app import app


@app.task(name="run_import", queue="imports", retry=False)
async def run_import_task(workspace_id: str, job_id: str) -> None:
    # Failures are recorded on import_jobs.status/stats; the user re-runs after fixing the mapping.
    await run_import(UUID(workspace_id), UUID(job_id))


@app.task(name="run_discovery", queue="discovery", retry=False)
async def run_discovery_task(workspace_id: str, run_id: str) -> None:
    await run_discovery(UUID(workspace_id), UUID(run_id))


@app.task(name="run_plan", queue="plans", retry=False)
async def run_plan_task(workspace_id: str, plan_id: str) -> None:
    await run_plan(UUID(workspace_id), UUID(plan_id))
