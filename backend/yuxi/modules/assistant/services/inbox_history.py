"""按本人收件原件、明确事项引用与本轮直接回复展示历史。"""

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from itertools import batched
from typing import Literal

from yuxi.modules.agents.deliveries import read_published_delivery
from yuxi.modules.agents.services.public_resources import public_run_error_message
from yuxi.modules.assistant.models.inbox import ASSISTANT_MAIL_SOURCE
from yuxi.modules.assistant.repositories.inbox import AgentInboxRepository, InboxHistoryFilter, InboxReferenceFilter
from yuxi.modules.assistant.repositories.mail import MailHistoryRepository
from yuxi.modules.assistant.repositories.workboard import visible_workboard_wakeups
from yuxi.modules.assistant.workboard.files import read_workboard_files
from yuxi.modules.assistant.workboard.parser import OPEN_TASK_STATUSES
from yuxi.modules.channels.registry import channel_name
from yuxi.shared.datetime import SHANGHAI_TZ
from yuxi.shared.errors import InvalidInputError, ResourceNotFoundError


@dataclass(frozen=True)
class InboxHistoryRequest:
    """记录显式选择的筛选、分页和单封定位条件。"""

    q: str | None = None
    source: str | None = None
    day: str | None = None
    task_id: str | None = None
    followed: bool = False
    failed: bool = False
    cursor: str | None = None
    inbox_id: str | None = None
    limit: int = 30
    folder: Literal["inbox", "sent"] | None = None


async def read_inbox_history(db, *, receiver, request: InboxHistoryRequest) -> dict:
    """整页共用一次事项读取，只调取本页各封信的直接回复。"""
    repo = AgentInboxRepository(db)
    scope = {"uid": receiver.uid, "thread_id": receiver.thread_id}
    tasks, errors = await asyncio.to_thread(read_workboard_files, receiver.uid, include_body=False)
    followed_subjects = await _followed_subjects(db, receiver, tasks)
    links = defaultdict(list)
    selected = set()
    for task in tasks:
        refs = set(task["refs"])
        refs.update(ref for entry in task["timeline"] for ref in entry["sources"] if ref.startswith(("inbox:", "input:")))
        if task["id"] == request.task_id:
            selected = refs
        for ref in refs:
            if ref.startswith(("inbox:", "input:", "github:")):
                links[ref].append(task)

    after = None
    if request.inbox_id is not None:
        # 原件入口独立于列表筛选及游标。
        filters = InboxHistoryFilter(followed_subjects=followed_subjects, inbox_id=request.inbox_id)
    else:
        filters = _history_filters(request, receiver.thread_id, selected, followed_subjects)
        if request.cursor is not None:
            created = await repo.cursor_time(**scope, inbox_id=request.cursor)
            if created is None:
                raise InvalidInputError("收件分页游标已失效")
            after = created, request.cursor
    records = await repo.history(**scope, filters=filters, after=after, limit=request.limit + 1)
    if request.inbox_id is not None and not records:
        raise ResourceNotFoundError("助理收件不存在")
    page = records[: request.limit]
    replies = {}
    reports = []
    targets = [(record.AgentInbox.id, record.turn_id) for record in page if record.turn_id is not None]
    for receipt in await repo.published_replies(**scope, targets=targets):
        delivery = read_published_delivery(receipt.output)
        if delivery is None:
            continue
        text = _reply_text(delivery)
        if replies.get(receipt.inbox_id) is None:
            replies[receipt.inbox_id] = text
        if request.inbox_id is not None and request.folder == "inbox":
            reports.append({"content": text, "created_at": receipt.published_at})

    sources, failed_count = await repo.overview(**scope)
    result = {
        "events": [_history_event(record, links, replies) for record in page],
        "next_cursor": page[-1].AgentInbox.id if len(records) > request.limit else None,
        "incomplete": bool(errors),
        "failed_count": failed_count,
        "sources": [_source_view(source) for source in sources],
        "tasks": [{"id": task["id"], "title": task["title"]} for task in tasks],
    }
    if reports:
        # 旧 reply 保留按消息编号取最近一条的语义。处理记录与主对话同序，同一时刻按编号升序。
        result["events"][0]["reports"] = sorted(reversed(reports), key=lambda item: item["created_at"] or datetime.min.replace(tzinfo=UTC))
    if request.folder == "inbox":
        mail = MailHistoryRepository(db, **scope)
        await _add_correspondence(mail, request, result, [record.AgentInbox for record in page])
    return result


async def read_sent_mail(db, *, receiver, request: InboxHistoryRequest) -> dict:
    """只读发件事实。跳过收件队列、事项、接收方执行状态和工作区。"""
    if request.source not in (None, ASSISTANT_MAIL_SOURCE) or request.task_id or request.failed or request.followed:
        raise InvalidInputError("已发送仅支持站内信、日期和关键词筛选")
    mail = MailHistoryRepository(db, uid=receiver.uid, thread_id=receiver.thread_id)
    records = await mail.sent(
        inbox_id=request.inbox_id,
        text=(request.q or "").strip(),
        received_between=_day_range(request.day) if request.inbox_id is None else None,
        cursor=request.cursor,
        limit=request.limit + 1,
    )
    if request.inbox_id is not None and not records:
        raise ResourceNotFoundError("已发送的站内信不存在")
    result = _mail_page(records, request.limit, receiver.uid)
    await _add_correspondence(mail, request, result, records[: request.limit])
    return result


async def _add_correspondence(mail: MailHistoryRepository, request: InboxHistoryRequest, result: dict, rows) -> None:
    """列表只附往来数量。详情以已核实的当前信件为准，不接受客户端指定首封或参与者。"""
    letters = [(event, row) for event, row in zip(result["events"], rows, strict=True) if event["source"] == ASSISTANT_MAIL_SOURCE]
    if not letters:
        return
    counts = await mail.counts([row for _, row in letters])
    for event, row in letters:
        event["mail_count"] = counts.get(mail.group_key(row), 1)
    if request.inbox_id is not None:
        records = await mail.correspondence(letters[0][1], cursor=request.cursor, limit=request.limit + 1)
        result["correspondence"] = _mail_page(records, request.limit, mail.uid)


def _mail_page(records, limit: int, uid: str) -> dict:
    """双向记录共用最小字段，不把收到的原件详情直接序列化给发信方。"""
    events = []
    for row in records[:limit]:
        event = {
            "inbox_id": row.id,
            "source": ASSISTANT_MAIL_SOURCE,
            "title": row.title,
            "content": row.content,
            "received_at": row.created_at,
        }
        if row.sender_uid == uid:
            event["direction"] = "sent"
            event["recipient"] = {"uid": row.uid, "username": row.recipient_name or row.uid}
        else:
            event["direction"] = "received"
            event["sender"] = {"uid": row.sender_uid, "username": row.sender_name or row.sender_uid}
        events.append(event)
    return {"events": events, "next_cursor": events[-1]["inbox_id"] if len(records) > limit else None}


def _history_event(record, links: dict[str, list[dict]], replies: dict[str, str | None]) -> dict:
    """只展示受权原件与同一封信的处理状态、关联事项和直接回复。"""
    row = record.AgentInbox
    refs = [f"inbox:{row.id}"]
    if record.input_status is not None:
        refs.append(f"input:{row.thread_id}/{row.input_id}")
    if record.subject:
        refs.append(record.subject)
    related = {task["id"]: task for ref in refs for task in links.get(ref, ())}
    error = record.execution_error if record.turn_id is not None else row.delivery_error
    if row.source == ASSISTANT_MAIL_SOURCE and row.input_id is None:
        error = None
    return {
        "inbox_id": row.id,
        "title": row.title,
        "content": row.content,
        "source": row.source,
        "source_url": row.source_url,
        **({"sender": sender} if (sender := row.sender) else {}),
        "received_at": row.created_at,
        "waiting_for": record.waiting_for,
        "error": public_run_error_message(error),
        "input_id": row.input_id,
        "input_status": record.input_status,
        "turn_id": record.turn_id,
        "execution_status": record.execution_status,
        "run_status": record.run_status,
        "current_run_id": record.current_run_id,
        "result_run_id": record.result_run_id,
        "failure_stage": record.failure_stage,
        "subject": record.subject,
        "followed": record.followed,
        "notified": row.id in replies,
        "reply": replies.get(row.id),
        "related": [
            {"kind": "task", **{key: task[key] for key in ("id", "title", "status", "owner", "next")}} for task in related.values()
        ],
    }


def _history_filters(
    request: InboxHistoryRequest, thread_id: str, selected: set[str], followed_subjects: tuple[str, ...]
) -> InboxHistoryFilter:
    """将工作文件中的引用和上海日期转换为数据库历史筛选。"""
    return InboxHistoryFilter(
        text=(request.q or "").strip(),
        source=request.source,
        received_between=_day_range(request.day),
        group_mail=request.folder == "inbox",
        relation=_classify_refs(selected, thread_id) if request.task_id is not None else None,
        followed_subjects=followed_subjects,
        followed_only=request.followed,
        failed_only=request.failed,
    )


def _day_range(day: str | None) -> tuple[datetime, datetime] | None:
    """收件和已发送使用同一上海自然日。"""
    if day is None:
        return None
    try:
        start = datetime.combine(date.fromisoformat(day), time.min, SHANGHAI_TZ)
        return start.astimezone(UTC), (start + timedelta(days=1)).astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise InvalidInputError("收件日期须为有效的 YYYY-MM-DD") from exc


def _classify_refs(refs: set[str], thread_id: str) -> InboxReferenceFilter:
    """精确 Input 引用必须指向拥有原件的助理主会话。"""
    input_prefix = f"input:{thread_id}/"
    return InboxReferenceFilter(
        inbox_ids={ref.removeprefix("inbox:") for ref in refs if ref.startswith("inbox:")},
        input_ids={ref.removeprefix(input_prefix) for ref in refs if ref.startswith(input_prefix)},
        github_subjects={ref for ref in refs if ref.startswith("github:")},
    )


async def _followed_subjects(db, receiver, tasks: list[dict]) -> tuple[str, ...]:
    """只有本人实际登记且原事项仍保留该引用的关注才入筛选。"""
    open_tasks = {task["id"]: task for task in tasks if task["status"] in OPEN_TASK_STATUSES}
    subjects = set()
    for group in batched(open_tasks, 1000):
        for row in await visible_workboard_wakeups(db, caller=receiver, ids=set(), task_ids=set(group)):
            condition = row.condition_data
            ref = condition.get("ref")
            if condition.get("when") in ("terminal", "closed", "merged") and ref in open_tasks[condition["task_id"]]["refs"]:
                subjects.add(ref)
    return tuple(sorted(subjects))


def _reply_text(delivery: dict) -> str | None:
    """附件交付没有正文时仍可沿原轮次到对话查阅。"""
    content = delivery.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()
    return "\n\n".join(part["text"] for part in delivery.get("parts", []) if part["type"] == "text") or None


def _source_view(source: str) -> dict[str, str]:
    """说明可查的原件接入范围，保留部署方扩展的来源名称。"""
    if name := channel_name(source):
        return {"id": source, "label": name, "coverage": "仅配对成功的本人私聊按用户请求处理。"}
    label, coverage = {
        "github": ("GitHub", "已接入仓库的新 Issue 与 PR。顶层讨论评论由部署配置决定，条目状态变化需另行登记关注。"),
        ASSISTANT_MAIL_SOURCE: ("站内信", "其他用户通过个人助理发来的消息，发件账号由系统核实。"),
        "agent": ("智能体投递", "智能体或计划任务明确投递给助理的结果。"),
        "debug": ("模拟", "管理员通过调试入口投递的模拟事件。"),
    }.get(source, (source, "由部署接入的外部来源。"))
    return {"id": source, "label": label, "coverage": coverage}
