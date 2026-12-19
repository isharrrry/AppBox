"""系统原生的「选择文件 / 选择文件夹」对话框。

**为什么不在本进程里弹**：`tkinter` 的 root 必须在主线程创建，而这条请求跑在
HTTP 线程池里，在非主线程起始 Tcl 解释器会偶发崩溃（而且崩的是整个控制台）。
起一个独立的 PowerShell 进程最干净：它有自己的 STA 线程与消息循环，
GUI 库的坑全关在那个子进程里，弹不出来也只是这个子进程失败。

**为什么不从命令行传参**：过滤串里有中文（`可执行与脚本`），命令行参数在
Windows 上要过一次 ANSI 代码页，中文会被破坏。所以脚本走 `-EncodedCommand`
（UTF-16LE + base64），结果走临时文件（UTF-8 无 BOM），两端都不经过代码页。
"""

from __future__ import annotations

import base64
import logging
import os
import subprocess
import tempfile
from pathlib import Path

logger = logging.getLogger("apphub.picker")

# 用户可能在对话框里翻很久；超时只防「脚本卡死」，不是催用户。
_PICK_TIMEOUT_S = 180

# 打开文件对话框的过滤串。顺序即默认项：可执行与脚本排第一，
# 因为「新增一个条目」最常见的输入就是它。
_FILE_FILTER = (
    "可执行与脚本|*.exe;*.bat;*.cmd;*.ps1;*.py;*.js;*.mjs;*.cjs;*.jar;*.sh"
    "|工程清单|package.json;*.csproj;*.sln;Cargo.toml;go.mod;manage.py"
    "|所有文件|*.*"
)

_SCRIPT = """
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
$out = '{out}'
$owner = New-Object System.Windows.Forms.Form
$owner.Text = 'apphub'
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$owner.StartPosition = 'CenterScreen'
$owner.FormBorderStyle = 'None'
$owner.Size = New-Object System.Drawing.Size(1, 1)
$owner.Opacity = 0
$owner.Show()
$chosen = ''
try {{
{body}
}} finally {{
  $owner.Close()
}}
[System.IO.File]::WriteAllText($out, $chosen, (New-Object System.Text.UTF8Encoding($false)))
"""

_FILE_BODY = """    $dialog = New-Object System.Windows.Forms.OpenFileDialog
    $dialog.Title = '选择可执行文件、脚本或工程清单'
    $dialog.Filter = '{filter}'
    $dialog.CheckFileExists = $true
    if ($dialog.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {{
      $chosen = $dialog.FileName
    }}"""

_DIR_BODY = """    $dialog = New-Object System.Windows.Forms.FolderBrowserDialog
    $dialog.Description = '选择工程目录'
    $dialog.ShowNewFolderButton = $false
    if ($dialog.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {{
      $chosen = $dialog.SelectedPath
    }}"""


def pick_path(kind: str = "file") -> dict:
    """弹出原生选择框。

    返回 `{"path": str, "cancelled": bool, "reason": str}`：
    - `path` 非空 = 用户选了；
    - `cancelled=True` = 用户按了取消（不是错误，界面不该报错）；
    - `reason` 非空 = 弹不出来（无桌面会话、超时、PowerShell 不可用），界面要如实说。
    """
    wanted_dir = str(kind or "file").lower() in ("dir", "folder", "directory")
    body = (_DIR_BODY if wanted_dir else _FILE_BODY).format(filter=_FILE_FILTER)
    handle, temp_name = tempfile.mkstemp(prefix="apphub-pick-", suffix=".txt")
    os.close(handle)
    out_path = Path(temp_name)
    try:
        script = _SCRIPT.format(out=out_path.as_posix().replace("'", "''"), body=body)
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        try:
            completed = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-STA",
                    "-EncodedCommand",
                    encoded,
                ],
                capture_output=True,
                timeout=_PICK_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.info("选择对话框启动失败：%s", exc)
            return {"path": "", "cancelled": False, "reason": f"无法弹出系统选择框（{exc}），请直接粘贴路径"}
        try:
            chosen = out_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            chosen = ""
        if chosen:
            return {"path": chosen, "cancelled": False, "reason": ""}
        # 脚本没写出内容多半是起不来（无桌面会话最常见的表现），
        # 与「用户按了取消」是两件不同的事，不能都说成取消。
        detail = (completed.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        if completed.returncode != 0 and detail:
            return {"path": "", "cancelled": False, "reason": f"选择框没有弹出来：{detail[-1][:200]}"}
        return {"path": "", "cancelled": True, "reason": ""}
    finally:
        try:
            out_path.unlink()
        except OSError:
            pass


__all__ = ["pick_path"]
