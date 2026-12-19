"""apphub 清单性能基准：旧 YAML 解析/导出、缓存命中与刷新、打包目录列表规模。

用法：
    python tools/benchmark_apphub.py --sizes 100 1000 10000

只跑内存与本地临时文件，不访问网络。输出 JSON，便于与改动前基线或目标机结果对比。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import yaml  # noqa: E402

from apphub.application.services.config import load_config  # noqa: E402
from apphub.application.services.service_store import ServiceStore  # noqa: E402
from apphub.adapters.outbound.sqlite_catalog.store import SqliteStore  # noqa: E402
from apphub.yaml_compat import dump_yaml, load_yaml  # noqa: E402


def _entries(count: int) -> dict:
    return {
        "tick_interval_s": 3,
        "services": [
            {
                "id": f"svc-{i}",
                "label": f"示例服务 {i}",
                "group": "压测",
                "default_mode": "run",
                "modes": {
                    "run": {
                        "cwd": ".",
                        "cmd": f"python run.py --index {i}",
                        "ports": [6000 + (i % 1000)],
                    }
                },
            }
            for i in range(count)
        ],
    }


def _median_ms(fn, runs: int) -> float:
    fn()  # 预热
    samples = []
    for _ in range(runs):
        start = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - start) * 1000)
    return round(statistics.median(samples), 3)


def bench_size(count: int, runs: int) -> dict:
    payload = _entries(count)
    text = dump_yaml(payload)
    pure_text = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)
    result = {
        "count": count,
        "yaml_bytes": len(text.encode("utf-8")),
        "c_load_ms": _median_ms(lambda: load_yaml(text), runs),
        "c_dump_ms": _median_ms(lambda: dump_yaml(payload), runs),
        "pure_load_ms": _median_ms(lambda: yaml.safe_load(pure_text), runs),
        "pure_dump_ms": _median_ms(lambda: yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), runs),
    }
    with tempfile.TemporaryDirectory(prefix="apphub-bench-") as tmp:
        tmp_path = Path(tmp)
        baseline = tmp_path / "services.yaml"
        local = tmp_path / "services.local.yaml"
        baseline.write_text(text, encoding="utf-8")
        store = ServiceStore(baseline, local)
        result["store_cold_snapshot_ms"] = _median_ms(lambda: _fresh_snapshot(baseline, local), runs)
        result["store_cached_snapshot_ms"] = _median_ms(lambda: store.snapshot(), runs)
        result["load_config_ms"] = _median_ms(
            lambda: load_config(baseline, repo_root=tmp_path), runs
        )
    return result


def _fresh_snapshot(baseline: Path, local: Path) -> None:
    ServiceStore(baseline, local).snapshot()


def bench_catalog_db(count: int, runs: int) -> dict:
    """SQLite 目录库分页：10,000 条记录下取前 50 条的时间（不含网络与渲染）。"""
    with tempfile.TemporaryDirectory(prefix="apphub-catalog-") as tmp:
        store = SqliteStore(Path(tmp) / "apphub.sqlite3")
        now = time.time()
        rows = [
            (
                "src",
                f"app-{i:05d}",
                "1.0",
                f"示例应用 {i}",
                "压测" if i % 2 else "工具",
                f"描述 {i}",
                "run.exe",
                0,
                "1 MB",
                "",
                "{}",
                now,
            )
            for i in range(count)
        ]
        with store.transaction() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO source_catalog(source_id, app_key, version, name, category, "
                "description, init_file, item_type, size_text, icon, extra_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )

        def page() -> None:
            store.query(
                "SELECT * FROM source_catalog WHERE source_id = ? ORDER BY name LIMIT 50 OFFSET 0",
                ("src",),
            )

        result = {"count": count, "page_size": 50, "page_ms": _median_ms(page, runs)}
        store.close()
        return result


def main() -> None:
    parser = argparse.ArgumentParser(description="apphub 清单性能基准")
    parser.add_argument("--sizes", nargs="+", type=int, default=[100, 1000, 10000])
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--catalog-size", type=int, default=10000)
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    report = {
        "python": sys.version.split()[0],
        "pyyaml": yaml.__version__,
        "with_libyaml": bool(getattr(yaml, "__with_libyaml__", False)),
        "results": [bench_size(size, max(1, args.runs)) for size in args.sizes],
        "catalog_db": bench_catalog_db(args.catalog_size, max(1, args.runs)),
    }
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
