"""真实 PostgreSQL、Cube 和 HTTP 的用户环境接入验收。"""

import asyncio
import hashlib
import os
import shlex
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import httpx
import pytest
from psycopg.types.json import Json

from test.integration.sandbox.cube_requests import ensure_environment, execute_request, recover_request
from yuxi.modules.agents.runtime.workspace_files import WorkspaceFileBackend
from yuxi.modules.extensions.skills.projection import get_user_skills_root_dir
from yuxi.modules.sandbox.managed_process import CommandIdentity, CommandRequest, ProcessProbeResult
from yuxi.modules.sandbox.provider import ProcessSpec
from yuxi.modules.workspace.paths import ensure_user_workspace, user_workspace_dir, workspace_uid_dirname
from yuxi.modules.workspace.runtime_paths import SHARED_SKILLS_PATH, WORKSPACE_PATH
from yuxi.shared.errors import StateConflictError, UpstreamError

pytestmark = [pytest.mark.integration, pytest.mark.self_managed_resources]


def _internal_operations(connection, uid: str) -> list[dict]:
    """回读当前测试用户尚未清理的来宾操作。"""
    return connection.execute(
        "SELECT *, process_ref->>'pgid' AS pgid FROM sandbox_executions WHERE kind='request' AND uid=%s", (uid,)
    ).fetchall()


def run(backend, command, timeout=60):
    """命令必须返回真实退出码。"""
    response = backend.execute(command, timeout=timeout)
    assert response.exit_code == 0, response.output
    return response.output.strip()


def test_concurrent_first_use_and_home_files_wake_original_vm(resources, monkeypatch):
    """独立 provider 通过数据库锁共享同一 VM，Home 文件自动唤醒。"""
    uid, _, provider, backend = resources
    import subprocess
    import sys

    code = (
        "from test.integration.sandbox.cube_requests import ensure_environment; "
        "from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider; "
        f"print(ensure_environment(CubeSandboxProvider(), {uid!r}).sandbox_id)"
    )
    processes = [
        subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)
    ]
    try:
        identities = []
        for process in processes:
            output, error = process.communicate(timeout=120)
            assert process.returncode == 0, error
            identities.append(output.strip())
        assert identities[0] == identities[1]
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait(5)
    reference = ensure_environment(provider, uid)
    assert reference.sandbox_id == identities[0]
    assert run(backend, "id -u") == str(os.getuid())
    run(backend, "test ~/.agents/skills -ef ~/workspace/agents/skills && test -w ~/.agents/skills")
    assert backend.execute("sudo -n id").exit_code != 0
    denied = run(
        backend,
        "curl --noproxy '*' --max-time 3 -s -o /dev/null -w '%{http_code}' 'http://127.0.0.1:49983/files?path=/etc/passwd&username=root'",
    )
    assert denied == "401"
    denied = run(
        backend,
        "curl --noproxy '*' --max-time 3 -s -o /dev/null -w '%{http_code}' -X POST "
        "-H 'Content-Type: application/json' -d '{\"accessToken\":\"untrusted-reset-attempt\"}' http://127.0.0.1:49983/init",
    )
    assert denied == "401"
    assert backend.execute("printf forbidden > /etc/cube-test-protected").exit_code != 0
    run(backend, "printf home-persisted > ~/config-test.txt")
    provider.adapter.pause(reference)
    assert provider.adapter.state(reference).lower() == "paused"
    assert run(backend, "cat ~/config-test.txt") == "home-persisted"
    assert provider.adapter.state(reference).lower() == "running"
    assert run(backend, "test ! -L ~/workspace && cd ~/workspace && pwd -P") == WORKSPACE_PATH
    assert provider.status(uid)["active_operations"] == 0


def test_managed_command_keeps_workdir_exit_receipt_and_original_identity(resources):
    """验证会话命令在授权工作目录启动，结束回执和进程身份一致。"""
    uid, _, provider, _ = resources
    identity = CommandIdentity(uuid.uuid4().hex, uid, "thread")
    request = CommandRequest(identity, "agents", 10, 'printf "%s:%s" "$PWD" "$CHECK"; exit 7', {"CHECK": "ok"})
    process = ProcessSpec.from_request(request, command_output_budget=65536)
    resource = provider.prepare_managed(process, uuid.uuid4().hex)
    output = bytearray()
    started = []
    try:
        assert provider.execute_managed(process, resource, output.extend, lambda: False, started.append) is None
        assert not started and not output
        assert provider.execute_managed(process, resource, output.extend, lambda: True, started.append) == 7
        (resource["pgid"],) = started
        assert output.decode() == f"{WORKSPACE_PATH}/agents:ok"
        assert provider.probe_managed(identity, resource, "status") == ProcessProbeResult("exited", 7)
    finally:
        provider.release_managed(identity, resource)


def test_shared_workspace_skills_pause_and_rebuild(resources, monkeypatch):
    """宿主字节、软件持久化与显式重建通过同一真实实例验证。"""
    uid, _, provider, backend = resources
    shared = get_user_skills_root_dir(uid) / "shared"
    shared.mkdir()
    (shared / "SKILL.md").write_text("before-sleep")
    personal = user_workspace_dir(uid) / "agents/skills/personal"
    personal.mkdir(parents=True)
    (personal / "SKILL.md").write_text("personal-persisted")
    path = f"{WORKSPACE_PATH}/latest.txt"
    files = WorkspaceFileBackend(uid=uid)
    assert files.write(path, "first").error is None
    run(backend, "python3 -m venv ~/.venv && ~/.venv/bin/pip -q install six==1.17.0", timeout=180)
    assert run(backend, f"cat {SHARED_SKILLS_PATH}/shared/SKILL.md") == "before-sleep"
    assert backend.execute(f"printf forbidden > {SHARED_SKILLS_PATH}/shared/SKILL.md").exit_code != 0
    reference = ensure_environment(provider, uid)
    provider.adapter.pause(reference)
    assert files.edit(path, "first", "latest").error is None
    (shared / "SKILL.md").write_text("after-sleep")
    assert files.read(path).file_data["content"] == "latest"
    assert provider.adapter.state(reference).lower() == "paused"
    time.sleep(45)
    assert run(backend, f"cat {path}; echo; ~/.venv/bin/python -c 'import six; print(six.__version__)'").splitlines() == [
        "latest",
        "1.17.0",
    ]
    before = provider.status(uid)["generation"]
    confirmation = provider.status(uid)["actions"]["rebuild"]["token"]
    rebuilt = provider.rebuild(uid, rebuild_token=confirmation)
    with pytest.raises(StateConflictError, match="运行环境已改变"):
        provider.rebuild(uid, rebuild_token=confirmation)
    assert rebuilt["generation"] == before + 1
    assert run(backend, "test ! -e ~/.venv; cat ~/workspace/latest.txt") == "latest"
    assert run(backend, f"cat {SHARED_SKILLS_PATH}/shared/SKILL.md") == "after-sleep"
    assert (personal / "SKILL.md").read_text() == "personal-persisted"


def test_concurrent_cancel_and_idle_rebuild_guards(resources, monkeypatch):
    """取消一组父子进程，另一组并行完成，忙碌重建明确拒绝。"""
    uid, _, provider, backend = resources
    cancelled = threading.Event()
    a = "(while :; do printf a >> cancelled.txt; sleep .1; done) & wait"
    b = "for i in $(seq 1 35); do printf b >> survivor.txt; sleep .1; done"
    with ThreadPoolExecutor(2) as executor:
        first = executor.submit(
            execute_request,
            provider,
            uid,
            ["/bin/bash", "-lc", a],
            WORKSPACE_PATH,
            60,
            cancelled,
        )
        second = executor.submit(execute_request, provider, uid, ["/bin/bash", "-lc", b], WORKSPACE_PATH, 60)
        deadline = time.monotonic() + 30
        with provider.repository.connect() as conn:
            while time.monotonic() < deadline:
                commands = _internal_operations(conn, uid)
                if len(commands) == 2 and all(command["pgid"] for command in commands):
                    break
                time.sleep(0.1)
        assert len(commands) == 2 and all(command["pgid"] for command in commands)
        assert not provider.status(uid)["actions"]["rebuild"]["enabled"]
        with pytest.raises(StateConflictError) as rejected:
            provider.rebuild(uid, rebuild_token="0" * 64)
        assert rejected.value.code == "sandbox_busy"
        monkeypatch.setenv("SANDBOX_IDLE_SECONDS", "1")
        with provider.repository.connect() as conn:
            conn.execute("UPDATE user_sandboxes SET last_active_at=now()-interval '10 minutes' WHERE uid=%s", (uid,))
        provider.maintain_environments()
        assert provider.status(uid)["state"] == "running"
        cancelled.set()
        with pytest.raises(asyncio.CancelledError):
            first.result(timeout=15)
        after = (user_workspace_dir(uid) / "cancelled.txt").read_bytes()
        time.sleep(0.3)
        assert (user_workspace_dir(uid) / "cancelled.txt").read_bytes() == after
        assert second.result(timeout=20)[1] == 0
    assert (user_workspace_dir(uid) / "survivor.txt").read_bytes() == b"b" * 35
    assert run(backend, "printf third") == "third"
    time.sleep(1.1)
    provider.maintain_environments()
    assert provider.status(uid)["state"] == "paused"


def test_idle_vm_pauses_while_a_chat_run_has_no_sandbox_operation(resources, monkeypatch):
    """有租约的聊天 Run 仍在运行时，空闲 VM 可以休眠。"""
    uid, _, provider, _ = resources
    reference = ensure_environment(provider, uid)
    thread_id, turn_id, run_id, project_id = (uuid.uuid4().hex for _ in range(4))
    with provider.repository.connect() as conn, conn.transaction():
        conn.execute(
            "INSERT INTO projects (id,uid,selection_status,workdir_path,directory_mode) VALUES (%s,%s,'implicit','chat','managed')",
            (project_id, uid),
        )
        session_id = conn.execute(
            "INSERT INTO sessions (thread_id,tree_root_thread_id,uid,agent_id,project_id,status,is_pinned) "
            "VALUES (%s,%s,%s,'chat',%s,'active',false) RETURNING id",
            (thread_id, thread_id, uid, project_id),
        ).fetchone()["id"]
        conn.execute(
            "INSERT INTO agent_turns (id,thread_id,uid,status,created_at) VALUES (%s,%s,%s,'running',now())",
            (turn_id, thread_id, uid),
        )
        conn.execute(
            "INSERT INTO agent_runs (id,thread_id,runtime_scope_id,agent_slug,uid,status,turn_id,source,channel,"
            "session_record_id,run_type,origin_metadata,input_payload,token_usage,worker_id,lease_expires_at) "
            "VALUES (%s,%s,%s,'chat',%s,'running',%s,'chat','web',%s,'chat','{}','{}','{}','cube-test',now()+interval '5 minutes')",
            (run_id, thread_id, thread_id, uid, turn_id, session_id),
        )
        conn.execute("UPDATE user_sandboxes SET last_active_at=now()-interval '10 minutes' WHERE uid=%s", (uid,))
        candidate = provider.repository.environment(conn, uid)
    cutoff = candidate["last_active_at"]
    expected = {"uid": uid, "generation": candidate["generation"]}
    candidates = provider.repository.idle_candidates
    monkeypatch.setattr(provider.repository, "idle_candidates", lambda _before: [candidate])
    monkeypatch.setenv("SANDBOX_IDLE_SECONDS", "300")
    try:
        assert expected in candidates(cutoff)
        assert expected not in candidates(cutoff - timedelta(seconds=1))
        initial = provider.status(uid)
        assert "active_runs" not in initial and initial["actions"]["rebuild"]["enabled"]
        assert not initial["busy"]
        provider.maintain_environments()
        assert provider.adapter.state(reference).lower() == "paused"
        assert expected not in candidates(cutoff)
        with provider.repository.connect() as conn:
            assert conn.execute("SELECT status FROM agent_runs WHERE id=%s", (run_id,)).fetchone()["status"] == "running"
    finally:
        with provider.repository.connect() as conn, conn.transaction():
            conn.execute("DELETE FROM agent_runs WHERE id=%s", (run_id,))
            conn.execute("DELETE FROM agent_turns WHERE id=%s", (turn_id,))
            conn.execute("DELETE FROM sessions WHERE id=%s", (session_id,))
            conn.execute("DELETE FROM projects WHERE id=%s", (project_id,))


def test_pause_checks_protect_original_vm_and_serialize_concurrent_resume(resources, monkeypatch):
    """休眠检查与暂停使用同一用户锁，等待暂停的调用方必须复核授权再恢复。"""
    uid, _, provider, _ = resources
    expected = provider.start_environment(uid)
    provider.pause_checks = (lambda _: True,)
    assert not provider.restore_external_session(uid, expected=expected, owner=None, online=True)
    repo = provider.repository
    with repo.connect() as db:
        db.execute("UPDATE user_sandboxes SET last_active_at=now()-interval '10 minutes' WHERE uid=%s", (uid,))
        candidate = repo.environment(db, uid)
    monkeypatch.setattr(repo, "idle_candidates", lambda _: [candidate])
    monkeypatch.setenv("SANDBOX_IDLE_SECONDS", "300")
    reference = provider._reference(candidate)
    installation = hashlib.sha256(expected[1].encode()).hexdigest()
    provider.pause_checks = (lambda _: True, lambda instance: instance != installation)
    provider.maintain_environments()
    assert provider.adapter.state(reference).lower() == "running"

    with repo.connect() as db:
        assert repo.environment(db, uid)["last_active_at"] == candidate["last_active_at"]

    def unavailable(_):
        raise httpx.ReadTimeout("offline")

    for checks in [(), (unavailable,)]:
        provider.pause_checks = checks
        with pytest.raises(UpstreamError):
            provider.maintain_environments()
        assert provider.adapter.state(reference).lower() == "running"

    def check(instance):
        assert instance == installation
        # 巡检拿到空闲结果时若恰有打开请求，不能从旧的在线状态直接返回成功。
        with pytest.raises(StateConflictError) as conflict:
            provider.restore_external_session(uid, expected=expected, owner=None, online=True)
        assert conflict.value.code == "sandbox_busy"
        return True

    provider.pause_checks = (check,)
    provider.maintain_environments()
    assert provider.adapter.state(reference).lower() == "paused"
    with repo.connect() as db:
        assert not repo.environment(db, uid)["pause_check_required"]
    with pytest.raises(StateConflictError):
        provider.restore_external_session(uid, expected=(expected[0] + 1, expected[1]), owner=None, online=True)
    assert provider.adapter.state(reference).lower() == "paused"
    assert provider.start_environment(uid) == expected
    assert provider.adapter.state(reference).lower() == "running"
    # 新运行周期仅有普通操作，外部服务宕机也要照常休眠。
    with repo.connect() as db:
        db.execute("UPDATE user_sandboxes SET last_active_at=now()-interval '10 minutes' WHERE uid=%s", (uid,))
    provider.pause_checks = (unavailable,)
    provider.maintain_environments()
    assert provider.adapter.state(reference).lower() == "paused"


def test_http_status_rebuild_is_authenticated_and_busy_returns_conflict(resources):
    """真实 HTTP 查询不创建 VM，忙碌状态与控制凭据不对外泄漏。"""
    uid, password, provider, backend = resources
    base = os.environ.get("TEST_BASE_URL", "http://127.0.0.1:5050")
    with httpx.Client(base_url=base, timeout=120, trust_env=False) as client:
        assert client.get("/api/user/sandbox").status_code == 401
        login = client.post("/api/auth/token", data={"username": uid, "password": password})
        assert login.status_code == 200, login.text
        headers = {"Authorization": "Bearer " + login.json()["access_token"]}
        response = client.get("/api/user/sandbox", headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "not_created"
        assert response.json()["paused_at"] is None
        assert response.json()["idle_deadline_at"] is None
        assert not any("token" in key for key in response.json())
        assert response.json()["actions"] == {"start": {"enabled": True}, "browser": {"enabled": True}, "browser_viewer": {"enabled": True}}
        assert client.post("/api/user/sandbox/rebuild", headers=headers, json={"rebuild_token": "0" * 64}).status_code == 409
        assert client.get("/api/user/sandbox", headers=headers).json()["state"] == "not_created"
        assert client.post("/api/user/sandbox/rebuild", headers=headers).status_code == 422
        # 尚未对话的新用户没有投影目录。实际部署只允许 API/Worker 准备它。
        projection = get_user_skills_root_dir(uid)
        projection.rmdir()
        started = client.post("/api/user/sandbox/start", headers=headers)
        assert started.status_code == 200 and started.json()["state"] == "running" and projection.is_dir()
        assert "start" not in started.json()["actions"]
        assert client.put("/api/user/agent-env", headers=headers, json={"env": {"CHECK": "yes"}}).status_code == 200
        verified = client.post("/api/user/agent-env/verify", headers=headers)
        assert verified.status_code == 200 and projection.is_dir()
        token = client.get("/api/user/sandbox", headers=headers).json()["actions"]["rebuild"]["token"]
        rebuilt = client.post("/api/user/sandbox/rebuild", headers=headers, json={"rebuild_token": token})
        assert rebuilt.status_code == 200, rebuilt.text
        token = rebuilt.json()["actions"]["rebuild"]["token"]
        reference = ensure_environment(provider, uid)
        with ThreadPoolExecutor(1) as executor:
            future = executor.submit(
                execute_request,
                provider,
                uid,
                ["/bin/bash", "-lc", "sleep 2"],
                WORKSPACE_PATH,
                10,
            )
            deadline = time.monotonic() + 10
            while not provider.status(uid)["active_operations"] and time.monotonic() < deadline:
                time.sleep(0.05)
            busy = client.post("/api/user/sandbox/rebuild", headers=headers, json={"rebuild_token": token})
            assert busy.status_code == 409, busy.text
            active = client.get("/api/user/sandbox", headers=headers).json()
            assert active["busy"] and active["idle_deadline_at"] is None
            action = active["actions"]["rebuild"]
            assert not action["enabled"] and action["reason"] and "token" not in action
            assert ensure_environment(provider, uid).sandbox_id == reference.sandbox_id
            assert future.result(timeout=10)[1] == 0
        assert client.delete("/api/user/sandbox", headers=headers).status_code == 405


def test_http_sleep_timestamps_follow_confirmed_pause_and_original_resume(resources, monkeypatch):
    """Web 时间来自数据库确认，旧时间未知，状态查询不唤醒，恢复清除旧时间。"""
    uid, password, provider, backend = resources
    base = os.environ.get("TEST_BASE_URL", "http://127.0.0.1:5050")
    reference = ensure_environment(provider, uid)
    with httpx.Client(base_url=base, timeout=120, trust_env=False) as client:
        login = client.post("/api/auth/token", data={"username": uid, "password": password})
        assert login.status_code == 200
        headers = {"Authorization": "Bearer " + login.json()["access_token"]}

        def status():
            """只读取当前测试用户的真实 HTTP 状态。"""
            response = client.get("/api/user/sandbox", headers=headers)
            assert response.status_code == 200
            return response.json()

        running = status()
        assert running["state"] == "running" and running["paused_at"] is None
        active = datetime.fromisoformat(running["last_active_at"])
        deadline = datetime.fromisoformat(running["idle_deadline_at"])
        assert (deadline - active).total_seconds() == running["idle_timeout_seconds"]
        provider.adapter.pause(reference)
        with provider.repository.connect() as conn:
            conn.execute("UPDATE user_sandboxes SET last_active_at=now()-interval '10 minutes' WHERE uid=%s", (uid,))
            candidate = provider.repository.environment(conn, uid)
        # 两个维护阶段都只处理本测试资源，不接管其他用户的残留命令。
        monkeypatch.setattr(provider.repository, "idle_candidates", lambda _before: [candidate])
        provider.maintain_environments()
        unknown = status()
        assert unknown["state"] == "paused" and unknown["paused_at"] is None
        assert unknown["idle_deadline_at"] is None
        assert provider.adapter.state(reference).lower() == "paused"
        assert run(backend, "printf before-idle") == "before-idle"
        with provider.repository.connect() as conn:
            conn.execute(
                "UPDATE user_sandboxes SET last_active_at=now()-interval '10 minutes', error=%s WHERE uid=%s",
                ("上次休眠失败", uid),
            )
            candidate = provider.repository.environment(conn, uid)
        before_pause = status()
        assert before_pause["error"] == "上次休眠失败"
        before = datetime.fromisoformat(before_pause["server_time"])
        provider.maintain_environments()
        paused = status()
        after = datetime.fromisoformat(paused["server_time"])
        assert paused["state"] == "paused" and paused["idle_deadline_at"] is None
        assert paused["error"] is None
        assert before <= datetime.fromisoformat(paused["paused_at"]) <= after
        with provider.repository.connect() as conn:
            row = provider.repository.environment(conn, uid)
            assert row["paused_at"] == datetime.fromisoformat(paused["paused_at"])
            assert row["error"] is None
        assert status()["paused_at"] == paused["paused_at"]
        assert provider.adapter.state(reference).lower() == "paused"
        assert run(backend, "printf resumed-original") == "resumed-original"
        resumed = status()
        assert resumed["state"] == "running" and resumed["paused_at"] is None
        assert ensure_environment(provider, uid).sandbox_id == reference.sandbox_id
        assert resumed["generation"] == running["generation"]


def test_http_disk_usage_wakes_original_vm_and_matches_filesystem(resources):
    """手动查询读取真实文件系统，自动状态查询不恢复，命令句柄清理。"""
    uid, password, provider, backend = resources
    base = os.environ.get("TEST_BASE_URL", "http://127.0.0.1:5050")
    reference = ensure_environment(provider, uid)
    generation = provider.status(uid)["generation"]
    with httpx.Client(base_url=base, timeout=120, trust_env=False) as client:
        path = "/api/user/sandbox/disk-usage"
        assert client.post(path).status_code == 401
        login = client.post("/api/auth/token", data={"username": uid, "password": password})
        assert login.status_code == 200
        headers = {"Authorization": "Bearer " + login.json()["access_token"]}
        # df 使用文件系统原生统计，独立于产品的 Python statvfs 输出与解析。
        expected = run(backend, "df -B1 --output=used,avail /home/user | tail -n 1").split()
        provider.adapter.pause(reference)
        for _ in range(2):
            assert client.get("/api/user/sandbox", headers=headers).json()["state"] == "paused"
        assert provider.adapter.state(reference).lower() == "paused"
        response = client.post(path, headers=headers)
        assert response.status_code == 200
        usage = response.json()
        assert set(usage) == {"used_bytes", "available_bytes"}
        # 执行通道自身可能生成少量标记文件，允许最多 1 MiB 的文件系统波动。
        assert abs(usage["used_bytes"] - int(expected[0])) < 1048576
        assert abs(usage["available_bytes"] - int(expected[1])) < 1048576
        assert usage["used_bytes"] > 0 and usage["available_bytes"] > 0
        assert provider.status(uid)["state"] == "running"
        assert provider.status(uid)["active_operations"] == 0
        assert provider.status(uid)["generation"] == generation
        assert ensure_environment(provider, uid).sandbox_id == reference.sandbox_id


def test_http_env_verification_uses_new_values_preserves_existing_process_and_wakes_vm(resources):
    """回读进程和 HTTP 字节证明实时变量、休眠恢复与不匹配反馈。"""
    uid, password, provider, backend = resources
    base = os.environ.get("TEST_BASE_URL", "http://127.0.0.1:5050")
    with httpx.Client(base_url=base, timeout=120, trust_env=False) as client:
        path = "/api/user/agent-env"
        assert client.post(path + "/verify").status_code == 401
        login = client.post("/api/auth/token", data={"username": uid, "password": password})
        headers = {"Authorization": "Bearer " + login.json()["access_token"]}
        first, latest = "original-value", "new-value-with-secret"
        assert client.put(path, headers=headers, json={"env": {"LAB_ENV": first}}).status_code == 200
        with ThreadPoolExecutor(1) as executor:
            future = executor.submit(
                execute_request,
                provider,
                uid,
                [
                    "/bin/bash",
                    "-lc",
                    ": > before-env.tmp; touch env-writing-started; "
                    "while [ ! -f env-write-release ]; do sleep .1; done; "
                    'printf %s "$LAB_ENV" > before-env.tmp && mv before-env.tmp before-env.txt; '
                    'while [ ! -f env-release ]; do sleep .1; done; printf %s "$LAB_ENV" > after-env.txt',
                ],
                WORKSPACE_PATH,
                30,
            )
            workspace = user_workspace_dir(uid)
            try:
                deadline = time.monotonic() + 20
                while not (workspace / "env-writing-started").exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                assert (workspace / "env-writing-started").exists(), f"环境写入未开始: uid={uid}, state={provider.status(uid)}"
                assert not (workspace / "before-env.txt").exists(), "未写完的文件不能发布为就绪"
                (workspace / "env-write-release").touch()
                while not (workspace / "before-env.txt").exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                assert (workspace / "before-env.txt").exists(), f"环境文件未发布: uid={uid}, state={provider.status(uid)}"
                assert (workspace / "before-env.txt").read_text() == first
                saved = client.put(path, headers=headers, json={"env": {"LAB_ENV": latest}})
                assert saved.status_code == 200
                verified = client.post(path + "/verify", headers=headers)
                assert verified.status_code == 200, verified.text
                assert verified.json()["variables"] == [{"key": "LAB_ENV", "matches": True}]
                assert verified.json()["updated_at"] == saved.json()["updated_at"]
                assert first not in verified.text and latest not in verified.text
            finally:
                (workspace / "env-write-release").touch()
                (workspace / "env-release").touch()
            assert future.result(timeout=10)[1] == 0
            assert (workspace / "after-env.txt").read_text() == first
        assert run(backend, 'printf %s "$LAB_ENV"') == latest
        reference = ensure_environment(provider, uid)
        provider.adapter.pause(reference)
        assert provider.status(uid)["state"] == "paused"
        assert client.post(path + "/verify", headers=headers).json()["variables"][0]["matches"]
        assert provider.status(uid)["state"] == "running"
        assert ensure_environment(provider, uid).sandbox_id == reference.sandbox_id
        run(backend, "echo export LAB_ENV=overridden > ~/.bash_profile")
        mismatch = client.post(path + "/verify", headers=headers)
        assert mismatch.status_code == 200, mismatch.text
        assert mismatch.json()["variables"] == [{"key": "LAB_ENV", "matches": False}]
        assert latest not in mismatch.text and "overridden" not in mismatch.text
        run(backend, ": > ~/.bash_profile")
        assert client.put(path, headers=headers, json={"env": {}}).status_code == 200
        assert run(backend, 'test -z "${LAB_ENV+x}"') == ""
        assert not provider.status(uid)["active_operations"]


def test_http_env_verification_rejects_configuration_changed_during_probe(resources):
    """配置在真实 shell 验证期间更新时不能返回过时成功。"""
    uid, password, provider, backend = resources
    base = os.environ.get("TEST_BASE_URL", "http://127.0.0.1:5050")
    with httpx.Client(base_url=base, timeout=120, trust_env=False) as client:
        login = client.post("/api/auth/token", data={"username": uid, "password": password})
        headers = {"Authorization": "Bearer " + login.json()["access_token"]}
        path = "/api/user/agent-env"
        assert client.put(path, headers=headers, json={"env": {"LAB_ENV": "before"}}).status_code == 200
        profile = (
            "printf ready > ~/workspace/probe-started.tmp && mv ~/workspace/probe-started.tmp ~/workspace/probe-started.txt; "
            "while [ ! -f ~/workspace/probe-release ]; do sleep .1; done"
        )
        run(backend, f"printf %s {shlex.quote(profile)} > ~/.bash_profile")
        workspace = user_workspace_dir(uid)
        with ThreadPoolExecutor(1) as executor:
            future = executor.submit(client.post, path + "/verify", headers=headers)
            try:
                deadline = time.monotonic() + 15
                while not (workspace / "probe-started.txt").exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                assert (workspace / "probe-started.txt").exists(), f"环境探针未开始: uid={uid}, state={provider.status(uid)}"
                assert (workspace / "probe-started.txt").read_text() == "ready"
                assert client.put(path, headers=headers, json={"env": {"LAB_ENV": "after"}}).status_code == 200
            finally:
                (workspace / "probe-release").touch()
            response = future.result(timeout=10)
        assert response.status_code == 409, response.text
        assert "验证期间环境变量已修改" in response.text
        assert not provider.status(uid)["active_operations"]


def test_cancel_ignores_blocking_user_shell_startup(resources):
    """阻塞的用户 profile 不能阻断目标进程组取消。"""
    uid, _, provider, backend = resources
    reference = ensure_environment(provider, uid)
    cancelled = threading.Event()
    workspace = user_workspace_dir(uid)
    with ThreadPoolExecutor(1) as executor:
        future = executor.submit(
            execute_request,
            provider,
            uid,
            ["/bin/bash", "-lc", "while :; do printf x >> blocked-profile.txt; sleep .05; done"],
            WORKSPACE_PATH,
            30,
            cancelled,
        )
        deadline = time.monotonic() + 10
        while not (workspace / "blocked-profile.txt").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (workspace / "blocked-profile.txt").exists()
        code, _ = provider.adapter.run_guest_program(
            reference, user="user", command="/bin/sh", arguments=["-c", "echo 'sleep 60' > ~/.bash_profile"], timeout=5
        )
        assert code == 0
        cancelled.set()
        with pytest.raises(asyncio.CancelledError):
            future.result(timeout=10)
    before = (workspace / "blocked-profile.txt").read_bytes()
    time.sleep(0.3)
    assert (workspace / "blocked-profile.txt").read_bytes() == before
    assert not provider.status(uid)["active_operations"]
    code, output = provider.adapter.run_guest_program(
        reference, user="user", command="/bin/sh", arguments=["-c", "cat ~/.bash_profile && : > ~/.bash_profile"], timeout=5
    )
    assert (code, output) == (0, b"sleep 60\n")
    assert run(backend, "printf recovered") == "recovered"


def test_timeout_and_crashed_executor_cleanup_preserve_other_commands(resources):
    """真实子进程崩溃后从持久句柄清理，超时不留下普通子进程。"""
    import signal
    import subprocess
    import sys

    uid, _, provider, backend = resources
    ensure_environment(provider, uid)
    deadline_response = backend.execute("(while :; do printf t >> timeout.txt; sleep .1; done) & wait", timeout=1)
    assert deadline_response.exit_code != 0
    path = user_workspace_dir(uid) / "timeout.txt"
    before = path.read_bytes()
    time.sleep(0.3)
    assert path.read_bytes() == before
    code = (
        "from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider; "
        "from test.integration.sandbox.cube_requests import execute_request; execute_request(CubeSandboxProvider(),"
        f"{uid!r}, ['/bin/bash', '-lc', 'while :; do printf c >> crashed.txt; sleep .1; done'], "
        f"{WORKSPACE_PATH!r}, 120)"
    )
    process = subprocess.Popen([sys.executable, "-c", code])
    with provider.repository.connect() as conn:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            commands = _internal_operations(conn, uid)
            if commands and commands[0]["pgid"]:
                break
            time.sleep(0.05)
        assert len(commands) == 1 and commands[0]["pgid"]
        os.kill(process.pid, signal.SIGKILL)
        assert process.wait(timeout=5) == -signal.SIGKILL
    recover_request(provider, uid)
    with provider.repository.connect() as conn:
        assert not _internal_operations(conn, uid)
    path = user_workspace_dir(uid) / "crashed.txt"
    before = path.read_bytes()
    time.sleep(0.3)
    assert path.read_bytes() == before
    assert run(backend, "printf still-usable") == "still-usable"


def test_abandoned_lifecycle_can_be_rebuilt_and_stale_generation_handle_converges(resources):
    """用户可确认原故障代次重建，旧代次的确认和执行均不影响新 VM。"""
    uid, password, provider, backend = resources
    base = os.environ.get("TEST_BASE_URL", "http://127.0.0.1:5050")
    path = "/api/user/sandbox"
    workspace_file = f"{WORKSPACE_PATH}/rebuild-persisted.txt"
    home_file = "/home/user/replacement.txt"
    original = ensure_environment(provider, uid)
    assert WorkspaceFileBackend(uid=uid).write(workspace_file, "workspace-persisted").error is None
    with provider.repository.user_lock(uid) as conn:
        row = provider.repository.environment(conn, uid)
        generation = row["generation"]
        row["state"] = "creating"
        provider.repository.save_environment(conn, row)

    with httpx.Client(base_url=base, timeout=120, trust_env=False) as client:
        login = client.post("/api/auth/token", data={"username": uid, "password": password})
        assert login.status_code == 200
        headers = {"Authorization": "Bearer " + login.json()["access_token"]}
        response = client.get(path, headers=headers)
        assert response.status_code == 200
        failed = response.json()
        assert failed["state"] == "failed" and failed["actions"]["rebuild"]["enabled"] and not failed["busy"]
        assert failed["generation"] == generation

        wrong_generation = client.post(f"{path}/rebuild", headers=headers, json={"rebuild_token": "0" * 64})
        assert wrong_generation.status_code == 409
        assert wrong_generation.json()["detail"]["code"] == "sandbox_changed"
        rebuilt = client.post(f"{path}/rebuild", headers=headers, json={"rebuild_token": failed["actions"]["rebuild"]["token"]})
        assert rebuilt.status_code == 200, rebuilt.text
        assert rebuilt.json()["generation"] == generation + 1
        assert rebuilt.json()["state"] == "running"
        replacement = ensure_environment(provider, uid)
        assert replacement.sandbox_id != original.sandbox_id
        run(backend, f"printf replacement-persisted > {home_file}")
        provider.adapter.pause(replacement)

        for rejected_token in (failed["actions"]["rebuild"]["token"], "0" * 64):
            rejected = client.post(f"{path}/rebuild", headers=headers, json={"rebuild_token": rejected_token})
            assert rejected.status_code == 409
            assert rejected.json()["detail"]["code"] == "sandbox_changed"

    provider.pause_checks = (lambda _: True,)
    with pytest.raises(StateConflictError) as stale:
        provider.restore_external_session(uid, expected=(generation, original.sandbox_id), owner=None, online=False)
    assert stale.value.code == "sandbox_changed"
    assert provider.adapter.state(replacement).lower() == "paused"

    with pytest.raises(StateConflictError) as asleep:
        provider.run_guest_program(
            uid, (generation + 1, replacement.sandbox_id), user="user", command="/usr/bin/true", arguments=[], timeout=5
        )
    assert asleep.value.code == "sandbox_changed"
    assert provider.adapter.state(replacement).lower() == "paused"

    command_id = uuid.uuid4().hex
    with provider.repository.connect() as conn:
        row = provider.repository.environment(conn, uid)
        assert (row["generation"], row["sandbox_id"]) == (generation + 1, replacement.sandbox_id)
        conn.execute(
            "INSERT INTO sandbox_executions(id,uid,kind,status,started_at,observed_at,"
            "timeout_seconds,executor_id,process_ref,cleanup_pending)"
            " VALUES (%s,%s,'request','unknown',now(),now(),10,'old',%s,true)",
            (command_id, uid, Json({"backend": "cube", "generation": generation, "cube_id": original.sandbox_id, "ref": command_id})),
        )
    recover_request(provider, uid)
    with provider.repository.connect() as conn:
        assert not _internal_operations(conn, uid)
    assert provider.adapter.state(replacement).lower() == "paused"
    expected = generation + 1, replacement.sandbox_id
    assert provider.restore_external_session(uid, expected=expected, owner=None, online=False)
    code, output = provider.run_guest_program(
        uid,
        expected,
        user="user",
        command="/usr/bin/python3",
        arguments=["-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.readline()); sys.exit(3)"],
        timeout=5,
        stdin_data=b"private-input-example\n",
    )
    assert (code, output) == (3, b"private-input-example\n")
    assert run(backend, f"cat {workspace_file}") == "workspace-persisted"
    assert run(backend, f"cat {home_file}") == "replacement-persisted"


def test_guest_program_receives_stdin_eof(resources):
    """在同一真实 VM 核对流末尾、完整数据和提前退出的退出码。"""
    uid, _, provider, _ = resources
    expected = provider.start_environment(uid)
    multi_chunk_input = bytes(range(256)) * 520
    for stdin_data in (None, b"", b"binary\0input", multi_chunk_input):
        code, output = provider.run_guest_program(
            uid,
            expected,
            user="user",
            command="/usr/bin/python3",
            arguments=["-I", "-c", "import hashlib,sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest()); sys.exit(3)"],
            timeout=5,
            stdin_data=stdin_data,
        )
        assert (code, output) == (3, hashlib.sha256(stdin_data or b"").hexdigest().encode() + b"\n")

    code, output = provider.run_guest_program(
        uid,
        expected,
        user="user",
        command="/usr/bin/python3",
        arguments=["-I", "-c", "import sys; print(sys.stdin.buffer.read(3).hex()); sys.exit(24)"],
        timeout=5,
        stdin_data=multi_chunk_input,
    )
    assert (code, output) == (24, b"000102\n")

    fixed_length_reader = f"import hashlib,sys; print(hashlib.sha256(sys.stdin.buffer.read({len(multi_chunk_input)})).hexdigest())"
    code, output = provider.run_guest_program(
        uid,
        expected,
        user="user",
        command="/usr/bin/python3",
        arguments=["-I", "-c", fixed_length_reader],
        timeout=5,
        stdin_data=multi_chunk_input,
    )
    assert (code, output) == (0, hashlib.sha256(multi_chunk_input).hexdigest().encode() + b"\n")


def test_vm_cannot_read_other_user_or_control_credentials(resources):
    """跨用户宿主目录、envd 控制凭据和私网管理端点均不可达。"""
    uid, _, provider, backend = resources
    other_uid = "cube-isolation-" + uuid.uuid4().hex
    ensure_user_workspace(other_uid)
    secret_path = user_workspace_dir(other_uid) / "secret.txt"
    secret_path.write_bytes(b"another-user-secret")
    try:
        reference = ensure_environment(provider, uid)
        roots = (os.environ["CUBE_NODE_USER_DATA_DIR"], os.environ["CUBE_NODE_SKILL_PROJECTION_DIR"])
        for path in (
            str(secret_path),
            f"{roots[0]}/shared/{workspace_uid_dirname(other_uid)}/workspace/secret.txt",
            "/var/log/envd.log",
            "/proc/1/environ",
        ):
            assert backend.execute(f"cat {shlex.quote(path)} >/dev/null").exit_code != 0, path
        output = run(backend, "env")
        assert reference.envd_token not in output
        if reference.traffic_token:
            assert reference.traffic_token not in output
        assert "POSTGRES_URL=" not in output and "CUBE_API_KEY=" not in output
        assert backend.execute("curl --noproxy '*' --max-time 2 -fsS http://172.17.0.1:13001/health", timeout=5).exit_code != 0
        assert secret_path.read_bytes() == b"another-user-secret"
    finally:
        import shutil

        shutil.rmtree(secret_path.parent.parent)


def test_disconnected_control_keeps_cleanup_and_never_recreates_environment(resources):
    """控制面失败不能假装停止；恢复后核对原实例清理且继续可用。"""
    uid, _, provider, backend = resources
    reference = ensure_environment(provider, uid)
    cancelled = threading.Event()
    api_url = provider.adapter.config.api_url
    with ThreadPoolExecutor(1) as executor:
        future = executor.submit(
            execute_request,
            provider,
            uid,
            ["/bin/bash", "-lc", "while :; do printf x >> pending.txt; printf .; sleep .1; done"],
            WORKSPACE_PATH,
            120,  # 长于接管等待时间，避免把命令自身超时误判为 Runner 主动停止。
            cancelled,
        )
        try:
            deadline = time.monotonic() + 15
            with provider.repository.connect() as conn:
                while time.monotonic() < deadline:
                    commands = _internal_operations(conn, uid)
                    if commands and commands[0]["pgid"]:
                        break
                    time.sleep(0.05)
            assert commands and commands[0]["pgid"]
            provider.adapter.config.api_url = "http://127.0.0.1:1"
            cancelled.set()
            with pytest.raises(asyncio.CancelledError):
                future.result(timeout=10)
            with provider.repository.connect() as conn:
                row = provider.repository.environment(conn, uid)
                assert row["sandbox_id"] == reference.sandbox_id
                assert _internal_operations(conn, uid)[0]["cleanup_pending"]
                assert provider.repository.active_operation_count(conn, uid) == 1
            with pytest.raises(UpstreamError):
                provider.status(uid)
            with pytest.raises(StateConflictError):
                provider.rebuild(uid, rebuild_token="0" * 64)
        finally:
            provider.adapter.config.api_url = api_url
            cancelled.set()
    recover_request(provider, uid)
    with provider.repository.connect() as conn:
        assert not _internal_operations(conn, uid)
    path = user_workspace_dir(uid) / "pending.txt"
    before = path.read_bytes()
    time.sleep(0.3)
    assert path.read_bytes() == before
    assert ensure_environment(provider, uid).sandbox_id == reference.sandbox_id
    assert run(backend, "printf original-restored") == "original-restored"


def test_environment_clearing_children_are_stopped_and_vm_files_use_kernel_permissions(resources):
    """清空环境不脱离普通进程组；远端文件读写不能绕过 Linux 权限。"""
    uid, _, provider, backend = resources
    run(backend, "env -i /bin/bash -c 'while :; do printf x >> cleared.txt; sleep .05; done' >/dev/null 2>&1 & sleep .2")
    path = user_workspace_dir(uid) / "cleared.txt"
    before = path.read_bytes()
    time.sleep(0.3)
    assert path.read_bytes() == before
    assert backend.execute("cat /var/log/envd.log >/dev/null").exit_code != 0
    assert backend.execute("printf forbidden > /etc/cube-protected.txt").exit_code != 0
    data = b"file-byte-content\n" * 65536
    files = WorkspaceFileBackend(uid=uid)
    target = f"{WORKSPACE_PATH}/large.bin"
    assert files.upload_files([(target, data)])[0].error is None
    assert run(backend, f"sha256sum {target}").split()[0] == hashlib.sha256(data).hexdigest()
    run(backend, f"cp {target} ~/large.bin")
    assert files.write("/home/user/large.bin", "must-not-overwrite").error
    assert run(backend, "sha256sum ~/large.bin").split()[0] == hashlib.sha256(data).hexdigest()
    assert files.download_files([target])[0].content == data
    assert not provider.status(uid)["active_operations"]


def test_confirmed_end_removes_marker_but_uncertain_launch_stays_cancelled(resources, monkeypatch):
    """持久环境不积累普通终态标记，断连晚启动仍被 tombstone 拦截。"""
    uid, _, provider, backend = resources
    execution = run(backend, 'printf %s "$YUXI_EXECUTION_ID"')
    assert len(execution) == 32
    assert run(backend, "test ! -e /tmp/.yuxi-command-" + execution) == ""
    reference = ensure_environment(provider, uid)
    pending = []
    original_stream = provider.adapter.stream_guest_program

    def disconnected_start(environment, **kwargs):
        """模拟请求已发出但未收到启动或终态响应。"""
        if kwargs["arguments"][4] != "run-session":
            return original_stream(environment, **kwargs)
        kwargs.pop("before_start")()
        pending.append(kwargs)
        raise ConnectionError("启动响应断连，远端仍可能迟到执行")

    with monkeypatch.context() as patch:
        patch.setattr(provider.adapter, "stream_guest_program", disconnected_start)
        with pytest.raises(ConnectionError, match="启动响应断连"):
            execute_request(
                provider,
                uid,
                ["/bin/bash", "-lc", "printf forbidden > late-start.txt"],
                WORKSPACE_PATH,
                5,
            )
    events = list(original_stream(reference, **pending[0]))
    assert next(event["end"]["exitCode"] for event in events if "end" in event) == 0
    ref = pending[0]["arguments"][3]
    assert provider._probe(reference, ref, "purge", None).status == "unknown"
    assert not (user_workspace_dir(uid) / "late-start.txt").exists()


@pytest.mark.asyncio
@pytest.mark.usefixtures("service_postgres")
async def test_workspace_usage_follows_real_cube_lifecycle(resources, tmp_path, monkeypatch):
    """空闲且无人读取的 Cube 用户经过最后一次成功计量后退出巡检。"""

    from yuxi.modules.workspace import usage_changes
    from yuxi.modules.workspace.services import quota

    uid, _, provider, backend = resources
    # 标记索引独立于其他用户，真实目录与 Cube 挂载仍用测试部署的数据卷。
    monkeypatch.setattr(usage_changes, "get_user_data_dir", lambda: tmp_path)

    def snapshot():
        """从独立连接回读已经提交的成功测量。"""
        with provider.repository.connect() as conn:
            return conn.execute("SELECT used_bytes, measured_at, last_attempt_at FROM workspace_usage WHERE uid=%s", (uid,)).fetchone()

    assert usage_changes.pending_workspace_changes() == []
    reference = await asyncio.to_thread(ensure_environment, provider, uid)
    await quota.scan_workspace_usage()
    first = snapshot()
    assert first["measured_at"] is not None
    assert [change.uid for change in usage_changes.pending_workspace_changes()] == [uid]

    await asyncio.to_thread(run, backend, "dd if=/dev/zero of=quota-proof.bin bs=64K count=1 status=none")
    assert (user_workspace_dir(uid) / "quota-proof.bin").stat().st_size == 65536
    await quota.scan_workspace_usage()
    active = snapshot()
    assert active["measured_at"] > first["measured_at"] and active["used_bytes"] > first["used_bytes"]
    assert [change.uid for change in usage_changes.pending_workspace_changes()] == [uid]

    with provider.repository.connect() as conn:
        conn.execute("UPDATE user_sandboxes SET last_active_at=now()-interval '10 minutes' WHERE uid=%s", (uid,))
        candidate = provider.repository.environment(conn, uid)
    monkeypatch.setattr(provider.repository, "idle_candidates", lambda _before: [candidate])
    await asyncio.to_thread(provider.maintain_environments)
    assert provider.adapter.state(reference).lower() == "paused"

    async def unavailable(_uid):
        """模拟宿主读目录失败，验证真实数据库不会丢失上一观测。"""
        raise OSError("故障注入：工作区不可读")

    with monkeypatch.context() as failed_scan:
        failed_scan.setattr(quota, "measure_allocated_bytes", unavailable)
        await quota.scan_workspace_usage()
    failed = snapshot()
    assert failed["used_bytes"] == active["used_bytes"] and failed["measured_at"] == active["measured_at"]
    assert failed["last_attempt_at"] > active["last_attempt_at"]
    assert [change.uid for change in usage_changes.pending_workspace_changes()] == [uid]

    await quota.scan_workspace_usage()
    final = snapshot()
    assert final["measured_at"] > active["measured_at"] and final["used_bytes"] == active["used_bytes"]
    assert usage_changes.pending_workspace_changes() == []
    await quota.scan_workspace_usage()
    assert snapshot() == final

    resumed = await asyncio.to_thread(ensure_environment, provider, uid)
    assert resumed.sandbox_id == reference.sandbox_id
    assert provider.adapter.state(resumed).lower() == "running"
    assert [change.uid for change in usage_changes.pending_workspace_changes()] == [uid]
