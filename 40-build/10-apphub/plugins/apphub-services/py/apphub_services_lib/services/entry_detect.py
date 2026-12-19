"""把「一个可执行文件 / 一个脚本 / 一个项目目录」识别成条目草稿。

为什么要有它：新增一条条目要填七个字段（ID、名称、分组、工作目录、启动命令、
声明端口、访问地址），其中五个是「看一眼文件就知道」的。让人手抄既慢又容易抄错，
而抄错的后果不是报错而是条目起不来、日志里翻半天。

**设计原则：能确定的才填，填了都说明依据。**

返回里的 `hints` 逐条交代「这个值是从哪儿读出来的」（例：`package.json 的
scripts.dev`），`warnings` 逐条交代「哪一项没读出来、要你自己补」。宁可留空让人填，
也不要猜一个看起来合理的值——猜错的代价是用户对着一个错误的命令排查半天，
比留空糟得多。

这一层是纯函数：不读系统环境、不起进程、不碰网络。图标这种要动平台能力的
东西由 HTTP 层补（见 `http_services_admin`）。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

# 扫文件内容的字节上限：读一个几百 KB 的脚本找端口够了，读整个 node_modules 不够。
MAX_SCAN_BYTES = 256 * 1024

# 一条命令里最高频的端口写法，精度从高到低。
# 第一组 `--port` 覆盖命令行参数；第二组管 `port=8099` 这种函数调用写法
# （负向后视挡掉 `--port=` 已被第一组收走的情况，也挡掉 `import`/`export` 这类词尾）。
_PORT_FLAG = re.compile(r"--port[=\s]+(\d{2,5})", re.IGNORECASE)
_PORT_KWARG = re.compile(r"(?<![-\w])port\s*=\s*(\d{2,5})", re.IGNORECASE)
_PORT_URL = re.compile(r"://[^\s/:\"']+:(\d{2,5})")
_PORT_LOOPBACK = re.compile(r"(?:localhost|127\.0\.0\.1)\s*:\s*(\d{2,5})", re.IGNORECASE)
_PORT_ENV = re.compile(
    r"^\s*(?:export\s+)?(?:\w+_)?PORT\s*=\s*[\"']?(\d{2,5})[\"']?\s*$", re.MULTILINE
)

# 脚本后缀 → (解释器可执行名, 命令行前缀)；`None` 表示「直接执行这个文件」。
_SCRIPT_RUNNERS: dict[str, str | None] = {
    ".py": "python",
    ".js": "node",
    ".mjs": "node",
    ".cjs": "node",
    ".jar": "java -jar",
    ".ps1": "powershell -NoProfile -ExecutionPolicy Bypass -File",
    ".sh": "bash",
    ".bat": None,
    ".cmd": None,
    ".exe": None,
}

# `--urls http://*:8080` / `--urls=...`：Kestrel 的绑定地址，等价于监听端口。
_PORT_URLS = re.compile(r"--urls[=\s]+[\"']?[a-z*+]*://[^\s:/\"']*:(\d{2,5})", re.IGNORECASE)

# `server: { ... }` 的锚点；真正的端口由 `_vite_server_port` 按花括号深度取。
_VITE_SERVER = re.compile(r"server\s*:\s*\{")
_VITE_PORT_TAIL = re.compile(r"\"?\s*:\s*(\d{2,5})")

# 块注释：配置文件里用 `/* ... */` 注掉一整段（含示例端口）是常见写法。
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)

# 框架的缺省端口。只在**确认是这个框架**时才用，并且一定会写进 hints。
_FRAMEWORK_PORTS = (
    ("vite", 5173, "Vite 的默认端口是 5173"),
    ("next", 3000, "Next.js 的默认端口是 3000"),
    ("@angular/cli", 4200, "Angular 的默认端口是 4200"),
    ("react-scripts", 3000, "Create React App 的默认端口是 3000"),
)

# 目录里出现这些文件就按哪种工程处理（顺序即优先级）。
_PROJECT_MARKERS = (
    ("package.json", "node"),
    ("manage.py", "django"),
    ("Cargo.toml", "cargo"),
    ("go.mod", "go"),
)


def _plain(text: str) -> str:
    """把一段路径变成能放进 cmd 的安全形态：含空格或中文就加引号。"""
    stripped = str(text).strip()
    if not stripped:
        return ""
    if any(ch in stripped for ch in ' \t"'):
        return '"' + stripped.replace('"', "") + '"'
    return stripped


def _rel_to_repo(path: Path, repo_root: Path) -> str:
    """仓库内的路径写成相对形式，仓库外保留绝对路径。

    相对写法能跟着仓库一起搬（清单就是这么约定的）；仓库外的程序只能写绝对路径，
    那种条目换个机器就得改，这是无法回避的代价。
    """
    try:
        return path.resolve().relative_to(Path(repo_root).resolve()).as_posix()
    except ValueError:
        return str(path)


def _suggest_id(stem: str) -> str:
    """文件名 → 合法条目 id（只允许字母、数字与 `. _ -`）。

    纯中文名会整段被替换掉，得到空串——那种情况交给调用方补一个，并且要在
    warnings 里说清楚「id 是自动生成的」，否则用户会以为识别失败了。
    """
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", stem or "").strip("-._").lower()
    return cleaned[:64]


def _read_text(path: Path) -> str:
    """读一段文本用于找端口；超限截断，编码不认识就当空。"""
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_SCAN_BYTES)
    except OSError:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", "replace")


def _as_port(raw: str) -> int | None:
    try:
        port = int(raw)
    except (TypeError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


def _strip_comments(text: str) -> str:
    """去掉整行注释与行内 `//` 之后的内容。

    注释里最常出现的恰恰是文档地址与示例端口（`// 打开 http://127.0.0.1:5101`），
    不剔掉就会被当成「它监听的端口」——而这个错值的后果是确定的坏：真的去起时
    要么被「端口已被占用」拦下，要么等超时后被自己的错误声明杀掉。
    `://` 里的 `//` 不能当注释切，所以要先挡一下。
    """
    kept: list[str] = []
    # 块注释先清掉：`/* server: { port: 3000 } */ server: { port: 5101 }` 这种
    # 注释掉的示例会让锚点先命中假的那段。
    text = _BLOCK_COMMENT.sub(lambda m: "\n" * m.group(0).count("\n") or " ", text)
    for line in text.splitlines():
        head = line.lstrip()
        if head.startswith(("#", "//", "<!--", "/*", "*", "--", "REM ", "rem ")):
            continue
        cut = line.find("//")
        if cut > 0:
            scheme = line[max(0, cut - 1) : cut + 3]
            if "://" not in scheme:
                line = line[:cut]
        kept.append(line)
    return "\n".join(kept)


def _scan_text_ports(text: str) -> tuple[list[int], list[str]]:
    """从一段文本里找**它监听的**端口。

    分两档置信度，因为「一个端口写进文件里」有两种截然相反的语义：

    * 高置信 —— `--port 5097`、`PORT=5097`。这是「我要监听哪个端口」。
    * 低置信 —— `port=6379`、`http://host:8443`、`127.0.0.1:5100`。这更可能是
      「我连哪个对端」或文档里的一句示例。填进端口栏会直接害了这条目：
      端口被占 → 启动回 6006；没人占 → 判不就绪 → 超时后把**正确的进程**杀掉。

    所以低置信只写进 `hints` 供人工确认，不写进 `ports`。宁可让端口栏空着让用户
    填一次，也不能填一个会把进程杀掉的值。
    """
    text = _strip_comments(text)
    # 被客户端语义挡下来的候选：端口不填，但**要留一句话**。
    # 全丢掉的话，`ng serve --port 4200 --proxy-config p.json` 这类合法写法
    # 会连提示都没有，用户只看到端口栏空着、不知道为什么。
    skipped: list[tuple[int, str]] = []
    for pattern, template in (
        (_PORT_FLAG, "文件里写了 --port {port}"),
        (_PORT_URLS, "文件里写了 --urls 绑定端口 {port}"),
        (_PORT_ENV, "文件里设了 PORT={port}"),
        (_PORT_KWARG, "文件里写了 port={port}"),
    ):
        for match in pattern.finditer(text):
            port = _as_port(match.group(1))
            if port is None:
                continue
            # 客户端语义两个模式都要挡：`mysql --port=3306` 的 3306 是它连的库，
            # 不是它监听的端口，填进去就会把正确进程杀掉。`--urls` 不过滤
            # （那个参数本身只表示绑定地址）。
            if pattern in (_PORT_FLAG, _PORT_KWARG) and _looks_like_client(_line_at(text, match.start())):
                skipped.append((port, template.format(port=port)))
                continue
            return [port], [template.format(port=port)]

    # 同一端口可能在「被挡下的」和「低置信的」两轮里各出现一次，
    # 按端口号去重，否则屏幕上同一个数字会配两三句不同的说明。
    notes: list[tuple[int, str]] = [
        (port, f"{text_}，但这一行还含 proxy/target/upstream 之类的连对端写法，分不清是监听还是对端，确认后再填")
        for port, text_ in skipped
    ]
    for pattern, template in (
        (_PORT_KWARG, "文件里出现了 port={port}"),
        (_PORT_URL, "文件里出现了 URL 端口 :{port}"),
        (_PORT_LOOPBACK, "文件里出现了 127.0.0.1:{port}"),
    ):
        match = pattern.search(text)
        if match:
            port = _as_port(match.group(1))
            if port is not None:
                notes.append(
                    (
                        port,
                        template.format(port=port)
                        + "，但这更可能是它连接的对端（或文档示例），确认是监听端口再手动填",
                    )
                )
                break

    hints: list[str] = []
    seen: set[int] = set()
    for port, text_ in notes:
        if port in seen:
            continue
        seen.add(port)
        hints.append(text_)
    return [], hints


def _line_at(text: str, pos: int) -> str:
    start = text.rfind("\n", 0, pos) + 1
    end = text.find("\n", pos)
    return text[start : end if end != -1 else len(text)].lower()


# 这些词出现在同一行，说明那个 `port=` / `--port` 是「连谁」而不是「听哪个」。
# 用词边界匹配：`proxy_headers=True` 是合法的服务端写法，不能因为含 `proxy` 就降级。
_CLIENT_WORDS = re.compile(
    r"\b(?:redis|memurai|mysql|mariadb|postgres|postgresql|psql|mongosh|amqp|kafka)\b"
    r"|\bclient\s*\("
    r"|\bconnect\s*\("
    r"|\bproxy\b(?!_)"
    r"|\b(?:target|upstream)\b",
    re.IGNORECASE,
)


def _looks_like_client(line: str) -> bool:
    return bool(_CLIENT_WORDS.search(line))


def _application_url_port(raw: str) -> int | None:
    """`launchSettings.json` 的 `applicationUrl` 是**监听**地址，按字段取，不靠正则猜。

    Kestrel 就是用这个值绑端口的，所以它属于高置信；但它是 URL 形态，
    走 `_scan_text_ports` 会被当成「文档里的 URL 端口」降级，所以单独解析。
    """
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    profiles = payload.get("profiles") if isinstance(payload, dict) else None
    if not isinstance(profiles, dict):
        return None
    for profile in profiles.values():
        if not isinstance(profile, dict):
            continue
        url = profile.get("applicationUrl")
        candidates = url if isinstance(url, list) else [url]
        for item in candidates:
            if not isinstance(item, str):
                continue
            match = re.search(r":(\d{2,5})\s*/?\s*$", item.strip())
            if match:
                port = _as_port(match.group(1))
                if port is not None:
                    return port
    return None


def _is_object_key(text: str, index: int, name: str) -> bool:
    """这个位置是不是一个对象键名（而不是字符串里或更长的标识符的一部分）。"""
    before = text[index - 1] if index > 0 else ""
    if before.isalnum() or before in "_$-.":
        return False
    return bool(re.match(r"\"?\s*:\s*\{", text[index + len(name) :]))


def _port_inside(text: str, start: int) -> int | None:
    """从 `{` 开始扫一个对象，只在它自己的那一层（depth==1）取 `port:`。

    限界是必须的：不按深度找的话，`server` 自己没有 port 时会取到
    `preview.port` / proxy 内层的 port —— 填一个别人的端口比留空更坏：
    5173 撞端口会被 6006 拦住（看得见），别人的端口起得来却永远不就绪，
    超时后把正确的那个进程杀掉。
    """
    depth = 0
    for index in range(start, len(text)):
        char = text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return None
        elif depth == 1 and text.startswith("port", index):
            previous = text[index - 1] if index > 0 else ""
            if previous.isalnum() or previous in "_-$.":
                continue
            match = _VITE_PORT_TAIL.match(text, index + 4)
            if match:
                return _as_port(match.group(1))
    return None


def _vite_server_port(text: str) -> int | None:
    """`vite.config.*` 里**顶层** `server.port` 才是 `npm run dev` 监听的端口。

    `preview.port` 与 `test.server.port` 都不认：前者是 `vite preview` 的口，
    后者是 vitest 的口。所以锚点必须限定在顶层对象那一层（depth==1）——
    否则 `test: { server: { port: 5000 } }` 写在真 `server` 前面就会赢。
    """
    cleaned = _strip_comments(text)
    depth = 0
    for index in range(len(cleaned)):
        char = cleaned[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth = max(0, depth - 1)
        elif depth == 1 and cleaned.startswith("server", index) and _is_object_key(cleaned, index, "server"):
            brace = cleaned.find("{", index)
            if brace >= 0:
                found = _port_inside(cleaned, brace)
                if found is not None:
                    return found
    return None


def _appsettings_urls_port(path: Path) -> int | None:
    """`appsettings.json` 的 `Urls`：Kestrel 的绑定地址，与 launchSettings 同义。"""
    payload = _load_json(path)
    # ASP.NET 的配置键不区分大小写：`urls` 与 `Urls` 等价。
    urls = payload.get("Urls")
    if urls is None:
        urls = payload.get("urls")
    candidates = urls if isinstance(urls, list) else [urls]
    for item in candidates:
        if not isinstance(item, str):
            continue
        match = re.search(r":(\d{2,5})\s*/?\s*$", item.strip())
        if match:
            port = _as_port(match.group(1))
            if port is not None:
                return port
    return None


def _load_json(path: Path) -> dict:
    """读一个 JSON；读不出或不是对象都回空字典（识别是尽力而为，不报错）。"""
    try:
        with path.open("rb") as handle:
            payload = json.loads(handle.read(MAX_SCAN_BYTES).decode("utf-8", "replace"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _node_project(directory: Path) -> dict | None:
    """按 `package.json` 识别 Node 工程：优先 dev 脚本，其次 start。"""
    manifest_path = directory / "package.json"
    manifest = _load_json(manifest_path)
    if not manifest:
        return None
    scripts = manifest.get("scripts")
    scripts = scripts if isinstance(scripts, dict) else {}
    script_name = ""
    for candidate in ("dev", "start", "serve", "preview"):
        if isinstance(scripts.get(candidate), str) and scripts[candidate].strip():
            script_name = candidate
            break

    hints: list[str] = []
    warnings: list[str] = []
    ports: list[int] = []
    if script_name:
        command_text = str(scripts[script_name])
        cmd = "npm start" if script_name == "start" else f"npm run {script_name}"
        hints.append(f"package.json 的 scripts.{script_name}（{command_text[:60]}）")
        ports, port_hints = _scan_text_ports(command_text)
        hints.extend(port_hints)
    else:
        cmd = "npm start"
        warnings.append("package.json 里没有 dev / start 脚本，先填了 npm start，请按实际脚本改")

    # 依赖里认得出框架就补默认端口（脚本里没写端口时才有意义）。
    deps: dict = {}
    for key in ("dependencies", "devDependencies"):
        block = manifest.get(key)
        if isinstance(block, dict):
            deps.update(block)
    if not ports:
        for package, port, reason in _FRAMEWORK_PORTS:
            if package in deps:
                ports = [port]
                hints.append(reason)
                break

    # Vite 的端口常写在 vite.config.* 里，比框架默认值可靠。
    if not ports or ports == [5173]:
        for name in ("vite.config.js", "vite.config.ts", "vite.config.mjs"):
            config_path = directory / name
            if not config_path.is_file():
                continue
            found = _vite_server_port(_read_text(config_path))
            if found is not None:
                ports = [found]
                # 覆盖掉框架默认值之后，那条「Vite 默认 5173」的依据就不成立了。
                # 留着会让同一屏出现两条互相矛盾的证据。
                hints = [item for item in hints if not item.startswith("Vite 的默认端口")]
                hints.append(f"{name} 的 server.port 是 {found}")
                break

    if not ports:
        warnings.append("没从工程里读出端口：启动后到「进程」屏看它实际监听了哪个端口，再回来补")
    note = str(manifest.get("description") or "").strip()[:120]
    return {"kind": "node", "cmd": cmd, "ports": ports, "hints": hints, "warnings": warnings, "note": note}


def _django_project(directory: Path) -> dict:
    """Django：`manage.py` 就是入口，端口取 runserver 的缺省 8000。"""
    return {
        "kind": "django",
        "cmd": "python manage.py runserver 127.0.0.1:8000",
        "ports": [8000],
        "hints": ["目录里有 manage.py，按 Django 开发服务器处理", "Django runserver 的默认端口是 8000"],
        "warnings": [],
        "note": "",
    }


def _dotnet_project(directory: Path) -> dict | None:
    """按 `*.csproj` / `*.sln` / `*.slnx` 识别 .NET 工程。

    子目录要扫：常见 .NET 工程就是 `src/Demo.Server/*.csproj` + 顶层 `*.slnx`，
    只认顶层的话连自家模块目录都会被判成「不认识」。
    """
    found_projects: set[Path] = set()
    for pattern in ("*.csproj", "*/*.csproj", "*/*/*.csproj"):
        found_projects.update(directory.glob(pattern))
    projects = sorted(
        path
        for path in found_projects
        # bin/obj 里是 MSBuild 复制出来的同名工程，扫进去会挑错目标。
        if not any(part in ("bin", "obj") for part in path.relative_to(directory).parts)
    )
    solutions = sorted(list(directory.glob("*.sln")) + list(directory.glob("*.slnx")))
    if not projects and not solutions:
        return None
    hints: list[str] = []
    ports: list[int] = []
    # launchSettings 里的 applicationUrl 是 .NET 自己声明的端口，最可靠。
    # 工程在子目录时，launchSettings 跟着工程走。
    settings_files = list(directory.glob("Properties/launchSettings.json"))
    for project in projects:
        settings_files.extend(project.parent.glob("Properties/launchSettings.json"))
    launch_project: Path | None = None
    for settings in settings_files:
        try:
            raw = settings.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # 按 JSON 字段取（Kestrel 就是绑这个地址），不走通用端口扫：
        # 那样会把 URL 形态误降级成「文档里的示例端口」。
        found = _application_url_port(raw)
        if found is not None:
            ports = [found]
            # `Properties` 的上一级就是工程目录：有 launchSettings 的那个工程
            # 才是能本地跑起来的入口（一个模块常带 Core/UI/Desktop 好几个工程）。
            launch_project = settings.parent.parent
            hints.append(f"{settings.relative_to(directory).as_posix()} 的 applicationUrl 里是 {found}")
            break
    # 先定「命令要跑的那个工程」，端口只在它身上找。
    # 两者若各自独立选择，就会出现「端口来自 Core 类库、命令跑的是 Server」
    # 这种错配 —— 填进去的端口不是任何人在听的那个。
    chosen_project: Path | None = None
    if launch_project is not None:
        own = sorted(launch_project.glob("*.csproj"))
        if own:
            chosen_project = own[0]
    if chosen_project is None and projects:
        chosen_project = projects[0]

    if not ports:
        # launchSettings 里没有时，`appsettings.json` 的 `Urls` 也是 Kestrel 的绑定地址。
        # 顺序：**命令所用工程的**配置优先，根目录那份只作兜底。反过来按整条路径
        # 字典序取第一份的话，根目录那份几乎总能赢，端口就会来自一个不运行的工程。
        # 只有 `*.slnx`、没有 csproj 的目录也要走到这里（那时工程未知，只剩根目录兜底）。
        configs: list[Path] = []
        if chosen_project is not None:
            configs.extend(sorted(chosen_project.parent.glob("appsettings*.json")))
        configs.extend(sorted(directory.glob("appsettings*.json")))
        found_ports: dict[Path, int] = {}
        for config in configs:
            if config in found_ports:
                continue
            found = _appsettings_urls_port(config)
            if found is not None:
                found_ports[config] = found
        if found_ports:
            # 按「先工程、后根目录」的插入序取第一条，不重排。
            chosen = next(iter(found_ports))
            ports = [found_ports[chosen]]
            hints.append(f"{chosen.relative_to(directory).as_posix()} 的 Urls 里是 {ports[0]}")
            # 多份配置给出不同端口时要说一声：用户得知道我们只取了一份。
            # 提示里必须带相对路径：同名文件（两份 appsettings.json）光看名字分不出是哪个。
            others = {path: port for path, port in found_ports.items() if path != chosen and port != ports[0]}
            if others:
                detail = "、".join(
                    f"{path.relative_to(directory).as_posix()}={port}" for path, port in sorted(others.items())
                )
                hints.append(
                    f"另有 {detail}，这里只取了 {chosen.relative_to(directory).as_posix()}；以实际启动配置为准"
                )
    if projects:
        # 用上面定好的那个工程：有 launchSettings 的就是可运行入口，
        # 按路径排序取第一个会挑到 `Core`/`UI` 这类类库工程。
        chosen = chosen_project if chosen_project is not None else projects[0]
        target = chosen.relative_to(directory).as_posix()
        cmd = f"dotnet run --project {_plain(target)}"
        hints.append(f"目录里有 {target}")
        if launch_project is None and len(projects) > 1:
            # 只有「没有 launchSettings 可据」时挑工程才算猜。模块正常的
            # Core/UI/Server 多工程布局是有依据挑出来的，提示反而制造噪音。
            hints.append(
                f"这个目录下有 {len(projects)} 个 .csproj，没有 launchSettings 可据，先取了 {target}；"
                "要别的工程请直接选它的目录"
            )
    else:
        cmd = "dotnet run"
        hints.append(f"目录里有 {solutions[0].name}")
    if not ports:
        hints.append("没有 launchSettings / appsettings 的 Urls：.NET 的端口由程序决定，启动后到「进程」屏核对")
    return {"kind": "dotnet", "cmd": cmd, "ports": ports, "hints": hints, "warnings": [], "note": ""}


def _detect_dir(directory: Path, repo_root: Path) -> dict:
    """目录：按工程标志文件分派，认不出就只给出「在里面找入口」的建议。"""
    hints: list[str] = []
    warnings: list[str] = []
    node = _node_project(directory) if (directory / "package.json").is_file() else None
    if node is not None:
        kind, cmd, ports = "node", node["cmd"], node["ports"]
        hints.extend(node["hints"])
        warnings.extend(node["warnings"])
        note = node.get("note") or ""
        label = directory.name
    elif (directory / "manage.py").is_file():
        django = _django_project(directory)
        kind, cmd, ports = "django", django["cmd"], django["ports"]
        hints.extend(django["hints"])
        note, label = "", directory.name
    elif (dotnet := _dotnet_project(directory)) is not None:
        kind, cmd, ports = "dotnet", dotnet["cmd"], dotnet["ports"]
        hints.extend(dotnet["hints"])
        note, label = "", directory.name
    elif (directory / "Cargo.toml").is_file():
        kind, cmd, ports, note, label = "cargo", "cargo run", [], "", directory.name
        hints.append("目录里有 Cargo.toml")
        warnings.append("Rust 工程没有固定启动端口，启动后到「进程」屏核对")
    elif (directory / "go.mod").is_file():
        kind, cmd, ports, note, label = "go", "go run .", [], "", directory.name
        hints.append("目录里有 go.mod")
        warnings.append("Go 工程没有固定启动端口，启动后到「进程」屏核对")
    elif (directory / "main.py").is_file():
        kind, cmd, ports, note, label = "python", "python main.py", [], "", directory.name
        hints.append("目录里有 main.py")
        ports, port_hints = _scan_text_ports(_read_text(directory / "main.py"))
        hints.extend(port_hints)
    elif (directory / "index.js").is_file():
        kind, cmd, ports, note, label = "node", "node index.js", [], "", directory.name
        hints.append("目录里有 index.js")
    else:
        kind, cmd, ports, note, label = "unknown", "", [], "", directory.name
        warnings.append(
            "这个目录里没找到 package.json / manage.py / *.csproj / Cargo.toml / go.mod / main.py，"
            "认不出怎么启动；请先选一个具体文件，或手工填启动命令"
        )

    if not ports and kind in ("python", "node"):
        warnings.append("没读出端口：启动后到「进程」屏看它实际监听了哪个端口")
    return {
        "kind": kind,
        "cmd": cmd,
        "cwd": directory,
        "label": label,
        "ports": ports,
        "hints": hints,
        "warnings": warnings,
        "note": note,
    }


def _detect_file(path: Path, repo_root: Path) -> dict:
    """文件：按后缀决定解释器，`.exe` 直接执行。"""
    suffix = path.suffix.lower()
    hints: list[str] = []
    warnings: list[str] = []

    if suffix == ".json" and path.name.lower() == "package.json":
        # 选到 package.json 等价于选它所在的工程目录。
        return _detect_dir(path.parent, repo_root)

    if suffix not in _SCRIPT_RUNNERS:
        return {
            "kind": "unknown",
            "cmd": "",
            "cwd": path.parent,
            "label": path.stem,
            "ports": [],
            "hints": [],
            "warnings": [
                f"不认识 {suffix or '无后缀'} 这种文件：支持 .exe/.bat/.cmd/.ps1/.py/.js/.mjs/.jar/.sh，"
                "或直接选一个工程目录"
            ],
            "note": "",
        }

    runner = _SCRIPT_RUNNERS[suffix]
    name = _plain(path.name)
    if runner is None:
        cmd = name
        hints.append(f"{suffix or '无后缀'} 文件直接执行")
    else:
        cmd = f"{runner} {name}"
        hints.append(f"按 {suffix} 后缀用 {runner.split()[0]} 执行")

    ports, port_hints = _scan_text_ports(_read_text(path))
    hints.extend(port_hints)
    if not ports:
        # 不分后缀：`--port` 在 .bat/.ps1 里同样常见，而 .exe 读出来是二进制、
        # 本来就不该扫到东西。两种情况都要明说「没读出来」，不能留空让人以为结论是「无端口」。
        warnings.append("没从文件里读出端口：启动后到「进程」屏看它实际监听了哪个端口，再回来补")

    return {
        "kind": suffix.lstrip(".") or "exe",
        "cmd": cmd,
        "cwd": path.parent,
        "label": path.stem,
        "ports": ports,
        "hints": hints,
        "warnings": warnings,
        "note": "",
    }


def detect_entry(target: str, *, repo_root: Path, group: str = "导入的条目") -> dict:
    """识别一个路径 → 条目草稿。识别不出来也给 `draft`（空命令），只是 `warnings` 里说清楚。"""
    raw = str(target or "").strip().strip('"').strip("'")
    if not raw:
        return {"ok": False, "kind": "unknown", "path": "", "draft": None, "hints": [], "warnings": ["没有给路径"]}

    candidate = Path(raw).expanduser()
    if not candidate.exists():
        # 允许写「相对仓库根」的路径（清单里的 cwd 就是这个写法）。
        alternative = Path(repo_root) / raw
        if alternative.exists():
            candidate = alternative
        else:
            return {
                "ok": False,
                "kind": "unknown",
                "path": raw,
                "draft": None,
                "hints": [],
                "warnings": [f"路径不存在：{raw}"],
            }
    try:
        resolved = candidate.resolve()
    except OSError:
        resolved = candidate

    found = _detect_dir(resolved, repo_root) if resolved.is_dir() else _detect_file(resolved, repo_root)
    ports = list(found["ports"])
    hints = list(found["hints"])
    warnings = list(found["warnings"])
    cmd = str(found["cmd"])
    cwd = Path(found["cwd"])
    label = str(found.get("label") or resolved.stem or resolved.name)
    if not cmd:
        warnings.append("启动命令没能推出来，请手工填")

    if found["kind"] == "django" and not ports:
        ports = [8000]

    mode = {
        "key": "run",
        "label": f"直接启动（{found['kind']}）",
        "cwd": _rel_to_repo(cwd, repo_root),
        "cmd": cmd,
        "ports": ports,
        "url": f"http://127.0.0.1:{ports[0]}" if len(ports) == 1 else "",
        "ports_fixed": len(ports) == 1,
    }
    suggested_id = _suggest_id(label)
    if not suggested_id:
        # 不回空串：路由层会把空 id 兜成 `svc` 并另附一条「id 先填成 svc」的提示，
        # 这里再说一句「需要你手动填」就和屏幕上的实际值自相矛盾了。
        # 只说「建议改名字」，具体值由路由层按它实际填的内容说。
        warnings.append("文件名里没有可用的 ASCII 字符，ID 会是自动生成的，建议改成有意义的名字（只允许字母数字与 . _ -）")

    return {
        "ok": bool(cmd),
        "kind": found["kind"],
        "path": str(resolved),
        "draft": {
            "id": suggested_id,
            "label": label,
            "group": group,
            "note": str(found.get("note") or "")[:120],
            "default_mode": "run",
            "modes": {mode["key"]: mode},
            "icon": "",
        },
        "hints": hints,
        "warnings": warnings,
    }


__all__ = ["detect_entry", "MAX_SCAN_BYTES"]
