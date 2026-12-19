"""自动识别：把「一个文件 / 一个工程目录」变成条目草稿。

全是纯函数测试：在 `tmp_path` 里现造目录结构，不碰真进程、不碰网络，
也不依赖本机恰好装了什么。断言只锁两件事——**填了什么**、**依据说了什么**。
"""

import json

from apphub_services_lib.services.entry_detect import detect_entry


def _repo(tmp_path):
    """一个空仓库根：识别结果里的 `cwd` 会相对它来写。"""
    root = tmp_path / "repo"
    (root / "apps").mkdir(parents=True, exist_ok=True)
    return root


def _write_json(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_exe_becomes_direct_command_with_relative_cwd(tmp_path):
    root = _repo(tmp_path)
    exe = root / "apps" / "tool.exe"
    exe.write_bytes(b"MZ")

    found = detect_entry(str(exe), repo_root=root)

    assert found["ok"] is True
    mode = found["draft"]["modes"]["run"]
    assert mode["cmd"] == "tool.exe"
    assert mode["cwd"] == "apps"
    assert mode["ports"] == []
    assert found["draft"]["label"] == "tool"
    # 认不出端口必须明说，不能让人以为「没端口」是识别结论。
    assert any("没从文件里读出端口" in item for item in found["warnings"])


def test_script_port_is_read_from_content_with_evidence(tmp_path):
    root = _repo(tmp_path)
    script = root / "apps" / "serve.py"
    script.write_text("import uvicorn\nuvicorn.run(app, port=8099)\n", encoding="utf-8")

    found = detect_entry(str(script), repo_root=root)

    mode = found["draft"]["modes"]["run"]
    assert found["kind"] == "py"
    assert mode["cmd"] == "python serve.py"
    assert mode["ports"] == [8099]
    assert mode["url"] == "http://127.0.0.1:8099"
    assert any("--port 8099" in item or "8099" in item for item in found["hints"])


def test_node_project_prefers_dev_script_and_reads_its_port(tmp_path):
    root = _repo(tmp_path)
    project = root / "apps" / "front"
    project.mkdir(parents=True)
    _write_json(
        project / "package.json",
        {"name": "front", "scripts": {"dev": "vite --port 5273"}, "dependencies": {"vite": "^6"}},
    )

    found = detect_entry(str(project), repo_root=root)

    mode = found["draft"]["modes"]["run"]
    assert found["kind"] == "node"
    assert mode["cmd"] == "npm run dev"
    assert mode["ports"] == [5273]
    assert any("scripts.dev" in item for item in found["hints"])


def test_node_project_falls_back_to_framework_default_port(tmp_path):
    root = _repo(tmp_path)
    project = root / "apps" / "front"
    project.mkdir(parents=True)
    _write_json(project / "package.json", {"scripts": {"dev": "vite"}, "devDependencies": {"vite": "^6"}})

    found = detect_entry(str(project), repo_root=root)

    assert found["draft"]["modes"]["run"]["ports"] == [5173]
    assert any("5173" in item for item in found["hints"])


def test_node_project_without_scripts_warns_instead_of_guessing(tmp_path):
    root = _repo(tmp_path)
    project = root / "apps" / "lib"
    project.mkdir(parents=True)
    _write_json(project / "package.json", {"name": "lib"})

    found = detect_entry(str(project), repo_root=root)

    assert found["draft"]["modes"]["run"]["cmd"] == "npm start"
    assert any("没有 dev / start 脚本" in item for item in found["warnings"])


def test_django_project_uses_runserver_and_default_port(tmp_path):
    root = _repo(tmp_path)
    project = root / "apps" / "api"
    project.mkdir(parents=True)
    (project / "manage.py").write_text("", encoding="utf-8")

    found = detect_entry(str(project), repo_root=root)

    mode = found["draft"]["modes"]["run"]
    assert found["kind"] == "django"
    assert mode["cmd"] == "python manage.py runserver 127.0.0.1:8000"
    assert mode["ports"] == [8000]


def test_dotnet_project_reads_launch_settings(tmp_path):
    root = _repo(tmp_path)
    project = root / "apps" / "svc"
    (project / "Properties").mkdir(parents=True)
    (project / "Svc.csproj").write_text("<Project />", encoding="utf-8")
    _write_json(
        project / "Properties" / "launchSettings.json",
        {"profiles": {"http": {"applicationUrl": "http://127.0.0.1:5301"}}},
    )

    found = detect_entry(str(project), repo_root=root)

    mode = found["draft"]["modes"]["run"]
    assert found["kind"] == "dotnet"
    assert mode["cmd"] == "dotnet run --project Svc.csproj"
    assert mode["ports"] == [5301]


def test_powershell_script_gets_bypass_prefix(tmp_path):
    root = _repo(tmp_path)
    script = root / "apps" / "boot.ps1"
    # 这是「打开浏览器」，不是监听端口：不能填进端口栏。
    # 填错的后果是确定的坏——真起时要么被「端口已被占用」拦下，
    # 要么等超时后被自己的错误声明杀掉。
    script.write_text("Start-Process http://127.0.0.1:6001\n", encoding="utf-8")

    found = detect_entry(str(script), repo_root=root)

    mode = found["draft"]["modes"]["run"]
    assert mode["cmd"].startswith("powershell -NoProfile -ExecutionPolicy Bypass -File ")
    assert mode["ports"] == []
    # 不填不等于不说：要留下依据并明确要求确认。
    assert any("6001" in item and "确认" in item for item in found["hints"])


def test_comment_example_does_not_win_over_real_listener_port(tmp_path):
    root = _repo(tmp_path)
    script = root / "apps" / "serve.py"
    script.write_text(
        "# 打开 http://127.0.0.1:8000 看看\n"
        "import uvicorn\n"
        "uvicorn.run(app, host=\"0.0.0.0\", port=5097)\n",
        encoding="utf-8",
    )

    found = detect_entry(str(script), repo_root=root)

    # 注释里的 8000 是文档示例，必须被剔掉；真监听的是 5097。
    assert found["draft"]["modes"]["run"]["ports"] == [5097]


def test_vite_config_server_port_overrides_framework_default(tmp_path):
    """`vite.config.ts` 的 `server.port` 才是 dev 监听端口，优先于框架默认 5173。

    同时验证：覆盖之后那条「Vite 默认 5173」的依据必须被删掉，
    否则同一屏会给出两条互相矛盾的证据。
    """
    root = _repo(tmp_path)
    project = root / "apps" / "front"
    project.mkdir(parents=True)
    _write_json(project / "package.json", {"scripts": {"dev": "vite"}, "devDependencies": {"vite": "^6"}})
    (project / "vite.config.ts").write_text(
        "export default {\n"
        "  // 本工程固定 5101\n"
        "  server: {\n"
        "    host: '127.0.0.1',\n"
        "    // proxy 是嵌套对象，且写在 port 前面：只按 `server: { ... port }`\n"
        "    // 那种扁平正则会跨不过嵌套，回落成错误的 5173。\n"
        "    proxy: { '/api': { target: 'http://127.0.0.1:5100' } },\n"
        "    port: 5101,\n"
        "  },\n"
        "  preview: { port: 5102 },\n"
        "}\n",
        encoding="utf-8",
    )

    found = detect_entry(str(project), repo_root=root)

    mode = found["draft"]["modes"]["run"]
    assert mode["ports"] == [5101]
    assert not any("5173" in item for item in found["hints"])
    assert any("server.port" in item for item in found["hints"])


def test_client_dependency_port_is_not_mistaken_for_listen_port(tmp_path):
    root = _repo(tmp_path)
    script = root / "apps" / "worker.py"
    script.write_text(
        "import redis\ncache = redis.Redis(host=\"localhost\", port=6379)\n",
        encoding="utf-8",
    )

    found = detect_entry(str(script), repo_root=root)

    # 6379 是它连的 redis，不是它自己监听的端口。
    assert found["draft"]["modes"]["run"]["ports"] == []
    assert any("6379" in item for item in found["hints"])


def test_dotnet_project_in_subdirectory_is_found_with_its_launch_settings(tmp_path):
    """工程在 `src/<模块>/` 下、顶层只有 `.slnx` 时也要认出来。

    常见 .NET 工程就是这种布局（`src/Demo.Server/*.csproj` + 顶层 `*.slnx`）：
    只 glob 顶层 csproj/sln 会把自家模块判成「不认识怎么启动」。
    """
    root = _repo(tmp_path)
    project = root / "apps" / "mod-x"
    core = project / "src" / "ModX.Core"
    server = project / "src" / "ModX.Server"
    (server / "Properties").mkdir(parents=True)
    core.mkdir(parents=True)
    (project / "ModX.slnx").write_text("<Solution />", encoding="utf-8")
    (core / "ModX.Core.csproj").write_text("<Project />", encoding="utf-8")
    (server / "ModX.Server.csproj").write_text("<Project />", encoding="utf-8")
    _write_json(
        server / "Properties" / "launchSettings.json",
        {"profiles": {"http": {"applicationUrl": "http://127.0.0.1:5085"}}},
    )

    found = detect_entry(str(project), repo_root=root)

    mode = found["draft"]["modes"]["run"]
    assert found["kind"] == "dotnet"
    assert mode["ports"] == [5085]
    # 有 launchSettings 的那个工程才是可运行入口，不能按路径排序挑到 Core。
    assert mode["cmd"] == "dotnet run --project src/ModX.Server/ModX.Server.csproj"


def test_dotnet_urls_flag_is_read_from_command_line(tmp_path):
    """`--urls http://*:8080` 是 Kestrel 的绑定地址，等价于监听端口。

    示例清单里 demo-web/demo-console 就是用 `--urls` 写的：只认 `--port` 会读不出来。
    """
    root = _repo(tmp_path)
    script = root / "apps" / "run.ps1"
    script.write_text("dotnet app.dll --urls http://*:5099\n", encoding="utf-8")

    found = detect_entry(str(script), repo_root=root)

    assert found["draft"]["modes"]["run"]["ports"] == [5099]


def test_client_port_appearing_first_does_not_hide_the_real_listener(tmp_path):
    """文件里先出现客户端配置、后出现真监听端口时，后者必须还能被读到。

    曾经这里用 `break`：第一个 `port=` 是客户端语义就放弃整个模式，
    于是识别结果取决于两段的先后顺序。
    """
    root = _repo(tmp_path)
    script = root / "apps" / "serve.py"
    script.write_text(
        "import redis\n"
        "cache = redis.Redis(host=\"localhost\", port=6379)\n"
        "import uvicorn\n"
        "uvicorn.run(app, port=8080)\n",
        encoding="utf-8",
    )

    found = detect_entry(str(script), repo_root=root)

    assert found["draft"]["modes"]["run"]["ports"] == [8080]


def test_vite_server_without_own_port_does_not_borrow_a_neighbour_port(tmp_path):
    """`server` 自己没写 port 时，绝不能取 preview / proxy 内层 / 后续 server 的 port。

    取到别人的端口比取不到更坏：5173 撞端口会被 6006 拦住（看得见），
    而一个「别人的端口」起得来却永远不就绪，最后超时把正确的进程杀掉。
    """
    root = _repo(tmp_path)
    project = root / "apps" / "front"
    project.mkdir(parents=True)
    _write_json(project / "package.json", {"scripts": {"dev": "vite"}, "devDependencies": {"vite": "^6"}})
    (project / "vite.config.ts").write_text(
        "export default {\n"
        "  server: { host: '127.0.0.1' },\n"
        "  preview: { port: 4173 },\n"
        "  test: { server: { port: 5000 } },\n"
        "}\n",
        encoding="utf-8",
    )

    found = detect_entry(str(project), repo_root=root)

    # 认不出来就回落框架默认，并说明依据；绝不能填 4173 或 5000。
    assert found["draft"]["modes"]["run"]["ports"] == [5173]


def test_proxy_inside_server_does_not_hide_the_real_port(tmp_path):
    """`server` 里的 `proxy` 嵌套对象写在 `port` 前面时仍要读到 port。"""
    root = _repo(tmp_path)
    project = root / "apps" / "front"
    project.mkdir(parents=True)
    _write_json(project / "package.json", {"scripts": {"dev": "vite"}, "devDependencies": {"vite": "^6"}})
    (project / "vite.config.ts").write_text(
        "export default {\n"
        "  server: {\n"
        "    proxy: { '/api': { target: 'http://127.0.0.1:5100', port: 8080 } },\n"
        "    port: 5101,\n"
        "  },\n"
        "}\n",
        encoding="utf-8",
    )

    found = detect_entry(str(project), repo_root=root)

    # proxy 内层那个 port: 8080 属于别的对象，不能当自己的监听端口。
    assert found["draft"]["modes"]["run"]["ports"] == [5101]


def test_client_command_port_flag_is_not_taken_as_listen_port(tmp_path):
    """`mysql --port=3306` 的 3306 是它连的库，不是监听端口。"""
    root = _repo(tmp_path)
    script = root / "apps" / "db.ps1"
    script.write_text("mysql --port=3306 -h db.prod -u app\n", encoding="utf-8")

    found = detect_entry(str(script), repo_root=root)

    assert found["draft"]["modes"]["run"]["ports"] == []


def test_proxy_headers_is_not_mistaken_for_a_client(tmp_path):
    """`proxy_headers=True` 是合法的服务端写法，不能因为含 `proxy` 就丢掉端口。"""
    root = _repo(tmp_path)
    script = root / "apps" / "serve.py"
    script.write_text(
        "import uvicorn\nuvicorn.run(app, port=8080, proxy_headers=True)\n",
        encoding="utf-8",
    )

    found = detect_entry(str(script), repo_root=root)

    assert found["draft"]["modes"]["run"]["ports"] == [8080]


def test_appsettings_urls_follow_the_project_the_command_runs(tmp_path):
    """端口必须来自命令真正跑的那个工程的配置。

    根目录也常有 `appsettings.json`，按整条路径字典序取第一份的话根目录几乎
    总能赢，端口就会来自一个根本不运行的工程 —— 起得来却永远不就绪。
    """
    root = _repo(tmp_path)
    project = root / "apps" / "mod-x"
    server = project / "src" / "ModX.Server"
    server.mkdir(parents=True)
    (project / "ModX.slnx").write_text("<Solution />", encoding="utf-8")
    (server / "ModX.Server.csproj").write_text("<Project />", encoding="utf-8")
    # 根目录那份字典序在前（appsettings.json < src/...），工程里那份才是真的。
    _write_json(project / "appsettings.json", {"Urls": "http://*:8080"})
    _write_json(server / "appsettings.json", {"Urls": "http://*:5085"})

    found = detect_entry(str(project), repo_root=root)

    mode = found["draft"]["modes"]["run"]
    assert mode["cmd"] == "dotnet run --project src/ModX.Server/ModX.Server.csproj"
    assert mode["ports"] == [5085]


def test_appsettings_conflict_hint_uses_paths_not_bare_names(tmp_path):
    """两份同名 `appsettings.json` 端口不同时，提示要能区分是哪一个。"""
    root = _repo(tmp_path)
    project = root / "apps" / "mod-x"
    server = project / "src" / "ModX.Server"
    server.mkdir(parents=True)
    (project / "ModX.slnx").write_text("<Solution />", encoding="utf-8")
    (server / "ModX.Server.csproj").write_text("<Project />", encoding="utf-8")
    _write_json(project / "appsettings.json", {"Urls": "http://*:8080"})
    _write_json(server / "appsettings.json", {"Urls": "http://*:5085"})

    found = detect_entry(str(project), repo_root=root)

    conflict = [item for item in found["hints"] if item.startswith("另有")]
    assert conflict, "两份配置端口不同时必须说一声"
    assert "8080" in conflict[0]
    # 选中的那份必须带路径：只说文件名的话，两份同名 `appsettings.json`
    # 在屏幕上是同一个词，用户根本不知道我们取了哪个目录的。
    assert "src/ModX.Server/appsettings.json" in conflict[0], "选中的那份要带路径"


def test_vite_server_anchor_must_be_top_level(tmp_path):
    """`test.server.port` 不是 dev 的端口，哪怕它写在真 `server` 前面。"""
    root = _repo(tmp_path)
    project = root / "apps" / "front"
    project.mkdir(parents=True)
    _write_json(project / "package.json", {"scripts": {"dev": "vite"}, "devDependencies": {"vite": "^6"}})
    (project / "vite.config.ts").write_text(
        "export default {\n"
        "  test: { server: { port: 5000 } },\n"
        "  server: { port: 5101 },\n"
        "}\n",
        encoding="utf-8",
    )

    found = detect_entry(str(project), repo_root=root)

    assert found["draft"]["modes"]["run"]["ports"] == [5101]


def test_filtered_port_flag_still_leaves_a_hint(tmp_path):
    """端口被客户端语义挡下时不填，但要留一句话说明「这里写过端口」。"""
    root = _repo(tmp_path)
    script = root / "apps" / "serve.ps1"
    # `--proxy-config` 是合法的服务端参数，不该让端口被悄悄丢掉。
    script.write_text("ng serve --port 4200 --proxy-config proxy.conf.json\n", encoding="utf-8")

    found = detect_entry(str(script), repo_root=root)

    assert found["draft"]["modes"]["run"]["ports"] == []
    assert any("4200" in item for item in found["hints"]), "不能连提示都不给"


def test_unknown_suffix_reports_what_is_supported(tmp_path):
    root = _repo(tmp_path)
    doc = root / "apps" / "notes.txt"
    doc.write_text("hi", encoding="utf-8")

    found = detect_entry(str(doc), repo_root=root)

    assert found["ok"] is False
    assert found["warnings"] and "不认识" in found["warnings"][0]
    assert ".exe" in found["warnings"][0]


def test_missing_path_is_reported_not_guessed(tmp_path):
    root = _repo(tmp_path)

    found = detect_entry(str(root / "apps" / "ghost.exe"), repo_root=root)

    assert found["ok"] is False
    assert found["draft"] is None
    assert "不存在" in found["warnings"][0]


def test_relative_to_repo_path_is_accepted(tmp_path):
    root = _repo(tmp_path)
    (root / "apps" / "run.py").write_text("", encoding="utf-8")

    found = detect_entry("apps/run.py", repo_root=root)

    assert found["ok"] is True
    assert found["draft"]["modes"]["run"]["cwd"] == "apps"


def test_path_outside_repo_keeps_absolute_cwd(tmp_path):
    root = _repo(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    exe = outside / "x.exe"
    exe.write_bytes(b"MZ")

    found = detect_entry(str(exe), repo_root=root)

    # 仓库外的程序只能写绝对路径：这条记录换机器就得改，是识别不掉的代价。
    assert found["draft"]["modes"]["run"]["cwd"] == str(outside)


def test_non_ascii_name_warns_that_id_is_generated(tmp_path):
    root = _repo(tmp_path)
    exe = root / "apps" / "示例服务.exe"
    exe.write_bytes(b"MZ")

    found = detect_entry(str(exe), repo_root=root)

    # 中文名做不出合法 id，必须明说「id 是自动生成的、建议改名」。
    # 这里不能说「需要你手动填」：路由层随后会把它兜成 `svc` 并另说一句，
    # 同屏两条口径不同的提示会让人不知道该不该动那个框。
    assert found["draft"]["id"] == ""
    assert any("ID 会是自动生成的" in item for item in found["warnings"])
    assert not any("手动填" in item for item in found["warnings"])


def test_empty_input_returns_not_ok(tmp_path):
    found = detect_entry("   ", repo_root=_repo(tmp_path))

    assert found["ok"] is False
    assert found["draft"] is None


def test_package_json_pick_is_treated_as_its_directory(tmp_path):
    root = _repo(tmp_path)
    project = root / "apps" / "web"
    project.mkdir(parents=True)
    _write_json(project / "package.json", {"scripts": {"start": "node server.js --port 5500"}})

    found = detect_entry(str(project / "package.json"), repo_root=root)

    mode = found["draft"]["modes"]["run"]
    assert mode["cwd"] == "apps/web"
    assert mode["cmd"] == "npm start"
    assert mode["ports"] == [5500]
