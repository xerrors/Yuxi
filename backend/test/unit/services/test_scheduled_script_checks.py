"""计划检查的通用脚本输出协议。"""

import pytest

from yuxi.modules.schedules.script_checks import parse_check_output


@pytest.mark.parametrize("output", ["YUXI_CHECK_RESULT_V1", "YUXI_CHECK_RESULT_V1\n{}", 'YUXI_CHECK_RESULT_V1\n{"cursor":NaN}'])
def test_invalid_structured_result_is_a_failed_check(output):
    """协议损坏时不把控制信息当作命中，也不推进游标。"""
    assert parse_check_output(output) == {"error": "检查脚本返回了无效的事件或游标"}
