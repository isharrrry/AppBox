"""清单加载：结构错误必须报 6007，且不半装配。"""

import pytest

from apphub_services_lib.services.config import load_config
from apphub.application.shared.errors import CODE_BAD_CONFIG, AppError


def write(tmp_path, text: str):
    path = tmp_path / "services.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_loads_modes_and_default_mode(tmp_path):
    (tmp_path / "mod-a").mkdir()
    path = write(
        tmp_path,
        """
tick_interval_s: 2
services:
  - id: mod-a
    label: 甲模块
    group: 演示
    default_mode: server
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
""",
    )
    config = load_config(path, repo_root=tmp_path)
    assert config.tick_interval_s == 2
    assert len(config.services) == 1
    service = config.services[0]
    assert service.default_mode == "server"
    assert set(service.modes) == {"server", "desktop"}
    assert service.modes["server"].ports == (5085,)
    assert service.modes["desktop"].ports == ()
    assert service.modes["desktop"].ports_fixed is True
    assert config.warnings == ()


def test_missing_cwd_is_warning_not_error(tmp_path):
    path = write(
        tmp_path,
        """
services:
  - id: mod-x
    modes:
      api:
        cwd: 还不存在
        cmd: echo hi
""",
    )
    config = load_config(path, repo_root=tmp_path)
    assert len(config.services) == 1
    assert any("工作目录不存在" in item for item in config.warnings)


@pytest.mark.parametrize(
    "body",
    [
        "services: []",
        "services:\n  - id: a\n    modes: {}\n",
        "services:\n  - id: a\n    default_mode: nope\n    modes:\n      api: {cwd: ., cmd: x}\n",
        "services:\n  - modes:\n      api: {cwd: ., cmd: x}\n",
    ],
)
def test_bad_config_raises_6007(tmp_path, body):
    path = write(tmp_path, body)
    with pytest.raises(AppError) as info:
        load_config(path, repo_root=tmp_path)
    assert info.value.code == CODE_BAD_CONFIG


def test_duplicate_id_rejected(tmp_path):
    path = write(
        tmp_path,
        """
services:
  - id: dup
    modes:
      api: {cwd: ., cmd: a}
  - id: dup
    modes:
      api: {cwd: ., cmd: b}
""",
    )
    with pytest.raises(AppError) as info:
        load_config(path, repo_root=tmp_path)
    assert info.value.code == CODE_BAD_CONFIG
    assert "重复" in info.value.message
