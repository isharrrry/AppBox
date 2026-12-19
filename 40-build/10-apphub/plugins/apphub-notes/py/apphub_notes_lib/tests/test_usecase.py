"""笔记存储：正文一份 `.md` + 附件放同目录，删笔记要连附件一起清掉。

这里最要紧的一条是「删干净」：删完笔记后磁盘上不能留下任何附件文件。
留下的话它们永远找不到主人——用户以为是删了，实际还在占盘、还可能被当成
「别的笔记的残图」。
"""

import os
from pathlib import Path

import pytest

from apphub.plugin_sdk import AppError
from apphub_notes_lib.usecase import (
    MAX_FILE_BYTES,
    MAX_STORED_NAME,
    NotesStore,
    _safe_filename,
)


def _store(tmp_path) -> NotesStore:
    return NotesStore(tmp_path / "notes")


def test_create_note_shows_up_in_list(tmp_path):
    store = _store(tmp_path)
    note = store.create_note("第一篇")

    assert note["title"] == "第一篇"
    assert note["content"] == ""
    assert note["files"] == []

    items = store.list_notes()
    assert [item["id"] for item in items] == [note["id"]]
    assert items[0]["title"] == "第一篇"


def test_empty_title_falls_back_to_placeholder(tmp_path):
    store = _store(tmp_path)
    assert store.create_note("   ")["title"] == "未命名笔记"


def test_save_body_and_read_it_back(tmp_path):
    store = _store(tmp_path)
    note = store.create_note("x")
    body = "# 标题\n\n- 一条\n- 两条\n"

    store.save_note(note["id"], content=body)

    assert store.get_note(note["id"])["content"] == body
    # 正文单独落成 `.md`：能用任何编辑器打开、能直接备份。
    assert (tmp_path / "notes" / note["id"] / "note.md").read_text(encoding="utf-8") == body


def test_save_without_content_keeps_body(tmp_path):
    store = _store(tmp_path)
    note = store.create_note("x")
    store.save_note(note["id"], content="原文")

    store.save_note(note["id"], title="新标题")

    got = store.get_note(note["id"])
    assert got["content"] == "原文", "只改标题不能把正文清空"
    assert got["title"] == "新标题"


def test_list_is_ordered_by_update_time(tmp_path):
    store = _store(tmp_path)
    first = store.create_note("早")
    second = store.create_note("晚")
    store.save_note(first["id"], content="再改一次")

    assert [item["id"] for item in store.list_notes()] == [first["id"], second["id"]]


def test_excerpt_strips_markdown_markers(tmp_path):
    store = _store(tmp_path)
    note = store.create_note("x")
    store.save_note(note["id"], content="## 这是标题\n\n**正文**内容 [链接](http://a)")

    excerpt = store.list_notes()[0]["excerpt"]
    assert "##" not in excerpt
    assert "**" not in excerpt
    assert "这是标题" in excerpt


def test_attach_file_and_read_it_back(tmp_path):
    store = _store(tmp_path)
    note = store.create_note("x")
    payload = b"\x89PNG\r\n\x1a\n fake"

    added = store.add_file(note["id"], "截图.png", payload)

    assert added["size"] == len(payload)
    assert added["mime"] == "image/png"
    assert added["title"] == "截图.png", "展示名是用户原来的文件名（去掉随机前缀）"
    assert added["url"].startswith(f"/api/notes/{note['id']}/files/")

    data, mime, _ = store.read_file(note["id"], added["name"])
    assert data == payload
    assert mime == "image/png"


def test_attachment_url_is_percent_encoded(tmp_path):
    """地址会被原样写进 Markdown 的 `![](…)`：中文与空格不编码就会断句。"""
    store = _store(tmp_path)
    note = store.create_note("x")

    added = store.add_file(note["id"], "截图 2026-12-04.png", b"x")

    assert " " not in added["url"]
    assert added["url"].endswith("%E6%88%AA%E5%9B%BE%202026-12-04.png")
    # 编码后的地址按后端路由能取回来（FastAPI 会自动解码 path 参数）。
    assert store.read_file(note["id"], added["name"])[0] == b"x"


def test_attachment_count_is_visible_in_list(tmp_path):
    store = _store(tmp_path)
    note = store.create_note("x")
    store.add_file(note["id"], "a.txt", b"a")
    store.add_file(note["id"], "b.txt", b"b")

    assert store.list_notes()[0]["files"] == 2
    assert len(store.get_note(note["id"])["files"]) == 2


def test_deleting_note_removes_its_attachments_from_disk(tmp_path):
    """核心需求：删笔记必须把附件一起清掉，不能留孤儿文件。"""
    store = _store(tmp_path)
    note = store.create_note("x")
    store.add_file(note["id"], "a.png", b"a")
    store.add_file(note["id"], "b.png", b"b")
    directory = tmp_path / "notes" / note["id"]
    assert (directory / "files").is_dir()

    result = store.delete_note(note["id"])

    assert result["files_removed"] == 2
    assert not directory.exists(), "整个笔记目录必须消失（正文 + 附件一起）"
    assert list((tmp_path / "notes").iterdir()) == []


def test_delete_single_attachment_keeps_note(tmp_path):
    store = _store(tmp_path)
    note = store.create_note("x")
    keep = store.add_file(note["id"], "keep.txt", b"1")
    drop = store.add_file(note["id"], "drop.txt", b"2")

    store.delete_file(note["id"], drop["name"])

    names = [item["name"] for item in store.get_note(note["id"])["files"]]
    assert names == [keep["name"]]


def test_same_name_twice_does_not_overwrite(tmp_path):
    """同名附件贴两次不能互相覆盖：否则第一篇的图会变成第二张。"""
    store = _store(tmp_path)
    note = store.create_note("x")

    first = store.add_file(note["id"], "shot.png", b"one")
    second = store.add_file(note["id"], "shot.png", b"two")

    assert first["name"] != second["name"]
    assert store.read_file(note["id"], first["name"])[0] == b"one"
    assert store.read_file(note["id"], second["name"])[0] == b"two"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("../../etc/passwd", "passwd"),
        (r"C:\Windows\system32\evil.exe", "evil.exe"),
        ("a/b/c.txt", "c.txt"),
        ("..", "file"),
        ("", "file"),
        ("  .hidden.png  ", "hidden.png"),
        ("截图 2026-12-04.png", "截图 2026-12-04.png"),
    ],
)
def test_filename_is_flattened_and_cleaned(raw, expected):
    assert _safe_filename(raw) == expected


def test_path_traversal_in_filename_cannot_escape_files_dir(tmp_path):
    store = _store(tmp_path)
    note = store.create_note("x")

    added = store.add_file(note["id"], "../../../escape.txt", b"x")

    files_dir = (tmp_path / "notes" / note["id"] / "files").resolve()
    written = list(files_dir.iterdir())
    assert len(written) == 1
    assert written[0].parent == files_dir
    assert not (tmp_path / "escape.txt").exists()
    assert store.read_file(note["id"], added["name"])[0] == b"x"


@pytest.mark.parametrize("note_id", ["", "../x", "0123456789ABCDEF", "not-hex-0000", ".."])
def test_bad_note_id_is_treated_as_missing(tmp_path, note_id):
    store = _store(tmp_path)
    with pytest.raises(AppError) as excinfo:
        store.get_note(note_id)
    assert excinfo.value.code == 6001


def test_unknown_attachment_is_6001(tmp_path):
    store = _store(tmp_path)
    note = store.create_note("x")
    with pytest.raises(AppError) as excinfo:
        store.read_file(note["id"], "nope.png")
    assert excinfo.value.code == 6001


def test_oversize_body_is_6010(tmp_path):
    store = _store(tmp_path)
    note = store.create_note("x")
    with pytest.raises(AppError) as excinfo:
        store.save_note(note["id"], content="x" * (2 * 1024 * 1024 + 10))
    assert excinfo.value.code == 6010


def test_oversize_attachment_is_6010(tmp_path):
    store = _store(tmp_path)
    note = store.create_note("x")
    with pytest.raises(AppError) as excinfo:
        store.add_file(note["id"], "big.bin", b"x" * (MAX_FILE_BYTES + 1))
    assert excinfo.value.code == 6010


def test_empty_attachment_is_rejected(tmp_path):
    store = _store(tmp_path)
    note = store.create_note("x")
    with pytest.raises(AppError) as excinfo:
        store.add_file(note["id"], "empty.txt", b"")
    assert excinfo.value.code == 6010


def test_broken_meta_file_is_skipped_not_fatal(tmp_path):
    store = _store(tmp_path)
    good = store.create_note("好")
    broken = tmp_path / "notes" / "0123456789ab"
    broken.mkdir(parents=True)
    (broken / "note.json").write_text("{ not json", encoding="utf-8")

    assert [item["id"] for item in store.list_notes()] == [good["id"]]


@pytest.mark.parametrize("pad", [100, 110, 112, 200, 400])
def test_very_long_filename_survives_a_round_trip(tmp_path, pad):
    """超长文件名要能「传上去、读回来、删得掉」三件事全做到。

    这里曾经有个坑：落盘名 = 8 位随机前缀 + 净化名（各自都截到 120），
    合起来可能 129 字符；而读回/删除时又对整名再跑一次净化 → 截回 120，
    名字对不上 → 报「附件不存在」。表现出来就是图片永远显示不出来、
    单删也删不掉，只能靠删整篇笔记清掉。
    """
    store = _store(tmp_path)
    note = store.create_note("长名")
    stored = store.add_file(note["id"], "a" * pad + ".png", b"payload")

    assert len(stored["name"]) <= MAX_STORED_NAME, "落盘名必须不超过读回时用的上限"
    data, mime, _name = store.read_file(note["id"], stored["name"])
    assert data == b"payload"
    assert mime == "image/png", "截断要保留扩展名，mime 靠它"
    store.delete_file(note["id"], stored["name"])
    assert store.get_note(note["id"])["files"] == []


def test_long_chinese_filename_also_round_trips(tmp_path):
    """中文名才是用户真实的贴图场景（截图文件名常带一长串中文）。"""
    store = _store(tmp_path)
    note = store.create_note("中文长名")
    stored = store.add_file(note["id"], "很长的中文文件名" * 20 + ".png", b"cn")

    assert len(stored["name"]) <= MAX_STORED_NAME
    assert store.read_file(note["id"], stored["name"])[0] == b"cn"


def test_delete_note_reports_the_file_that_could_not_be_removed(tmp_path, monkeypatch):
    """附件被别的程序占着时，要给一句能行动的提示，而不是 500「服务内部错误」。"""
    from apphub_notes_lib import usecase as module

    store = _store(tmp_path)
    note = store.create_note("占用")

    def fake_rmtree(path, onerror=None):
        target = os.path.join(str(path), "files", "busy.bin")
        if onerror:
            # 复刻 `shutil.rmtree` 在删单个文件失败时的回调形状。
            onerror(os.unlink, target, (PermissionError, PermissionError(13, "busy"), None))

    monkeypatch.setattr(module.shutil, "rmtree", fake_rmtree)

    with pytest.raises(AppError) as excinfo:
        store.delete_note(note["id"])

    assert excinfo.value.code == 6010
    assert "busy.bin" in excinfo.value.message
    assert "关掉占用它的程序" in excinfo.value.message


def test_list_notes_does_not_read_attachment_bytes(tmp_path, monkeypatch):
    """列表只要 `size` 与 `mime`，不该把每个附件整个读进内存。

    几个 15 MB 的截图能让一次 `list_notes` 吃掉几十 MB，而且那段时间还持着锁。
    """
    store = _store(tmp_path)
    note = store.create_note("大附件")
    store.add_file(note["id"], "big.bin", b"z" * (1024 * 1024))

    read_names: list[str] = []
    original = Path.read_bytes

    def counting(self):
        read_names.append(self.name)
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", counting)
    listed = store.list_notes()

    assert "big.bin" not in read_names, "列表不该整读附件"
    assert any(item["id"] == note["id"] for item in listed)
    # 大小仍然要准（靠 stat 拿）。
    assert store.get_note(note["id"])["files"][0]["size"] == 1024 * 1024


def test_id_with_trailing_newline_is_rejected(tmp_path):
    """id 校验用 `\\Z` 而不是 `$`：`$` 会放过结尾换行。"""
    from apphub_notes_lib.usecase import _ID_PATTERN

    assert _ID_PATTERN.match("986651e5171\n") is None
    assert _ID_PATTERN.match("986651e51719") is not None


def test_attachment_limit_follows_provider_dynamically(tmp_path):
    """附件上限由 provider 每次动态提供：改设置后无需重启即生效。"""
    limits = [16]
    store = NotesStore(tmp_path / "notes", max_file_bytes_provider=lambda: limits[0])
    note = store.create_note("动态上限")

    assert store.add_file(note["id"], "ok.bin", b"x" * 16)["size"] == 16
    with pytest.raises(AppError) as excinfo:
        store.add_file(note["id"], "big.bin", b"x" * 17)
    assert excinfo.value.code == 6010

    limits[0] = 64
    assert store.add_file(note["id"], "bigger.bin", b"x" * 40)["size"] == 40


def test_attachment_limit_falls_back_to_default_without_provider(tmp_path):
    """provider 为空时退回 20 MB 常量。"""
    store = NotesStore(tmp_path / "notes")
    assert store._max_file_bytes() == MAX_FILE_BYTES
