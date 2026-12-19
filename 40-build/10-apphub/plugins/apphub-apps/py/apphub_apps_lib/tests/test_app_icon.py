"""应用安装图标端点：安装根内图片优先、安全限域、无图回退 exe 图标、精确绑定与 404。"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from apphub.plugin_sdk import CODE_NOT_FOUND, AppError, envelope
from apphub_apps_lib.http import build_apps_router
from apphub_apps_lib.deployments.usecase import DeploymentService
from apphub_apps_lib.outbound.app_paths import AppPaths
from apphub_apps_lib.outbound.sqlite_catalog.store import SqliteStore
from apphub_apps_lib.apps.usecase import AppService

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"app-image-icon"
EXE_ICON_BYTES = b"\x89PNG\r\n\x1a\n" + b"exe-extracted-icon"


def make_client(
    tmp_path: Path,
    *,
    icon_for_cmd=None,
    # 未注入时走路由内的本地只读兜底（与壳 /api/icon 同口径），
    # 测试不依赖壳的 exe_icon 模块。
    image_reader=None,
):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    paths = AppPaths(tmp_path / "data")
    apps = AppService(store, paths)
    deployments = DeploymentService(store, paths, reload_config=lambda: None)
    app = FastAPI()

    @app.exception_handler(AppError)
    async def on_app_error(_request, exc: AppError):
        return JSONResponse(envelope(exc.code, exc.message))

    app.include_router(
        build_apps_router(
            apps,
            paths,
            deployments,
            image_file_bytes=image_reader,
            icon_for_cmd=icon_for_cmd,
        ),
        prefix="/api/apps",
    )
    return TestClient(app), apps, store


def import_app(
    apps: AppService,
    path: Path,
    *,
    name: str,
    version: str = "1.0",
    icon: str = "",
    entry: str = "",
    kind: str = "reference",
) -> tuple[str, str]:
    payload = {
        "path": str(path),
        "kind": kind,
        "name": name,
        "version": version,
        "icon": icon,
    }
    if entry:
        payload["entry"] = entry
    result = apps.import_app(payload)
    return str(result["app"]["id"]), str(result["install"]["id"])


def test_install_icon_reads_image_inside_install_root(tmp_path):
    exe_calls: list[tuple] = []

    def fake_exe_icon(cmd, cwd=None):
        exe_calls.append((cmd, cwd))
        return EXE_ICON_BYTES

    client, apps, store = make_client(tmp_path, icon_for_cmd=fake_exe_icon)
    root = tmp_path / "demo"
    root.mkdir()
    (root / "demo.exe").write_bytes(b"MZ-dummy")
    (root / "icon.png").write_bytes(PNG_BYTES)
    (root / "icon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
    app_id, install_id = import_app(
        apps, root, name="Demo", icon="icon.png", entry="demo.exe"
    )

    # 相对路径与安装根内的绝对路径都允许
    for icon_value in ("icon.png", str(root / "icon.png")):
        store.execute(
            "UPDATE installs SET icon = ? WHERE id = ?", (icon_value, install_id)
        )
        resp = client.get(f"/api/apps/{app_id}/installs/{install_id}/icon")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("image/png")
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.content == PNG_BYTES
    # 有可用图片时不走 exe 图标
    assert exe_calls == []

    # SVG 照 /api/icon 口径加 CSP 沙箱头
    store.execute("UPDATE installs SET icon = ? WHERE id = ?", ("icon.svg", install_id))
    svg = client.get(f"/api/apps/{app_id}/installs/{install_id}/icon")
    assert svg.status_code == 200
    assert svg.headers["content-type"].startswith("image/svg+xml")
    assert svg.headers["content-security-policy"] == "script-src 'none'; style-src 'unsafe-inline'"


def test_install_icon_reads_image_without_injected_reader(tmp_path):
    """未注入 image_file_bytes 时，入站层用同口径的只读兜底仍能读安装根内图片。"""
    client, apps, _ = make_client(tmp_path, image_reader=None)
    root = tmp_path / "demo"
    root.mkdir()
    (root / "demo.exe").write_bytes(b"MZ")
    (root / "icon.png").write_bytes(PNG_BYTES)
    app_id, install_id = import_app(
        apps, root, name="Demo", icon="icon.png", entry="demo.exe"
    )
    resp = client.get(f"/api/apps/{app_id}/installs/{install_id}/icon")
    assert resp.status_code == 200
    assert resp.content == PNG_BYTES


def test_install_icon_rejects_unsafe_image_paths_and_falls_back_to_exe(tmp_path):
    state = {"enabled": False, "calls": []}

    def fake_exe_icon(cmd, cwd=None):
        state["calls"].append((cmd, cwd))
        return EXE_ICON_BYTES if state["enabled"] else None

    client, apps, store = make_client(tmp_path, icon_for_cmd=fake_exe_icon)
    root = tmp_path / "demo"
    root.mkdir()
    (root / "demo.exe").write_bytes(b"MZ")
    (root / "sub").mkdir()
    (root / "evil.txt").write_bytes(PNG_BYTES)
    # 安装根外的图片：任何越界引用都不能读到它
    (tmp_path / "outside.png").write_bytes(b"SECRET-OUTSIDE-IMAGE")
    (root / "sub" / "outside2.png").write_bytes(b"SECRET-NESTED-IMAGE")
    app_id, install_id = import_app(
        apps, root, name="Demo", entry="demo.exe", icon="../outside.png"
    )

    bad_icons = [
        "../outside.png",
        "sub/../../outside.png",
        str(tmp_path / "outside.png"),
        "https://example.test/icon.png",
        "http://example.test/icon.png",
        "file:///C:/Windows/win.ini",
        "//server/share/icon.png",
        "\\\\server\\share\\icon.png",
        "C:relative.png",
        "evil.txt",
    ]
    for bad_icon in bad_icons:
        store.execute(
            "UPDATE installs SET icon = ? WHERE id = ?", (bad_icon, install_id)
        )
        # 拿不到 exe 图标时返回 404，且绝不能读到根外/非图片内容
        state["enabled"] = False
        missing = client.get(f"/api/apps/{app_id}/installs/{install_id}/icon")
        assert missing.status_code == 404, bad_icon
        assert missing.json()["code"] == CODE_NOT_FOUND
        assert b"SECRET" not in missing.content
        # 有实际 exe 时回退到 exe 自身图标，不读取非法图片路径
        state["enabled"] = True
        fallback = client.get(f"/api/apps/{app_id}/installs/{install_id}/icon")
        assert fallback.status_code == 200, bad_icon
        assert fallback.content == EXE_ICON_BYTES

    # exe 图标回调收到的是安装根内实际 exe 的带引号路径
    expected_exe = str((root / "demo.exe").resolve())
    assert state["calls"][-1][0] == f'"{expected_exe}"'
    assert state["calls"][-1][1] == str(root.resolve())


def test_install_icon_exact_binding_and_not_found(tmp_path):
    client, apps, store = make_client(tmp_path, icon_for_cmd=lambda *a, **k: None)
    root_a = tmp_path / "app-a"
    root_b = tmp_path / "app-b"
    root_a.mkdir()
    root_b.mkdir()
    (root_a / "a.exe").write_bytes(b"MZ")
    (root_a / "icon.png").write_bytes(PNG_BYTES)
    (root_b / "b.exe").write_bytes(b"MZ")
    (root_b / "icon.png").write_bytes(b"OTHER-APP-ICON")
    app_a, install_a = import_app(
        apps, root_a, name="AppA", icon="icon.png", entry="a.exe"
    )
    app_b, install_b = import_app(
        apps, root_b, name="AppB", icon="icon.png", entry="b.exe"
    )

    ok = client.get(f"/api/apps/{app_a}/installs/{install_a}/icon")
    assert ok.status_code == 200
    assert ok.content == PNG_BYTES

    # 跨应用、错安装、错应用、大小写不一致都不能命中
    for path in (
        f"/api/apps/{app_a}/installs/{install_b}/icon",
        f"/api/apps/{app_b}/installs/{install_a}/icon",
        f"/api/apps/no-such-app/installs/{install_a}/icon",
        f"/api/apps/{app_a}/installs/no-such-install/icon",
        f"/api/apps/{app_a.upper()}/installs/{install_a}/icon",
    ):
        resp = client.get(path)
        assert resp.status_code == 404, path
        assert resp.json()["code"] == CODE_NOT_FOUND

    # 安装记录图标为空时回退到应用级图标（仍必须在安装根内）
    store.execute("UPDATE installs SET icon = '' WHERE id = ?", (install_a,))
    app_level = client.get(f"/api/apps/{app_a}/installs/{install_a}/icon")
    assert app_level.status_code == 200
    assert app_level.content == PNG_BYTES

    # 安装目录/入口文件不存在 -> 404
    store.execute("UPDATE apps SET icon = '' WHERE id = ?", (app_a,))
    (root_a / "a.exe").unlink()
    missing_exe = client.get(f"/api/apps/{app_a}/installs/{install_a}/icon")
    assert missing_exe.status_code == 404
    assert missing_exe.json()["code"] == CODE_NOT_FOUND


def test_install_icon_prefers_entry_exe_and_handles_launcher_and_single_file(tmp_path):
    calls: list[tuple] = []

    def fake_exe_icon(cmd, cwd=None):
        calls.append((cmd, cwd))
        return EXE_ICON_BYTES

    client, apps, _ = make_client(tmp_path, icon_for_cmd=fake_exe_icon)

    # 入口 .bat：取同目录同名的实际 exe，而不是执行 bat
    root = tmp_path / "launcher-app"
    root.mkdir()
    (root / "launch.bat").write_text("@echo off\n", encoding="utf-8")
    (root / "launch.exe").write_bytes(b"MZ")
    app_id, install_id = import_app(
        apps, root, name="Launcher", entry="launch.bat"
    )
    resp = client.get(f"/api/apps/{app_id}/installs/{install_id}/icon")
    assert resp.status_code == 200
    assert resp.content == EXE_ICON_BYTES
    assert calls[-1][0] == f'"{str((root / "launch.exe").resolve())}"'

    # 单文件引用安装：install_path 就是 exe 本身
    single = tmp_path / "tool.exe"
    single.write_bytes(b"MZ")
    app_id2, install_id2 = import_app(apps, single, name="Tool", version="2.0")
    resp2 = client.get(f"/api/apps/{app_id2}/installs/{install_id2}/icon")
    assert resp2.status_code == 200
    assert resp2.content == EXE_ICON_BYTES
    assert calls[-1][0] == f'"{str(single.resolve())}"'


def test_install_icon_returns_404_for_broken_install_paths(tmp_path):
    client, apps, store = make_client(tmp_path, icon_for_cmd=lambda *a, **k: None)
    root = tmp_path / "gone"
    root.mkdir()
    (root / "demo.exe").write_bytes(b"MZ")
    app_id, install_id = import_app(
        apps, root, name="Gone", entry="demo.exe"
    )
    # 把安装路径改成远端地址 / 空串 / 不存在的目录，都应安全回 404
    for bad_path in ("", "https://example.test/app", "\\\\server\\share\\app", str(tmp_path / "missing")):
        store.execute(
            "UPDATE installs SET install_path = ? WHERE id = ?", (bad_path, install_id)
        )
        resp = client.get(f"/api/apps/{app_id}/installs/{install_id}/icon")
        assert resp.status_code == 404, bad_path
        assert resp.json()["code"] == CODE_NOT_FOUND
