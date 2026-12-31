from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from uuid import uuid4

import pytest

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest.mark.parametrize("truncated", [True, False], ids=["truncated", "mixed-endings"])
async def test_read_only_preview_preserves_source(test_client, admin_headers, truncated):
    """即使提交原件的正确修订号，截断和混合换行的预览也不能覆盖原件。"""
    name = f"pytest-preview-{uuid4().hex}.md"
    params = {"path": f"/{name}"}
    source = ("甲" * 250_000 + "尾" if truncated else "相同\r\n相同\n末行").encode()
    uploaded = await test_client.post(
        "/api/workspace/upload", data={"parent_path": "/"}, files={"files": (name, source)}, headers=admin_headers
    )
    assert uploaded.status_code == 200
    try:
        opened = await test_client.post("/api/workspace/open-file", params=params, headers=admin_headers)
        preview = opened.json()
        assert preview["truncated"] is truncated and not preview.get("revision")
        draft = {"content": "乙" + preview["content"][1:].replace("\r\n", "\n"), **params}
        legacy = await test_client.put("/api/workspace/file", json=draft, headers=admin_headers)
        assert legacy.status_code == 422
        version = hashlib.sha256(source).hexdigest()
        result = await test_client.put("/api/workspace/file", json={**draft, "expected_revision": version}, headers=admin_headers)
        assert result.status_code == (409 if truncated else 400)
        downloaded = await test_client.get("/api/workspace/download", params=params, headers=admin_headers)
        assert downloaded.content == source
    finally:
        await test_client.delete("/api/workspace/file", params=params, headers=admin_headers)


async def test_workspace_edit_compares_revision_at_publication(test_client, admin_headers):
    """两页同时保存同一版，只能一页成功；胜出的页面可沿用新修订继续编辑。"""
    name = f"pytest-revision-{uuid4().hex}.txt"
    params = {"path": f"/{name}"}
    suffix = "中" * 249_997 + "\r\n"
    source = ("甲" + suffix).encode()
    uploaded = await test_client.post(
        "/api/workspace/upload", data={"parent_path": "/"}, files={"files": (name, source)}, headers=admin_headers
    )
    assert uploaded.status_code == 200

    async def save(first: str, revision: str):
        payload = {**params, "content": first + suffix, "expected_revision": revision}
        return await test_client.put("/api/workspace/file", json=payload, headers=admin_headers)

    try:
        opened = await test_client.post("/api/workspace/open-file", params=params, headers=admin_headers)
        preview = await test_client.get("/api/workspace/file", params=params, headers=admin_headers)
        revision = opened.json()["revision"]
        assert preview.json()["revision"] == revision and not preview.json()["truncated"]
        saves = await asyncio.gather(save("乙", revision), save("丙", revision))
        assert sorted(reply.status_code for reply in saves) == [200, 409]
        winner = next(i for i, reply in enumerate(saves) if reply.status_code == 200)
        downloaded = await test_client.get("/api/workspace/download", params=params, headers=admin_headers)
        assert downloaded.content == ("乙丙"[winner] + suffix).encode()
        assert (await save("丁", revision)).status_code == 409
        extended = await save("戊己", saves[winner].json()["revision"])
        assert extended.status_code == 200
        assert extended.json()["revision"] is None
        downloaded = await test_client.get("/api/workspace/download", params=params, headers=admin_headers)
        assert downloaded.content == ("戊己" + suffix).encode()
    finally:
        await test_client.delete("/api/workspace/file", params=params, headers=admin_headers)


async def test_office_preview_and_download_return_the_original_file(test_client, admin_headers):
    """Office 预览和独立下载均返回上传的原件。"""
    fixture = Path(__file__).resolve().parents[2] / "data" / "测试文档.docx"
    original = fixture.read_bytes()
    filename = f"pytest-office-preview-{uuid4().hex}.docx"
    workspace_path = f"/{filename}"

    try:
        with fixture.open("rb") as source:
            upload = await test_client.post(
                "/api/workspace/upload",
                data={"parent_path": "/"},
                files={
                    "files": (
                        filename,
                        source,
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    )
                },
                headers=admin_headers,
            )
        assert upload.status_code == 200, upload.text

        preview = await test_client.get("/api/workspace/file", params={"path": workspace_path}, headers=admin_headers)
        assert preview.status_code == 200, preview.text
        assert preview.headers["content-type"] == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        assert preview.headers["x-yuxi-preview-type"] == "office"
        assert preview.headers["content-disposition"].startswith("attachment;")
        assert preview.headers["x-content-type-options"] == "nosniff"
        assert preview.content == original

        download = await test_client.get("/api/workspace/download", params={"path": workspace_path}, headers=admin_headers)
        assert download.status_code == 200, download.text
        assert download.headers["content-disposition"].startswith("attachment;")
        assert download.content == original
    finally:
        await test_client.delete("/api/workspace/file", params={"path": workspace_path}, headers=admin_headers)


async def test_office_source_uses_document_media_type(test_client, admin_headers):
    """Office 响应的媒体类型不能被上传内容改成浏览器可内联的类型。"""
    filename = f"pytest-office-media-{uuid4().hex}.xlsx"
    params = {"path": f"/{filename}"}
    content = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
    uploaded = await test_client.post(
        "/api/workspace/upload", data={"parent_path": "/"}, files={"files": (filename, content)}, headers=admin_headers
    )
    assert uploaded.status_code == 200, uploaded.text
    try:
        response = await test_client.get("/api/workspace/file", params=params, headers=admin_headers)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        assert response.headers["content-disposition"].startswith("attachment;")
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.content == content
    finally:
        await test_client.delete("/api/workspace/file", params=params, headers=admin_headers)
