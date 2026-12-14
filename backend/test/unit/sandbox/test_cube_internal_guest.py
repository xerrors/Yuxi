"""验证 Cube 来宾正常结束和取消时的会话回收。"""

import os
import select
import shutil
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

import pytest

from yuxi.modules.sandbox.managed_process import guest_probe_command, guest_run_command

pytestmark = pytest.mark.skipif(sys.platform != "linux" or not hasattr(os, "pidfd_open"), reason="需要 Linux 来宾进程接口")


@pytest.mark.parametrize("mode", ["exit", "cancel", "cancel_before_start_frame"])
def test_internal_guest_reaps_group_in_the_same_session(tmp_path, mode):
    """同会话子组清空环境后仍应回收，其他会话保持运行。"""
    execution_id = uuid4().hex
    directory = Path(f"/tmp/.yuxi-command-{execution_id}")
    ready = tmp_path / "ready"
    done = tmp_path / "done"
    child_source = """
import subprocess, sys, time
from pathlib import Path

ready, done = map(Path, sys.argv[1:])
worker = '''
import os, sys, time
from pathlib import Path

Path("/proc/self/comm").write_bytes(b"worker-" + bytes([255]))
Path(sys.argv[1]).write_text(str(os.getpid()))
time.sleep(10)
'''
subprocess.Popen([sys.executable, "-c", worker, ready], env={}, process_group=0)
while not done.exists():
    time.sleep(0.01)
"""
    python = [sys.executable, "-c"]
    launch_env = {**os.environ, "YUXI_EXECUTION_ID": execution_id}
    unrelated = subprocess.Popen([*python, "import time; time.sleep(10)"], env=launch_env, start_new_session=True)
    command = guest_run_command(execution_id, argv=[*python, child_source, str(ready), str(done)], timeout=10, new_posix_session=True)
    command[0] = sys.executable
    wrapper = subprocess.Popen(command, env=launch_env)
    child_fd = None
    try:
        deadline = time.monotonic() + 5
        while (not ready.exists() or not ready.stat().st_size) and time.monotonic() < deadline:
            time.sleep(0.01)
        child = int(ready.read_text())
        child_fd = os.pidfd_open(child)
        assert os.getsid(child) == wrapper.pid
        assert os.getpgid(child) == child != wrapper.pid

        if mode == "exit":
            done.touch()
            assert wrapper.wait(timeout=5) == 0
        else:
            probe = guest_probe_command(execution_id, "force", wrapper.pid if mode == "cancel" else None)
            subprocess.run([sys.executable, *probe[1:]], timeout=5, check=True)
            wrapper.wait(timeout=5)
        subprocess.run([sys.executable, *guest_probe_command(execution_id, "purge", wrapper.pid)[1:]], timeout=5, check=True)
        assert not directory.exists()

        assert select.select([child_fd], [], [], 0.5)[0] == [child_fd]
        assert unrelated.poll() is None
    finally:
        done.touch()
        if child_fd is not None:
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(child_fd, signal.SIGKILL)
            os.close(child_fd)
        for process in (unrelated, wrapper):
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
        shutil.rmtree(directory, ignore_errors=True)
