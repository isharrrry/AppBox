"""DingTalkClient 对真实 dws 返回信封形状的解析测试（用录制形状，不连外网）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from apphub.application.shared.errors import CODE_REPO_AUTH, AppError
from apphub_apps_lib.dingtalk.runner import _raise_if_failed
from apphub_apps_lib.dingtalk.service import DingTalkClient


class _ScriptedRunner:
    available = True
    display_path = "scripted"

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def isolated_env(self, account_dir: Path) -> dict:
        return {"DWS_CONFIG_DIR": str(account_dir / "dws")}

    def run_json(self, args, *, env, cwd=None, timeout=30.0):
        self.calls.append({"kind": "json", "args": list(args), "cwd": cwd})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, dict) and response.get("ok") is False:
            _raise_if_failed(response, 1)
        return response

    def run_raw_json(self, args, *, env, cwd=None, timeout=30.0):
        self.calls.append({"kind": "raw", "args": list(args), "cwd": cwd})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def test_list_spaces_parses_wiki_space_list_shape(tmp_path):
    runner = _ScriptedRunner(
        [
            {
                "success": True,
                "result": {
                    "items": [
                        {
                            "spaceId": "3000000001",
                            "spaceName": "我的文件",
                            "spaceType": "mySpace",
                            "rootFolderId": "my-root",
                            "createTime": 1,
                            "modifyTime": 2,
                        }
                    ]
                },
            },
            {
                "success": True,
                "result": {
                    "items": [
                        {
                            "spaceId": "3000000002",
                            "spaceName": "示例软件空间",
                            "spaceType": "orgSpace",
                            "rootFolderId": "root-1",
                        }
                    ]
                },
            },
        ]
    )
    client = DingTalkClient(runner)  # type: ignore[arg-type]
    spaces = client.list_spaces(tmp_path)
    assert [item["space_id"] for item in spaces] == ["3000000001", "3000000002"]
    assert spaces[1]["root_folder_id"] == "root-1"
    assert spaces[1]["space_type"] == "orgSpace"


def test_inspect_and_download_url_parse_observed_dws_payloads(tmp_path):
    runner = _ScriptedRunner(
        [
            {
                "ok": True,
                "outcome": "success",
                "data": {
                    "complete": True,
                    "status": "success",
                    "steps": [{"status": "success", "tool": "get_file_info"}],
                    "data": {
                        "file": {
                            "fileId": "1YGl6Pm2Db8D4k9B9kACl8xLq0Ee4p79",
                            "name": "示例软件空间",
                            "type": "FOLDER",
                            "spaceId": "3000000002",
                        }
                    },
                },
            },
            {
                "success": True,
                "urlOnly": True,
                "nodeId": "zip-node",
                "downloadUrl": "https://download.example.invalid/zip-node?sig=1",
                "headers": {"X-Sign": "abc"},
                "fileName": "Demo_1.0.zip",
                "fileSize": 409970,
            },
        ]
    )
    client = DingTalkClient(runner)  # type: ignore[arg-type]
    info = client.inspect_node(tmp_path, "root-1")
    assert info["fileId"] == "1YGl6Pm2Db8D4k9B9kACl8xLq0Ee4p79"
    assert info["type"] == "FOLDER"
    url_info = client.download_url(tmp_path, "zip-node")
    assert url_info["url"].startswith("https://download.example.invalid/zip-node")
    assert url_info["headers"] == {"X-Sign": "abc"}
    assert url_info["file_size"] == 409970


def test_inspect_forbidden_maps_to_repo_auth(tmp_path):
    runner = _ScriptedRunner(
        [
            {
                "ok": False,
                "outcome": "failure",
                "error": {
                    "type": "api",
                    "subtype": "business_error",
                    "upstream_code": "forbidden.accessDenied",
                    "message": "您没有权限访问该文件，请联系文件所有者或空间管理员获取权限。",
                },
            }
        ]
    )
    client = DingTalkClient(runner)  # type: ignore[arg-type]
    with pytest.raises(AppError) as info:
        client.inspect_node(tmp_path, "root-deny")
    assert info.value.code == CODE_REPO_AUTH


def test_list_folder_accepts_real_partial_pagination_payload(tmp_path):
    payload = {
        "ok": False,
        "outcome": "failure",
        "error": {
            "type": "api",
            "subtype": "drive_pagination_pagination_unproven",
            "message": "list_files 分页未完成，已在第 1 页停止",
            "details": {
                "complete": False,
                "count": 2,
                "files": [
                    {"dentryId": "1", "name": "a.zip", "nodeId": "n1", "type": "FILE", "fileSize": 10},
                    {"dentryId": "2", "name": "b.zip", "nodeId": "n2", "type": "FILE", "fileSize": 20},
                ],
                "page": 1,
                "reason": "pagination_unproven",
                "status": "partial_success",
            },
        },
    }
    runner = _ScriptedRunner([(1, payload, "")])
    client = DingTalkClient(runner)  # type: ignore[arg-type]
    result = client.list_folder(tmp_path, "root-1")
    assert result["truncated"] is True
    assert [item["name"] for item in result["files"]] == ["a.zip", "b.zip"]


def test_upload_extracts_node_id_from_nested_file_shape(tmp_path):
    local = tmp_path / "Demo_1.0.zip"
    local.write_bytes(b"zip")
    runner = _ScriptedRunner(
        [
            {
                "ok": True,
                "outcome": "success",
                "data": {
                    "complete": True,
                    "status": "success",
                    "data": {"file": {"fileId": "uploaded-node", "name": "Demo_1.0.zip", "size": 3}},
                },
            }
        ]
    )
    client = DingTalkClient(runner)  # type: ignore[arg-type]
    result = client.upload_file(tmp_path, local, folder_id="f1", space_id="s1", remote_name="Demo_1.0.zip")
    assert result["node_id"] == "uploaded-node"
    assert result["name"] == "Demo_1.0.zip"
    call = runner.calls[0]
    assert call["cwd"] == tmp_path.resolve() or str(call["cwd"]) == str(tmp_path)
    assert "--folder" in call["args"] and "--space-id" in call["args"] and "--yes" in call["args"]
    assert "--file-name" in call["args"]
