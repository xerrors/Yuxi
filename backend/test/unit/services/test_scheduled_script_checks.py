"""计划检查的纯文本结果。"""

from yuxi.modules.schedules.script_checks import parse_check_output


def test_script_check_preserves_plain_text_output():
    """去掉首尾空白，保留正文中的空白和换行。"""
    output = "  示例结果\n  原始正文\0\n"

    assert parse_check_output(output) == {"content": "示例结果\n  原始正文\ufffd"}


def test_script_check_skips_blank_output():
    """stdout 只有空白时没有可触发的正文。"""
    assert parse_check_output(" \r\n\t") == {"content": ""}


def test_script_check_rejects_oversized_text():
    """正文限制仍低于沙盒传输的字节上限。"""
    assert parse_check_output("a" * 16_001) == {"error": "检查脚本正文超出大小限制"}


def test_script_check_rejects_legacy_output_marker():
    """旧版结构化标记不能重新成为专用适配入口。"""
    assert parse_check_output("YUXI_CHECK_RESULT_V1\n{\"content\": \"ok\"}") == {
        "error": "检查脚本使用了旧输出协议，请改为输出纯文本"
    }
