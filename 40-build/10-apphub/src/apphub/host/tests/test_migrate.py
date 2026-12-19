"""旧目录迁移工具：可重入、冲突整批不写、保留旧目录、坏文件告警。"""

import json

from apphub.host.migrate import migrate


def _old_tree(tmp_path):
    old = tmp_path / "deploy-hub"
    (old / "config" / "notes" / "n1").mkdir(parents=True)
    (old / "config" / "services.yaml").write_text("services: []\n", encoding="utf-8")
    (old / "config" / "console-settings.json").write_text(
        json.dumps({"bind_host": "127.0.0.1", "bind_port": 5100}), encoding="utf-8"
    )
    (old / "config" / "notes" / "n1" / "note.md").write_text("正文", encoding="utf-8")
    (old / "logs").mkdir()
    (old / "logs" / "svc.log").write_text("日志", encoding="utf-8")
    (old / "config" / "runstate.json").write_text("{bad json", encoding="utf-8")
    return old


def test_dry_run_reports_without_writing(tmp_path):
    old = _old_tree(tmp_path)
    new = tmp_path / "apphub"
    result = migrate(old, new, dry_run=True)
    assert result["dry_run"] is True
    assert result["migrated"] is False
    assert "config/services.yaml" in result["copied"]
    assert any("runstate.json" in w for w in result["warnings"])
    assert not new.exists()


def test_migrate_is_reentrant_and_keeps_old_tree(tmp_path):
    old = _old_tree(tmp_path)
    new = tmp_path / "apphub"
    first = migrate(old, new)
    assert first["migrated"] is True
    assert (new / "config" / "notes" / "n1" / "note.md").read_text(encoding="utf-8") == "正文"
    assert (new / "logs" / "svc.log").is_file()
    assert (old / "config" / "services.yaml").is_file(), "旧目录不能被删除或改动"

    second = migrate(old, new)
    assert second["migrated"] is True
    assert second["copied"] == []
    assert "config/services.yaml" in second["identical"]


def test_conflict_blocks_whole_batch_unless_forced(tmp_path):
    old = _old_tree(tmp_path)
    new = tmp_path / "apphub"
    (new / "config").mkdir(parents=True)
    (new / "config" / "services.yaml").write_text("services: [different]\n", encoding="utf-8")

    blocked = migrate(old, new)
    assert blocked["migrated"] is False
    assert blocked["conflicts"] == ["config/services.yaml"]
    assert not (new / "logs" / "svc.log").exists(), "有冲突时整批不写"

    forced = migrate(old, new, force=True)
    assert forced["migrated"] is True
    assert (new / "config" / "services.yaml").read_text(encoding="utf-8") == "services: []\n"
    assert (new / "logs" / "svc.log").is_file()


def test_missing_old_dir_is_not_an_error(tmp_path):
    result = migrate(tmp_path / "no-such-deploy-hub", tmp_path / "apphub", dry_run=True)
    assert result["exists"] is False
    assert result["migrated"] is False
    assert result["conflicts"] == []
    assert any("不存在" in w for w in result["warnings"])
