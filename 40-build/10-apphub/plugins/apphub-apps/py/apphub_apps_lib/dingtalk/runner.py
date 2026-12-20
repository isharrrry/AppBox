"""dws CLI 探测与隔离执行。

安全边界：
- 所有调用都带独立的 ``DWS_CONFIG_DIR`` / ``DWS_KEYCHAIN_DIR``，并禁用系统钥匙串，
  绝不读写用户默认的 ``~/.dws`` 登录态（也不调用 logout/reset）；
- 不把子进程输出里的敏感字段写入日志；错误消息只保留可读摘要；
- 命令与参数全部以结构化列表传递，不经过 shell 拼接。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_INTERNAL,
    CODE_NOT_FOUND,
    CODE_REPO_AUTH,
    AppError,
)
from apphub.plugin_sdk import get_env

# Windows 下不弹出黑框；非 Windows 为 0（不传）。
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
# 极简平台（如 Windows 测试模拟 POSIX）可能没有 SIGKILL：优先真 SIGKILL，否则退回 SIGTERM。
_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)
_KILL_GRACE_S = 3.0

_LOGIN_URL_RE = re.compile(r"https?://[^\s\"'<>]+")
# CSI（颜色/光标）与 OSC（超链接等）控制序列都可能被终端工具输出。
_ANSI_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-_])"
)
_PKG_VENDOR_REL = Path("node_modules") / "dingtalk-workspace-cli" / "vendor"
_PKG_JS_REL = Path("node_modules") / "dingtalk-workspace-cli" / "bin" / "dws.js"


@dataclass(frozen=True)
class DwsCommand:
    """可直接交给 subprocess 的命令前缀。"""

    argv_prefix: tuple[str, ...]
    display: str


def _is_posix() -> bool:
    return os.name != "nt"


def _is_executable(path: Path) -> bool:
    return os.access(path, os.X_OK)


def _vendor_binary(base: Path) -> Path | None:
    """从 npm 包装脚本/包目录推导包内置的 vendor dws 可执行文件。

    Linux 全局安装常见 `/usr/local/bin/dws -> .../bin/dws.js` 符号链接；直接找到
    包内 vendor 二进制可避免 systemd 等最小 PATH 环境里找不到 node，也少一次 Node 启动。
    """
    names = ("dws", "dws.exe") if _is_posix() else ("dws.exe", "dws")
    vendor_dirs: list[Path] = []
    for parent in (base, base.parent):
        vendor_dirs.extend((parent / "vendor", parent / _PKG_VENDOR_REL))
    seen: set[str] = set()
    for vendor_dir in vendor_dirs:
        key = str(vendor_dir).lower()
        if key in seen:
            continue
        seen.add(key)
        for name in names:
            candidate = vendor_dir / name
            if not candidate.is_file():
                continue
            # POSIX 下必须可执行；若安装时漏了 chmod，继续回退到同包 bin/dws.js。
            if _is_posix() and not _is_executable(candidate):
                continue
            return candidate
    return None


def _node_binary(base: Path | None = None) -> str:
    """优先查包装目录附近的 node，其次 PATH 里的 node；找不到返回空串。"""
    if base is not None:
        for parent in (base, base.parent, base.parent.parent):
            for name in ("node", "node.exe"):
                candidate = parent / name
                if not candidate.is_file():
                    continue
                if _is_posix() and not _is_executable(candidate):
                    continue
                return str(candidate)
    return shutil.which("node") or shutil.which("node.exe") or ""


def _command_for_path(path: Path) -> DwsCommand | None:
    """把探测到的某个路径转换成实际可执行的命令前缀。"""
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        resolved = path.expanduser()
    if not resolved.exists():
        return None
    suffix = resolved.suffix.lower()
    if suffix == ".js":
        # npm 链接解析后通常是包内 bin/dws.js：优先直接跑同包 vendor 二进制。
        vendor = _vendor_binary(resolved.parent)
        if vendor is not None:
            return DwsCommand((str(vendor),), str(vendor))
        node = _node_binary(resolved.parent)
        if not node:
            return None
        return DwsCommand((node, str(resolved)), str(resolved))
    if suffix in (".cmd", ".bat", ".ps1") or resolved.name.lower() in ("dws", "dws.cmd", "dws.ps1"):
        # npm 包装脚本优先绕过 Node/PowerShell，直接调包内二进制（更快、参数不经 shell）。
        vendor = _vendor_binary(resolved.parent)
        if vendor is not None:
            return DwsCommand((str(vendor),), str(vendor))
        js = resolved.parent / _PKG_JS_REL
        if js.is_file():
            node = _node_binary(resolved.parent)
            if node:
                return DwsCommand((node, str(js)), str(js))
        if suffix == ".ps1":
            powershell = shutil.which("pwsh") or shutil.which("powershell")
            if powershell:
                return DwsCommand(
                    (powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(resolved)),
                    str(resolved),
                )
            return None
        if not _is_posix():
            return DwsCommand(
                (os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", str(resolved)),
                str(resolved),
            )
        return DwsCommand((str(resolved),), str(resolved)) if _is_executable(resolved) else None
    if not _is_posix():
        if suffix in (".exe", ".com", "") or _is_executable(resolved):
            return DwsCommand((str(resolved),), str(resolved))
        return None
    if _is_executable(resolved):
        return DwsCommand((str(resolved),), str(resolved))
    return None


def _candidate_paths(explicit: str = "") -> list[Path]:
    """按“显式配置 > 环境变量 > PATH > 常见安装位置”的顺序列出候选路径。"""
    explicit_value = str(explicit or "").strip()
    env_value = str(get_env("DWS_BIN", "") or "").strip()
    if explicit_value:
        # 显式配置是唯一来源：写错路径不能静默回退到 DWS_BIN 或 PATH。
        raw_values = [explicit_value]
    elif env_value:
        raw_values = [env_value]
    else:
        raw_values = []
        for name in ("dws", "dws.exe", "dws.cmd", "dws.ps1"):
            found = shutil.which(name)
            if found:
                raw_values.append(found)
        # 通用安装位置（不写个人目录）：npm / pnpm 全局目录与常见 bin。
        for env_key, sub in (("APPDATA", "npm"), ("LOCALAPPDATA", "pnpm")):
            root = os.environ.get(env_key)
            if root:
                for name in ("dws.cmd", "dws.ps1", "dws.exe", "dws"):
                    raw_values.append(str(Path(root) / sub / name))
        for generic in ("/usr/local/bin/dws", "/usr/bin/dws", "/snap/bin/dws"):
            raw_values.append(generic)
        if _is_posix():
            # 标准用户级安装目录（相对 home，不绑定具体用户名）；服务环境 PATH 往往不全。
            try:
                home = Path.home()
            except RuntimeError:
                home = None
            if home is not None:
                raw_values.extend(
                    (
                        str(home / ".local" / "bin" / "dws"),
                        str(home / ".npm-global" / "bin" / "dws"),
                    )
                )

    candidates: list[Path] = []
    seen: set[str] = set()
    for raw in raw_values:
        path = Path(raw).expanduser()
        if path.is_dir():
            # 显式给了目录：在目录里找常见文件名，再尝试包内 vendor。
            for name in ("dws.exe", "dws.cmd", "dws.ps1", "dws", "dws.js"):
                child = path / name
                key = str(child).lower()
                if key not in seen:
                    seen.add(key)
                    candidates.append(child)
            vendor = _vendor_binary(path)
            if vendor is not None:
                key = str(vendor).lower()
                if key not in seen:
                    seen.add(key)
                    candidates.append(vendor)
            continue
        if not path.is_file():
            # 裸命令名（不是路径）再走一次 which。
            found = shutil.which(raw)
            if found:
                path = Path(found)
            else:
                continue
        key = str(path).lower()
        if key not in seen:
            seen.add(key)
            candidates.append(path)
    return candidates


def resolve_dws_command(explicit: str = "") -> DwsCommand | None:
    """解析可用的 dws 命令；找不到返回 None（界面显示“未检测到 dws”）。"""
    for path in _candidate_paths(explicit):
        command = _command_for_path(path)
        if command is not None:
            return command
    return None


def extract_login_url(text: str) -> str:
    """从 dws 登录输出中提取钉钉 OAuth 授权地址。"""
    for match in _LOGIN_URL_RE.finditer(_ANSI_RE.sub("", str(text or ""))):
        url = match.group(0).rstrip(".,);]")
        lowered = url.lower()
        if "oauth2/auth" in lowered or "login.dingtalk" in lowered or "open.dingtalk" in lowered:
            return url
    return ""


def _process_group_alive(pgid: int) -> bool:
    """POSIX：进程组里只要还有任意进程（含父进程已退出的子进程）就返回 True。"""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (AttributeError, OSError):
        return False
    return True


def kill_process_tree(proc: subprocess.Popen | None) -> None:
    """终止登录子进程；Windows 用 taskkill /T，POSIX 用独立进程组信号。"""
    if proc is None:
        return
    if not _is_posix():
        if proc.poll() is not None:
            return
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=10,
                creationflags=_NO_WINDOW,
            )
        except Exception:  # noqa: BLE001 - 清理尽力而为
            pass
        try:
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        return

    # POSIX：父进程退出≠登录流程的子进程已退出；按进程组收尾。
    pgid = getattr(proc, "_apphub_pgid", None)
    if pgid is None:
        if proc.poll() is not None:
            return
        try:
            pgid = os.getpgid(proc.pid)
        except (AttributeError, OSError):
            pgid = None
    try:
        own_pgid = os.getpgrp()
    except (AttributeError, OSError):
        own_pgid = None
    use_group = pgid is not None and own_pgid is not None and int(pgid) != int(own_pgid)

    def _signal_tree(sig: int) -> None:
        if use_group:
            try:
                os.killpg(int(pgid), sig)
                return
            except ProcessLookupError:
                return
            except (AttributeError, OSError):
                pass
        try:
            if sig == _SIGKILL:
                proc.kill()
            else:
                proc.terminate()
        except Exception:  # noqa: BLE001
            pass

    def _wait_exit(seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while True:
            parent_dead = proc.poll() is not None
            group_dead = not use_group or not _process_group_alive(int(pgid))
            if parent_dead and group_dead:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    _signal_tree(signal.SIGTERM)
    try:
        proc.wait(timeout=_KILL_GRACE_S)
    except Exception:  # noqa: BLE001
        pass
    if _wait_exit(_KILL_GRACE_S):
        return
    _signal_tree(_SIGKILL)
    try:
        proc.wait(timeout=_KILL_GRACE_S)
    except Exception:  # noqa: BLE001
        pass
    _wait_exit(_KILL_GRACE_S)


class DwsRunner:
    """一处负责“找 dws + 构造隔离环境 + 执行 + 解析 JSON”。"""

    def __init__(self, explicit_path: str = "") -> None:
        self.explicit_path = str(explicit_path or "").strip()
        self.command: DwsCommand | None = resolve_dws_command(self.explicit_path)

    @property
    def available(self) -> bool:
        return self.command is not None

    @property
    def display_path(self) -> str:
        return self.command.display if self.command else ""

    @staticmethod
    def isolated_env(account_dir: Path) -> dict[str, str]:
        """构造只指向 account_dir 的隔离环境，屏蔽主机已有钉钉登录态。"""
        account = Path(account_dir)
        dws_dir = account / "dws"
        keychain_dir = account / "keychain"
        for directory in (dws_dir, keychain_dir):
            directory.mkdir(parents=True, exist_ok=True)
            if _is_posix():
                # POSIX 下隔离凭据目录只允许当前用户进入；失败不应阻止启动。
                try:
                    os.chmod(directory, 0o700)
                except OSError:
                    pass
        env = os.environ.copy()
        env["DWS_CONFIG_DIR"] = str(dws_dir)
        env["DWS_KEYCHAIN_DIR"] = str(keychain_dir)
        env["DWS_DISABLE_KEYCHAIN"] = "1"
        env["DWS_NO_UPDATE_CHECK"] = "1"
        env.setdefault("DWS_LANG", "zh")
        # 宿主环境里的直接令牌/凭据不能混进 apphub 的隔离授权。
        for key in ("DWS_ACCESS_TOKEN", "DWS_TOKEN"):
            env.pop(key, None)
        return env

    def _argv(self, args: list[str]) -> list[str]:
        if self.command is None:
            raise AppError(
                CODE_BAD_REQUEST,
                "未检测到钉钉 dws CLI；请先安装 dws，或在钉钉授权设置中填写 dws 路径",
                field="dws",
            )
        return [*self.command.argv_prefix, *(str(item) for item in args)]

    def run_json(
        self,
        args: list[str],
        *,
        env: Mapping[str, str],
        cwd: Path | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """执行 dws 并从 stdout 解析 JSON；失败按类别映射成业务错误。"""
        argv = self._argv(args)
        if "--format" not in argv and "-f" not in argv:
            argv = [*argv, "--format", "json"]
        try:
            completed = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=float(timeout),
                cwd=str(cwd) if cwd is not None else None,
                env=dict(env),
                creationflags=_NO_WINDOW,
            )
        except subprocess.TimeoutExpired as exc:
            raise AppError(CODE_INTERNAL, f"dws 命令超时（{int(timeout)} 秒）", field="dws") from exc
        except OSError as exc:
            raise AppError(CODE_INTERNAL, f"无法启动 dws：{exc}", field="dws") from exc

        payload = parse_json_output(completed.stdout) or parse_json_output(completed.stderr)
        if payload is None:
            detail = _first_nonempty_line(completed.stderr or completed.stdout)
            if completed.returncode != 0:
                raise AppError(
                    _classify_error(detail),
                    f"dws 执行失败：{detail or f'退出码 {completed.returncode}'}",
                    field="dws",
                )
            return {}
        _raise_if_failed(payload, completed.returncode)
        return payload

    def run_raw_json(
        self,
        args: list[str],
        *,
        env: Mapping[str, str],
        cwd: Path | None = None,
        timeout: float = 30.0,
    ) -> tuple[int, dict[str, Any] | None, str]:
        """返回 (退出码, 解析后的 JSON, 原始输出摘要)，供需要处理部分分页的调用方使用。"""
        argv = self._argv(args)
        if "--format" not in argv and "-f" not in argv:
            argv = [*argv, "--format", "json"]
        try:
            completed = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=float(timeout),
                cwd=str(cwd) if cwd is not None else None,
                env=dict(env),
                creationflags=_NO_WINDOW,
            )
        except subprocess.TimeoutExpired as exc:
            raise AppError(CODE_INTERNAL, f"dws 命令超时（{int(timeout)} 秒）", field="dws") from exc
        except OSError as exc:
            raise AppError(CODE_INTERNAL, f"无法启动 dws：{exc}", field="dws") from exc
        payload = parse_json_output(completed.stdout) or parse_json_output(completed.stderr)
        raw = (completed.stderr or completed.stdout or "").strip()
        return completed.returncode, payload, raw[:400]

    def spawn(
        self,
        args: list[str],
        *,
        env: Mapping[str, str],
        cwd: Path | None = None,
    ) -> subprocess.Popen:
        """启动长驻子进程（如登录流程），输出由调用方后台读取。"""
        argv = self._argv(args)
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "cwd": str(cwd) if cwd is not None else None,
            "env": dict(env),
        }
        if not _is_posix():
            kwargs["creationflags"] = _NO_WINDOW
        else:
            # 独立进程组：取消登录时能连子进程一起收掉，且不波及 apphub 自身。
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(argv, **kwargs)
        if _is_posix():
            try:
                # 记录进程组，父进程先退出时仍能检查/清理组内残留子进程。
                setattr(proc, "_apphub_pgid", os.getpgid(proc.pid))
            except (AttributeError, OSError):
                pass
        return proc


def parse_json_output(text: str) -> dict[str, Any] | None:
    """从命令输出中截取最外层 JSON 对象（容忍版本检查等前导提示）。"""
    raw = _ANSI_RE.sub("", str(text or "")).strip()
    if not raw:
        return None
    start = raw.find("{")
    if start < 0:
        return None
    try:
        parsed = json.loads(raw[start:])
    except ValueError:
        # 输出后还有额外的非 JSON 行时，截到最后一个右花括号再试一次。
        end = raw.rfind("}")
        if end <= start:
            return None
        try:
            parsed = json.loads(raw[start : end + 1])
        except ValueError:
            return None
    return parsed if isinstance(parsed, dict) else None


def _first_nonempty_line(text: str) -> str:
    for line in str(text or "").splitlines():
        value = line.strip()
        if value:
            return value[:300]
    return ""


def _classify_error(message: str) -> int:
    text = str(message or "").lower()
    if any(token in text for token in ("无权", "权限", "forbidden", "unauthorized", "401", "403", "未登录", "token")):
        return CODE_REPO_AUTH
    if any(token in text for token in ("不存在", "not found", "404")):
        return CODE_NOT_FOUND
    return CODE_BAD_REQUEST


def _raise_if_failed(payload: dict[str, Any], returncode: int) -> None:
    """统一识别 dws 的 ok/success/error 结构。"""
    ok = payload.get("ok")
    if ok is None:
        ok = payload.get("success", True)
    error_block = payload.get("error") if isinstance(payload.get("error"), dict) else {}
    if ok is False or returncode != 0 or error_block:
        message = (
            str(error_block.get("message") or "").strip()
            or str(payload.get("message") or "").strip()
            or str(payload.get("errorMsg") or "").strip()
            or f"dws 执行失败（退出码 {returncode}）"
        )
        code = _classify_error(message)
        # 401/403 业务错误优先归为鉴权错误，便于界面引导重新授权。
        upstream = str(error_block.get("upstream_code") or "").lower()
        if "forbidden" in upstream or "unauthorized" in upstream:
            code = CODE_REPO_AUTH
        raise AppError(code, message, field="dingtalk")


__all__ = [
    "DwsCommand",
    "DwsRunner",
    "resolve_dws_command",
    "extract_login_url",
    "kill_process_tree",
    "parse_json_output",
]
