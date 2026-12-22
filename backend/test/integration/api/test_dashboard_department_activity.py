"""用真实 PostgreSQL 验证部门活跃度的日历边界、成员归属和输入来源。"""

from datetime import date, datetime, timedelta
from uuid import uuid4

import pytest

from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.identity.models import Department, User
from yuxi.modules.system.services.dashboard import DashboardService
from yuxi.modules.workspace.models import Project
from yuxi.shared.datetime import SHANGHAI_TZ

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


async def test_department_activity_counts_senders_by_current_department(postgres_sessions):
    day = datetime(2025, 1, 1, tzinfo=SHANGHAI_TZ)
    now = day + timedelta(days=2, hours=12)
    async with postgres_sessions() as db:
        original, current, empty = [Department(name=uuid4().hex) for _ in range(3)]
        db.add_all([original, current, empty])
        await db.flush()

        async def member(**fields):
            uid = uuid4().hex
            user = User(uid=uid, username=uid, password_hash="test", department_id=original.id, **fields)
            db.add(user)
            await db.flush()
            project = Project(id=uuid4().hex, uid=uid, selection_status="implicit", workdir_path="test/stats", directory_mode="managed")
            db.add(project)
            await db.flush()
            return user, project

        async def thread(owner, status="active", app_id=None):
            user, project = owner
            session = Session(thread_id=uuid4().hex, uid=user.uid, project_id=project.id, agent_id="test", status=status, app_id=app_id)
            db.add(session)
            await db.flush()
            return session

        def send(session, at=day, *, sender=None, **fields):
            db.add(
                AgentInput(
                    id=uuid4().hex,
                    thread_id=session.thread_id,
                    uid=sender or session.uid,
                    agent_slug="test",
                    kind="follow_up",
                    messages=[{"role": "user", "content": "test"}],
                    created_at=at,
                    **fields,
                )
            )

        moved = await member()
        archived = await thread(moved, "archived")
        send(archived)
        send(archived, day + timedelta(days=1))
        send(await thread(moved))
        moved[0].department_id = current.id

        monday = await thread(await member(), "archived")
        send(monday, day - timedelta(days=2), source="public_api", channel="api")
        # 按接收时间统计，次日唯一一次提交即使后来取消，本周和本月仍应计入。
        submitted = day + timedelta(days=1)
        send(await thread(await member()), submitted, status="cancelled", cancelled_at=submitted + timedelta(seconds=1))
        send(await thread(await member()), day - timedelta(days=2, microseconds=1))
        excluded = await member()
        automated = await thread(excluded)
        send(archived, sender=excluded[0].uid)
        send(automated, source="scheduled_agent")
        send(automated, source="cooperation")
        send(automated, source="system")
        send(automated, source="public_api", api_key_id=1)
        send(automated, app_id="app")
        send(automated, now)
        send(await thread(excluded, "deleted"))
        send(await thread(excluded, app_id="app"))
        send(await thread(await member(is_deleted=1)))
        await member(user_kind="end_user", owner_user_id=excluded[0].id, app_id="app", end_user_id="external")
        await db.flush()

        service = DashboardService(db)
        for period, start, end, active in [
            ("day", day.date(), day.date(), 0),
            ("week", date(2024, 12, 30), now.date(), 2),
            ("month", day.date(), now.date(), 1),
        ]:
            result = await service.get_department_activity(period=period, reference_date=day.date(), now=now)
            assert (result["start_date"], result["end_date"]) == (start, end)
            counts = {row["department_id"]: (row["total_users"], row["active_users"]) for row in result["departments"]}
            assert counts[original.id] == (4, active)
            assert counts[current.id] == (1, 1)
            assert counts[empty.id] == (0, 0)


async def test_department_activity_http(test_client, admin_headers, standard_user):
    path = "/api/dashboard/stats/departments"
    params = {"period": "month", "date": "2024-02-29"}
    response = await test_client.get(path, params=params, headers=admin_headers)
    assert response.status_code == 200, response.text
    result = response.json()
    assert (result["start_date"], result["end_date"]) == ("2024-02-01", "2024-02-29")
    assert result["departments"]
    for row in result["departments"]:
        assert set(row) == {"department_id", "department_name", "total_users", "active_users"}
        assert 0 <= row["active_users"] <= row["total_users"]
    assert (await test_client.get(path, params=params)).status_code == 401
    assert (await test_client.get(path, params=params, headers=standard_user["headers"])).status_code == 403
    for invalid in ({"period": "year"}, {"date": "2024-02-30"}, {"date": "9999-12-31"}):
        assert (await test_client.get(path, params=params | invalid, headers=admin_headers)).status_code == 422
