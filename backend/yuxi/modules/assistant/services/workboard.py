"""助理事项的本人只读投影。"""

import asyncio
from collections import defaultdict
from itertools import batched
from urllib.parse import quote

from yuxi.modules.agents.repositories.cooperation import CooperationRepository
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.services.public_resources import public_run_error_message, session_work_status, thread_trace_url
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.assistant.models.wakeups import AUTONOMOUS_WAKEUP_KINDS
from yuxi.modules.assistant.repositories.workboard import visible_workboard_threads, visible_workboard_wakeups
from yuxi.modules.assistant.services.inbox import visible_inbox_titles
from yuxi.modules.assistant.services.profile import require_assistant_main_session
from yuxi.modules.assistant.workboard.files import read_workboard_activity, read_workboard_files, task_activity
from yuxi.modules.schedules.models import scheduled_execution_status
from yuxi.modules.schedules.repository import ScheduledAgentRepository
from yuxi.shared.datetime import SHANGHAI_TZ, format_utc_datetime
from yuxi.shared.errors import ResourceNotFoundError
from yuxi.shared.github import github_reference


async def read_assistant_activity(db, *, uid: str) -> dict:
    """动态列表只需要可定位的进展，不查询关联资源或计划。"""
    await _workboard_caller(db, uid)
    await db.rollback()
    activity = await asyncio.to_thread(read_workboard_activity, uid)
    return {"timezone": SHANGHAI_TZ.key, "activity": activity}


async def read_assistant_workboard(db, *, uid: str) -> dict:
    """读取本人事项、进展和明确关联的可见资源。"""
    caller = await _workboard_caller(db, uid)
    tasks, errors = await asyncio.to_thread(read_workboard_files, uid)
    by_ref = {f"task:{item['id']}": item for item in tasks}
    refs = {source for item in tasks for entry in item["timeline"] for source in entry["sources"]}
    backlinks = defaultdict(list)
    for key, item in by_ref.items():
        refs.update(item["refs"])
        for ref in item["refs"]:
            if ref in by_ref and ref != key:
                backlinks[ref].append(key)
                refs.add(key)
    by_task = {task["id"]: task for task in tasks}
    resources, internal_refs = await _local_resources(db, caller, refs, by_ref, task_ids=set(by_task))
    await db.rollback()
    for key, item in by_ref.items():
        item["refs"] = [ref for ref in item["refs"] if ref not in internal_refs]
        references = list(dict.fromkeys([*item["refs"], *backlinks[key]]))
        item["resources"] = _resolved_resources(references, resources)
        item["timeline"] = [_activity_resources(entry, resources, internal_refs) for entry in item["timeline"]]
    for resource in resources.values():
        if resource["type"] == "wakeup" and resource.get("task_id") in by_task:
            item = by_task[resource["task_id"]]
            if resource["ref"] not in item["refs"]:
                item["resources"].append(resource)
    return {
        "timezone": SHANGHAI_TZ.key,
        "tasks": tasks,
        "activity": task_activity(tasks),
        "partial": bool(errors),
        "errors": errors,
    }


async def _workboard_caller(db, uid: str):
    """用持久登记确定目录与个人引用作用域。"""
    binding = await db.get(Assistant, uid)
    if binding is None:
        raise ResourceNotFoundError("助理不存在")
    await require_assistant_main_session(db, uid=uid, thread_id=binding.main_thread_id)
    caller = await SessionRepository(db).get_session_by_thread_id(binding.main_thread_id)
    if caller is None or caller.uid != uid or caller.app_id is not None or caller.status == "deleted":
        raise ResourceNotFoundError("助理主会话不存在")
    return caller


async def _local_resources(db, caller, refs: set[str], by_ref: dict[str, dict], *, task_ids: set[str]) -> tuple[dict, set[str]]:
    """同一引用只查询一次，并保持会话摘要与精确任务各自的状态语义。"""
    ids: dict[str, set[str]] = defaultdict(set)
    for ref in refs:
        kind, key = ref.split(":", 1)
        ids[kind].add(key)
    resources: dict[str, dict] = {}
    # Issue 和 PR 共用编号，工作台只生成链接，不请求远端状态。
    for target in ids["github"]:
        ref = f"github:{target}"
        repository, number = github_reference(ref)
        resources[ref] = {"ref": ref, "type": "github", "url": f"https://github.com/{repository}/issues/{number}"}
    for ref in refs:
        if entry := by_ref.get(ref):
            resources[ref] = _resource(
                ref,
                title=entry["title"],
                status=entry["status"],
                path=entry["path"],
                due=entry.get("due"),
                owner=entry.get("owner"),
            )
    schedules = ScheduledAgentRepository(db)
    for group in batched(ids["schedule"], 1000):
        jobs = await schedules.referenced_jobs(caller.uid, group)
        for job in jobs:
            ref = f"schedule:{job.id}"
            state = job.to_dict()
            resources[ref] = _resource(
                ref,
                title=job.name,
                status=state["status"],
                url="/agent-manage?tab=schedules&schedule_id=" + quote(job.id, safe=""),
                next_run_at=state["next_run_at"],
                last_run=None,
            )
        if jobs:
            for occurrence, input_status, turn_status, run_status, error in await schedules.latest_workboard_runs(
                caller.uid, tuple(job.id for job in jobs)
            ):
                resources[f"schedule:{occurrence.job_id}"]["last_run"] = {
                    "status": scheduled_execution_status(occurrence.status, input_status, turn_status, run_status),
                    "error": occurrence.error_message or public_run_error_message(error),
                }

    input_refs = {tuple(key.split("/", 1)) for key in ids["input"]}
    thread_ids = ids["thread"] | {thread_id for thread_id, _ in input_refs}
    threads = []
    for group in batched(thread_ids, 1000):
        threads.extend(await visible_workboard_threads(db, uid=caller.uid, thread_ids=group))
    by_id = {thread.thread_id: thread for thread in threads}
    session_repo = SessionRepository(db)
    for group in batched((thread for thread in threads if thread.thread_id in ids["thread"]), 1000):
        for thread, turn, run, queued, *_ in await session_repo.work_facts(group, uid=caller.uid, app_id=None):
            ref = f"thread:{thread.thread_id}"
            resources[ref] = _resource(
                ref,
                title=thread.title,
                status=session_work_status(thread, turn, run, queued),
                url=thread_trace_url(thread, assistant_thread_id=caller.thread_id),
            )
    available = {input_id for thread_id, input_id in input_refs if thread_id in by_id}
    cooperation = CooperationRepository(db)
    for group in batched(available, 1000):
        rows = await cooperation.task_rows(caller, input_ids=list(group), include_output=False, include_waitpoint_kind=True)
        for row in rows:
            if (row.session_id, row.input_id) not in input_refs:
                continue
            thread = by_id[row.session_id]
            ref = f"input:{row.session_id}/{row.input_id}"
            status = row.turn_status or row.input_status
            action = {}
            if row.turn_status == "waiting":
                if row.waitpoint_kind in {"approval", "answer"}:
                    status = "requires_action"
                    action["action_kind"] = row.waitpoint_kind
                elif row.waitpoint_kind == "cooperation":
                    status = "in_progress"
            elif row.turn_status == "running" and row.run_status == "pending":
                status = "queued"
            resources[ref] = _resource(
                ref,
                title=thread.title,
                status=status,
                url=thread_trace_url(thread, assistant_thread_id=caller.thread_id, turn_id=row.turn_id),
                **action,
            )

    wakeups = []
    for group in batched(task_ids, 1000):
        wakeups.extend(await visible_workboard_wakeups(db, caller=caller, ids=set(), task_ids=set(group)))
    for group in batched(ids["wakeup"], 1000):
        wakeups.extend(await visible_workboard_wakeups(db, caller=caller, ids=group, task_ids=set()))
    internal_refs = set()
    for row in wakeups:
        ref = f"wakeup:{row.id}"
        if row.kind not in AUTONOMOUS_WAKEUP_KINDS:
            # 自动回报等内部预约不作为用户可操作的资源。
            internal_refs.add(ref)
            continue
        condition = row.condition_data if row.kind == "github_watch" else {}
        resources[ref] = _resource(
            ref,
            title=row.reason,
            status=row.status,
            kind=row.kind,
            condition_ref=condition.get("ref"),
            condition_when=condition.get("when"),
            next_run_at=format_utc_datetime(row.due_at) if row.status == "pending" else None,
            error=row.error,
            task_id=condition.get("task_id"),
        )
    if ids["inbox"]:
        for inbox_id, title in (await visible_inbox_titles(db, uid=caller.uid, inbox_ids=sorted(ids["inbox"]))).items():
            ref = f"inbox:{inbox_id}"
            resources[ref] = _resource(ref, title=title, status="available")
    return resources, internal_refs


def _resolved_resources(refs: list[str], resources: dict[str, dict]) -> list[dict]:
    """为无法授权或定位的引用保留原标识，省略其元数据。"""
    return [resources.get(ref) or _resource(ref, status="unavailable") for ref in refs]


def _activity_resources(entry: dict, resources: dict[str, dict], internal_refs: set[str]) -> dict:
    """为进展添加按当前用户可见范围读取的来源。"""
    sources = [ref for ref in entry["sources"] if ref not in internal_refs]
    return {**entry, "sources": sources, "resources": _resolved_resources(sources, resources)}


def _resource(ref: str, *, status: str, title: str | None = None, url: str | None = None, **details) -> dict:
    """记录可观察状态与资源自身的读取信息。"""
    return {"ref": ref, "type": ref.partition(":")[0], "status": status, "title": title, "url": url, **details}
