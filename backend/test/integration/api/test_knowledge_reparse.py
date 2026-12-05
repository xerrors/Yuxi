"""验证知识库重新解析完成后，用户仍能下载上传的原件。"""

import asyncio
from io import BytesIO

import pytest
from docx import Document

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def test_reparse_preserves_original_download(test_client, admin_headers, knowledge_base_resource):
    """上传 DOCX，等待解析及重新解析完成，再经授权下载逐字节比较原件。"""
    kb_id = knowledge_base_resource["kb_id"]
    documents = f"/api/knowledge/knowledge-bases/{kb_id}/documents"
    doc = Document()
    doc.add_paragraph("重新解析后仍可下载这份原始 Word 文件。")
    buffer = BytesIO()
    doc.save(buffer)
    original = buffer.getvalue()

    uploaded = await test_client.post(
        "/api/knowledge/files/upload",
        params={"kb_id": kb_id},
        files={"file": ("original.docx", original, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        headers=admin_headers,
    )
    assert uploaded.status_code == 200, uploaded.text
    upload = uploaded.json()
    source = upload["file_path"]
    added = await test_client.post(
        f"{documents}/add",
        json={"items": [source], "params": {"content_hashes": {source: upload["content_hash"]}, "file_sizes": {source: len(original)}}},
        headers=admin_headers,
    )
    assert added.status_code == 200, added.text
    file_id = added.json()["items"][0]["file_id"]
    params = {"ocr_engine": "disable"}
    for path, payload in (
        (f"{documents}/parse", {"file_ids": [file_id], "params": params}),
        (f"{documents}/{file_id}/reparse", {"params": params}),
    ):
        submitted = await test_client.post(path, json=payload, headers=admin_headers)
        assert submitted.status_code == 200, submitted.text
        job_id = submitted.json()["job_id"]
        async with asyncio.timeout(120):
            while True:
                response = await test_client.get(f"/api/background-jobs/{job_id}", headers=admin_headers)
                assert response.status_code == 200, response.text
                job = response.json()["job"]
                if job["status"] in {"success", "failed", "cancelled"}:
                    assert job["status"] == "success" and job["result"]["succeeded"] == 1, job
                    break
                await asyncio.sleep(0.25)

    downloaded = await test_client.get(f"{documents}/{file_id}/download", headers=admin_headers)
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.content == original
