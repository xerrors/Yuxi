"""真实 HTTP、本人文件与 PostgreSQL 引用的观察契约。"""

from datetime import datetime
from io import BytesIO

import pytest

from test.integration.services.agent_input_fixtures import SCOPE, start_input_run
from yuxi.modules.agents.models.inputs import AgentInput, AgentInputReceipt
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.assistant.models.wakeups import SessionWakeup
from yuxi.modules.assistant.repositories.inbox import AgentInboxRepository
from yuxi.modules.assistant.services import profile as assistants
from yuxi.modules.assistant.services import workboard as assistant_workboard
from yuxi.modules.assistant.services.delegation_reports import DelegationOptions, create_attention_report
from yuxi.modules.extensions.triggers import github_watch
from yuxi.modules.schedules.models import ScheduledAgentJob, ScheduledAgentRun
from yuxi.modules.workspace.filesystem import Workspace

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


async def test_navigation_reads_only_personal_work_status(assistant_http, monkeypatch):
    """导航不查询模型，状态与本人主会话一致，不能返回配置或其他用户的登记。"""
    client, _, headers = assistant_http
    path = "/api/assistant/navigation"
    assert (await client.get(path)).status_code == 401

    async def unexpected_model_lookup(**kwargs):
        pytest.fail("导航不应解析模型")

    monkeypatch.setattr(assistants, "resolve_assistant_model_spec", unexpected_model_lookup)
    mine = await client.get(path, headers=headers[SCOPE.uid])
    assert mine.status_code == 200, mine.text
    summary = mine.json()["assistant"]
    assert set(summary) == {"name", "thread_id", "status", "unread", "queue_paused"}
    assert (summary["thread_id"], summary["status"], summary["unread"]) == ("input-thread", "idle", False)
    other = await client.get(path, headers=headers["other-user"])
    assert other.json()["assistant"]["thread_id"] != "input-thread"


async def test_workboard_reads_owner_files_reports_invalid_items_and_hides_other_threads(assistant_http):
    """源文件与实际授权状态决定投影，合法相邻事项始终可以读取。"""
    client, factory, headers = assistant_http
    path = "/api/assistant/workboard"
    mine, other = headers[SCOPE.uid], headers["other-user"]
    workspace = Workspace(SCOPE.uid)
    async with factory() as db:
        other_thread_id = (await db.get(Assistant, "other-user")).main_thread_id
    source = f"""---
title: Book the train
status: waiting
next: Check available trains
refs:
  - 'thread:input-thread'
  - 'thread:{other_thread_id}'
  - 'task:release'
  - 'archive:retired'
---
## Follow-up
Waiting for the date.
""".encode()
    for name, text in (
        ("tasks/tickets", source),
        ("tasks/invalid", b"missing front matter"),
        ("tasks/release", b"---\ntitle: Release\nstatus: done\n---\n"),
    ):
        workspace.upload_authorized_file_from_stream(f"/agents/assistant/{name}.md", BytesIO(text), max_bytes=4096)
    assert (await client.get(path)).status_code == 401
    result = await client.get(path, headers=mine)
    assert result.status_code == 200, result.text
    board = result.json()
    release, item = board["tasks"]
    assert [resource["ref"] for resource in release["resources"]] == ["task:tickets"]
    assert item["body"].endswith("Waiting for the date.\n")
    assert item["status"] == "waiting"
    assert {ref["ref"]: ref["status"] for ref in item["resources"]} == {
        "thread:input-thread": "idle",
        f"thread:{other_thread_id}": "unavailable",
        "task:release": "done",
    }
    assert set(board) == {"activity", "tasks", "timezone", "partial", "errors"}
    invalid, obsolete = board["errors"]
    assert invalid["path"].endswith("/invalid.md")
    assert board["partial"] and obsolete["path"] == item["path"] and obsolete["line"] == 9
    assert "archive" in obsolete["message"] and "archive:retired" not in item["refs"]
    assert workspace.read_authorized_file("/agents/assistant/tasks/tickets.md", 4096) == source
    assert (await client.get(path, headers=other)).json()["tasks"] == []


async def test_workboard_github_links_never_fetch_status(assistant_http, monkeypatch):
    """普通读取和旧版手动刷新都只投影链接，进展来源不会额外访问 GitHub。"""
    client, _, headers = assistant_http
    requests = []

    async def record_lookup(ref):
        requests.append(ref)
        return {"status": "open"}

    monkeypatch.setattr(github_watch, "read_github_status", record_lookup)
    task = """---
title: 检查发版
next: 确认发版范围
status: todo
refs: ["github:Example/Project#12"]
---

## 进展

- 2026-12-16 09:10 | 已记录问题
  - 来源：github:example/project#13
"""
    Workspace(SCOPE.uid).upload_authorized_file_from_stream("/agents/assistant/tasks/release.md", BytesIO(task.encode()), max_bytes=4096)
    for params in ({}, {"refresh_github": "true"}):
        response = await client.get("/api/assistant/workboard", params=params, headers=headers[SCOPE.uid])
        assert response.status_code == 200
        assert requests == []
        board = response.json()
        [item] = board["tasks"]
        assert item["resources"] == [
            {"type": "github", "ref": "github:example/project#12", "url": "https://github.com/example/project/issues/12"}
        ]
        assert (
            item["timeline"][0]["resources"]
            == board["activity"][0]["resources"]
            == [{"type": "github", "ref": "github:example/project#13", "url": "https://github.com/example/project/issues/13"}]
        )


async def test_workboard_projects_activity_and_authorized_sources(assistant_http, monkeypatch):
    """实际工作文件与本人原件共同决定动态和详情中的来源。"""
    client, factory, headers = assistant_http
    room_id = "10000000-0000-4000-8000-000000000001"
    private_id = "10000000-0000-4000-8000-000000000002"
    async with factory() as db:
        repository = AgentInboxRepository(db)
        for uid, inbox_id, title in ((SCOPE.uid, room_id, "会场检修"), ("other-user", private_id, "另一人的私人来信")):
            binding = await db.get(Assistant, uid)
            await repository.receive(
                inbox_id=inbox_id, uid=uid, thread_id=binding.main_thread_id, source="debug", title=title, content="原始附注"
            )
        await db.commit()

    task = f"""---
title: 筹备分享会
status: done
description: 组织会议
---

## 目标

确认会场与讲师。

## 进展

- 2026-12-29 09:10 | 会场和档期已核实。
  - 来源：inbox:{room_id}
  - 来源：inbox:{private_id}
- 2026-12-32 09:10 | 待修正的时间。
""".encode()
    workspace = Workspace(SCOPE.uid)
    task_path = "agents/assistant/tasks/prepare.md"
    workspace.upload_authorized_file_from_stream("/" + task_path, BytesIO(task), max_bytes=4096)

    path = "/api/assistant/workboard"
    response = await client.get(path, headers=headers[SCOPE.uid])
    assert response.status_code == 200, response.text
    board = response.json()
    [progress] = board["activity"]
    assert (progress["kind"], progress["id"], progress["line"], progress["path"]) == ("task", "prepare", 13, task_path)
    [mail, private] = progress["resources"]
    assert (mail["title"], mail["ref"]) == ("会场检修", f"inbox:{room_id}")
    assert (private["title"], private["status"]) == (None, "unavailable")
    assert "另一人的私人来信" not in response.text

    [item] = board["tasks"]
    [entry] = item["timeline"]
    assert (item["progress"], item["progress_at"]) == (entry["text"], entry["at"])
    assert entry["text"] not in item["body"] and "待修正的时间。" in item["body"]
    [diagnostic] = board["errors"]
    assert board["partial"] and diagnostic["line"] == 16 and diagnostic["path"] == task_path
    assert workspace.read_authorized_file("/" + task_path, 4096) == task

    async def unexpected_lookup(*args, **kwargs):
        pytest.fail("动态摘要不应加载计划或事项跟进")

    monkeypatch.setattr(assistant_workboard.ScheduledAgentRepository, "referenced_jobs", unexpected_lookup)
    monkeypatch.setattr(assistant_workboard, "visible_workboard_wakeups", unexpected_lookup)
    activity_path = "/api/assistant/activity"
    assert (await client.get(activity_path)).status_code == 401
    recent = await client.get(activity_path, headers=headers[SCOPE.uid])
    [latest] = recent.json()["activity"]
    assert latest == {key: progress[key] for key in ("id", "kind", "line", "title", "text", "at")}
    assert (await client.get(activity_path, headers=headers["other-user"])).json()["activity"] == []


async def test_workboard_actions_follow_only_the_referenced_input_waitpoint(assistant_http):
    """人工操作只绑定原 Input。普通会话和其他输入不继承入口，内部回报不显示。"""
    client, factory, headers = assistant_http
    run = await start_input_run(factory)
    async with factory() as db:
        receipt = await db.get(AgentInputReceipt, "receipt-0")
        result = await DelegationOptions(report_policy="exceptions").accepted(db, run, receipt)
        report = await db.get(SessionWakeup, result["report_wakeup_id"])
        attention = await create_attention_report(db, report, target_turn_id=run.turn_id, waitpoint_id="wait")
        refs = ["thread:input-thread", "input:input-thread/input-0", "input:input-thread/unrelated-input"]
        all_refs = [*refs, f"wakeup:{report.id}", f"wakeup:{attention.id}"]
        source = f"---\ntitle: Confirm the new date\nstatus: waiting\nowner: user\nnext: Decide\nrefs: {all_refs}\n---\n"
        Workspace(SCOPE.uid).upload_authorized_file_from_stream(
            "/agents/assistant/tasks/confirm.md", BytesIO(source.encode()), max_bytes=4096
        )

        persisted_run = await db.get(AgentRun, run.id)
        turn = await db.get(AgentTurn, run.turn_id)
        persisted_run.status = "interrupted"
        turn.status = "waiting"
        db.add(AgentInput(id="unrelated-input", thread_id="input-thread", uid=SCOPE.uid, agent_slug="main", kind="follow_up", messages=[]))

        for kind, expected in (("approval", "requires_action"), ("answer", "requires_action"), ("cooperation", "in_progress")):
            # 待处理和已跳过的内部回报均不能占据任务入口。
            report.status = "pending" if kind == "approval" else "skipped"
            turn.waitpoint = {"kind": kind, "run_id": run.id, "private_details": "仅原执行入口读取"}
            await db.commit()

            response = await client.get("/api/assistant/workboard", headers=headers[SCOPE.uid])
            assert response.status_code == 200, response.text
            [item] = response.json()["tasks"]
            assert item["refs"] == [resource["ref"] for resource in item["resources"]] == refs
            thread, exact, unrelated = item["resources"]
            assert exact["status"] == expected and exact["url"] == f"/assistant?session_id=input-thread&turn_id={run.turn_id}"
            assert exact.get("action_kind") == (kind if expected == "requires_action" else None)
            assert thread["status"] == expected and thread["url"] == "/assistant?session_id=input-thread"
            assert "action_kind" not in thread
            assert unrelated["status"] == "pending" and "action_kind" not in unrelated
            assert "仅原执行入口读取" not in response.text


async def test_retired_examples_endpoint_cannot_populate_workboard(assistant_http):
    """旧版页面请求也不能向用户工作区填入事项。"""
    client, _, headers = assistant_http
    mine = headers[SCOPE.uid]
    path = "/api/assistant/workboard"
    assert (await client.post(path + "/examples", headers=mine)).status_code == 404
    response = await client.get(path, headers=mine)
    assert response.status_code == 200
    board = response.json()
    assert board["tasks"] == board["activity"] == []


async def test_workboard_displays_the_last_run_only_for_owned_schedule_references(assistant_http):
    """保留本人事项引用的普通提醒与其真实运行结果，隐藏他人计划。"""
    client, factory, headers = assistant_http
    now = datetime.fromisoformat("2026-12-12T08:00:00+08:00")
    async with factory() as db:
        for job_id in ("mine", "other"):
            db.add(
                ScheduledAgentJob(
                    id=job_id,
                    uid="other-user" if job_id == "other" else SCOPE.uid,
                    target="new",
                    agent_slug="main",
                    name="周一检查",
                    prompt="检查",
                    creation_request_id=job_id,
                    creation_intent_hash=job_id,
                    cron_expression="0 9 * * 1",
                    timezone="Asia/Shanghai",
                    next_run_at=datetime.fromisoformat("2026-12-14T09:00:00+08:00"),
                )
            )
        await db.flush()
        db.add(
            ScheduledAgentRun(
                id="failed-check",
                job_id="mine",
                thread_id="input-thread",
                target="new",
                agent_slug="main",
                session_title="周一检查",
                prompt="检查",
                tool_approval_mode="default",
                occurrence_key="scheduled:failed-check",
                scheduled_for=now,
                status="dispatch_failed",
                error_message="对话不可用",
            )
        )
        await db.commit()
    Workspace(SCOPE.uid).upload_authorized_file_from_stream(
        "/agents/assistant/tasks/watch-plan.md",
        BytesIO(b"---\ntitle: Check release\nstatus: waiting\nnext: Review results\nrefs: ['schedule:mine', 'schedule:other']\n---\n"),
        max_bytes=4096,
    )
    path = "/api/assistant/workboard"
    mine = headers[SCOPE.uid]
    response = await client.get(path, headers=mine)
    assert response.status_code == 200, response.text
    linked, private = response.json()["tasks"][0]["resources"]
    assert linked["title"] == "周一检查" and linked["last_run"] == {"status": "failed", "error": "对话不可用"}
    assert private["status"] == "unavailable"
