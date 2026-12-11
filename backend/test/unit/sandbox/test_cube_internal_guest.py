"""验证 Cube 来宾正常结束和取消时的会话回收。"""

import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

import pytest

from yuxi.modules.sandbox.cube import internal_guest

pytestmark = pytest.mark.skipif(sys.platform != "linux" or not hasattr(os, "pidfd_open"), reason="需要 Linux 来宾进程接口")


@pytest.mark.parametrize("mode", ["exit", "cancel", "cancel_before_start_frame"])
def test_internal_guest_reaps_group_in_the_same_session(tmp_path, mode):
    """同会话子组清空环境后仍应回收，其他会话保持运行。"""
    source = Path(internal_guest.__file__).read_text()
    execution_id = uuid4().hex
    tombstone = Path(f"/tmp/.yuxi-cancel-{execution_id}")
    ready = tmp_path / "ready"
    done = tmp_path / "done"
    child_source = """
import subprocess, sys, time
from pathlib import Path

ready, done = map(Path, sys.argv[1:])
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(10)"], env={}, process_group=0
)
ready.write_text(str(child.pid))
while not done.exists():
    time.sleep(0.01)
"""
    python = [sys.executable, "-c"]
    launch_env = {**os.environ, "YUXI_EXECUTION_ID": execution_id}
    unrelated = subprocess.Popen([*python, "import time; time.sleep(10)"], env=launch_env, start_new_session=True)
    wrapper = subprocess.Popen(
        [*python, source, "wrap", *python, child_source, str(ready), str(done)],
        env=launch_env,
    )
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
            env = {
                **os.environ,
                "YUXI_EXECUTION": execution_id,
                "YUXI_PGID": str(wrapper.pid) if mode == "cancel" else "",
                "YUXI_TERMINAL": "0",
            }
            subprocess.run([*python, source, "cancel"], env=env, timeout=5, check=True)
            assert wrapper.wait(timeout=5) != 0
            assert not tombstone.exists()

        stat = Path(f"/proc/{child}/stat")
        with suppress(FileNotFoundError):
            assert stat.read_text().rsplit(")", 1)[1].split()[0] in {"Z", "X"}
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
        tombstone.unlink(missing_ok=True)
