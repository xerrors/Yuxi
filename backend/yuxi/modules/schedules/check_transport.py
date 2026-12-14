"""计划检查的来宾参数及 Runner 内部 HTTP 协议。"""

SCRIPT_MAX_BYTES = 32_768
SCRIPT_OUTPUT_BYTES = 24_576
SCHEDULE_CHECK_ROUTE = "/v1/schedule-checks/{job_id}"

# 检查只读 stdout，脚本在固定环境中启动。
_SCRIPT_LAUNCHER = """import os, sys
script, scheduled_for = sys.argv[1:]
os.dup2(os.open(os.devnull, os.O_WRONLY), 2)
os.execve('/bin/bash', ['/bin/bash', '--noprofile', '--norc', '-c', script], {
    'PATH': '/usr/local/bin:/usr/bin:/bin',
    'HOME': '/home/user',
    'LANG': 'C.UTF-8',
    'YUXI_CHECK_SCHEDULED_FOR': scheduled_for,
})
"""


def schedule_check_argv(*, script: str, scheduled_for: str) -> list[str]:
    """构造两种沙盒使用的固定命令，保留脚本和输入参数边界。"""
    return ["/usr/bin/python3", "-I", "-c", _SCRIPT_LAUNCHER, script, scheduled_for]
