"""传输任务的数据视图（字段名对齐 API 契约 §3）。"""

from __future__ import annotations


def transfer_view(row: dict) -> dict:
    return {
        "id": str(row.get("id") or ""),
        "source_id": str(row.get("source_id") or ""),
        "app_key": str(row.get("app_key") or ""),
        "version": str(row.get("version") or ""),
        "name": str(row.get("name") or ""),
        "kind": str(row.get("kind") or "download"),
        "state": str(row.get("state") or "queued"),
        "total_bytes": int(row.get("total_bytes") or 0),
        "received_bytes": int(row.get("received_bytes") or 0),
        "speed_bps": float(row.get("speed_bps") or 0.0),
        "error": str(row.get("error") or ""),
        # 取消已落库、残留路径尚未清空时退出，重启后仍需保留重试入口。
        "cleanup_pending": row.get("state") == "canceled" and (
            str(row.get("cleanup_paths_json") or "").strip() not in ("", "[]")
            or str(row.get("error") or "").strip().startswith("清理未完成")
        ),
        "install_id": str(row.get("install_id") or ""),
        "digest_expected": str(row.get("digest_expected") or ""),
        "digest_actual": str(row.get("digest_actual") or ""),
        "created_at": float(row.get("created_at") or 0.0),
        "updated_at": float(row.get("updated_at") or 0.0),
    }


__all__ = ["transfer_view"]
