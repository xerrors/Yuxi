"""access-options 服务层：命中窗口之外的已选用户两分支都必须经补查回填。"""

from types import SimpleNamespace

import pytest

import yuxi.modules.identity.services.users as svc


def _row(uid: str):
    return (SimpleNamespace(uid=uid, username=uid, role="user", department_id=None), None)


class _Repo:
    def __init__(self, hits, selected=()):
        self.calls = []
        self.hits = hits
        self.selected = list(selected)

    async def list_with_department(self, *, skip=0, limit, search=None, include_uids=None, roles=None):
        self.calls.append((search, tuple(include_uids or ()), tuple(roles or ()), skip, limit))
        return self.selected if include_uids else self.hits


@pytest.mark.parametrize("keyword", [None, "zhang"])
async def test_selected_outside_hit_window_is_backfilled(monkeypatch, keyword):
    repo = _Repo([_row("u1")], selected=[_row("u2")])
    monkeypatch.setattr(svc, "UserRepository", lambda _db: repo)

    result = await svc.list_access_options(None, skip=3, limit=1, search=keyword, include_uids=[" u1 ", "", "u2"])

    assert repo.calls == [(keyword, (), (), 0 if keyword else 3, 1), (None, ("u2",), (), 0, 1)]
    assert [item["uid"] for item in result] == ["u1", "u2"]


async def test_no_selected_skips_backfill_query(monkeypatch):
    repo = _Repo([_row("u1")])
    monkeypatch.setattr(svc, "UserRepository", lambda _db: repo)

    await svc.list_access_options(None, skip=0, limit=50, search="alpha", include_uids=[])

    assert repo.calls == [("alpha", (), (), 0, 50)]


async def test_roles_narrows_before_limit_on_first_screen(monkeypatch):
    """数据库先筛角色再分页。"""
    repo = _Repo([_row("root")])
    monkeypatch.setattr(svc, "UserRepository", lambda _db: repo)

    await svc.list_access_options(None, skip=0, limit=50, roles=["admin", "superadmin"])

    assert repo.calls == [(None, (), ("admin", "superadmin"), 0, 50)]


async def test_zero_limit_only_resolves_selected_without_candidate_page(monkeypatch):
    repo = _Repo([_row("unrelated")], selected=[_row("former-admin")])
    monkeypatch.setattr(svc, "UserRepository", lambda _db: repo)

    result = await svc.list_access_options(None, skip=0, limit=0, include_uids=["former-admin"], roles=["admin"])

    assert repo.calls == [(None, ("former-admin",), (), 0, 1)]
    assert [(item["uid"], item["role"]) for item in result] == [("former-admin", "user")]
