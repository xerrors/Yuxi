"""没有聊天 Run 的远程发现、草稿与个人安装验收。"""

from __future__ import annotations

import shutil
import uuid

import httpx
import pytest

from test.support.postgres import postgres_dsn
from yuxi.modules.extensions.skills.install_draft import load_skill_draft
from yuxi.modules.identity.security import AuthUtils
from yuxi.modules.sandbox.client import SandboxClient
from yuxi.modules.workspace.paths import get_user_skills_root_dir, user_workspace_dir

pytestmark = [pytest.mark.asyncio, pytest.mark.e2e, pytest.mark.slow, pytest.mark.self_managed_resources]


@pytest.fixture
def remote_skill_user():
    """只创建并回收本例的登录身份与个人文件。"""
    import psycopg

    uid = f"pytest-remote-{uuid.uuid4().hex}"
    password = f"Test!{uuid.uuid4().hex}"
    with psycopg.connect(postgres_dsn()) as conn:
        department_id = conn.execute("INSERT INTO departments(name,created_at) VALUES (%s,now()) RETURNING id", (uid,)).fetchone()[0]
        conn.execute(
            "INSERT INTO users(uid,username,password_hash,role,user_kind,login_failed_count,is_deleted,created_at,department_id) "
            "VALUES (%s,%s,%s,'user','human',0,0,now(),%s)",
            (uid, uid, AuthUtils.hash_password(password), department_id),
        )
    try:
        yield uid, password
    finally:
        with psycopg.connect(postgres_dsn()) as conn:
            conn.execute("DELETE FROM users WHERE uid=%s", (uid,))
            conn.execute("DELETE FROM departments WHERE id=%s", (department_id,))
        shutil.rmtree(user_workspace_dir(uid).parent, ignore_errors=True)
        shutil.rmtree(get_user_skills_root_dir(uid), ignore_errors=True)


@pytest.mark.parametrize(
    ("source", "names", "unavailable_files"),
    [
        (
            "https://modelscope.cn/collections/MiniMax/MiniMax-Office-skills",
            {"minimax-docx", "minimax-pdf", "minimax-xlsx", "pptx-generator"},
            # 这两个包的文件曾返回 403。仍请求四个包，文件恢复后必须一起安装。
            {"minimax-docx", "minimax-pdf"},
        ),
        ("mattpocock/skills", {"grill-me"}, set()),
    ],
)
async def test_remote_skill_install_without_chat_run(e2e_client: httpx.AsyncClient, remote_skill_user, source, names, unavailable_files):
    """真实来源经 HTTP 安装后，列表、预览和个人文件字节一致。"""
    sandbox = SandboxClient()
    uid, password = remote_skill_user
    if (await sandbox.status(uid))["scope"] != "session":
        pytest.skip("一次性容器挂载清理仅适用于 Container")
    login = await e2e_client.post("/api/auth/token", data={"username": uid, "password": password})
    assert login.status_code == 200, login.text
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    listed = await e2e_client.post("/api/skills/remote/list", headers=headers, json={"source": source})
    assert listed.status_code == 200, listed.text
    assert names <= {item["name"] for item in listed.json()["data"]}

    prepared = await e2e_client.post("/api/skills/remote/prepare", headers=headers, json={"source": source, "skills": sorted(names)})
    assert prepared.status_code == 200, prepared.text
    draft = prepared.json()["data"]
    try:
        failed = [item["slug"] for item in draft["failures"]]
        ready = sorted(item["slug"] for item in draft["items"])
        assert sorted(ready + failed) == sorted(names)
        assert set(failed) <= unavailable_files
        assert all(item["error"] == "远端 Skill 文件不可用" for item in draft["failures"])
        confirm = f"/api/skills/personal/install-drafts/{draft['draft_id']}/confirm"
        personal = user_workspace_dir(uid) / "agents" / "skills"
        if failed:
            rejected = await e2e_client.post(confirm, headers=headers, json={"slugs": sorted(names)})
            assert rejected.status_code == 400
            assert not any((personal / name).exists() for name in names)

        draft_dir, stored = load_skill_draft(draft["draft_id"])
        staged = {item["slug"]: (draft_dir / item["source_dir"] / "SKILL.md").read_bytes() for item in stored["items"]}
        assert sorted(staged) == ready
        confirmed = await e2e_client.post(confirm, headers=headers, json={"slugs": ready})
        assert confirmed.status_code == 200, confirmed.text
        result = confirmed.json()
        assert sorted(item["slug"] for item in result["data"]) == ready
        assert all(item["success"] for item in result["data"])
        assert result["summary"] == {"total": len(ready), "success": len(ready), "failed": 0}

        cards = await e2e_client.get("/api/skills", headers=headers)
        assert cards.status_code == 200, cards.text
        published = {item["slug"] for item in cards.json()["data"] if item["source_scope"] == "personal"}
        assert published & names == set(ready)
        assert not any((personal / name).exists() for name in failed)
        for name in ready:
            preview = await e2e_client.get(f"/api/skills/personal/{name}/file", headers=headers, params={"path": "SKILL.md"})
            assert preview.status_code == 200, preview.text
            content = preview.json()["data"]["content"]
            installed = personal / name / "SKILL.md"
            assert installed.read_bytes() == staged[name]
            assert installed.read_text(encoding="utf-8") == content
            assert f"name: {name}" in content
        assert list((user_workspace_dir(uid) / ".remote-skills").iterdir()) == []
        assert not await sandbox.active_workspace_uids([uid])
        assert (await sandbox.status(uid))["active_operations"] == 0
    finally:
        response = await e2e_client.delete(f"/api/skills/install-drafts/{draft['draft_id']}", headers=headers)
        assert response.status_code in {200, 404}, response.text
