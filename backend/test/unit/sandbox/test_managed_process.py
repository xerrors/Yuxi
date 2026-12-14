"""验证来宾进程组的退出回执与异常恢复。"""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

from yuxi.modules.sandbox.managed_process import (
    GUEST_COMMAND,
    GUEST_ENV_PREFIX,
    CommandIdentity,
    CommandRequest,
    Operation,
    ProcessProbeResult,
    confirm_command_exit,
    guest_probe_command,
    guest_run_command,
    parse_command_probe,
)
from yuxi.modules.sandbox.provider import ProcessSpec

# 本机虚拟环境可能由缺少 pidfd 的解释器构建，来宾使用系统 Python。
GUEST_PYTHON = sys.executable if hasattr(os, "pidfd_open") else "/usr/bin/python3"


def test_session_and_request_share_launch_contract():
    """对话工作目录映射一次，同步操作保留原始参数、专用限额和环境变量。"""
    envs = {"NOTE": "sensitive-env"}
    command = CommandRequest(CommandIdentity("c" * 32, "user", "thread"), "projects/demo", 9, "echo sensitive-command", envs)
    process = ProcessSpec.from_request(command, command_output_budget=789)
    assert (process.cwd, process.mount) == ("/home/user/workspace/projects/demo", "projects/demo")
    assert process.argv == ["/bin/bash", "-lc", command.command]
    assert (process.timeout, process.output_budget, process.envs) == (9, 789, envs)

    argv = ["/bin/echo", "sensitive-command with spaces"]
    request = Operation(CommandIdentity("d" * 32, "user", None, kind="request"), argv, "/tmp", 5, 123, envs)
    probe = ProcessSpec.from_request(request, command_output_budget=789)
    assert (probe.cwd, probe.mount, probe.argv) == ("/tmp", None, argv)
    assert (probe.timeout, probe.output_budget, probe.envs) == (5, 123, envs)
    assert "sensitive-" not in repr((process, probe))


def test_guest_start_can_only_be_claimed_once(tmp_path):
    """相同来宾引用仅执行一次，重放也不覆盖原退出回执。"""
    ref = uuid4().hex
    directory = Path(f"/tmp/.yuxi-command-{ref}")
    program = [GUEST_PYTHON, "-I", "-c", GUEST_COMMAND, ref]
    argument = "x 'quoted' $(echo changed)\nsecond line"
    writer = "import pathlib, sys; pathlib.Path('runs').open('a').write(sys.argv[1]); sys.exit(124)"
    run = [*program, "run", "5", GUEST_PYTHON, "-c", writer, argument]
    try:
        assert subprocess.run(run, cwd=tmp_path, timeout=5).returncode == 124
        duplicate = subprocess.run(run, cwd=tmp_path, capture_output=True, timeout=5)
        assert duplicate.returncode != 0
        assert (tmp_path / "runs").read_text() == argument
        result = subprocess.check_output([*program, "inspect"], timeout=5)
        assert parse_command_probe(result) == ProcessProbeResult("exited", 124)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def test_guest_creates_state_only_for_launch_or_stop(tmp_path):
    """查询和清理不创建目录，启动未确认时保留拦截迟到启动的标记。"""
    ref = uuid4().hex
    directory = Path(f"/tmp/.yuxi-command-{ref}")
    program = [GUEST_PYTHON, "-I", "-c", GUEST_COMMAND, ref]
    marker = tmp_path / "started"
    try:
        for mode in ("inspect", "purge"):
            subprocess.check_output([*program, mode], timeout=5)
            assert not directory.exists()

        subprocess.check_output([*program, "cancelled"], timeout=5)
        subprocess.check_output([*program, "purge"], timeout=5)
        assert (directory / "stop").is_file()

        subprocess.run([*program, "run", "5", "/usr/bin/touch", "started"], cwd=tmp_path, timeout=5, check=True)
        assert not marker.exists()
        result = subprocess.check_output([*program, "purge"], timeout=5)
        assert parse_command_probe(result) == ProcessProbeResult("cancelled")
        assert not directory.exists()
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def test_force_recovers_live_child_after_supervisor_is_killed(tmp_path):
    """单独杀掉 supervisor，恢复必须停止仍在原组的真实子进程。"""
    ref = uuid4().hex
    leader_path = Path(f"/tmp/.yuxi-command-{ref}")
    ready = tmp_path / "child-pid"
    command = 'printf "%s\n" "$$" > "$CHILD_PID_PATH"; exec sleep 10'
    program = guest_run_command(ref, argv=["/bin/bash", "-lc", command], timeout=20)
    program[0] = GUEST_PYTHON
    env = {**os.environ, f"{GUEST_ENV_PREFIX}CHILD_PID_PATH": str(ready)}
    with subprocess.Popen(program, env=env) as supervisor:
        try:
            deadline = time.monotonic() + 5
            while (not ready.exists() or not ready.stat().st_size) and time.monotonic() < deadline:
                time.sleep(0.02)
            pid = int(ready.read_text())
            assert os.getpgid(pid) == supervisor.pid
            supervisor.kill()
            assert supervisor.wait(timeout=5) == -signal.SIGKILL

            probe = guest_probe_command(ref, "unknown", supervisor.pid)
            probe[0] = GUEST_PYTHON
            assert parse_command_probe(subprocess.check_output(probe, timeout=5)) == ProcessProbeResult("running")
            with Path(f"/proc/{pid}/stat").open() as stat_file:
                assert stat_file.read().rsplit(")", 1)[1].split()[0] not in {"X", "Z"}
                probe[-2] = "force"
                assert parse_command_probe(subprocess.check_output(probe, timeout=5)) == ProcessProbeResult("unknown")
                try:
                    stat_file.seek(0)
                    state = stat_file.read().rsplit(")", 1)[1].split()[0]
                except ProcessLookupError:
                    state = "X"
                assert state in {"X", "Z"}
        finally:
            if supervisor.poll() is None:
                supervisor.kill()
            shutil.rmtree(leader_path, ignore_errors=True)


def test_force_leaves_reused_group_untouched():
    """持久句柄中的组号被占用时，原组的清理由内核开始时间确认。"""
    ref = uuid4().hex
    directory = Path(f"/tmp/.yuxi-command-{ref}")
    directory.mkdir(mode=0o700)
    with subprocess.Popen(["sleep", "15"], start_new_session=True) as other:
        try:
            birth = Path(f"/proc/{other.pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
            (directory / "leader").write_text(json.dumps([other.pid, str(int(birth) - 1)]))
            (directory / "stop").write_text(json.dumps(["unknown", time.monotonic()]))
            output = subprocess.check_output([GUEST_PYTHON, "-I", "-c", GUEST_COMMAND, ref, "force", str(other.pid)], timeout=5)
            assert json.loads(output) == ["unknown", None]
            assert other.poll() is None
        finally:
            other.terminate()
            shutil.rmtree(directory)


def test_force_stops_live_supervisor_without_prior_stop():
    """软停止未送达时，强制停止依然能识别并终止原 supervisor。"""
    ref = uuid4().hex
    directory = Path(f"/tmp/.yuxi-command-{ref}")
    program = [GUEST_PYTHON, "-I", "-c", GUEST_COMMAND, ref]
    with subprocess.Popen([*program, "run", "15", "/usr/bin/sleep", "10"]) as supervisor:
        try:
            deadline = time.monotonic() + 5
            while not (directory / "leader").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert (directory / "leader").exists()
            assert not (directory / "stop").exists()
            supervisor.send_signal(signal.SIGSTOP)

            subprocess.check_output([*program, "force", str(supervisor.pid)], timeout=5)

            assert supervisor.wait(timeout=5) == -signal.SIGKILL
            result = subprocess.check_output([*program, "inspect", str(supervisor.pid)], timeout=5)
            assert json.loads(result) == ["unknown", None]
        finally:
            if supervisor.poll() is None:
                supervisor.kill()
            shutil.rmtree(directory, ignore_errors=True)


def test_guest_exit_receipt_requires_agreement_with_available_stream_exit():
    """可信执行流显示 supervisor 被杀时，来宾回执不能宣称命令成功。"""
    receipt = ProcessProbeResult("exited", 0)

    assert confirm_command_exit(receipt, 0) == receipt
    assert confirm_command_exit(receipt, 137) == ProcessProbeResult("unknown")
