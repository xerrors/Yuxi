from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from importlib import import_module
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from yuxi.workers.background_job_context import BackgroundJobContext

JobHandler = Callable[["BackgroundJobContext"], Awaitable[object]]
JobFailureHandler = Callable[[object, object, str], Awaitable[None]]


class JobSuccessHandler(Protocol):
    """成功钩子接收执行结果。返回公开摘要时保存该摘要，返回 None 时保存原结果。"""

    async def __call__(self, session, job, /, *, result: object) -> dict | None: ...


@dataclass(frozen=True)
class JobDefinition:
    """描述可持久重建的任务 Handler。"""

    job_type: str
    module: str
    function: str
    success_function: str | None = None
    failure_function: str | None = None
    version: int = 1
    requires_knowledge: bool = field(kw_only=True)
    allow_failure_hook_on_version_mismatch: bool = False

    def load_handler(self) -> JobHandler:
        return self._load(self.function, "handler")

    def load_success_handler(self) -> JobSuccessHandler | None:
        return self._load(self.success_function, "success handler") if self.success_function is not None else None

    def load_failure_handler(self) -> JobFailureHandler | None:
        return self._load(self.failure_function, "failure handler") if self.failure_function is not None else None

    def _load(self, function: str, label: str):
        """惰性加载并校验一个注册 Handler。"""
        handler = getattr(import_module(self.module), function)
        if not callable(handler):
            raise TypeError(f"Job {label} is not callable: {self.module}:{function}")
        return handler


def get_job_definition(job_type: str, handler_version: int | None = None) -> JobDefinition:
    """返回当前 shipping JobDefinition，并拒绝未知类型或版本。"""
    definition = JOB_DEFINITIONS.get(job_type)
    if definition is None:
        raise ValueError(f"Unknown job type: {job_type}")
    if handler_version is not None and definition.version != handler_version:
        raise ValueError(f"Unsupported handler version for {job_type}: {handler_version}; expected {definition.version}")
    return definition


JOB_DEFINITIONS = {
    definition.job_type: definition
    for definition in (
        JobDefinition(
            "scheduled_script_check",
            "yuxi.modules.schedules.script_checks",
            "run_script_check_job",
            success_function="finish_schedule_script",
            failure_function="fail_schedule_script",
            requires_knowledge=False,
        ),
        JobDefinition(
            "knowledge_ingest",
            "yuxi.modules.knowledge.services.background_jobs",
            "run_knowledge_ingest",
            version=2,
            failure_function="fail_knowledge_file_job",
            requires_knowledge=True,
        ),
        JobDefinition(
            "knowledge_parse",
            "yuxi.modules.knowledge.services.background_jobs",
            "run_knowledge_parse",
            failure_function="fail_knowledge_file_job",
            requires_knowledge=True,
        ),
        JobDefinition(
            "knowledge_index",
            "yuxi.modules.knowledge.services.background_jobs",
            "run_knowledge_index",
            failure_function="fail_knowledge_file_job",
            requires_knowledge=True,
        ),
        JobDefinition(
            "knowledge_document_reset",
            "yuxi.modules.knowledge.services.document_resets",
            "run_document_reset",
            success_function="finish_document_reset",
            failure_function="fail_document_reset",
            requires_knowledge=True,
        ),
        JobDefinition(
            "knowledge_graph_index",
            "yuxi.modules.knowledge.services.background_jobs",
            "run_knowledge_graph",
            success_function="finish_knowledge_graph",
            requires_knowledge=True,
        ),
        JobDefinition(
            "dataset_generation",
            "yuxi.modules.knowledge.evaluation.service",
            "run_dataset_generation_job",
            success_function="finish_dataset_generation_job",
            failure_function="fail_dataset_generation_job",
            requires_knowledge=True,
            allow_failure_hook_on_version_mismatch=True,
        ),
        JobDefinition(
            "rag_evaluation",
            "yuxi.modules.knowledge.evaluation.service",
            "run_rag_evaluation_job",
            success_function="finish_rag_evaluation_job",
            failure_function="fail_rag_evaluation_job",
            requires_knowledge=True,
            allow_failure_hook_on_version_mismatch=True,
        ),
    )
}
