"""以 GitHub 协议回放核对交付脚本的基线、游标和外部身份。"""

import json
import sys
from pathlib import Path

import pytest

from yuxi.modules.agents.services.scheduled_script_checks import parse_check_output

SCRIPT = Path(__file__).resolve().parents[3] / "yuxi/modules/extensions/plugins/schedules/skills/scheduled-tasks/github-check.sh"
STAMP = "2030-06-01T12:00:00Z"


@pytest.fixture
def script_namespace():
    """加载实际随 Skill 交付的脚本内容，通过协议边界回放。"""
    code = SCRIPT.read_text().split("<<'PYTHON'\n", 1)[1].rsplit("\nPYTHON\n", 1)[0]
    namespace = {"__name__": __name__}
    exec(compile(code, str(SCRIPT), "exec"), namespace)
    return namespace


def test_github_script_emits_each_match_once_in_order(monkeypatch, capsys, script_namespace):
    """同一秒内多个 Issue 分轮交付，消费后从新游标继续。"""
    scope = script_namespace
    entries = [{"created_at": STAMP, "number": 1, "title": "known"}]

    def fetch(feed, params, repository):
        """回放按创建时间降序排列的 Issue/PR 页面。"""
        assert (feed, repository) == ("issues", "owner/repo")
        return scope["Page"](entries, False)

    monkeypatch.setitem(scope, "fetch_github_page", fetch)
    monkeypatch.setattr(sys, "argv", ["github-check.sh", "owner/repo", "issue_created", "", ""])
    monkeypatch.setenv("YUXI_CHECK_SCHEDULED_FOR", STAMP)
    monkeypatch.setenv("YUXI_CHECK_CURSOR", "null")

    def check(cursor):
        """将上次保存的游标交回脚本，观察真实输出。"""
        monkeypatch.setenv("YUXI_CHECK_CURSOR", json.dumps(cursor))
        scope["main"]()
        return parse_check_output(capsys.readouterr().out)

    initial = check(None)
    assert "content" not in initial
    assert initial["cursor"]["position"] == [STAMP, 1]
    entries[:0] = [
        {"created_at": STAMP, "number": 4, "title": "new PR", "pull_request": {}},
        {"created_at": STAMP, "number": 3, "title": "second"},
        {"created_at": STAMP, "number": 2, "title": "first"},
    ]
    first = check(initial["cursor"])
    assert first["event_id"] == "github:owner/repo:created:2"
    assert first["cursor"]["position"] == [STAMP, 2]
    second = check(first["cursor"])
    assert second["event_id"] == "github:owner/repo:created:3"
    assert second["cursor"]["position"] == [STAMP, 4]
    exhausted = check(second["cursor"])
    assert "content" not in exhausted and exhausted["cursor"] == second["cursor"]


@pytest.mark.parametrize("output", ["YUXI_CHECK_RESULT_V1", "YUXI_CHECK_RESULT_V1\n{}", 'YUXI_CHECK_RESULT_V1\n{"cursor":NaN}'])
def test_invalid_structured_result_is_a_failed_check(output):
    """协议损坏时不把控制信息当作命中，也不推进游标。"""
    assert parse_check_output(output) == {"error": "检查脚本返回了无效的事件或游标"}


def test_github_script_emits_merge_once(monkeypatch, capsys, script_namespace):
    """GitHub 在合并时同时记录的关闭不形成第二次计划触发。"""
    scope = script_namespace
    pages = {
        "issues/7/events": [
            {"created_at": STAMP, "id": 23, "event": "closed"},
            {"created_at": STAMP, "id": 22, "event": "merged"},
        ],
        "pulls/7": {"merged_at": STAMP, "closed_at": STAMP},
    }

    def fetch(feed, params, repository):
        """以真实响应字段回放同秒关闭和合并。"""
        return scope["Page"](pages[feed], False)

    monkeypatch.setitem(scope, "fetch_github_page", fetch)
    monkeypatch.setattr(sys, "argv", ["github-check.sh", "owner/repo", "pull_state", "7", "closed,merged"])
    monkeypatch.setenv("YUXI_CHECK_SCHEDULED_FOR", STAMP)
    monkeypatch.setenv(
        "YUXI_CHECK_CURSOR",
        json.dumps(
            {
                "scope": ["owner/repo", "pull_state", "7", ["closed", "merged"]],
                "position": ["2030-06-01T11:59:00Z", 0],
            }
        ),
    )
    scope["main"]()
    merged = parse_check_output(capsys.readouterr().out)
    assert merged["event_id"] == "github:owner/repo:state:22"
    assert merged["cursor"]["position"] == [STAMP, 23]
    monkeypatch.setenv("YUXI_CHECK_CURSOR", json.dumps(merged["cursor"]))
    scope["main"]()
    assert "content" not in parse_check_output(capsys.readouterr().out)
