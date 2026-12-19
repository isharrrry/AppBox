"""笔记 HTTP 接口：用插件 router + FastAPI TestClient 直接验证，不依赖壳。

上传按前端真实发法测：原始 body + `X-Filename`（中文名需 URL 编码）。
"""

from urllib.parse import quote

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from apphub.plugin_sdk import AppError, envelope
from apphub_notes_lib.http import build_router
from apphub_notes_lib.usecase import NotesStore


def _make_client(tmp_path, *, max_file_bytes_getter=None) -> TestClient:
    store = NotesStore(tmp_path / "notes", max_file_bytes_provider=max_file_bytes_getter)
    router = build_router(store, max_file_bytes_getter=max_file_bytes_getter)

    app = FastAPI()

    @app.exception_handler(AppError)
    async def _on_app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(envelope(exc.code, exc.message))

    @app.exception_handler(StarletteHTTPException)
    async def _on_http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = 6001 if exc.status_code == 404 else 6010
        return JSONResponse(envelope(code, f"HTTP {exc.status_code}：{exc.detail}"))

    app.include_router(router, prefix="/api/notes")
    return TestClient(app)


def _create_note(client: TestClient, title: str = "") -> str:
    body = client.post("/api/notes/", json={"title": title}).json()
    assert body["code"] == 0, body
    return body["data"]["note"]["id"]


def test_router_exposes_exactly_eight_routes():
    store = NotesStore.__new__(NotesStore)  # 只检查路由表，不触发文件 IO
    router = build_router(store)
    actual = set()
    for route in router.routes:
        for method in getattr(route, "methods", ()) or ():
            if method == "HEAD":  # Starlette 给 GET 自动派生 HEAD，不算显式路由
                continue
            actual.add((method, route.path))

    assert actual == {
        ("GET", "/"),
        ("POST", "/"),
        ("GET", "/{note_id}"),
        ("PUT", "/{note_id}"),
        ("DELETE", "/{note_id}"),
        ("POST", "/{note_id}/files"),
        ("GET", "/{note_id}/files/{name}"),
        ("DELETE", "/{note_id}/files/{name}"),
    }


def test_create_list_get_save_delete_note(tmp_path):
    client = _make_client(tmp_path)

    assert client.get("/api/notes/").json()["data"]["notes"] == []

    created = client.post("/api/notes/", json={"title": "会议记录"}).json()
    assert created["code"] == 0
    note = created["data"]["note"]
    note_id = note["id"]
    assert note["title"] == "会议记录"
    assert note["content"] == ""

    listed = client.get("/api/notes/").json()["data"]["notes"]
    assert [item["id"] for item in listed] == [note_id]

    got = client.get(f"/api/notes/{note_id}").json()["data"]["note"]
    assert got["title"] == "会议记录"

    saved = client.put(f"/api/notes/{note_id}", json={"title": "改标题", "content": "# 你好\n"}).json()
    assert saved["code"] == 0
    assert saved["data"]["note"]["title"] == "改标题"
    assert client.get(f"/api/notes/{note_id}").json()["data"]["note"]["content"] == "# 你好\n"

    removed = client.delete(f"/api/notes/{note_id}").json()
    assert removed["code"] == 0
    assert removed["data"]["files_removed"] == 0
    assert client.get(f"/api/notes/{note_id}").json()["code"] == 6001


def test_create_without_body_is_allowed(tmp_path):
    """界面「新建」按钮就是一个不带参数的 POST。"""
    client = _make_client(tmp_path)
    body = client.post("/api/notes/").json()
    assert body["code"] == 0
    assert body["data"]["note"]["title"] == "未命名笔记"


def test_upload_read_and_delete_attachment(tmp_path):
    client = _make_client(tmp_path)
    note_id = _create_note(client, "附件")
    payload = b"\x89PNG\r\n\x1a\nfake-png"

    uploaded = client.post(
        f"/api/notes/{note_id}/files",
        content=payload,
        headers={"X-Filename": quote("截图 2026-12-04.png")},
    ).json()
    assert uploaded["code"] == 0, uploaded
    added = uploaded["data"]["file"]
    assert added["mime"] == "image/png"
    assert added["title"] == "截图 2026-12-04.png"
    assert " " not in added["url"]

    response = client.get(f"/api/notes/{note_id}/files/{added['name']}")
    assert response.status_code == 200
    assert response.content == payload
    assert response.headers["content-type"].startswith("image/png")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in response.headers["content-security-policy"]
    assert response.headers["content-disposition"] == "inline"
    assert response.headers["cache-control"] == "no-store"

    deleted = client.delete(f"/api/notes/{note_id}/files/{added['name']}").json()
    assert deleted["code"] == 0
    assert deleted["data"]["removed"] is True
    assert client.get(f"/api/notes/{note_id}/files/{added['name']}").json()["code"] == 6001


def test_upload_accepts_query_name(tmp_path):
    """不方便设头部的调用方用 `?name=`，同样按 URL 编码处理。"""
    client = _make_client(tmp_path)
    note_id = _create_note(client)
    body = client.post(
        f"/api/notes/{note_id}/files",
        params={"name": "中文 名称.txt"},
        content=b"hello",
    ).json()
    assert body["code"] == 0
    assert body["data"]["file"]["title"] == "中文 名称.txt"


def test_oversize_upload_returns_6010_with_configured_limit(tmp_path):
    """用 16 字节上限发 20 字节：真实走路由校验，不是只靠常量。"""
    client = _make_client(tmp_path, max_file_bytes_getter=lambda: 16)
    note_id = _create_note(client)

    body = client.post(
        f"/api/notes/{note_id}/files",
        content=b"x" * 20,
        headers={"X-Filename": "big.bin"},
    ).json()
    assert body["code"] == 6010
    assert "太大" in body["message"]


def test_oversize_upload_is_rejected_even_without_content_length(tmp_path):
    """不报 Content-Length 时，读到的真实 body 仍要按上限拦截。"""
    client = _make_client(tmp_path, max_file_bytes_getter=lambda: 16)
    note_id = _create_note(client)

    def chunks():
        yield b"x" * 20

    body = client.post(
        f"/api/notes/{note_id}/files",
        content=chunks(),
        headers={"X-Filename": "big.bin"},
    ).json()
    assert body["code"] == 6010
    assert "太大" in body["message"]


def test_path_traversal_filename_cannot_escape_files_dir(tmp_path):
    client = _make_client(tmp_path)
    note_id = _create_note(client)

    body = client.post(
        f"/api/notes/{note_id}/files",
        content=b"x",
        headers={"X-Filename": quote("../../../escape.txt")},
    ).json()
    assert body["code"] == 0
    added = body["data"]["file"]
    assert added["title"] == "escape.txt"

    files_dir = (tmp_path / "notes" / note_id / "files").resolve()
    written = list(files_dir.iterdir())
    assert len(written) == 1
    assert written[0].parent == files_dir
    assert not (tmp_path / "escape.txt").exists()
    assert client.get(f"/api/notes/{note_id}/files/{added['name']}").content == b"x"

    # 形状不合法 / 带穿越的 note_id 与附件名一律当不存在。
    assert client.get("/api/notes/..%2F..%2Fetc").json()["code"] == 6001
    assert client.get(f"/api/notes/{note_id}/files/note.json").json()["code"] == 6001


def test_bad_note_id_shape_is_6001(tmp_path):
    client = _make_client(tmp_path)
    assert client.get("/api/notes/0123456789AB").json()["code"] == 6001
    assert client.get("/api/notes/not-hex-0000").json()["code"] == 6001


def test_deleting_note_also_removes_attachments(tmp_path):
    client = _make_client(tmp_path)
    note_id = _create_note(client, "待删")
    added = client.post(
        f"/api/notes/{note_id}/files",
        content=b"data",
        headers={"X-Filename": "a.txt"},
    ).json()["data"]["file"]
    assert client.get(f"/api/notes/{note_id}/files/{added['name']}").status_code == 200

    removed = client.delete(f"/api/notes/{note_id}").json()
    assert removed["code"] == 0
    assert removed["data"]["files_removed"] == 1
    assert client.get(f"/api/notes/{note_id}/files/{added['name']}").json()["code"] == 6001
    assert not (tmp_path / "notes" / note_id).exists()
