"""apphub-theme 插件后端集成测试（P5 Task 5.1）。

用真实内核对象组装最小宿主（OwnerRegistry 全套 + SettingsHub + 最小 host），
经 ModuleLoader 加载插件入口并调 `register(ctx)`，验证：
- manifest 结构与 settingsTabs/slots 声明；
- 字段级自定义校验器经 SettingsHub 挂载后，合法自定义变量 / data URI 图标可通过；
- 危险 CSS 值、非法变量名、非 data URI 图标一律 6010 且不落盘；
- schema 默认值可补全、ctx 失效后写入回 6029、dispose 清理校验器且幂等。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from apphub.adapters.outbound.credentials import Credentials
from apphub.adapters.outbound.pluginhost.module_loader import ModuleLoader
from apphub.application.pluginhost.capabilities import CapabilityRegistry
from apphub.application.pluginhost.context import PluginActivation, PluginContext
from apphub.application.pluginhost.event_bus import EventBus
from apphub.application.pluginhost.manifest import parse_manifest
from apphub.application.pluginhost.registry import OwnerRegistry, RouteRegistry, ServiceRegistry
from apphub.application.pluginhost.settings_hub import SettingsHub
from apphub.application.pluginhost.slots import SlotRegistry
from apphub.application.shared.errors import CODE_BAD_REQUEST, CODE_PLUGIN_STATE, AppError

APP_ROOT = Path(__file__).resolve().parents[4]
PLUGIN_DIR = APP_ROOT / "plugins" / "apphub-theme"
MANIFEST_PATH = PLUGIN_DIR / "manifest.json"
PYTHON_ENTRY = "py/apphub_theme_lib/plugin.py"
PLUGIN_ID = "apphub-theme"


class _MinimalHost:
    """PluginContext 需要的最小宿主面（契约 §4.5）。"""

    def __init__(self, tmp_path: Path) -> None:
        self.host_paths = {
            "config_dir": str(tmp_path / "config"),
            "data_root": str(tmp_path / "data"),
            "repo_root": str(tmp_path),
            "plugins_dir": str(tmp_path / "plugins"),
        }
        self.settings_hub = SettingsHub(
            tmp_path / "plugin-data", Credentials(tmp_path / "credentials.json")
        )
        self.platform_facade = None
        self.routes = RouteRegistry()
        self.services = ServiceRegistry()
        self.capabilities = CapabilityRegistry()
        self.slots = SlotRegistry()
        self.event_bus = EventBus()
        self.registry = OwnerRegistry(
            routes=self.routes,
            services=self.services,
            capabilities=self.capabilities,
            slots=self.slots,
            event_bus=self.event_bus,
        )

    def official_prefixes(self, plugin_id: str) -> tuple[str, ...]:
        return ()


def _manifest_raw() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


@pytest.fixture()
def env(tmp_path: Path):
    raw = _manifest_raw()
    host = _MinimalHost(tmp_path)
    # 按真实运行期做法：manifest 里的 settings schema 先登记，默认值由 Hub 补齐；
    # 字段级深度校验器则由插件 register(ctx) 自己登记。
    host.settings_hub.register_schema(PLUGIN_ID, raw["contributes"]["settingsTabs"][0]["schema"])

    loader = ModuleLoader()
    module = loader.load(PLUGIN_ID, PLUGIN_DIR, PYTHON_ENTRY)
    activation = PluginActivation(PLUGIN_ID)
    ctx = PluginContext(plugin_id=PLUGIN_ID, activation=activation, host=host)
    activation.ctx = ctx
    dispose = module.register(ctx)
    activation.dispose = dispose
    assert callable(dispose)

    bundle = SimpleNamespace(
        host=host,
        loader=loader,
        module=module,
        activation=activation,
        ctx=ctx,
        dispose=dispose,
        settings_hub=host.settings_hub,
    )
    try:
        yield bundle
    finally:
        host.registry.dispose_owner(PLUGIN_ID, plugin_dispose=dispose)
        loader.unload_all()


def _settings_file(tmp_path: Path) -> Path:
    return tmp_path / "plugin-data" / PLUGIN_ID / "settings.json"


# ---------------------------------------------------------------- manifest
def test_manifest_parses_and_declares_expected_contributions():
    manifest = parse_manifest(_manifest_raw(), dir_name=f"{PLUGIN_ID}@1.0.0")

    assert manifest.schema == 1
    assert manifest.id == PLUGIN_ID
    assert manifest.name == "皮肤样式"
    assert manifest.version == "1.0.0"
    assert manifest.api_version == "1"
    assert manifest.activation == "startup"
    assert manifest.permissions == ()
    assert manifest.entries == {"python": PYTHON_ENTRY, "web": "web/index.mjs"}

    # 无导航、无路由、无能力；只有 1 个设置 Tab 与 1 个顶栏动作槽位。
    assert manifest.nav == []
    assert manifest.routes == []
    assert manifest.capabilities == []
    assert len(manifest.settings_tabs) == 1
    assert len(manifest.slots) == 1

    tab = manifest.settings_tabs[0]
    assert (tab.id, tab.title, tab.icon, tab.order, tab.mode, tab.component_export) == (
        PLUGIN_ID,
        "皮肤样式",
        "sun",
        20.0,
        "component",
        "Settings",
    )
    fields = tab.schema["fields"]
    assert set(fields) == {
        "app_title",
        "app_subtitle",
        "logo",
        "theme_mode",
        "active_skin_id",
        "custom_tokens",
    }
    assert fields["app_title"] == {"type": "string", "default": "部署中枢", "maxLength": 60}
    assert fields["app_subtitle"] == {
        "type": "string",
        "default": "apphub · 部署与运行保障",
        "maxLength": 80,
    }
    assert fields["logo"] == {"type": "string", "default": "", "maxLength": 400000}
    assert fields["theme_mode"]["default"] == "auto"
    assert fields["theme_mode"]["options"] == ["auto", "light", "dark"]
    assert fields["active_skin_id"] == {"type": "string", "default": ""}
    assert fields["custom_tokens"] == {"type": "object", "default": {}}

    slot = manifest.slots[0]
    assert (slot.slot, slot.mode, slot.priority, slot.entry_mode, slot.component_export) == (
        "shell.topbar.actions",
        "append",
        10.0,
        "component",
        "ThemeButton",
    )
    assert (PLUGIN_DIR / PYTHON_ENTRY).is_file()


# ---------------------------------------------------------------- schema 默认值
def test_schema_defaults_complete_snapshot(env):
    snapshot = env.settings_hub.get_snapshot(PLUGIN_ID)
    values = snapshot["values"]
    assert values["app_title"] == "部署中枢"
    assert values["app_subtitle"] == "apphub · 部署与运行保障"
    assert values["logo"] == ""
    assert values["theme_mode"] == "auto"
    assert values["active_skin_id"] == ""
    assert values["custom_tokens"] == {}
    # 只读快照不应顺手创建 settings.json
    assert set(snapshot["schemaDef"]) == set(_manifest_raw()["contributes"]["settingsTabs"][0]["schema"]["fields"])


# ---------------------------------------------------------------- 合法值通过
def test_valid_custom_tokens_and_logo_are_saved(env, tmp_path: Path):
    saved = env.settings_hub.save(
        PLUGIN_ID,
        {
            "custom_tokens": {
                "--color-bg": "#ffffff",
                "--color-accent": "rgba(27, 108, 128, 0.85)",
                "--radius": "8px",
                "--opacity": "0.5",
                "--font-sans": '"Segoe UI", "微软雅黑", sans-serif',
            }
        },
    )
    assert saved["values"]["custom_tokens"]["--color-bg"] == "#ffffff"
    assert saved["values"]["custom_tokens"]["--radius"] == "8px"
    assert _settings_file(tmp_path).is_file()

    # 合法 base64 data URI 图标可通过；空串表示回内置图标。
    logo_png = "data:image/png;base64,iVBORw0KGgo="
    saved_logo = env.settings_hub.save(PLUGIN_ID, {"logo": logo_png})
    assert saved_logo["values"]["logo"] == logo_png
    assert env.settings_hub.save(PLUGIN_ID, {"logo": ""})["values"]["logo"] == ""

    # 品牌文本正常保存
    brand = env.settings_hub.save(PLUGIN_ID, {"app_title": "运维中枢", "app_subtitle": "apphub"})
    assert brand["values"]["app_title"] == "运维中枢"
    assert brand["values"]["app_subtitle"] == "apphub"


@pytest.mark.parametrize(
    "tokens",
    [
        {"--x": "url(http://evil)"},
        {"--x": "red; expression(alert(1))"},
        {"--x": "javascript:alert(1)"},
        {"--x": "@import url(x)"},
        {"--x": "rgb(0,0,0) } body { color: red"},
        {"--x": "calc(1px + 2px)"},
        {"--x": 12},
        {"color": "#ffffff"},
        {"--Color-Bg": "#ffffff"},
        {"--x": ""},
    ],
)
def test_unsafe_custom_tokens_rejected_with_6010(env, tmp_path: Path, tokens):
    before = env.settings_hub.get_snapshot(PLUGIN_ID)["revision"]
    with pytest.raises(AppError) as excinfo:
        env.settings_hub.save(PLUGIN_ID, {"custom_tokens": tokens})
    assert excinfo.value.code == CODE_BAD_REQUEST
    assert excinfo.value.field == "custom_tokens"
    assert "外观自定义变量不合法" in excinfo.value.message
    # 校验失败不落盘、不涨 revision
    assert env.settings_hub.get_snapshot(PLUGIN_ID)["revision"] == before
    assert not _settings_file(tmp_path).exists()


def test_custom_tokens_must_be_object(env):
    with pytest.raises(AppError) as excinfo:
        env.settings_hub.save(PLUGIN_ID, {"custom_tokens": ["--x", "#fff"]})
    assert excinfo.value.code == CODE_BAD_REQUEST
    assert excinfo.value.field == "custom_tokens"


@pytest.mark.parametrize(
    "logo",
    [
        "http://evil/logo.png",
        "data:image/png;base64",  # 缺少逗号与内容
        "data:image/png;base64,",  # 空载荷
        "data:text/html;base64,PGh0bWw+",
        "data:image/svg+xml,%3Csvg%3E%3C/svg%3E",  # 非 base64
        "data:image/png;base64,AAA\n<script>",
        "data:image/png;base64," + "A" * 400000,  # 超长
    ],
    # 显式短 id：默认参数 id 会把 40 万字符的 logo 塞进环境变量，
    # Windows 下超过 32767 字符上限会让 pytest 在 setup 阶段直接抛 ValueError。
    ids=[
        "http-url",
        "missing-comma",
        "empty-payload",
        "text-html",
        "svg-not-base64",
        "newline-script",
        "oversized",
    ],
)
def test_invalid_logo_rejected_with_6010(env, logo):
    with pytest.raises(AppError) as excinfo:
        env.settings_hub.save(PLUGIN_ID, {"logo": logo})
    assert excinfo.value.code == CODE_BAD_REQUEST
    assert excinfo.value.field == "logo"
    # 超长值会先被 schema maxLength 拦下，其余走插件校验器。
    assert "页签图标不合法" in excinfo.value.message or "超过最大长度" in excinfo.value.message


def test_brand_text_control_chars_and_length_rejected(env):
    for patch, field in (
        ({"app_title": "部署\n中枢"}, "app_title"),
        ({"app_subtitle": "副标题\t带制表符"}, "app_subtitle"),
        ({"app_title": "x" * 61}, "app_title"),
        ({"app_subtitle": "x" * 81}, "app_subtitle"),
        ({"app_title": 123}, "app_title"),
    ):
        with pytest.raises(AppError) as excinfo:
            env.settings_hub.save(PLUGIN_ID, patch)
        assert excinfo.value.code == CODE_BAD_REQUEST
        assert excinfo.value.field == field


# ---------------------------------------------------------------- 校验器生命周期
def test_dispose_clears_validators_idempotently(env, tmp_path: Path):
    hub = env.settings_hub
    env.dispose()
    env.dispose()  # 幂等

    # 校验器随插件 dispose 一起撤掉：此后宿主不再拦危险值（插件已停用，不再提供该约束）
    saved = hub.save(PLUGIN_ID, {"custom_tokens": {"--x": "url(http://evil)"}, "logo": "not-a-data-uri"})
    assert saved["values"]["custom_tokens"]["--x"] == "url(http://evil)"
    assert saved["values"]["logo"] == "not-a-data-uri"


def test_register_validator_overrides_same_field(env, tmp_path: Path):
    # 同一 plugin+field 重登记覆盖：后登记的校验器生效
    seen: list[object] = []

    def custom(value):
        seen.append(value)
        raise AppError(CODE_BAD_REQUEST, "覆盖后的校验器生效", field="custom_tokens")

    env.settings_hub.register_validator(PLUGIN_ID, "custom_tokens", custom)
    with pytest.raises(AppError) as excinfo:
        env.settings_hub.save(PLUGIN_ID, {"custom_tokens": {"--color-bg": "#ffffff"}})
    assert excinfo.value.message == "覆盖后的校验器生效"
    assert seen == [{"--color-bg": "#ffffff"}]
    assert not _settings_file(tmp_path).exists()


def test_non_callable_validator_rejected(env):
    with pytest.raises(AppError) as excinfo:
        env.settings_hub.register_validator(PLUGIN_ID, "logo", "not-callable")  # type: ignore[arg-type]
    assert excinfo.value.code == CODE_BAD_REQUEST


# ---------------------------------------------------------------- ctx 失效
def test_invalid_ctx_rejects_save_settings_with_6029(env):
    env.activation.valid = False
    with pytest.raises(AppError) as excinfo:
        env.ctx.save_settings({"app_title": "迟到写入"})
    assert excinfo.value.code == CODE_PLUGIN_STATE

    # ctx 失效不影响宿主侧已有校验器本身（清理由 dispose 负责）
    with pytest.raises(AppError) as excinfo:
        env.settings_hub.save(PLUGIN_ID, {"custom_tokens": {"--x": "url(http://evil)"}})
    assert excinfo.value.code == CODE_BAD_REQUEST
