"""笔记的 HTTP 接口：列表、读写、附件上传与读取。

**上传走原始 body + `X-Filename` 头，不用 multipart**：FastAPI 的 `UploadFile`
依赖 `python-multipart`，而本项目的依赖表里没有它（也不该为一个功能加）。前端
直接把 `File` 对象当 `fetch` 的 body 发过来即可，服务端 `await request.body()`
拿到原始字节，文件名从请求头读——中文名也不经过任何代码页转换。

附件读取返回**二进制**、不走统一信封：前端要能把它当 `<img src>` 或
`<a download>` 用，包一层 JSON 反而没法用。

本模块返回相对路径的 `APIRouter`（`"/"`、`"/{note_id}"`……），由宿主按
`prefix="/api/notes"` 挂到槽位上；这样插件不依赖壳的 FastAPI 实例。
"""

from urllib.parse import unquote

from fastapi import APIRouter, Request
from fastapi.responses import Response
from pydantic import BaseModel

from apphub.plugin_sdk import CODE_BAD_REQUEST, AppError, envelope

from .usecase import MAX_FILE_BYTES, NotesStore


class NoteCreate(BaseModel):
    title: str = ""


class NoteUpdate(BaseModel):
    """两个字段都是「给才改」：`None` 表示这条请求没动它。"""

    title: str | None = None
    content: str | None = None


def build_router(
    notes: NotesStore,
    *,
    max_file_bytes_getter=None,
) -> APIRouter:
    """构造笔记路由。

    `max_file_bytes_getter` 每次上传时动态取单附件字节上限（来自插件设置
    `max_file_mb`）；未提供时退回 20 MB 常量。这样改设置后无需重启即可生效。
    """

    router = APIRouter()

    def _max_file_bytes() -> int:
        if max_file_bytes_getter is None:
            return MAX_FILE_BYTES
        limit = int(max_file_bytes_getter())
        return limit if limit > 0 else MAX_FILE_BYTES

    def _too_large(limit: int) -> AppError:
        return AppError(
            CODE_BAD_REQUEST,
            f"附件太大，单个上限 {limit // 1024 // 1024} MB",
            field="file",
        )

    @router.get("/")
    def list_notes() -> dict:
        return envelope(data={"notes": notes.list_notes()})

    @router.post("/")
    def create_note(body: NoteCreate | None = None) -> dict:
        # 允许空 body：界面「新建」按钮就是一个不带参数的 POST。
        return envelope(data={"note": notes.create_note((body.title if body else "") or "")})

    @router.get("/{note_id}")
    def get_note(note_id: str) -> dict:
        return envelope(data={"note": notes.get_note(note_id)})

    @router.put("/{note_id}")
    def update_note(note_id: str, body: NoteUpdate) -> dict:
        return envelope(
            data={"note": notes.save_note(note_id, title=body.title, content=body.content)}
        )

    @router.delete("/{note_id}")
    def delete_note(note_id: str) -> dict:
        return envelope(data=notes.delete_note(note_id))

    @router.post("/{note_id}/files")
    async def upload_file(note_id: str, request: Request) -> dict:
        limit = _max_file_bytes()
        # 先看 Content-Length 再读 body：大 body 也不该先读进内存再说「太大」。
        declared = str(request.headers.get("content-length") or "").strip()
        if declared.isdigit() and int(declared) > limit:
            raise _too_large(limit)
        data = await request.body()
        # 兜底再按真实 body 长度校验一次：客户端可能不报或谎报 Content-Length。
        if len(data) > limit:
            raise _too_large(limit)
        # 文件名走 `X-Filename` 头时必须**先 URL 编码**：HTTP 头只能放 ASCII，
        # 中文名直接塞进去，客户端那边就抛 UnicodeEncodeError 了。所以约定是
        # 发件方 `encodeURIComponent`、这里 `unquote` 解回来。
        # 查询参数 `name` 是给不方便设置请求头的调用方的，同样按编码处理。
        raw_name = request.headers.get("x-filename") or request.query_params.get("name") or "file"
        filename = unquote(raw_name)
        return envelope(data={"file": notes.add_file(note_id, filename, data)})

    @router.get("/{note_id}/files/{name}")
    def read_file(note_id: str, name: str) -> Response:
        data, mime, stored = notes.read_file(note_id, name)
        return Response(
            content=data,
            media_type=mime,
            headers={
                # 附件内容由用户决定，绝不能让浏览器去「猜」类型：
                # 一个伪装成 png 的 html 会被当成页面执行。
                "X-Content-Type-Options": "nosniff",
                # SVG 之类的主动内容作为独立文档打开时不许跑脚本。
                "Content-Security-Policy": "default-src 'none'; img-src data:; style-src 'unsafe-inline'; sandbox",
                "Content-Disposition": "inline",
                # 不缓存：删掉附件或整篇笔记后，浏览器不该还能从缓存里打开它。
                # 本机小文件，缓存的收益远小于「删了还在」的困惑。
                "Cache-Control": "no-store",
            },
        )

    @router.delete("/{note_id}/files/{name}")
    def delete_file(note_id: str, name: str) -> dict:
        return envelope(data=notes.delete_file(note_id, name))

    return router


__all__ = ["build_router"]
