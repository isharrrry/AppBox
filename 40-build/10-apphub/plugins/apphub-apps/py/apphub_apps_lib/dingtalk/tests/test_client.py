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
            {
                "success": True,
                "result": {
                    "spaces": [
                        {
                            "workspaceId": "ws-mine",
                            "name": "我的文档",
                            "spaceType": "myWikiSpace",
                        }
                    ]
                },
            },
            {
                "success": True,
                "result": {
                    "spaces": [
                        {
                            "workspaceId": "ws-project",
                            "name": "示例知识库",
                            "spaceType": "orgWikiSpace",
                        }
                    ]
                },
            },
        ]
    )
    client = DingTalkClient(runner)  # type: ignore[arg-type]
    spaces = client.list_spaces(tmp_path)
    assert [item["space_id"] for item in spaces] == [
        "3000000001",
        "3000000002",
        "ws-mine",
        "ws-project",
    ]
    assert spaces[1]["root_folder_id"] == "root-1"
    assert spaces[1]["space_type"] == "orgSpace"
    assert spaces[2]["space_type"] == "myWikiSpace"
    assert spaces[2]["space_name"] == "我的文档"
    assert spaces[2]["root_folder_id"] == ""
    assert spaces[3]["space_type"] == "orgWikiSpace"
    assert spaces[3]["space_name"] == "示例知识库"
    assert spaces[3]["root_folder_id"] == ""
    assert [call["args"][4] for call in runner.calls] == [
        "mySpace",
        "orgSpace",
        "myWikiSpace",
        "orgWikiSpace",
    ]


def test_list_spaces_parses_real_wiki_spaces_key(tmp_path):
    """真实 dws 的知识库列表返回顶层 wikiSpaces（workspaceId/name，无 rootFolderId）。"""
    runner = _ScriptedRunner(
        [
            {"success": True, "result": {"items": []}},
            {"success": True, "result": {"items": []}},
            {
                "hasMore": False,
                "success": True,
                "wikiSpaces": [{"workspaceId": "my-ws", "name": "我的文档"}],
            },
            {
                "hasMore": False,
                "success": True,
                "wikiSpaces": [
                    {"workspaceId": "ws-project", "name": "示例知识库"},
                    {"workspaceId": "ws-empty", "name": "空知识库"},
                ],
            },
        ]
    )
    client = DingTalkClient(runner)  # type: ignore[arg-type]
    spaces = client.list_spaces(tmp_path)
    assert [item["space_id"] for item in spaces] == ["my-ws", "ws-project", "ws-empty"]
    assert spaces[0]["space_type"] == "myWikiSpace"
    assert spaces[0]["space_name"] == "我的文档"
    assert spaces[1]["space_type"] == "orgWikiSpace"
    assert spaces[1]["space_name"] == "示例知识库"
    assert spaces[1]["root_folder_id"] == ""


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
    assert "--workspace" not in call["args"]
    assert "--file-name" in call["args"]


def test_list_wiki_folder_concatenates_extension_and_paginates(tmp_path):
    first_page = {
        "ok": True,
        "data": {
            "nodes": [
                {"nodeId": "folder-1", "name": "项目管理", "nodeType": "folder"},
                {
                    "nodeId": "zip-1",
                    "name": "DemoApp_1.2.3",
                    "nodeType": "file",
                    "extension": "zip",
                },
                {
                    "nodeId": "yml-1",
                    "name": "DemoApp_1.2.3",
                    "nodeType": "file",
                    "extension": "yml",
                },
                {
                    "nodeId": "full-1",
                    "name": "DemoApp_1.2.3.yml",
                    "nodeType": "file",
                    "extension": "yml",
                },
            ],
            "hasMore": True,
            "nextCursor": "page-2",
        },
    }
    second_page = {
        "success": True,
        "result": {
            "nodes": [
                {
                    "nodeId": "zip-2",
                    "name": "OtherApp_2.0",
                    "nodeType": "file",
                    "extension": "zip",
                }
            ],
            "hasMore": False,
        },
    }
    runner = _ScriptedRunner([(0, first_page, ""), (0, second_page, "")])
    client = DingTalkClient(runner)  # type: ignore[arg-type]
    result = client.list_wiki_folder(tmp_path, "ws-project", "folder-parent")
    assert result["truncated"] is False
    assert result["pages"] == 2
    assert [item["name"] for item in result["files"]] == [
        "项目管理",
        "DemoApp_1.2.3.zip",
        "DemoApp_1.2.3.yml",
        "DemoApp_1.2.3.yml",
        "OtherApp_2.0.zip",
    ]
    assert [item["type"] for item in result["files"]] == ["FOLDER", "FILE", "FILE", "FILE", "FILE"]
    first_args = runner.calls[0]["args"]
    assert first_args[:8] == [
        "wiki",
        "node",
        "list",
        "--workspace",
        "ws-project",
        "--folder",
        "folder-parent",
        "--limit",
    ]
    assert "--cursor" not in first_args
    assert "--cursor" in runner.calls[1]["args"]
    assert runner.calls[1]["args"][runner.calls[1]["args"].index("--cursor") + 1] == "page-2"

    # 知识库根目录不传 --folder。
    root_runner = _ScriptedRunner(
        [
            (
                0,
                {
                    "ok": True,
                    "data": {"nodes": [], "hasMore": False, "nextCursor": ""},
                },
                "",
            )
        ]
    )
    DingTalkClient(root_runner).list_wiki_folder(tmp_path, "ws-project", "")
    assert "--folder" not in root_runner.calls[0]["args"]


def test_wiki_upload_create_delete_commands_use_workspace(tmp_path):
    local = tmp_path / "Demo_1.0.zip"
    local.write_bytes(b"zip")
    runner = _ScriptedRunner(
        [
            {"ok": True, "data": {"file": {"nodeId": "new-node", "name": "Demo_1.0.zip"}}},
            {"ok": True, "data": {"file": {"nodeId": "old-node", "name": "Demo_1.0.zip"}}},
            {"success": True, "nodeId": "dir-new", "workspaceId": "ws-project"},
            {"success": True},
        ]
    )
    client = DingTalkClient(runner)  # type: ignore[arg-type]

    uploaded = client.upload_file(
        tmp_path,
        local,
        folder_id="folder-1",
        space_id="ws-project",
        remote_name="Demo_1.0.zip",
        space_type="orgWikiSpace",
    )
    assert uploaded["node_id"] == "new-node"
    upload_args = runner.calls[0]["args"]
    assert "drive" in upload_args and "+upload" in upload_args
    assert upload_args[upload_args.index("--folder") + 1] == "folder-1"
    assert upload_args[upload_args.index("--workspace") + 1] == "ws-project"
    assert "--space-id" not in upload_args

    overwritten = client.upload_file(
        tmp_path,
        local,
        space_id="ws-project",
        remote_name="Demo_1.0.zip",
        overwrite_node_id="old-node",
        space_type="orgWikiSpace",
    )
    assert overwritten["node_id"] == "old-node"
    overwrite_args = runner.calls[1]["args"]
    assert overwrite_args[overwrite_args.index("--node") + 1] == "old-node"
    assert overwrite_args[overwrite_args.index("--workspace") + 1] == "ws-project"
    assert "--folder" not in overwrite_args
    assert "--space-id" not in overwrite_args

    created = client.create_folder(
        tmp_path,
        "归档",
        folder_id="folder-1",
        space_id="ws-project",
        space_type="orgWikiSpace",
    )
    assert created["node_id"] == "dir-new"
    assert runner.calls[2]["args"][:10] == [
        "wiki",
        "node",
        "create",
        "--workspace",
        "ws-project",
        "--name",
        "归档",
        "--type",
        "folder",
        "--folder",
    ]
    assert runner.calls[2]["args"][10] == "folder-1"

    client.delete_node(
        tmp_path,
        "node-1",
        space_id="ws-project",
        space_type="orgWikiSpace",
    )
    assert runner.calls[3]["args"][:8] == [
        "wiki",
        "node",
        "delete",
        "--workspace",
        "ws-project",
        "--node",
        "node-1",
        "--yes",
    ]


def test_inspect_node_accepts_lowercase_nodetype_and_workspace(tmp_path):
    runner = _ScriptedRunner(
        [
            {
                "ok": True,
                "data": {
                    "data": {
                        "file": {
                            "nodeId": "n-1",
                            "name": "项目管理",
                            "nodeType": "folder",
                            "ws": "ws-project",
                        }
                    }
                },
            }
        ]
    )
    client = DingTalkClient(runner)  # type: ignore[arg-type]
    info = client.inspect_node(tmp_path, "n-1")
    assert info["type"] == "FOLDER"
    assert info["nodeType"] == "folder"
    assert info["spaceId"] == "ws-project"
    assert info["fileId"] == "n-1"
