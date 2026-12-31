"""指定文件和图谱任务的独占登记。"""

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.background_jobs.dispatch import dispatch_job, register_job_in_session
from yuxi.modules.background_jobs.models import BackgroundJobRecord
from yuxi.modules.knowledge.repositories.job_access import lock_managed_library, require_idle_library


async def submit_knowledge_job(*, name: str, job_type: str, payload: dict) -> BackgroundJobRecord:
    """锁库后检查管理权和活动任务，事务提交后才投递。"""
    kb_id = payload["kb_id"]
    async with pg_manager.get_async_session_context() as session:
        await lock_managed_library(session, kb_id, payload.get("operator_id"), lock_directory=True)
        await require_idle_library(session, kb_id)
        job, _ = await register_job_in_session(session, name=name, job_type=job_type, payload=payload)
    await dispatch_job(job.id)
    return job
