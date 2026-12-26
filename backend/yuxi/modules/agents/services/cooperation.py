"""统一会话协作的派发、消息、结果与持久等待。"""

from __future__ import annotations

import asyncio
import copy
import uuid
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import select

from yuxi.infrastructure.observability.logging import logger
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.input_messages import build_chat_input_message
from yuxi.modules.agents.models.cooperation import CooperationRuntime, DispatchedTasksWait, TargetTurnWait
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.receipts import control_intent_hash, require_idempotency_key, require_receipt_replay, tool_idempotency_key
from yuxi.modules.agents.repositories.cooperation import CooperationRepository
from yuxi.modules.agents.repositories.definitions import DEFAULT_AGENT_SLUG, AgentRepository
from yuxi.modules.agents.repositories.input_receipt import AgentInputReceiptRepository
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.repositories.thread_history import ThreadHistoryRepository
from yuxi.modules.agents.repositories.turn import AgentTurnRepository
from yuxi.modules.agents.runtime.agent_backends import get_agent_backend
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.agents.services.directory import list_public_agents
from yuxi.modules.agents.services.input_config import resolve_agent_context_snapshot
from yuxi.modules.agents.services.inputs import accept_locked
from yuxi.modules.agents.services.message_origins import navigation_targets
from yuxi.modules.agents.services.queue_control import pause_pending_queue
from yuxi.modules.agents.services.run_creation import create_resume_run, steer_api_key_id
from yuxi.modules.agents.services.run_lifecycle import lock_ready_steer, settle_waiting_cancel
from yuxi.modules.agents.services.scheduler import deliver, dispatch_next_input
from yuxi.modules.agents.services.thread_access import require_thread
from yuxi.modules.agents.services.cooperation_policy import CooperationDelegation, DefaultCooperationDelegation
from yuxi.modules.agents.services.thread_history import task_result
from yuxi.modules.agents.services.turns import cancel_locked_turn, require_running_session
from yuxi.modules.identity.models import User
from yuxi.modules.system.options import system_options
from yuxi.modules.workspace.models import Project
from yuxi.modules.workspace.repositories.projects import ProjectRepository
from yuxi.modules.workspace.services.bindings import ensure_session_workdir_available, session_workdir_is_available
from yuxi.modules.workspace.services.projects import create_implicit_project, materialize_implicit_project
from yuxi.shared.datetime import format_utc_datetime, utc_now
from yuxi.shared.errors import InvalidOperationError, ResourceNotFoundError, StateConflictError


class SessionCooperationService:
    """以持久 Run 为授权依据，处理会话协作的派发、收发与等待。"""

    def __init__(self, db, *, run_id: str, uid: str, worker_id: str, config_snapshot: dict | None = None):
        """绑定当前 Worker 持有的 Run 身份。"""
        self.db = db
        self.run_id = run_id
        self.uid = uid
        self.worker_id = worker_id
        self.config_snapshot = config_snapshot
        self.repo = CooperationRepository(db)

    async def create_task(
        self,
        *,
        name: str,
        description: str,
        call_id: str,
        agent_id: str | None = None,
        delegation: CooperationDelegation | None = None,
    ) -> dict:
        """委派独立任务：默认普通 Agent，创建自己的 Project，不继承调用方配置。"""
        result = await self.create_session(
            title=name,
            description=description,
            call_id=call_id,
            agent_id=DEFAULT_AGENT_SLUG if agent_id is None else agent_id,
            mode="root",
            new_project=True,
            delegation=delegation,
        )
        return {**result, "session_id": result["thread_id"]}

    async def create_session(
        self,
        *,
        title: str,
        description: str,
        call_id: str,
        agent_id: str | None = None,
        mode: str = "child",
        new_project: bool = False,
        delegation: CooperationDelegation | None = None,
    ) -> dict:
        """创建协作成员或独立会话，统一拥有授权、锁、幂等和输入派发。"""
        if mode not in {"child", "root"}:
            raise ValueError("创建模式必须是 child 或 root")
        title = title.strip()
        if not 1 <= len(title) <= 255 or not description.strip():
            raise ValueError("标题须为 1 至 255 个字符，任务描述不能为空")
        run, caller = await self.caller()
        # 同一 Turn 可经多个恢复 Run 重放工具，副作用身份不能随执行段改变。
        child_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"yuxi-session:{run.turn_id}:{call_id}"))
        # 共同锁序沿用 Agent → Project → Session；显式选择仍按持久执行用户授权。
        selected_agent_id = run.agent_slug if agent_id is None else agent_id
        user = await self.db.scalar(select(User).where(User.uid == run.uid, User.is_deleted == 0))
        if user is None:
            raise ValueError("执行账号已失效")
        agent = await AgentRepository(self.db).get_visible_by_slug(slug=selected_agent_id, user=user, for_key_share=True)
        if agent is None:
            raise ValueError("Agent 不存在或无权限运行")
        await self._validate_target(run, agent)
        project = await ProjectRepository(self.db).lock_active_for_user(caller.project_id, self.uid)
        if project is None:
            raise ValueError("Project 已不可访问")
        caller = await SessionRepository(self.db).lock_session_by_thread_id(caller.thread_id)
        await self.caller()
        child = await self.db.scalar(select(Session).where(Session.thread_id == child_id))
        created_project = None
        if child is None:
            maximum = (await system_options.get(self.db))["max_cooperation_depth"]
            depth = await self.repo.child_depth(caller) if mode == "child" else 0
            if depth > maximum:
                raise InvalidOperationError(
                    f"协作深度 {depth} 超过最大协作深度 {maximum}，无法创建新的协作会话", code="cooperation_depth_exceeded"
                )
            run_snapshot = run.input_payload["context_snapshot"]
            if agent_id is None:
                snapshot = self.config_snapshot if self.config_snapshot is not None else run_snapshot
            else:
                snapshot = await resolve_agent_context_snapshot(
                    None,
                    await self._approval_mode(run, agent),
                    agent,
                    get_agent_backend(agent.backend_id),
                    self.db,
                )
            if new_project:
                created_project = project = await create_implicit_project(uid=run.uid, db=self.db)
            child = Session(
                thread_id=child_id,
                tree_root_thread_id=caller.tree_root_thread_id if mode == "child" else child_id,
                parent_thread_id=caller.thread_id if mode == "child" else None,
                created_by_run_id=run.id,
                agent_id=selected_agent_id,
                uid=run.uid,
                app_id=run.app_id,
                project_id=project.id,
                title=title,
                status="active",
                config_snapshot=copy.deepcopy(snapshot),
                extra_metadata={},
            )
            self.db.add(child)
            await self.db.flush()
        elif child.parent_thread_id != (caller.thread_id if mode == "child" else None) or child.agent_id != selected_agent_id:
            raise ValueError("幂等创建请求的模式或 Agent 已变化")
        # 标题可由用户修改，重放时用首次创建的请求指纹核对参数。
        intent = control_intent_hash("create_session", title, description, mode, selected_agent_id)
        payload = await self._accept(
            target=child,
            content=description,
            mode="follow_up",
            call_id=call_id,
            intent=intent,
            created_project=created_project,
            delegation=delegation,
        )
        return {"title": child.title, "project_id": child.project_id, **payload} if new_project else {"title": child.title, **payload}

    async def send_message(
        self,
        *,
        thread_id: str,
        content: str,
        call_id: str,
        mode: Literal["steer", "follow_up"] = "steer",
        delegation: CooperationDelegation | None = None,
    ) -> dict:
        """将定向消息作为授权会话的输入，按引导或排队方式投递。"""
        if not content.strip() or len(content) > 100000:
            raise ValueError("协作消息不能为空且不能超过 100000 字符")
        if mode not in {"steer", "follow_up"}:
            raise ValueError("协作消息的 mode 必须是 steer 或 follow_up")
        run, caller = await self.caller()
        member = await self.require_target(caller, thread_id)
        agent = await AgentRepository(self.db).get_by_slug(member.agent_id, for_key_share=True)
        if agent is None:
            raise ValueError("Agent 已删除")
        await self._validate_target(run, agent)
        return await self._accept(
            target=member,
            content=content,
            mode=mode,
            call_id=call_id,
            intent=control_intent_hash(mode, content),
            delegation=delegation,
        )

    async def get_result(self, *, input_id: str | None = None, turn_id: str | None = None) -> dict:
        """读取精确提交或轮次的结果，不随下一轮工作改变。"""
        if bool(input_id) == bool(turn_id):
            raise ValueError("必须且只能提供 input_id 或 turn_id")
        _, caller = await self.caller()
        results = await read_task_results(self.db, caller, input_ids=[input_id] if input_id else None, turn_id=turn_id)
        return results[0]

    async def list_sessions(self, *, scope: Literal["project", "all", "delegated"] = "project", offset: int = 0) -> dict:
        """读取项目、历史或本人委派树，范围由当前执行会话确定。"""
        if scope not in {"project", "all", "delegated"}:
            raise ValueError("会话查询范围必须是 project、all 或 delegated")
        if offset < 0:
            raise ValueError("offset 不能为负数")
        _, caller = await self.caller()
        if scope == "delegated":
            snapshot = await tree_snapshot(self.db, caller, delegated=True)
            return {"scope": scope, **snapshot}
        rows = await self.repo.directory(caller, all_projects=scope == "all", offset=offset)
        return {
            "scope": scope,
            "sessions": [
                {
                    **session_identity(member),
                    "turn_id": turn.id if turn else None,
                    "turn_status": turn.status if turn else None,
                    "waiting_for": (turn.waitpoint or {}).get("kind") if turn else None,
                }
                for member, turn in rows
            ],
        }

    async def list_agents(self) -> dict:
        """复用公开目录的可调用范围，只输出最小角色信息。"""
        run, _ = await self.caller()
        user = await self.db.scalar(select(User).where(User.uid == run.uid, User.is_deleted == 0))
        if user is None:
            raise ValueError("执行账号已失效")
        agents = await list_public_agents(user=user, db=self.db)
        return {"agents": [{"id": agent.slug, "name": agent.name, "description": agent.description} for agent in agents]}

    async def wait(self, *, thread_id: str | None, reported_result_keys: list[str], timeout_seconds: int) -> dict:
        """等待本轮派发的新结果，或固定目标 Session 当前的活动 Turn。"""
        if not 1 <= timeout_seconds <= 1800:
            raise ValueError("等待时间必须为 1-1800 秒")
        run, caller = await self.caller()
        deadline = format_utc_datetime(utc_now() + timedelta(seconds=timeout_seconds))
        entry: TargetTurnWait | DispatchedTasksWait
        if thread_id is None:
            entry = DispatchedTasksWait(reported_result_keys=reported_result_keys, deadline=deadline)
        else:
            member = await self.require_target(caller, thread_id)
            if member.thread_id == caller.thread_id:
                raise ValueError("不能等待当前 Session 自身")
            turn = await AgentTurnRepository(self.db).get_active_for_thread(
                thread_id=member.thread_id,
                uid=member.uid,
                app_id=member.app_id,
            )
            if turn is None:
                return {"reason": "nothing_to_wait_for", "results": [], "thread_id": member.thread_id}
            entry = TargetTurnWait(target_turn_id=turn.id, deadline=deadline)

        response = await _wait_response(self.db, caller, source_turn_id=run.turn_id, entry=entry)
        return response if response is not None else {"kind": "cooperation", **entry}

    async def cancel_turn(self, *, thread_id: str, turn_id: str, call_id: str) -> dict:
        """取消精确目标 Turn，控制权限覆盖当前用户和 APP 的会话。"""
        _, caller = await self.caller()
        member = await self.require_target(caller, thread_id)

        member = await SessionRepository(self.db).lock_session_by_thread_id(member.thread_id)
        target_turn = await AgentTurnRepository(self.db).get_for_scope(
            turn_id=turn_id,
            thread_id=member.thread_id,
            uid=member.uid,
            app_id=member.app_id,
            for_update=True,
        )
        if target_turn is None:
            raise ResourceNotFoundError("Turn 不存在")
        # 双向取消按相同 Run 顺序领取，避免各持来源 Run 后等待对方。
        run = await self.lock_source_run(member, target_turn.current_run_id)
        key = tool_idempotency_key(f"cooperation:{run.turn_id}:{call_id}")
        existing = await self.repo.lock_tool_receipt(run, member, key)
        receipt = await cancel_locked_turn(
            db=self.db, agent_session=member, turn=target_turn, requested_turn_id=turn_id, idempotency_key=key, existing=existing
        )
        return {"thread_id": receipt["thread_id"], "turn_id": receipt["turn_id"], "status": receipt["status"]}

    async def _source_backend(self, run: AgentRun):
        """读取来源 Run 的后端扩展，普通后端返回通用默认行为。"""
        backend_id = ((run.manifest or {}).get("agent") or {}).get("backend_id")
        if not backend_id:
            return None
        return get_agent_backend(backend_id)

    async def _validate_target(self, run: AgentRun, target) -> None:
        """让来源后端核对其特有的委派边界。"""
        backend = await self._source_backend(run)
        if backend is not None:
            await backend.validate_cooperation_target(db=self.db, run=run, target=target)

    async def _approval_mode(self, run: AgentRun, target) -> str | None:
        """读取来源后端为新会话选择的审批模式。"""
        backend = await self._source_backend(run)
        if backend is None:
            return None
        return await backend.cooperation_approval_mode(db=self.db, run=run, target=target)

    async def caller(self) -> tuple[AgentRun, Session]:
        """核验当前协作调用的执行身份。"""
        return await require_running_session(self.db, run_id=self.run_id, uid=self.uid, worker_id=self.worker_id)

    async def require_target(self, caller: Session, thread_id: str) -> Session:
        """在产生副作用前收敛用户与 APP 可见范围。"""
        member = await self.repo.active_thread(caller, thread_id)
        if member is None:
            raise ValueError("目标 Session 不存在或不属于当前用户与 APP 授权范围")
        return member

    async def _accept(
        self,
        *,
        target: Session,
        content: str,
        mode: Literal["steer", "follow_up"],
        call_id: str,
        intent: str,
        created_project: Project | None = None,
        delegation: CooperationDelegation | None = None,
    ) -> dict:
        """复用 Input/Receipt 接收，不为排队输入提前创建 Turn。"""
        target = await SessionRepository(self.db).lock_session_by_thread_id(target.thread_id)

        run = await self.lock_source_run(target)
        if target.tree_root_thread_id != run.runtime_scope_id and await self.repo.is_tree_stopped(target.tree_root_thread_id):
            raise StateConflictError("协作树已停止，不能提交新工作")

        delegation = delegation or DefaultCooperationDelegation()
        accepted_intent = delegation.intent_hash(intent, mode=mode)
        key = tool_idempotency_key(f"cooperation:{run.turn_id}:{call_id}")
        existing = await self.repo.lock_tool_receipt(run, target, key)
        if existing is not None:
            return await delegation.replay(self.db, run, existing, intent=intent, accepted_intent=accepted_intent)

        content, delivery = await delegation.prepare(self.db, run, target, content, creating=created_project is not None)
        if created_project is None:
            await ensure_session_workdir_available(agent_session=target, uid=run.uid, db=self.db)
        receipt = await accept_locked(
            db=self.db,
            scope=ActorScope(uid=run.uid, app_id=run.app_id, api_key_id=run.api_key_id),
            agent_session=target,
            idempotency_key=key,
            event_type="agent.session.input.message",
            intent_hash=accepted_intent,
            mode=mode,
            messages=[build_chat_input_message(content).with_metadata({"cooperation_sender_thread_id": run.thread_id})],
            model_spec=None,
            tool_approval_mode=None,
            source="cooperation",
            channel="internal",
            external_id=None,
            origin_metadata={"created_by_run_id": run.id, "cooperation_dispatch": mode == "follow_up"},
        )
        payload = await delegation.accepted(self.db, run, receipt, delivery)
        if created_project is not None:
            await asyncio.to_thread(materialize_implicit_project, created_project)
        await self.db.commit()
        await dispatch_next_input(uid=run.uid, agent_slug=target.agent_id, thread_id=target.thread_id)
        return payload

    async def lock_source_run(self, target: Session | None = None, target_run_id: str | None = None) -> AgentRun:
        """按稳定顺序锁定工具涉及的 Run，将来源身份保护到副作用事务提交。"""
        repo = AgentRunRepository(self.db)
        source = None
        for run_id in sorted({self.run_id, target_run_id} - {None}):
            run = await repo.lock_run_for_user(run_id, self.uid)
            if run_id == self.run_id:
                source = run
        # 同树停止会先锁住目标会话。跨树时按 Run → 树的顺序保护来源，直到副作用提交。
        if source is not None and (target is None or source.runtime_scope_id != target.tree_root_thread_id):
            await self.repo.lock_tree(source.runtime_scope_id)
        if source is None or not source.has_running_lease(self.worker_id):
            raise StateConflictError("协作来源 Run 已失效，不能执行工具副作用")
        if await self.repo.is_tree_stopped(source.runtime_scope_id):
            raise StateConflictError("来源协作树已停止，不能执行工具操作")
        return source


def session_identity(member: Session) -> dict:
    """模型工具和协作提示共用同一份会话身份。"""
    return {
        "thread_id": member.thread_id,
        "title": member.title,
        "parent_thread_id": member.parent_thread_id,
        "root_thread_id": member.tree_root_thread_id,
        "project_id": member.project_id,
    }


async def tree_snapshot(db, caller: Session, *, delegated: bool = False, active_only: bool = False) -> dict:
    """公开接口保留原有导航字段。路径仅供旧客户端展示，业务寻址只用会话 ID。"""
    rows = await CooperationRepository(db).summary(caller, delegated=delegated, active_only=active_only)
    targets = await navigation_targets(db, scope=ActorScope(uid=caller.uid, app_id=caller.app_id), members=(member for member, *_ in rows))
    sessions = []
    paths = {}
    for member, turn, run_status, pending in rows:
        target = targets[member.thread_id]
        # 成员按先序排列，标题中的斜杠不能让旧客户端多算一层。
        label = target["name"].replace("%", "%25").replace("/", "%2F")
        path = f"{paths[member.parent_thread_id]}/{label}" if member.parent_thread_id in paths else "/root"
        paths[member.thread_id] = path
        sessions.append(
            {
                **target,
                **({"project_id": member.project_id} if delegated else {}),
                "thread_id": member.thread_id,
                "path": path,
                "title": member.title,
                "status": member.status,
                "queue_paused": member.queue_paused,
                "has_pending_input": pending,
                "turn_id": turn.id if turn else None,
                "turn_status": turn.status if turn else None,
                "run_status": run_status,
                "waiting_for": (turn.waitpoint or {}).get("kind") if turn else None,
                "current_run_id": turn.current_run_id if turn else None,
                "result_run_id": turn.result_run_id if turn else None,
            }
        )
    return {"tree_root_session_id": caller.tree_root_thread_id, "sessions": sessions}


async def get_cooperation_summary(*, db, scope: ActorScope, thread_id: str) -> dict:
    """HTTP 观察只读取授权范围内的持久摘要。"""

    caller = await require_thread(db=db, scope=scope, thread_id=thread_id)
    return await tree_snapshot(db, caller)


async def read_task_results(db, caller: Session, *, input_ids: list[str] | None = None, turn_id: str | None = None) -> list[dict]:
    """从精确任务事实与同一查询快照回读正文。"""
    return await _read_tasks(db, caller, input_ids=input_ids, turn_id=turn_id, include_output=True)


async def read_task_states(db, caller: Session, *, input_ids: list[str]) -> list[dict]:
    """只读取唤醒条件需要的精确任务状态，不加载输入、运行或结果正文。"""
    return await _read_tasks(db, caller, input_ids=input_ids, include_output=False)


async def _read_tasks(db, caller: Session, *, input_ids: list[str] | None, include_output: bool, turn_id: str | None = None) -> list[dict]:
    """共享授权、结果归属、终态和请求顺序，正文是否读取由调用用例决定。"""
    rows = await CooperationRepository(db).task_rows(caller, input_ids=input_ids, turn_id=turn_id, include_output=include_output)
    if not rows or (input_ids is not None and {row.input_id for row in rows} != set(input_ids)):
        raise ValueError("任务不存在或不属于当前用户与 APP 授权范围")
    results = []
    for row in rows:
        if row.message_id is not None and (
            row.message_turn_id != row.turn_id or row.message_run_id != row.run_id or row.message_session_record_id != row.session_record_id
        ):
            raise ValueError("协作结果消息的 Turn/Run 归属不一致")
        status = row.turn_status if row.turn_id else row.input_status
        result = {
            "session_id": row.session_id,
            "input_id": row.input_id,
            "input_status": row.input_status,
            "turn_id": row.turn_id,
            "status": status,
            "terminal": status in {"completed", "failed", "cancelled"},
            "current_run_id": row.current_run_id,
            "result_run_id": row.result_run_id,
        }
        if include_output:
            result["output"] = row.output
            result["waitpoint"] = row.waitpoint if status == "waiting" else None
        result["error"] = {"type": row.error_type, "message": row.error_message} if row.error_type else None
        results.append(result)
    if input_ids is not None:
        by_input = {result["input_id"]: result for result in results}
        return [by_input[input_id] for input_id in dict.fromkeys(input_ids)]
    return results


async def recover_cooperation_waits() -> None:
    """分页恢复等待；单项失败不阻止后续记录，失败仍使本轮健康失效。"""
    after = ""
    failures = 0
    while True:
        async with pg_manager.get_async_session_context() as db:
            ids = list(
                (
                    await db.scalars(
                        select(AgentTurn.id)
                        .where(
                            AgentTurn.status == "waiting",
                            AgentTurn.waitpoint["kind"].as_string() == "cooperation",
                            AgentTurn.id > after,
                        )
                        .order_by(AgentTurn.id)
                        .limit(100)
                    )
                ).all()
            )
        if not ids:
            break
        for turn_id in ids:
            try:
                await recover_cooperation_wait(turn_id)
            except Exception:
                failures += 1
                logger.exception("Cooperation recovery failed: turn_id={}", turn_id)
        after = ids[-1]
    if failures:
        raise RuntimeError(f"协作等待恢复失败：{failures} 条")


async def try_recover_cooperation_wait(turn_id: str) -> None:
    """提交后尽力唤醒指定 Turn。失败由恢复扫描补偿。"""
    try:
        await recover_cooperation_wait(turn_id)
    except Exception:
        logger.exception("Cooperation wakeup failed: turn_id={}", turn_id)


async def recover_cooperation_wait(turn_id: str) -> None:
    """在独立事务内领取等待点，提交后投递恢复 Run。"""
    async with pg_manager.get_async_session_context() as db:
        turn = await db.get(AgentTurn, turn_id)
        if turn is None:
            return
        member = await SessionRepository(db).lock_session_by_thread_id(turn.thread_id)
        if member is None:
            return
        turn = await AgentTurnRepository(db).get_for_scope(
            turn_id=turn_id,
            thread_id=member.thread_id,
            uid=member.uid,
            app_id=member.app_id,
            for_update=True,
        )
        if turn is None or not turn.waiting_for_cooperation:
            return

        # 停止意图先于逐成员取消提交，恢复在同一树锁下检查意图与等待点。
        repo = CooperationRepository(db)
        await repo.lock_tree(member.tree_root_thread_id)
        if await repo.is_tree_stopped(member.tree_root_thread_id):
            return
        waits = turn.waitpoint["waits"]
        previous = await db.get(AgentRun, turn.current_run_id)
        input_batch = await lock_ready_steer(db, agent_session=member, turn=turn, current_run=previous)
        message_reason = None
        if input_batch:
            message_reason = "user_message" if any(item.source != "cooperation" for item in input_batch) else "session_message"

        # 消息结束本轮所有等待工具，让模型立即看见正文。任务完结和超时仍按各等待项结算。
        response = {}
        for entry in waits:
            value = await _wait_response(db, member, source_turn_id=turn.id, entry=entry, message_reason=message_reason)
            if value is not None:
                response[entry["interrupt_id"]] = value
        if not response or not await session_workdir_is_available(agent_session=member, db=db):
            return
        run = await create_resume_run(
            db=db,
            agent_session=member,
            turn=turn,
            previous=previous,
            api_key_id=steer_api_key_id(previous, input_batch),
            response=response,
            metadata={"resume": response},
            input_batch=input_batch,
        )
        run_id = run.id

    await deliver(run_id)


async def _wait_response(
    db, caller: Session, *, source_turn_id: str, entry: TargetTurnWait | DispatchedTasksWait, message_reason: str | None = None
) -> dict | None:
    """读取本次等待的精确结果，只在出现结束条件时返回工具结果。"""
    repo = ThreadHistoryRepository(db)
    if "target_turn_id" in entry:
        row = await repo.task_row(ActorScope(uid=caller.uid, app_id=caller.app_id), turn_id=entry["target_turn_id"])
        results = [task_result(row)]
    else:
        rows = await repo.dispatched_task_rows(caller, source_turn_id=source_turn_id, reported_result_keys=entry["reported_result_keys"])
        results = [task_result(row) for row in rows]

    if message_reason is not None:
        reason = message_reason
    elif not results:
        reason = "nothing_to_wait_for"
    elif any(item["terminal"] for item in results):
        reason = "results_ready"
    elif utc_now() >= datetime.fromisoformat(entry["deadline"]):
        reason = "timeout"
    else:
        return None
    return {"reason": reason, "results": results}


async def control_tree(*, db, scope: ActorScope, thread_id: str, idempotency_key: str, stopped: bool) -> dict:
    """持久接受用户的整树停止或继续意图，重试不改变新一轮状态。"""

    from sqlalchemy.dialects.postgresql import insert

    from yuxi.modules.agents.services.threads import control_accepted

    require_idempotency_key(idempotency_key)
    member = await require_thread(db=db, scope=scope, thread_id=thread_id)
    event_type = "yuxi.session.tree.stop" if stopped else "yuxi.session.tree.continue"
    intent = control_intent_hash(event_type)
    # Session → 树锁；停止意图提交时固定全树队列，避免恢复早于逐成员取消。
    members = await SessionRepository(db).lock_tree_sessions(
        tree_root_thread_id=member.tree_root_thread_id, uid=scope.uid, app_id=scope.app_id, active_only=True
    )
    await CooperationRepository(db).lock_tree(member.tree_root_thread_id)
    repo = AgentInputReceiptRepository(db)
    receipt = await repo.get_for_scope(uid=scope.uid, app_id=scope.app_id, thread_id=thread_id, idempotency_key=idempotency_key)
    if receipt is not None:
        require_receipt_replay(receipt, event_type, intent)
        return control_accepted(receipt)
    if not stopped:
        await _require_tree_resumable(db=db, member=member)
        await ensure_session_workdir_available(agent_session=member, uid=scope.uid, db=db)
    await db.execute(
        insert(CooperationRuntime)
        .values(tree_root_thread_id=member.tree_root_thread_id, stopped=stopped)
        .on_conflict_do_update(index_elements=[CooperationRuntime.tree_root_thread_id], set_={"stopped": stopped})
    )
    receipt = await repo.create(
        receipt_id=str(uuid.uuid4()),
        idempotency_key=idempotency_key,
        uid=scope.uid,
        app_id=scope.app_id,
        thread_id=thread_id,
        event_type=event_type,
        intent_hash=intent,
    )
    for target in members:
        if stopped:
            await pause_pending_queue(db, target)
        else:
            target.queue_paused = False
    await db.commit()
    if stopped:
        await reconcile_stopped_trees(tree_root_thread_id=member.tree_root_thread_id)
    else:
        for target in members:
            await dispatch_next_input(uid=scope.uid, agent_slug=target.agent_id, thread_id=target.thread_id)
    return control_accepted(receipt)


async def resume_tree_for_user_input(*, db, agent_session: Session) -> bool:
    """整树结束后仅恢复用户目标会话，保留其他成员的旧待办暂停。"""
    await CooperationRepository(db).lock_tree(agent_session.tree_root_thread_id)
    runtime = await db.get(CooperationRuntime, agent_session.tree_root_thread_id, populate_existing=True)
    if runtime is None or not runtime.stopped:
        return False
    await _require_tree_resumable(db=db, member=agent_session)
    runtime.stopped = False
    return True


async def reconcile_stopped_trees(*, tree_root_thread_id: str | None = None) -> None:
    """补做已持久停止意图，禁止父轮次结束默认影响后代。"""
    async with pg_manager.get_async_session_context() as db:
        members = list(
            (
                await db.scalars(
                    select(Session)
                    .join(CooperationRuntime, CooperationRuntime.tree_root_thread_id == Session.tree_root_thread_id)
                    .where(
                        CooperationRuntime.stopped.is_(True),
                        Session.status == "active",
                        *([Session.tree_root_thread_id == tree_root_thread_id] if tree_root_thread_id else []),
                    )
                )
            ).all()
        )
    failures = 0
    waiting = []
    for member in members:
        try:
            async with pg_manager.get_async_session_context() as db:
                target = await SessionRepository(db).lock_session_by_thread_id(member.thread_id)
                if target is None:
                    continue
                # continue 同样先锁所有成员；持有 Session 锁后重读，丢弃旧停止快照。
                if not await CooperationRepository(db).is_tree_stopped(target.tree_root_thread_id):
                    continue
                await pause_pending_queue(db, target)
                turn = await AgentTurnRepository(db).lock_active_for_thread(
                    thread_id=target.thread_id,
                    uid=target.uid,
                    app_id=target.app_id,
                )
                if turn:
                    key = f"tree-stop:{turn.id}"
                    existing = await AgentInputReceiptRepository(db).get_for_scope(
                        uid=target.uid, app_id=target.app_id, thread_id=target.thread_id, idempotency_key=key
                    )
                    await cancel_locked_turn(
                        db=db,
                        agent_session=target,
                        turn=turn,
                        requested_turn_id=turn.id,
                        idempotency_key=key,
                        existing=existing,
                        cleanup_waiting=False,
                    )
                    if turn.waitpoint:
                        waiting.append((target, turn.id))
        except Exception:
            failures += 1
            logger.exception("Stopped tree recovery failed: thread_id={}", member.thread_id)
    for target, turn_id in waiting:
        try:
            await settle_waiting_cancel(thread_id=target.thread_id, turn_id=turn_id, uid=target.uid, app_id=target.app_id)
        except Exception:
            failures += 1
            logger.exception("Stopped waiting cleanup failed: turn_id={}", turn_id)
    if failures:
        raise RuntimeError(f"停止会话恢复失败：{failures} 条")


async def _require_tree_resumable(*, db, member: Session) -> None:
    """持有 Session → 树锁时，统一检查解除整树停止意图的前置条件。"""
    if await CooperationRepository(db).has_unfinished_execution(member):
        raise StateConflictError("正在停止全部任务，请等待清理完成")
