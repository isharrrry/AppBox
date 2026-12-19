"""条目管理：基线 + 界面改动的合并、写路径校验、图例落盘、导出导入幂等。

全部在 `tmp_path` 里跑：真实的 `config/services.local.yaml` 与 `config/legends/`
留给联调，测试不许碰。
"""

import base64
import json
from pathlib import Path

import pytest
import yaml

from apphub_services_lib.services.config import load_config
from apphub_services_lib.services.service_store import ServiceStore

PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c6300010000050001"
)
PNG_DATA_URI = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode()

BASELINE = """\
tick_interval_s: 3
services:
  - id: mod-a
    label: 甲模块
    group: 演示
    note: 甲的说明
    watchdog: false
    interval_s: 5
    startup_timeout_s: 30
    default_mode: server
    icon: rocket
    legend:
      - title: 首页
        image: mod-a/home.png
    modes:
      server:
        label: 浏览器宿主
        cwd: mod-a
        cmd: dotnet run
        ports: [5085]
        url: http://127.0.0.1:5085
      desktop:
        label: 桌面壳
        cwd: mod-a
        cmd: dotnet run --project Desktop
  - id: mod-b
    label: 乙模块
    group: 演示
    default_mode: api
    modes:
      api:
        cwd: mod-a
        cmd: echo b
"""

NEW_ENTRY = {
    "id": "mod-new",
    "label": "新模块",
    "group": "新组",
    "modes": {"api": {"cwd": "mod-a", "cmd": "echo new", "ports": [5090]}},
}


def write_baseline(tmp_path) -> Path:
    (tmp_path / "mod-a").mkdir(exist_ok=True)
    path = tmp_path / "services.yaml"
    path.write_text(BASELINE, encoding="utf-8")
    return path


@pytest.fixture()
def store(tmp_path) -> ServiceStore:
    return ServiceStore(write_baseline(tmp_path), tmp_path / "services.local.yaml")


def local_file(tmp_path) -> Path:
    return tmp_path / "services.local.yaml"


# ---------------------------------------------------------------- 读


def test_snapshot_separates_baseline_local_deleted(store, tmp_path):
    snap = store.snapshot()

    assert [item["id"] for item in snap["services"]] == ["mod-a", "mod-b"]
    assert snap["baseline_count"] == 2
    assert snap["local_count"] == 0
    assert snap["deleted"] == []
    assert {item["origin"] for item in snap["services"]} == {"baseline"}
    mod_a = snap["services"][0]
    assert mod_a["icon"] == "rocket"
    assert mod_a["legend"] == [{"title": "首页", "image": "mod-a/home.png"}]
    # modes 是映射，但每一项自带 key：前端用 Object.values(modes).map(...) 取方式。
    assert mod_a["modes"]["server"]["key"] == "server"

    store.update("mod-a", {"label": "甲模块改名"})
    store.delete("mod-b")
    snap = store.snapshot()
    assert snap["baseline_count"] == 2
    assert snap["local_count"] == 1
    assert snap["deleted"] == ["mod-b"]
    assert [item["id"] for item in snap["services"]] == ["mod-a"]
    assert snap["services"][0]["label"] == "甲模块改名"
    assert snap["services"][0]["origin"] == "local"
    assert snap["baseline"][0]["label"] == "甲模块"
    assert snap["local"][0]["label"] == "甲模块改名"


def test_new_entry_appended_after_baseline(store):
    store.create(dict(NEW_ENTRY))
    assert [item["id"] for item in store.snapshot()["services"]] == ["mod-a", "mod-b", "mod-new"]


def test_local_file_keeps_header_comment_and_is_yaml(store, tmp_path):
    store.create(dict(NEW_ENTRY))
    text = local_file(tmp_path).read_text(encoding="utf-8")

    assert text.startswith("# ")
    assert "# " in text.splitlines()[1]
    raw = yaml.safe_load(text)
    assert [item["id"] for item in raw["services"]] == ["mod-new"]
    assert raw["deleted"] == []


# ---------------------------------------------------------------- 新建校验


@pytest.mark.parametrize(
    "payload, expected",
    [
        ({"label": "无 id", "modes": {"api": {"cwd": ".", "cmd": "x"}}}, "id 不能为空"),
        ({"id": "a b", "label": "空格", "modes": {"api": {"cwd": ".", "cmd": "x"}}}, "id 只允许"),
        ({"id": "a/b", "label": "斜杠", "modes": {"api": {"cwd": ".", "cmd": "x"}}}, "id 只允许"),
        ({"id": "x" * 65, "label": "太长", "modes": {"api": {"cwd": ".", "cmd": "x"}}}, "id 只允许"),
        ({"id": "mod-z", "label": "  ", "modes": {"api": {"cwd": ".", "cmd": "x"}}}, "label 不能为空"),
        ({"id": "mod-z", "label": "丙", "modes": {}}, "modes 必须是非空映射"),
        ({"id": "mod-z", "label": "丙", "modes": "api"}, "modes 必须是非空映射"),
        ({"id": "mod-z", "label": "丙", "modes": {"api": {"cwd": "", "cmd": "x"}}}, "cwd 不能为空"),
        ({"id": "mod-z", "label": "丙", "modes": {"api": {"cwd": ".", "cmd": " "}}}, "cmd 不能为空"),
        (
            {"id": "mod-z", "label": "丙", "default_mode": "nope", "modes": {"api": {"cwd": ".", "cmd": "x"}}},
            "不在 modes 里",
        ),
        (
            {"id": "mod-z", "label": "丙", "interval_s": 0, "modes": {"api": {"cwd": ".", "cmd": "x"}}},
            "interval_s 必须在",
        ),
        (
            {"id": "mod-z", "label": "丙", "interval_s": 601, "modes": {"api": {"cwd": ".", "cmd": "x"}}},
            "interval_s 必须在",
        ),
        (
            {
                "id": "mod-z",
                "label": "丙",
                "startup_timeout_s": 9,
                "modes": {"api": {"cwd": ".", "cmd": "x"}},
            },
            "startup_timeout_s 必须在",
        ),
        (
            {
                "id": "mod-z",
                "label": "丙",
                "startup_timeout_s": 901,
                "modes": {"api": {"cwd": ".", "cmd": "x"}},
            },
            "startup_timeout_s 必须在",
        ),
        (
            {"id": "mod-z", "label": "丙", "modes": {"api": {"cwd": ".", "cmd": "x", "ports": [0]}}},
            "端口越界",
        ),
        (
            {
                "id": "mod-z",
                "label": "丙",
                "modes": {"api": {"cwd": ".", "cmd": "x"}},
                "legend": [{"title": "无图"}],
            },
            "缺少 title 或 image",
        ),
        (
            {
                "id": "mod-z",
                "label": "丙",
                "modes": {"api": {"cwd": ".", "cmd": "x"}},
                "legend": [{"title": "越界", "image": "../x.png"}],
            },
            "必须是 config/legends/ 下的相对路径",
        ),
    ],
)
def test_create_rejects_invalid_definition(store, tmp_path, payload, expected):
    with pytest.raises(ValueError) as info:
        store.create(payload)
    assert expected in str(info.value)
    # 校验不过不许半写入：一条都不落盘。
    assert not local_file(tmp_path).exists()


def test_create_rejects_baseline_id(store):
    with pytest.raises(ValueError) as info:
        store.create({"id": "mod-a", "label": "撞基线", "modes": {"api": {"cwd": ".", "cmd": "x"}}})
    assert "已存在" in str(info.value)


def test_create_rejects_local_id(store):
    store.create(dict(NEW_ENTRY))
    with pytest.raises(ValueError) as info:
        store.create(dict(NEW_ENTRY))
    assert "已存在" in str(info.value)


def test_create_works_again_after_local_entry_deleted(store):
    store.create(dict(NEW_ENTRY))
    store.delete("mod-new")
    store.create(dict(NEW_ENTRY))
    assert [item["id"] for item in store.snapshot()["services"]] == ["mod-a", "mod-b", "mod-new"]


# ---------------------------------------------------------------- 修改


def test_update_only_overrides_given_fields(store):
    result = store.update("mod-a", {"label": "甲模块改名", "interval_s": 12})
    updated = result["updated"]

    assert updated["label"] == "甲模块改名"
    assert updated["interval_s"] == 12
    # 没给的字段保持基线原值。
    assert updated["icon"] == "rocket"
    assert updated["group"] == "演示"
    assert updated["note"] == "甲的说明"
    assert set(updated["modes"]) == {"server", "desktop"}
    assert updated["modes"]["server"]["ports"] == [5085]


def test_update_rejects_unknown_id(store):
    with pytest.raises(ValueError) as info:
        store.update("mod-nope", {"label": "查无此条"})
    assert "没有条目" in str(info.value)


def test_update_rejects_id_change(store):
    with pytest.raises(ValueError) as info:
        store.update("mod-a", {"id": "mod-x"})
    assert "不允许改 id" in str(info.value)


def test_update_validates_merged_result(store):
    with pytest.raises(ValueError) as info:
        store.update("mod-a", {"interval_s": 0})
    assert "interval_s 必须在" in str(info.value)


def test_update_of_deleted_entry_restores_it(store):
    store.delete("mod-b")
    store.update("mod-b", {"label": "乙模块回来了"})
    snap = store.snapshot()

    assert snap["deleted"] == []
    assert [item["id"] for item in snap["services"]] == ["mod-a", "mod-b"]
    assert snap["services"][1]["label"] == "乙模块回来了"


# ---------------------------------------------------------------- 删除


def test_delete_marks_id_and_drops_override(store):
    store.update("mod-a", {"label": "改过"})
    result = store.delete("mod-a")

    assert result["deleted"] == "mod-a"
    assert result["deleted_ids"] == ["mod-a"]
    assert result["local_count"] == 0
    snap = store.snapshot()
    assert [item["id"] for item in snap["services"]] == ["mod-b"]
    assert snap["local"] == []
    # 基线本身没被动过。
    assert [item["id"] for item in snap["baseline"]] == ["mod-a", "mod-b"]


def test_delete_unknown_id_rejected(store):
    with pytest.raises(ValueError) as info:
        store.delete("mod-nope")
    assert "没有条目" in str(info.value)


# ---------------------------------------------------------------- 导出导入


@pytest.mark.parametrize("mode", ["merge", "replace"])
def test_export_import_roundtrip_is_idempotent(store, tmp_path, mode):
    store.update("mod-a", {"label": "甲改", "icon": "bolt"})
    store.create(dict(NEW_ENTRY))
    store.delete("mod-b")
    first = store.export_payload()

    target = ServiceStore(tmp_path / "services.yaml", tmp_path / "imported" / "services.local.yaml")
    result = target.import_payload(first, mode=mode)

    assert sorted(result["created"]) == ["mod-new"]
    assert sorted(result["updated"]) == ["mod-a"]
    assert result["skipped"] == []
    second = target.export_payload()

    assert json.dumps(second, sort_keys=True, ensure_ascii=False) == json.dumps(
        first, sort_keys=True, ensure_ascii=False
    )
    # 导入后的生效清单与源端一致（含被删的那条不回来）。
    assert [item["id"] for item in target.snapshot()["services"]] == ["mod-a", "mod-new"]
    assert target.snapshot()["deleted"] == ["mod-b"]


def test_export_covers_effective_definition_not_only_overrides(store):
    payload = store.export_payload()
    exported = {item["id"]: item for item in payload["services"]}

    assert payload["version"] == 1
    assert payload["group"] == ""
    assert set(exported) == {"mod-a", "mod-b"}
    assert exported["mod-b"]["label"] == "乙模块"
    assert "origin" not in exported["mod-b"]


def test_export_group_filter(store):
    store.create(dict(NEW_ENTRY))
    store.delete("mod-b")
    payload = store.export_payload(group="演示")

    assert payload["group"] == "演示"
    assert [item["id"] for item in payload["services"]] == ["mod-a"]
    # 分组导出不带 deleted：被删的条目已经不在任何分组里，导入方不该跟着删。
    assert payload["deleted"] == []
    assert store.export_payload()["deleted"] == ["mod-b"]


@pytest.mark.parametrize(
    "payload, mode, expected",
    [
        ({"services": []}, "append", "不支持的导入方式"),
        (["a"], "merge", "必须是映射"),
        ({"services": "x"}, "merge", "services 必须是列表"),
        ({"services": [], "deleted": "x"}, "merge", "deleted 必须是列表"),
        ({"services": [{"id": "mod-z", "label": "丙", "modes": {}}]}, "merge", "modes 必须是非空映射"),
    ],
)
def test_import_rejects_bad_payload(store, tmp_path, payload, mode, expected):
    with pytest.raises(ValueError) as info:
        store.import_payload(payload, mode=mode)
    assert expected in str(info.value)
    assert not local_file(tmp_path).exists()


def test_import_skips_non_mapping_and_duplicate_items(store):
    payload = {
        "services": [
            dict(NEW_ENTRY),
            "不是映射",
            dict(NEW_ENTRY),
        ]
    }
    result = store.import_payload(payload)

    assert result["created"] == ["mod-new"]
    assert len(result["skipped"]) == 2
    assert "不是映射" in result["skipped"][0]
    assert "mod-new" in result["skipped"][1]


def test_import_replace_clears_previous_overrides(store):
    store.update("mod-a", {"label": "改过"})
    store.delete("mod-b")
    store.import_payload({"services": [dict(NEW_ENTRY)]}, mode="replace")
    snap = store.snapshot()

    assert snap["local_count"] == 1
    assert snap["deleted"] == []
    # 基线里没被删的条目回到基线原样。
    assert [item["id"] for item in snap["services"]] == ["mod-a", "mod-b", "mod-new"]
    assert snap["services"][0]["label"] == "甲模块"


def test_import_merge_restores_previously_deleted_entry(store):
    store.delete("mod-b")
    store.import_payload(
        {
            "services": [
                {"id": "mod-b", "label": "乙模块回来", "group": "演示", "modes": {"api": {"cwd": "mod-a", "cmd": "echo b"}}}
            ]
        }
    )
    snap = store.snapshot()

    assert snap["deleted"] == []
    assert [item["id"] for item in snap["services"]] == ["mod-a", "mod-b"]
    assert snap["services"][1]["label"] == "乙模块回来"


def test_import_merge_updates_in_place_and_keeps_order(store):
    store.create(dict(NEW_ENTRY))
    store.import_payload(
        {
            "services": [
                {"id": "mod-a", "label": "甲改成", "modes": {"api": {"cwd": "mod-a", "cmd": "x"}}},
                {"id": "mod-extra", "label": "追加", "modes": {"api": {"cwd": "mod-a", "cmd": "y"}}},
            ]
        }
    )
    assert [item["id"] for item in store.snapshot()["services"]] == [
        "mod-a",
        "mod-b",
        "mod-new",
        "mod-extra",
    ]
    assert store.snapshot()["services"][0]["label"] == "甲改成"


# ---------------------------------------------------------------- 图例


def test_add_legend_writes_file_and_entry(store, tmp_path):
    result = store.add_legend("mod-a", {"title": "运行截图", "image_data": PNG_DATA_URI})

    image = result["image"]
    assert image.startswith("mod-a/")
    assert image.endswith(".png")
    stored = tmp_path / "legends" / image
    assert stored.is_file()
    assert stored.read_bytes() == PNG_BYTES
    assert [item["title"] for item in result["legend"]] == ["首页", "运行截图"]
    # 基线不存在这个文件，改动只进本地覆盖。
    assert [item["id"] for item in store.snapshot()["local"]] == ["mod-a"]

    content, media_type = store.legend_file("mod-a", Path(image).name)
    assert content == PNG_BYTES
    assert media_type == "image/png"


def test_add_legend_rejects_oversize(store, tmp_path):
    blob = base64.b64encode(b"\x00" * (2 * 1024 * 1024 + 1)).decode()
    with pytest.raises(ValueError) as info:
        store.add_legend("mod-a", {"title": "太大", "image_data": f"data:image/png;base64,{blob}"})
    assert "2 MB" in str(info.value)
    assert not (tmp_path / "legends").exists()


def test_add_legend_accepts_exactly_2mb(store, tmp_path):
    blob = base64.b64encode(b"\x00" * (2 * 1024 * 1024)).decode()
    result = store.add_legend("mod-a", {"title": "刚好", "image_data": f"data:image/png;base64,{blob}"})
    assert (tmp_path / "legends" / result["image"]).stat().st_size == 2 * 1024 * 1024


@pytest.mark.parametrize(
    "payload, expected",
    [
        ({"title": "无数据"}, "缺少图片数据"),
        ({"title": "不是 data URI", "image_data": "http://x/y.png"}, "必须是 data URI"),
        ({"title": "不支持", "image_data": "data:image/gif;base64,R0lGODlh"}, "不支持的图片类型"),
        ({"title": "坏 base64", "image_data": "data:image/png;base64,***"}, "必须是 data URI"),
        ({"image_data": PNG_DATA_URI}, "图例标题不能为空"),
    ],
)
def test_add_legend_rejects_bad_input(store, payload, expected):
    with pytest.raises(ValueError) as info:
        store.add_legend("mod-a", payload)
    assert expected in str(info.value)


def test_add_legend_rejects_unknown_service(store):
    with pytest.raises(ValueError) as info:
        store.add_legend("mod-nope", {"title": "图", "image_data": PNG_DATA_URI})
    assert "没有条目" in str(info.value)


def test_delete_legend_by_index(store):
    result = store.add_legend("mod-a", {"title": "第二张", "image_data": PNG_DATA_URI})
    removed = store.delete_legend("mod-a", 0)

    assert removed["removed"] == {"title": "首页", "image": "mod-a/home.png"}
    assert [item["title"] for item in removed["legend"]] == ["第二张"]
    assert result["image"] == removed["legend"][0]["image"]


def test_delete_legend_out_of_range(store):
    with pytest.raises(ValueError) as info:
        store.delete_legend("mod-a", 5)
    assert "越界" in str(info.value)


def test_delete_legend_removes_image_file(store, tmp_path):
    """图例是随条目上传的附件，删条目要连文件一起删——留着只会让 legends 无限长大。"""
    added = store.add_legend("mod-a", {"title": "要删的", "image_data": PNG_DATA_URI})
    stored = tmp_path / "legends" / added["image"]
    assert stored.is_file()

    result = store.delete_legend("mod-a", 1)

    assert result["image_removed"] is True
    assert not stored.exists()
    assert [item["title"] for item in result["legend"]] == ["首页"]


def test_delete_legend_missing_file_is_not_an_error(store):
    """基线里的图例可能指向一个早已不存在的文件：删条目本身不能因此失败。"""
    result = store.delete_legend("mod-a", 0)

    assert result["image_removed"] is False
    assert result["removed"]["title"] == "首页"


@pytest.mark.parametrize(
    "service_id, filename",
    [
        ("mod-a", "../services.yaml"),
        ("mod-a", ".."),
        ("mod-a", "sub/dir.png"),
        ("mod-a", "sub\\dir.png"),
        ("..", "x.png"),
        ("mod-a", "C:windows.png"),
        ("mod-a", ""),
    ],
)
def test_legend_path_traversal_rejected(store, service_id, filename):
    with pytest.raises(ValueError):
        store.legend_file(service_id, filename)


def test_legend_missing_file_raises_file_not_found(store):
    with pytest.raises(FileNotFoundError):
        store.legend_file("mod-a", "nope.png")


def test_local_file_broken_yaml_is_reported_not_silently_emptied(store, tmp_path):
    local_file(tmp_path).write_text("services: [\n", encoding="utf-8")
    with pytest.raises(ValueError) as info:
        store.snapshot()
    assert "本地改动文件不是合法 YAML" in str(info.value)


# ---------------------------------------------------------------- 与 load_config 的合并


def test_config_merges_local_override_new_and_deleted(store, tmp_path):
    store.update("mod-a", {"label": "甲模块改名", "icon": "bolt"})
    store.create(dict(NEW_ENTRY))
    store.delete("mod-b")

    merged = load_config(tmp_path / "services.yaml", repo_root=tmp_path, local_path=local_file(tmp_path))
    assert [service.id for service in merged.services] == ["mod-a", "mod-new"]
    assert merged.services[0].label == "甲模块改名"
    assert merged.services[0].icon == "bolt"
    assert merged.services[0].modes["server"].ports == (5085,)
    assert merged.services[1].label == "新模块"
    assert merged.services[1].legend == ()

    baseline_only = load_config(tmp_path / "services.yaml", repo_root=tmp_path)
    assert [service.id for service in baseline_only.services] == ["mod-a", "mod-b"]


def test_config_without_local_file_is_unchanged(tmp_path):
    path = write_baseline(tmp_path)
    merged = load_config(path, repo_root=tmp_path, local_path=tmp_path / "not-there.yaml")
    config = load_config(path, repo_root=tmp_path)

    assert [service.id for service in merged.services] == [service.id for service in config.services]
    assert merged.warnings == config.warnings
    # 本地文件不存在不是警告：这才是常态（没人改过条目）。
    assert merged.warnings == ()


def test_config_parses_icon_and_legend(tmp_path):
    config = load_config(write_baseline(tmp_path), repo_root=tmp_path)
    mod_a = config.by_id("mod-a")

    assert mod_a.icon == "rocket"
    assert [(item.title, item.image) for item in mod_a.legend] == [("首页", "mod-a/home.png")]
    assert mod_a.legend[0].title == "首页"


def test_config_bad_legend_items_are_skipped_with_warning(tmp_path):
    (tmp_path / "mod-a").mkdir()
    path = tmp_path / "services.yaml"
    path.write_text(
        """
services:
  - id: mod-a
    label: 甲
    legend:
      - title: 好的一条
        image: mod-a/ok.png
      - title: 缺图
      - 不是映射
    modes:
      api: {cwd: mod-a, cmd: x}
""",
        encoding="utf-8",
    )
    config = load_config(path, repo_root=tmp_path)

    assert [item.title for item in config.by_id("mod-a").legend] == ["好的一条"]
    assert any("legend 第 2 项缺少 title 或 image" in item for item in config.warnings)
    assert any("legend 第 3 项不是映射" in item for item in config.warnings)


def test_config_bad_legend_shape_is_warning(tmp_path):
    (tmp_path / "mod-a").mkdir()
    path = tmp_path / "services.yaml"
    path.write_text(
        """
services:
  - id: mod-a
    label: 甲
    legend: 不是列表
    modes:
      api: {cwd: mod-a, cmd: x}
""",
        encoding="utf-8",
    )
    config = load_config(path, repo_root=tmp_path)
    assert config.by_id("mod-a").legend == ()
    assert any("legend 必须是列表" in item for item in config.warnings)


def test_config_local_broken_entry_is_warning_not_fatal(tmp_path):
    path = write_baseline(tmp_path)
    local = tmp_path / "services.local.yaml"
    local.write_text(
        """
services:
  - id: mod-broken
    label: 缺 modes
  - id: mod-a
    label: 好的改动
    modes:
      api: {cwd: mod-a, cmd: x}
deleted:
  - mod-ghost
""",
        encoding="utf-8",
    )
    config = load_config(path, repo_root=tmp_path, local_path=local)

    assert [service.id for service in config.services] == ["mod-a", "mod-b"]
    assert config.services[0].label == "好的改动"
    assert any("本地改动第 1 项无法解析" in item for item in config.warnings)
    # 本地文件整体坏掉也只记警告，基线照常加载。
    local.write_text("services: 不是列表\n", encoding="utf-8")
    fallback = load_config(path, repo_root=tmp_path, local_path=local)
    assert [service.id for service in fallback.services] == ["mod-a", "mod-b"]
    assert any("已按纯基线加载" in item for item in fallback.warnings)
