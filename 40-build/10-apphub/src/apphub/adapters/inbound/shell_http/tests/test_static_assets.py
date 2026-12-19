"""插件静态资源测试（计划 §4.10）：状态门禁、目录自洽、后缀白名单与安全响应头。"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from apphub.adapters.inbound.shell_http import create_shell_app
from apphub.application.shared.errors import CODE_PLUGIN_NOT_FOUND, AppError

JS_BYTES = b"export const answer = 42;\n"
SVG_BYTES = b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"
VIDEO_BYTES = b"\x1aE\xdf\xa3fake-webm-bytes"
CSS_BYTES = b"body { color: #123456; }\n"


class NoAuthSettings:
    enabled = False


class StaticRuntime:
    """静态资源端点需要的最小 runtime：plugins_dir + 运行态 + get_plugin。"""

    def __init__(self, plugins_dir: Path):
        self.plugins_dir = plugins_dir
        self.states: dict[str, str] = {}
        self.infos: dict[str, dict] = {}

    def set_state(
        self,
        plugin_id: str,
        state: str,
        *,
        enabled: bool | None = None,
        version: str | None = None,
    ) -> None:
        self.states[plugin_id] = state
        info = dict(self.infos.get(plugin_id, {"id": plugin_id}))
        info["status"] = state
        if enabled is not None:
            info["enabled"] = enabled
        if version is not None:
            info["version"] = version
        self.infos[plugin_id] = info

    def plugin_state(self, plugin_id: str) -> str:
        return self.states.get(plugin_id, "")

    def get_plugin(self, plugin_id: str) -> dict:
        if plugin_id not in self.infos:
            raise AppError(CODE_PLUGIN_NOT_FOUND, f"插件不存在：{plugin_id}", field="plugin_id")
        return dict(self.infos[plugin_id])


def write_package(
    plugins_dir: Path,
    *,
    plugin_id: str = "demo-plugin",
    version: str = "1.0.0",
    dir_name: str | None = None,
    manifest_id: str | None = None,
    manifest_version: str | None = None,
    with_python: bool = False,
) -> Path:
    directory_name = dir_name or f"{plugin_id}@{version}"
    pkg = plugins_dir / directory_name
    web = pkg / "web"
    (web / "sub").mkdir(parents=True, exist_ok=True)
    entries = {"web": "web/index.mjs"}
    if with_python:
        (pkg / "py" / "demo_lib").mkdir(parents=True, exist_ok=True)
        (pkg / "py" / "demo_lib" / "plugin.py").write_text("def register(ctx):\n    return None\n", encoding="utf-8")
        entries["python"] = "py/demo_lib/plugin.py"
    manifest = {
        "schema": 1,
        "id": manifest_id or plugin_id,
        "name": "演示插件",
        "version": manifest_version or version,
        "apiVersion": "1",
        "entries": entries,
        "activation": "on-demand",
        "contributes": {},
    }
    (pkg / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    (web / "index.mjs").write_bytes(JS_BYTES)
    (web / "style.css").write_bytes(CSS_BYTES)
    (web / "icon.svg").write_bytes(SVG_BYTES)
    (web / "clip.webm").write_bytes(VIDEO_BYTES)
    (web / "sub" / "app.js").write_text("console.log('sub');", encoding="utf-8")
    # 这些文件故意放在 web/ 里：即使存在也必须被白名单挡掉。
    (web / "data.json").write_text('{"secret":"JSON-LEAK"}', encoding="utf-8")
    (web / "evil.py").write_text("SECRET = 'PY-LEAK'\n", encoding="utf-8")
    (web / "config.yaml").write_text("secret: YAML-LEAK\n", encoding="utf-8")
    (web / "notes.toml").write_text("secret = 'TOML-LEAK'\n", encoding="utf-8")
    (web / ".hidden.js").write_text("HIDDEN-LEAK", encoding="utf-8")
    # 包根与包外的敏感文件：任何越界路径都不能读到。
    (pkg / "secret.txt").write_text("PACKAGE-ROOT-LEAK", encoding="utf-8")
    (plugins_dir.parent / "outside-secret.txt").write_text("OUTSIDE-LEAK", encoding="utf-8")
    return pkg


def make_client(tmp_path: Path):
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    runtime = StaticRuntime(plugins_dir)
    app = create_shell_app(console_settings=NoAuthSettings(), runtime=runtime)
    return TestClient(app, follow_redirects=False), runtime, plugins_dir


def test_active_plugin_assets_served_with_nosniff_and_svg_csp(tmp_path):
    client, runtime, plugins_dir = make_client(tmp_path)
    write_package(plugins_dir, with_python=True)
    runtime.set_state("demo-plugin", "active", enabled=True, version="1.0.0")

    js = client.get("/plugin-assets/demo-plugin@1.0.0/index.mjs")
    assert js.status_code == 200
    assert js.content == JS_BYTES
    assert js.headers["content-type"].startswith("text/javascript")
    assert js.headers["x-content-type-options"] == "nosniff"
    assert js.headers["cache-control"] == "no-cache"

    sub = client.get("/plugin-assets/demo-plugin@1.0.0/sub/app.js")
    assert sub.status_code == 200
    assert sub.headers["content-type"].startswith("text/javascript")
    assert sub.headers["x-content-type-options"] == "nosniff"

    css = client.get("/plugin-assets/demo-plugin@1.0.0/style.css")
    assert css.status_code == 200
    assert css.content == CSS_BYTES
    assert css.headers["content-type"].startswith("text/css")

    svg = client.get("/plugin-assets/demo-plugin@1.0.0/icon.svg")
    assert svg.status_code == 200
    assert svg.content == SVG_BYTES
    assert svg.headers["content-type"].startswith("image/svg+xml")
    assert svg.headers["x-content-type-options"] == "nosniff"
    assert svg.headers["content-security-policy"] == "script-src 'none'; style-src 'unsafe-inline'"

    # 离线媒体资源：插件自带视频/音频也走同一套白名单（video/webm + nosniff）
    webm = client.get("/plugin-assets/demo-plugin@1.0.0/clip.webm")
    assert webm.status_code == 200
    assert webm.content == VIDEO_BYTES
    assert webm.headers["content-type"].startswith("video/webm")
    assert webm.headers["x-content-type-options"] == "nosniff"
    assert webm.headers["accept-ranges"] == "bytes"

    # 音视频拖动进度条依赖 Range/206；不能每次整文件读入再返回 200。
    ranged = client.get(
        "/plugin-assets/demo-plugin@1.0.0/clip.webm",
        headers={"Range": "bytes=0-3"},
    )
    assert ranged.status_code == 206
    assert ranged.content == VIDEO_BYTES[:4]
    assert ranged.headers["content-range"].startswith("bytes 0-3/")


def test_python_plugin_only_served_when_active(tmp_path):
    client, runtime, plugins_dir = make_client(tmp_path)
    write_package(plugins_dir, with_python=True)
    url = "/plugin-assets/demo-plugin@1.0.0/index.mjs"

    for state in (
        "disabled",
        "pending_consent",
        "blocked_missing_dep",
        "blocked_duplicate",
        "incompatible",
        "safe_mode_skipped",
        "inactive",
        "error",
    ):
        runtime.set_state("demo-plugin", state, enabled=state in ("inactive", "error"), version="1.0.0")
        resp = client.get(url)
        assert resp.status_code == 404, state

    runtime.set_state("demo-plugin", "active", enabled=True, version="1.0.0")
    assert client.get(url).status_code == 200


def test_pure_web_plugin_served_when_enabled_inactive_but_disabled_404(tmp_path):
    client, runtime, plugins_dir = make_client(tmp_path)
    write_package(plugins_dir, plugin_id="pure-web", with_python=False)
    url = "/plugin-assets/pure-web@1.0.0/index.mjs"

    # on-demand 纯 web 插件：已启用但尚未被激活时也要能加载前端占位。
    runtime.set_state("pure-web", "inactive", enabled=True, version="1.0.0")
    assert client.get(url).status_code == 200

    runtime.set_state("pure-web", "inactive", enabled=False, version="1.0.0")
    assert client.get(url).status_code == 404

    runtime.set_state("pure-web", "disabled", enabled=False, version="1.0.0")
    assert client.get(url).status_code == 404


def test_whitelist_blocks_json_python_yaml_toml_and_hidden_files(tmp_path):
    client, runtime, plugins_dir = make_client(tmp_path)
    write_package(plugins_dir, with_python=True)
    runtime.set_state("demo-plugin", "active", enabled=True, version="1.0.0")
    base = "/plugin-assets/demo-plugin@1.0.0/"

    for path, marker in (
        ("data.json", b"JSON-LEAK"),
        ("evil.py", b"PY-LEAK"),
        ("config.yaml", b"YAML-LEAK"),
        ("notes.toml", b"TOML-LEAK"),
        (".hidden.js", b"HIDDEN-LEAK"),
    ):
        resp = client.get(base + path)
        assert resp.status_code == 404, path
        assert marker not in resp.content


def test_path_escape_attempts_are_rejected(tmp_path):
    client, runtime, plugins_dir = make_client(tmp_path)
    write_package(plugins_dir, with_python=True)
    runtime.set_state("demo-plugin", "active", enabled=True, version="1.0.0")
    base = "/plugin-assets/demo-plugin@1.0.0/"

    for suffix in (
        "../secret.txt",
        "sub/../../secret.txt",
        "../manifest.json",
        "%2e%2e%2fsecret.txt",
        "sub%2f..%2f..%2fsecret.txt",
        # 百分号编码让路径保持落在 /plugin-assets 路由内，真正走到服务端逃逸校验
        "%2e%2e/%2e%2e/outside-secret.txt",
    ):
        resp = client.get(base + suffix)
        assert resp.status_code == 404, suffix
        assert b"LEAK" not in resp.content

    # 未编码的 ../../ 会被 HTTP 客户端先行规范化成 /outside-secret.txt：
    # 此时根本不会命中静态路由（壳 404 转 envelope 6001），同样不能泄露任何内容。
    normalized = client.get(base + "../../outside-secret.txt")
    assert normalized.status_code != 200 or normalized.json()["code"] != 0
    assert b"LEAK" not in normalized.content


def test_dir_name_must_be_direct_child_with_consistent_manifest(tmp_path):
    client, runtime, plugins_dir = make_client(tmp_path)
    write_package(plugins_dir, with_python=False)
    runtime.set_state("demo-plugin", "active", enabled=True, version="1.0.0")

    # 不存在的版本目录
    assert client.get("/plugin-assets/demo-plugin@9.9.9/index.mjs").status_code == 404

    # 目录存在但 manifest 的 id@version 与目录名不一致 -> 自洽校验失败 404
    write_package(
        plugins_dir,
        dir_name="bad-dir@1.0.0",
        manifest_id="demo-plugin",
        manifest_version="1.0.0",
    )
    assert client.get("/plugin-assets/bad-dir@1.0.0/index.mjs").status_code == 404

    # 隐藏目录名直接拒绝
    assert client.get("/plugin-assets/.hidden@1.0.0/index.mjs").status_code == 404


def test_disable_takes_effect_immediately_and_old_version_is_rejected(tmp_path):
    client, runtime, plugins_dir = make_client(tmp_path)
    write_package(plugins_dir, with_python=True)
    url = "/plugin-assets/demo-plugin@1.0.0/index.mjs"

    runtime.set_state("demo-plugin", "active", enabled=True, version="1.0.0")
    assert client.get(url).status_code == 200

    # 禁用后同一个 URL 立刻 404（不做进程内缓存）
    runtime.set_state("demo-plugin", "disabled", enabled=False, version="1.0.0")
    assert client.get(url).status_code == 404

    # 新版本已激活时，旧版本目录不允许再被访问（防旧版本后门）
    runtime.set_state("demo-plugin", "active", enabled=True, version="1.1.0")
    assert client.get(url).status_code == 404
