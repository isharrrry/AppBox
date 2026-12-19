"""插件扫描后的选择、依赖检查与拓扑排序（§4.3 启动步骤 5）。

规则：
- 同 id 多目录取最高可解析 semver，其余标 `blocked_duplicate`；
- `apiVersion` 主版本不等于宿主 `1` 标 `incompatible`（保留可见，不参与激活）；
- `requires.plugins` 缺依赖标 `blocked_missing_dep` 并列出缺谁；
- 依赖环上的插件标 `error` 并带 6030 诊断；
- 结果顺序确定：先依赖后自身，同层按 id 字典序。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from apphub.application.pluginhost import model as M


def parse_semver(version: str) -> tuple[int, int, int, tuple, str]:
    """返回可比较元组；构建号/预发布段按 semver 规则排在同版本正式版之前。"""
    text = str(version or "").strip()
    core, _, pre = text.partition("-")
    parts = core.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        raise ValueError(f"非法 semver：{version!r}")
    pre_tuple: tuple = ()
    if pre:
        segs = []
        for seg in pre.split("."):
            segs.append((0, int(seg)) if seg.isdigit() else (1, seg))
        pre_tuple = tuple(segs)
    # pre 为空（正式版）应排在带 pre 的版本之后：用 (pre == (), pre_tuple) 参与比较
    return (int(parts[0]), int(parts[1]), int(parts[2]), 1 if not pre else 0, pre_tuple)


def _cmp_key(version: str):
    try:
        return parse_semver(version)
    except ValueError:
        return None


def version_sort_key(version: str):
    key = _cmp_key(version)
    return key if key is not None else (-1, -1, -1, -1, ())


def _clause_ok(version: str, clause: str) -> bool:
    clause = clause.strip()
    if not clause or clause == "*":
        return True
    current = parse_semver(version)
    for op in (">=", "<=", ">", "<", "="):
        if clause.startswith(op):
            target = parse_semver(clause[len(op) :].strip())
            cur_core, tgt_core = current[:3], target[:3]
            if op == ">=":
                return current >= target
            if op == "<=":
                return current <= target
            if op == ">":
                return current > target
            if op == "<":
                return current < target
            return cur_core == tgt_core
    if clause.startswith("^"):
        target = parse_semver(clause[1:].strip())
        major, minor, patch = target[:3]
        if major > 0:
            return major == current[0] and current >= target
        if minor > 0:
            return current[:2] == (0, minor) and current >= target
        return current[:3] == (0, 0, patch)
    if clause.startswith("~"):
        target = parse_semver(clause[1:].strip())
        return current[:2] == target[:2] and current >= target
    # 裸版本视作精确匹配主次修补
    return current[:3] == parse_semver(clause)[:3]


def satisfies(version: str, spec: str) -> bool:
    """版本是否满足范围（支持逗号分隔与 `||` 任选其一）。"""
    try:
        parse_semver(version)
    except ValueError:
        return False
    alternatives = str(spec or "*").split("||")
    for alt in alternatives:
        clauses = [c for c in alt.split(",") if c.strip()]
        try:
            if not clauses or all(_clause_ok(version, c) for c in clauses):
                return True
        except ValueError:
            continue
    return False


@dataclass
class LoadPlan:
    """扫描选择结果。`statuses` 预置了不可激活的运行态原因。"""

    selected: dict[str, M.PluginManifest] = field(default_factory=dict)
    statuses: dict[str, str] = field(default_factory=dict)
    diagnostics: dict[str, list[dict]] = field(default_factory=dict)
    duplicates: dict[str, list[str]] = field(default_factory=dict)

    def add_diagnostic(self, plugin_id: str, code: int, message: str) -> None:
        self.diagnostics.setdefault(plugin_id, []).append({"code": code, "message": message})


def select_versions(candidates: list[M.PluginManifest]) -> LoadPlan:
    """按 id 选最高版本；重复版本（同 id@version 多份目录）保留首个。"""
    plan = LoadPlan()
    by_id: dict[str, list[M.PluginManifest]] = {}
    for manifest in candidates:
        by_id.setdefault(manifest.id, []).append(manifest)
    for plugin_id, group in sorted(by_id.items()):
        valid: list[M.PluginManifest] = []
        for manifest in group:
            if _cmp_key(manifest.version) is None:
                plan.add_diagnostic(plugin_id, 6027, f"版本号不可解析：{manifest.version}")
                continue
            valid.append(manifest)
        if not valid:
            plan.statuses[plugin_id] = M.STATE_ERROR
            continue
        valid.sort(key=lambda item: version_sort_key(item.version), reverse=True)
        best = valid[0]
        plan.selected[plugin_id] = best
        if len(valid) > 1:
            plan.duplicates[plugin_id] = [f"{m.version}" for m in valid[1:]]
            plan.add_diagnostic(
                plugin_id,
                6030,
                f"同一插件存在多份目录，已选 {best.version}，其余未加载：{plan.duplicates[plugin_id]}",
            )
    return plan


def check_api_compatibility(plan: LoadPlan) -> None:
    host_major = M.PLUGIN_API_VERSION.split(".")[0]
    for plugin_id, manifest in list(plan.selected.items()):
        if manifest.api_major != host_major:
            plan.statuses[plugin_id] = M.STATE_INCOMPATIBLE
            plan.add_diagnostic(
                plugin_id,
                6028,
                f"插件 apiVersion={manifest.api_version} 与宿主主版本 {host_major} 不兼容",
            )
        req_api = str(manifest.requires.get("apiVersion") or "")
        if req_api and req_api.split(".")[0] != host_major:
            plan.statuses[plugin_id] = M.STATE_INCOMPATIBLE
            plan.add_diagnostic(
                plugin_id,
                6028,
                f"插件要求 apiVersion {req_api}，与宿主主版本 {host_major} 不兼容",
            )


def check_dependencies(plan: LoadPlan) -> None:
    for plugin_id, manifest in list(plan.selected.items()):
        if plugin_id in plan.statuses and plan.statuses[plugin_id] != M.STATE_DISABLED:
            continue
        missing: list[str] = []
        for dep_id, spec in manifest.plugin_requires().items():
            dep = plan.selected.get(dep_id)
            if dep is None or not satisfies(dep.version, spec):
                missing.append(f"{dep_id} {spec}")
        if missing:
            plan.statuses[plugin_id] = M.STATE_BLOCKED_MISSING_DEP
            plan.add_diagnostic(plugin_id, 6030, f"缺少或版本不满足的依赖：{', '.join(missing)}")


def topological_order(plan: LoadPlan) -> list[str]:
    """Kahn + 最小字典序；环上插件标 `error`（6030）并从顺序里剔除。"""
    blocked = {
        pid
        for pid, state in plan.statuses.items()
        if state in (M.STATE_INCOMPATIBLE, M.STATE_BLOCKED_MISSING_DEP, M.STATE_ERROR)
    }
    nodes = sorted(pid for pid in plan.selected if pid not in blocked)
    node_set = set(nodes)
    indegree: dict[str, int] = {pid: 0 for pid in nodes}
    dependents: dict[str, list[str]] = {pid: [] for pid in nodes}
    for pid in nodes:
        for dep_id in plan.selected[pid].plugin_requires():
            if dep_id in node_set:
                indegree[pid] += 1
                dependents[dep_id].append(pid)
    ready = sorted(pid for pid in nodes if indegree[pid] == 0)
    ordered: list[str] = []
    while ready:
        current = ready.pop(0)
        ordered.append(current)
        for child in sorted(dependents[current]):
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
                ready.sort()
    leftover = [pid for pid in nodes if pid not in ordered]
    if leftover:
        for pid in leftover:
            plan.statuses[pid] = M.STATE_ERROR
            plan.add_diagnostic(pid, 6030, f"插件依赖存在环：{', '.join(leftover)}")
    return ordered


def build_plan(candidates: list[M.PluginManifest]) -> tuple[LoadPlan, list[str]]:
    plan = select_versions(candidates)
    check_api_compatibility(plan)
    check_dependencies(plan)
    order = topological_order(plan)
    return plan, order


__all__ = [
    "LoadPlan",
    "parse_semver",
    "satisfies",
    "version_sort_key",
    "select_versions",
    "check_api_compatibility",
    "check_dependencies",
    "topological_order",
    "build_plan",
]
