"""结构化启动：参数原样传递（空格/中文/特殊字符）、不经过 shell、不泄露控制台令牌。"""

import json
import sys

from apphub_services_lib.outbound.platform import make_platform
from apphub_services_lib.outbound.process import ProcessSupervisor
from apphub.application.shared.models import ModeSpec


def test_structured_launch_passes_argv_and_isolates_env(tmp_path, monkeypatch):
    monkeypatch.setenv("APPHUB_TOKEN", "secret-console-token")
    monkeypatch.setenv("DEPLOYHUB_RESOURCE_TOKEN", "secret-report-token")
    monkeypatch.setenv("APPHUB_REPOSITORY_TOKEN", "secret-repo-token")

    script = tmp_path / "dump.py"
    out = tmp_path / "out.json"
    script.write_text(
        "import json, os, sys\n"
        "with open(sys.argv[2], 'w', encoding='utf-8') as f:\n"
        "    json.dump({'argv': sys.argv[1:], 'env': dict(os.environ)}, f, ensure_ascii=False)\n",
        encoding="utf-8",
    )
    arg = "参数 带空格 & 中文.txt"
    sup = ProcessSupervisor(make_platform(), tmp_path / "logs", runstate_path=tmp_path / "runstate.json")
    spec = ModeSpec(
        key="run",
        label="结构化",
        cwd=str(tmp_path),
        cmd="",  # 结构化启动不需要 cmd
        executable=sys.executable,
        args=(str(script), arg, str(out)),
        inherit_env=False,
    )
    child, spawned = sup.start("structured", spec)
    assert spawned is True
    assert child.popen is not None
    child.popen.wait(timeout=15)
    sup.forget("structured")

    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["argv"] == [arg, str(out)], "参数必须原样传递，不能被 shell 拆开"
    env = payload["env"]
    for leaked in ("APPHUB_TOKEN", "DEPLOYHUB_RESOURCE_TOKEN", "APPHUB_REPOSITORY_TOKEN"):
        assert leaked not in env, f"{leaked} 不应传给应用进程"
    assert env.get("PYTHONUTF8") == "1"
