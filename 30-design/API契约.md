# apphub API 契约（业务端点 + 壳管理 API）

本文件是 apphub 的 HTTP 接口总表：§1~§5 共 94 条业务端点，§6 起补充插件化后的壳管理 API、健康检查、事件门面、插件静态资源与错误码。实现口径以 [《插件契约》](插件契约.md) 为准，关键设计取舍见 [《设计决策记录》](设计决策记录.md)。

## 0. 共性约定

- 响应 envelope：`{code: 0, message: "ok", data: ..., trace_id: "..."}`；业务错误仍回 HTTP 200，靠非 0 `code` 区分（由 `src/apphub/application/shared/errors.py` 定义），`AppError` 由 `adapters/inbound/shell_http/app.py` 的统一异常处理转 envelope。未捕获异常回 HTTP 500 + `code=6999`。
- 控制台鉴权：由壳中间件统一拦截，除 `/api/auth/status`、`/api/auth/login` 外的 `/api/*` 都要过门；请求头 `X-AppHub-Token`（兼容 `X-DeployHub-Token`），`?token=` 仅作兼容；两头同时出现且值不同回 `6013`。CORS 只放行 Vite dev 的 5101，并放行 `X-Filename` 头（插件 zip 原始字节上传用）。
- 仓库锁定规则：至少存在一个启用的可读资源源，才显示仓库并允许传输（`unlocked`）。`appbox`/`native` 源沿用“公开源匿名访问，或本机保存了非空仓库令牌（`credentials` 中 `repo-default` 或任一源读令牌）”的规则；`dingtalk` 源在启用且已绑定钉钉授权、空间与目录时即可读，不需要仓库令牌。公开源只读，保存为公开会清除该源读写令牌。私有源只向同源地址发送读令牌，跨源跳转不携带令牌。未解锁时除设置、钉钉授权管理与配置导入导出/预览外的仓库与传输端点抛 `AppError(CODE_REPO_LOCKED, ..., field="repositories")`，不发起任何外网请求。
- 持久化分工（插件化后）：`data/apphub.sqlite3` 的 12 张业务表归 `apphub-apps` 自持（表结构见 `plugins/apphub-apps/py/apphub_apps_lib/outbound/sqlite_catalog/store.py`）；文件落在 `AppPaths`（`data/apps` 托管安装、`data/downloads` 下载暂存、`data/uploads` 浏览器上传暂存、`data/published` 发布快照、`data/staging` 解压暂存）；插件的纯偏好落在 `data/plugin-data/<pluginId>/settings.json`；插件期望态落在 `data/plugins-state.json`；本机凭证仍在 `config/credentials.json`（只存引用）。
- 测试：与模块共置，放 `<模块>/tests/test_*.py`；壳测试在 `src/apphub/host/tests/`，插件测试在 `plugins/<id>/py/<pkg>_lib/**/tests/`；使用 pytest + `tmp_path` + `TestClient`；不得访问真实外网。

## 1. 应用（P3）

模块（插件化后）：`plugins/apphub-apps/py/apphub_apps_lib/apps/{model,ports,usecase}.py`；存储：`.../outbound/sqlite_catalog/apps_store.py`；路由：`.../http/apps_routes.py`，作为 `APIRouter` 由插件入口 `ctx.register_router(..., prefix="/api/apps")` 绑定到官方槽位。部署相关 5 条端点也合并在 `/api/apps` 前缀下（见 §5）。

数据视图：
```
AppView = {id, external_id, name, category, description, icon, active_install_id, installs: [InstallView], has_bundle, bundle_services,
           installed_at, last_used_at, created_at, updated_at}
InstallView = {id, app_id, version, name, kind, install_path, entry, args, category, description, icon,
               source_id, source_url, digest, size_bytes, risk, active, created_at, updated_at, has_bundle, bundle_services}
```
端点：
| 方法与路径 | 请求 | 返回 / 说明 |
| --- | --- | --- |
| `GET /api/apps` | query: `q`, `category`, `sort`（`recent` 默认 / `installed_desc` / `installed_asc` / `category` / `name`；未知值回退 `recent`） | `{apps: [AppView], categories: [str]}`；`recent` 按 `last_used_at` 倒序、未使用过的按 `installed_at` 倒序；`installed_*` 按 `installed_at` 排；`category` 空分类排最后。`installed_at` 取最近一次安装版本时间，`last_used_at` 在 `open` 启动成功后更新。后端 `category`/`name` 用 Unicode `casefold` 排序；壳前端列表展示时按 `Intl.Collator('zh-CN')` 对分组重排（中文按拼音序），以界面为准 |
| `GET /api/apps/{app_id}/installs/{install_id}/icon` | 按应用和安装双重定位 | 安装根内图片或 Windows 入口程序图标。图标缺失返回 HTTP 404，前端按类型回退到 SVG。 |
| `GET /api/apps/{app_id}` | | `AppView` |
| `POST /api/apps/import` | `{path, kind: "reference"\|"copy", name?, version?, category?, description?, entry?, args?}` | `{app, install, created, bundle: {present, services: [...]}}`。`path` 可为文件、目录、`.exe`、`.lnk`/`.url`、`.zip`（应用包，解压到托管区）。`kind=reference` 保留原路径，`copy` 复制到 `data/apps/<app_id>/<version>`。自动探测入口（单 EXE、目录内 `.exe`/`start.*`、ZIP 根入口）与版本（exe 文件版本或 `yy.MMdd.HHmmss`）。识别根目录 `apphub.yaml`/`apphub.yml`（两者并存视为冲突提示）。 |
| `POST /api/apps/upload` | multipart `file` | `{path, filename, size}`：写到 `data/uploads/<uuid>/<filename>` 返回宿主机路径，供前端随后调用 import(`copy`)。 |
| `POST /api/apps/import-appbox/preview` | `{config_path?}` | `{found, config_path, items: [InstallView-like + duplicate], skipped: [...]}`；只读解析旧 `ConfigAppBox.yml` 的 `LocalURIs`/`RemoteURIs` 与各工作区 `ConfigAppList.yml`（`AppItem` 字段），不写原文件。 |
| `POST /api/apps/import-appbox` | `{config_path?, confirm: true}` | `{imported: [id], duplicates: [id], skipped: [...]}`。 |
| `POST /api/apps/{app_id}/open` | `{install_id?, target?: "app"\|"install_dir"\|"package_dir"}`（默认 `app`） | `target=app`：`{opened: true, method: "process"\|"file"\|"url", path}`，激活对应安装、用结构化 `argv` 启动并刷新 `last_used_at`；`install_dir`/`package_dir`：`{opened: true, method: "folder", path}`，在系统文件管理器打开入口所在目录/包根目录（Windows 下 `install_dir` 选中入口文件），不改当前激活版本。目录或引用失效返回 `CODE_APP_INVALID`。 |
| `POST /api/apps/{app_id}/copy-package` | `{install_id?, dest_dir}`（`dest_dir` 必须是绝对路径） | `{copied: true, path, filename, size_bytes, kind: "zip"\|"file"}`；目录安装打包为 zip、单文件安装按原文件复制到目标目录；目录不存在自动创建，重名自动追加 `-2`，不覆盖；目标位于源包目录内部返回 `6010`。 |
| `POST /api/apps/{app_id}/versions/{install_id}/activate` | | `AppView` |
| `PATCH /api/apps/{app_id}` | `{name?, category?, description?, icon?}` | `AppView` |
| `GET /api/apps/{app_id}/versions/{install_id}/uninstall-preview` | | 见 §5（由 deployments 提供，apps 路由不得重复注册） |

## 2. 仓库与配置（P4）

模块（插件化后）：`plugins/apphub-apps/py/apphub_apps_lib/repositories/{model,ports,usecase}.py`；存储：`.../outbound/sqlite_catalog/repository_store.py`；旧 AppBox 协议读取与配置粘贴解析：`.../outbound/repository_client.py`（含 `load_appbox_catalog(url, token, ...)` 与 `parse_config_text`）；路由：`.../http/repositories_routes.py`，绑定到官方槽位 `/api/repositories`。

- 源协议：`protocol in ("appbox", "native", "dingtalk")`；`appbox` 读取 `GET <url>/ConfigAppList.yml`（工作区 URL 可直接给），条目映射 `AppItem`（`Uri/Name/Version/InitFile/AppItemTypeCode/Category/Description/Size/IconDept`），包 URL `<url>/<Uri>_<Version>.zip`（应用/应用包）或 `<url>/<InitFile>`（单文件）。旧公开源可以匿名读取，不发送令牌；`appbox` 源没有可信 digest 时标记 `unverified`。
- `native` 源：`GET <url>/v1/catalog?page=&page_size=` 返回 `{items:[{app_key, name, version, category, description, entry, digest, size_bytes, filename, download_url}], next_page}`；包地址 `/v1/packages/<digest>`，支持 Range。
- `dingtalk` 源（钉盘 / 知识库仓库）：源记录保存 `auth_id / space_id / space_type / space_name / root_folder_id / folder_id / folder_path / scan_depth`，`url` 为合成的 `dingtalk://<space_id>/<folder_id>`。`space_type` 取值为 `mySpace / orgSpace`（钉盘）或 `myWikiSpace / orgWikiSpace`（知识库）；旧数据 `space_type=''` 按钉盘向后兼容。通过本机 `dws` CLI 使用**每个授权独立隔离**的 `DWS_CONFIG_DIR`/`DWS_KEYCHAIN_DIR` 访问钉盘/知识库（不改动 `~/.dws` 系统登录态）：
  - 刷新目录：钉盘从 `folder_id`（空则 `root_folder_id`）开始用 `drive +list`，知识库用 `wiki node list --workspace <workspaceId>`（根目录不传 `--folder`；知识库根可能没有 `rootFolderId`）；有界 BFS，`scan_depth` 默认 3（范围 1..5，1=仅当前目录）；读取 `.zip` 与 `.yml/.yaml`，知识库条目返回的 `name + extension` 会拼成完整文件名后再识别。
  - 包识别：默认按 `名称_版本.zip` 的**最后一个下划线**拆分且版本段以数字开头（`DemoApp_1.2.3.zip`→`DemoApp`/`1.2.3`）；与 zip 并列的同名 AppItem `.yml/.yaml` 优先级更高（优先 `<zip 去后缀>.yml`，再回退 `<名称>.yml` 且版本须一致），可提供 `Name/Uri/Version/InitFile/Description/Category/IconDept/Digest/AppHubPlugin` 等字段。下载解压后默认优先探测 `<名称>.exe`（AppItem 的 `InitFile` 优先，可位于包内子目录）；找不到再回退既有入口探测；包根 `apphub.yaml`/`apphub.yml` 仍按部署模块解析服务/插件。
  - 下载：`resolve_download` 用授权解析当前目录条目的钉盘文件节点（`extra.download_node_id`）换取带时效的 HTTP(S) 地址，支持 Range；传输任务每次开跑/恢复都会重新换取，避免使用过期地址。
  - 上传：推送到 `dingtalk` 源时生成 `<Uri>_<版本>.zip` 与同名 AppItem `.yml`（`AppItemTypeCode: 3`）上传到目标文件夹；钉盘用 `--space-id`，知识库必须用 `--workspace <workspaceId>`（根目录不传 `--folder`，同名 yml 覆盖用 `--node <nodeId> --workspace <workspaceId>`）；同名 zip 已存在时拒绝覆盖；同名 yml 已存在时读取并合并未知字段后覆盖更新；yml 上传失败会尽力回滚刚上传的 zip（知识库回滚删除需带 `--workspace`；若当前 dws 不支持知识库节点覆盖，会明确报错并回滚）。
- 目录缓存：按源（source_id）缓存到 `source_catalog`/`source_meta`；离线保留上次有效目录并标 `stale`；同一源并发刷新合并为一次在途请求；源响应带 ETag/Last-Modified 时用条件 GET（304 跳过解析）；无校验头时比较内容 sha256，未变跳过解析。刷新失败不覆盖旧目录。
- 配置文本：JSON（UTF-8），可带 `{"format": "apphub-config-v1", "sources": [...], "default_token"?: "..."}`；粘贴导入时先解析校验，不存在/非法保留原状。默认导出不含密钥（`include_secrets=false`）；带密钥导出需显式 `include_secrets=true`。导入前自动保存旧配置到 `credentials` 的 `config-backup`（供 restore）。

端点：
| 方法与路径 | 请求 | 返回 / 说明 |
| --- | --- | --- |
| `GET /api/repositories/settings` | | `{unlocked, sources: [...], resource_server: {enabled, bind_host, bind_port, allow_upload}, has_token}`（令牌只回 `mask`） |
| `PUT /api/repositories/settings` | `{sources: [{id?, name, url?, protocol?, token?, write_token?, enabled?, is_public?, auth_id?, space_id?, space_type?, space_name?, root_folder_id?, folder_id?, folder_path?, scan_depth?}], token?}` | `settings`；`token` 写 `credentials["repo-default"]`；源令牌写 `credentials["source-<id>"]`。`dingtalk` 源不要求 `url`/令牌，但 `auth_id` 与空间/目录必填（知识库源只需 `space_id=workspaceId`，`root_folder_id/folder_id` 可为空表示库根）；修改 `auth_id/space_id/space_type/root_folder_id/folder_id/scan_depth` 会清空该源旧目录缓存。 |
| `GET /api/repositories` | query: `q, category, source_id, page=1, page_size=100, grouped=0, refresh=0` | `{unlocked, sources: [{id,name,protocol,enabled,is_public,last_ok_at,last_error,stale,entry_count}], items: [CatalogItem], categories: string[], total}`。`CatalogItem` 含 `has_icon, published_at, updated_at, catalog_updated_at, app_id?, source_id, source_name, app_key, version, name, category, description, init_file, item_type, size_text, digest, installed, install_id, transfer_id, manual`；钉盘条目另带 `protocol, rel_path, space_name, folder_path, zip_name, full_path, yml_name, source_kind`（`folder_path` 为相对空间根的完整目录，`full_path` 含空间/目录/包文件名，`yml_name` 与 `source_kind` 标明同目录 AppItem 描述文件）。`categories` 为全部可读源的去重分类，不受分页影响。`grouped=1` 时先筛选再按 `app_key` 分页，`total` 计应用数，`version_total` 计匹配的资源条数，`items` 包含本页应用的所有匹配版本。默认保持逐条分页。 |
| `POST /api/repositories/refresh` | `{source_id?}` | `{refreshed: [{source_id, ok, count, error, warnings?}]}`（钉盘源可能带 `warnings`，如无权限子目录跳过、同名 yml 解析失败等） |
| `GET /api/repositories/icon` | `source_id, app_key, version` | 只读已授权源中指定版本的内嵌位图。按文件签名返回图片类型，缺失或不支持返回 404。 |
| `POST /api/repositories/items` | `{source_id, app_key, version, download_url, name?, category?, description?, init_file?, digest?, size_text?}` | 登记或更新本机手动条目。仅接受与仓库同协议、主机、端口的 HTTP(S) `.zip` 直链。远端同标识同版本优先。刷新保留其余手动条目，删除或换址会清理该源本机目录。 |
| `POST /api/repositories/items/remove` | `{source_id, app_key, version}` | 返回 `{source_id, app_key, version, removed: true}`。只移除手动条目，不修改远端或已安装文件。 |
| `POST /api/repositories/config/export` | `{include_secrets?: false}` | `{text}` |
| `POST /api/repositories/config/preview` | `{text}` | `{added, updated, removed, token_changes, warnings}` |
| `POST /api/repositories/config/import` | `{text, confirm: true}` | `settings`（整体替换源配置并暂停失效源的任务）；`confirm!=true` 返回预览。 |
| `POST /api/repositories/config/restore` | | `settings`（恢复上次导入前配置） |
| `GET /api/repositories/dingtalk/accounts` | | `{settings: {dws_path, dws_available, dws_resolved_path, dws_error}, accounts: [{id, display_name, corp_id, corp_name, user_id, user_name, status, last_error, last_checked_at, source_count, created_at, updated_at}]}` |
| `PUT /api/repositories/dingtalk/settings` | `{dws_path?}` | 更新 `data/dingtalk/settings.json` 的 dws 路径并返回与上一行相同的结构；显式路径不可用时返回 `CODE_CONFIG_INVALID`（不会静默回退到其它 dws）。 |
| `POST /api/repositories/dingtalk/accounts/login` | `{account_id?}` | 启动隔离的 `dws auth login --recommend --no-browser` 会话，返回 `{session_id, status: "starting"\|"pending", auth_url, error, account_id}`；传 `account_id` 表示重新授权已有账号。 |
| `GET /api/repositories/dingtalk/accounts/login/{session_id}` | | 轮询登录会话：`status` 为 `starting/pending/success/failed/canceled`；成功时附 `account` 视图。 |
| `POST /api/repositories/dingtalk/accounts/login/{session_id}/cancel` | | 终止隔离登录进程、清理临时授权目录并返回会话视图。 |
| `GET /api/repositories/dingtalk/accounts/{account_id}/spaces` | | `{account_id, spaces: [{space_id, space_name, space_type, root_folder_id, readable, error, source_count?, root_source_id?}], warnings}`；同时返回钉盘空间（`mySpace/orgSpace`）与知识库（`myWikiSpace/orgWikiSpace`）；逐空间探测可读性（知识库根无 `rootFolderId` 时列库根探测），无权限标 `readable=false`。 |
| `GET /api/repositories/dingtalk/accounts/{account_id}/folders` | query: `folder_id`, 可选 `space_id`, `space_type` | `{account_id, folder_id, space_id, space_type, folders: [{folder_id, name}], truncated}`；只返回直接子文件夹；知识库请求必须带 `space_id=workspaceId`，`folder_id` 为空表示库根。 |
| `POST /api/repositories/dingtalk/accounts/{account_id}/spaces/add` | `{items: [{space_id, folder_id?, folder_path?, folder_name?, name?, scan_depth?}]}` | 校验空间可读与目录归属后加入仓库源；支持钉盘与知识库（知识库空间 `root_folder_id` 可为空，`folder_id` 可为空表示库根或所选子目录；`inspect_node` 兼容小写 `nodeType` 与 `workspaceId/ws`）；返回 `{added: [source], duplicates: [source_id], settings}`。 |
| `DELETE /api/repositories/dingtalk/accounts/{account_id}` | | 仅删除该账号在 `data/dingtalk/accounts/<id>` 的隔离授权目录；仍被仓库源引用时返回 `6010` 并列出引用源，不触碰系统 `~/.dws`。 |

`published_at` 和 `updated_at` 来自资源源，缺失时为空。`catalog_updated_at` 是本机目录条目写入时间，源的 `last_ok_at` 是最近同步成功时间。应用和安装时间均为 Unix 秒。安装级 `has_bundle` 表示该版本根清单能解析出服务，应用级对应当前版本。MCP 的 `list_apps` 和 `list_catalog` 同步返回这些诊断字段。

## 3. 传输与下载（P4）

模块（插件化后）：`plugins/apphub-apps/py/apphub_apps_lib/transfers/{model,ports,usecase,downloader}.py`；存储：`.../outbound/sqlite_catalog/transfer_store.py`；路由：`.../http/transfers_routes.py`，绑定到官方槽位 `/api/transfers`。下载线程使用 `urllib.request`（`Accept-Ranges`/`Range` 支持，流式 64KB 块写 `.part`，按时间窗更新已收字节/速度），支持暂停（Event）、恢复（带 `Range` 与 `If-Range`/ETag 条件）、取消并清理（`.part`、断点、解压暂存）；状态持久化，进程重启后暂停任务仍可恢复；并发上限默认 2。

端点：
| 方法与路径 | 请求 | 返回 / 说明 |
| --- | --- | --- |
| `GET /api/transfers` | | `{tasks: [TransferView]}` |
| `POST /api/transfers/clear` | `{ids: string[]}` | `{removed: number}`。只清理指定的已完成或取消且已清理干净的记录。跳过在途、失败和有待清理文件的任务。保留安装、应用和文件。空列表不删除。 |
| `POST /api/transfers/download` | `{source_id, app_key, version, name?, url?, init_file?, item_type?, digest?, size_bytes?}` | `TransferView`。同 source+app_key+version 且未取消/失败的任务复用；完成安装后写入 apps/installs/active_installs（安装到 `data/apps/<app_id>/<version>/`，复用 §1 的导入登记），返回 `install_id`。 |
| `POST /api/transfers/{id}/pause` | | `TransferView`（`downloading/queued -> paused`） |
| `POST /api/transfers/{id}/resume` | | `TransferView`（`paused -> downloading`） |
| `POST /api/transfers/{id}/cancel` | | `TransferView`（清理 `.part` 与暂存，`state=canceled`） |
| `POST /api/transfers/{id}/cleanup` | | 清理失败的取消任务并重试清理。 |

`TransferView = {id, source_id, app_key, version, name, kind, state, total_bytes, received_bytes, speed_bps, error, cleanup_pending, install_id, digest_expected, digest_actual, created_at, updated_at}`。状态值：`queued` / `downloading` / `paused` / `completed` / `failed` / `canceled`（清理失败另见 `cleanup` 接口）。

## 4. 发布、资源服务与推送（P5）

模块（插件化后）：`plugins/apphub-apps/py/apphub_apps_lib/publishing/{model,usecase,archive,resource_http}.py`；存储：`.../outbound/sqlite_catalog/publishing_store.py`；独立监听：`.../publishing/resource_http.py`（标准库 `ThreadingHTTPServer`，由 `PublishingService` 启停，绑配置地址端口，不影响控制台端口）；路由：`.../http/publishing_routes.py`，绑定到官方槽位 `/api/publishing`。

资源服务端点（独立端口，Bearer token 校验 `shares` 表的 sha256；未启用不监听）：
- `GET /v1/health` → `{ok: true, service: "apphub"}`（无需鉴权，仅存活）。
- `GET /v1/catalog?page=&page_size=` → `{items: [{app_key, name, version, category, description, entry, digest, size_bytes, filename}], total}`，只含 `visible=1` 且未删除的发布项；`scopes` 非空时只含允许的 app_key。
- `GET /v1/packages/{digest}` → 二进制 zip；支持 `Range: bytes=start-end` 返回 206 与 `Content-Range`、`Accept-Ranges: bytes`；需 read 或 write 权限。
- `POST /v1/uploads` → 仅 `allow_upload=true` 且 token permission=write；body 为 zip，`X-App-Meta: base64(JSON)`（`{app_key, name, version, category, description, entry}`）；服务端校验后存快照并写入 `published`，返回 `{digest, app_key, version}`；同名同版本不同摘要返回 409。

控制台端点：
| 方法与路径 | 请求 | 返回 / 说明 |
| --- | --- | --- |
| `GET /api/publishing` | | `{settings: {enabled,bind_host,bind_port,allow_upload,public_url}, server: {running, host, port, error}, items: [PublishedView], shares: [ShareView]}` |
| `PUT /api/publishing/settings` | `{enabled?, bind_host?, bind_port?, allow_upload?, public_url?}` | 同上；`enabled=true` 时启动监听，端口冲突返回 `CODE_RESOURCE_OFF`/`CODE_PUBLISH_FAILED` 且保持原状态。`public_url` 是分享配置里对外的可达地址（如 `http://192.0.2.10:7575`），留空时绑定 `0.0.0.0` 会自动尝试本机局域网地址。 |
| `POST /api/publishing/items` | `{install_id, name?, version?, visible?: true}` | 从安装目录生成不可变 zip 快照到 `data/published/<digest>.zip`（默认排除 `.env`、`*.log`、`logs/`、`node_modules/`、用户数据清单外文件与密钥文件），写 `published`；返回 `PublishedView`。 |
| `DELETE /api/publishing/items/{id}` | | 下架（`visible=0, deleted_at`）；在下载中的读者结束后才可清理快照文件。 |
| `POST /api/publishing/shares` | `{label?, permission: "read"\|"write", scopes?: [app_key], expires_in_s?, public_url?}` | `{share: ShareView, config_text, token}`（明文 token 只在此次返回；`config_text` 是可直接贴给对端的 JSON，含 `url/token/permission`，格式同时是 `apphub-config-v1` 仓库配置，可直接在另一台 Hub 设置页粘贴导入为 native 源）。 |
| `DELETE /api/publishing/shares/{id}` | | 撤销（`revoked_at`），后续请求 401/403。 |
| `POST /api/publishing/push` | `{install_id, source_id}` | 打包安装并推送到目标源：`native` 用 `POST <url>/v1/uploads`（Bearer write token + `X-App-Meta`）；`appbox` 只允许当源非公开、配置了写令牌，调用旧协议 `/uploadfile`（token 只放请求头/表单，不放 URL 查询串；若服务端不支持则返回 `CODE_PUBLISH_FAILED` 并说明原因）；`dingtalk` 通过授权上传 `<Uri>_<版本>.zip` 并生成/更新同名 AppItem `.yml`（同名 zip 冲突拒绝；钉盘用 `--space-id`，知识库用 `--workspace <workspaceId>`，同名 yml 覆盖用 `--node --workspace`，失败回滚 zip 时知识库删除节点也带 `--workspace`）。返回 `{digest, source_id, app_key, version, protocol, remote}`。 |

`PublishedView = {id, install_id, name, version, category, description, entry, digest, size_bytes, filename, visible, created_at, deleted_at}`；
`ShareView = {id, label, permission, scopes, token_prefix, created_at, expires_at, revoked_at}`。

## 5. 部署清单、服务绑定与卸载（P6）

模块（插件化后）：`plugins/apphub-apps/py/apphub_apps_lib/deployments/{manifest,usecase}.py`（`manifest.py` 解析 `apphub.yaml`）；存储：`.../outbound/sqlite_catalog/deployment_store.py`；路由并入 `.../http/apps_routes.py` 的 `/api/apps` 前缀（`/api/apps/{app_id}/versions/{install_id}/deployments*` 与 `uninstall*`），不再单独注册 `/api/deployments`。

`apphub.yaml`（包根，`apphub.yml` 同义，二者并存报冲突）：
```yaml
schemaVersion: 1
appId: demo
version: "1.2.0"
entry: bin/demo.exe          # 可选
services:
  - id: api
    label: Demo API
    group: 应用服务
    default_mode: run
    watchdog: false
    modes:
      run:
        executable: bin/demo.exe
        args: ["--port", "8080"]
        cwd: .
        ports: [8080]
        url: http://127.0.0.1:8080
        env: {DEMO_MODE: prod}
```
规则：只识别包根这一份清单；`services[].id` 包内唯一；`modes` 非空；禁止 `cmd`/shell；`executable` 必须落在包根内（规范路径校验，不能越界）；映射为 `ServiceSpec`（`id = "app-<app_id>-<bundle_service_id>"`，全局唯一；与手工/基线条目冲突标 `conflict`，不覆盖）；`ModeSpec` 使用 `executable/args/cwd/ports/url/env/inherit_env=False`。绑定写入 `bindings` 表；`apphub-apps` 通过 `apphub.service-overlay-source` 端口向 `apphub-services` 提供合并后的托管条目（服务插件缺失时只合并基线+本地 YAML，部署写操作回 `6025`），并给每个 `ServiceSpec` 标记 `managed_by_app`、`managed_install_id`、`managed_bundle_service_id`（`GET /api/services` 的每个条目原样返回这三个字段，前端据此显示「来自应用」并解绑；`_runtime_changed` 忽略这些归属字段）。
卸载等长流程会在 `operations` 表记录阶段（`stopping → unbinding → cleaning → done/failed`）；插件 `register` 时登记 `on_phase("reconcile", ...)` 续跑未完成的卸载（安装记录已删则清理残留绑定并收尾），失败只标 `failed` 不阻断启动。

端点：
| 方法与路径 | 请求 | 返回 / 说明 |
| --- | --- | --- |
| `GET /api/apps/{app_id}/versions/{install_id}/deployments` | | `{bundle: {present, path, error}, services: [{bundle_service_id, service_id, label, group, default_mode, modes: [ModeView], status: "available"\|"conflict"\|"invalid", reason, bound}]}` |
| `POST /api/apps/{app_id}/versions/{install_id}/deployments` | `{service_ids: [bundle_service_id]}` | `{added: [...], skipped: [...], conflicts: [...]}`；提交前校验整组，写 `bindings` 后调用 `reload_config`，失败回滚并抛 `CODE_DEPLOY_CONFLICT`。 |
| `DELETE /api/apps/{app_id}/versions/{install_id}/deployments/{bundle_service_id}` | `{stop?: true}` | `{removed: true, stopped: bool}`；先停运行中服务（复用 Supervisor.stop 的待停止落盘），再删绑定并重载。 |
| `GET /api/apps/{app_id}/versions/{install_id}/uninstall-preview` | | `{kind, install_id, services: [{service_id, label, running}], files: [str], kept_user_data: [str]}` |
| `POST /api/apps/{app_id}/versions/{install_id}/uninstall` | `{stop_services?: true, remove_files?: true, remove_user_data?: false}` | `{removed_services: [...], removed_files: n, kept_user_data: [...], errors: [...]}`；引用型永不删原文件；托管安装仅删与安装清单一致且未修改的程序文件；用户数据默认保留。 |

## 6. MCP 调试接口

模块：`src/apphub/adapters/inbound/mcp/{server,runtime,shell_tools,legacy_metadata}.py`。默认关闭：`APPHUB_MCP=on`（兼容 `DEPLOYHUB_MCP`）才启动，只绑 `127.0.0.1`（默认端口 `5102`，`APPHUB_MCP_PORT` 可改）。协议 JSON-RPC 2.0：`initialize`、`ping`、`tools/list`、`tools/call`（HTTP POST `http://127.0.0.1:<port>/mcp`，也接受 `/`，`Content-Type: application/json`）。

插件化后的工具面（D-05 过渡 B）：

- 壳固定 3 个工具（任何状态下都在 `tools/list`）：`list_plugins`、`list_capabilities`、`invoke_capability`；
- 原 24 个工具名在属主插件 `active` 时继续出现，handler 薄转发到对应 capability FQN；调用瞬间属主已非 active 时返回原 MCP 工具错误结构并带 `code: 6025`，不抛未捕获异常；
- `APPHUB_MCP_EXPOSE_PLUGIN_TOOLS` 默认开启；设为 `0/false/off/no` 时只暴露 3 个固定工具；
- 工具参数沿用原 `tools.py` 的参数名；描述、input schema、`write`/`dangerous` 标记沿用原值（24 个工具中 `write=True` 15 个、`dangerous=True` 6 个）；
- 返回统一为 `{ok, data}` 或 `{ok:false, code, message}`；完整 24 工具 → capability FQN 对照见 [《插件契约》](插件契约.md) §12。

由壳 lifespan startup 调用 `maybe_start_shell_mcp(runtime)` 装配，关闭时保存的 listener 停止。

## 7. 壳管理 API（插件化新增，受鉴权保护）

所有路径在 `/api/*` 下，除 `/api/auth/status`、`/api/auth/login` 外都过鉴权。管理 API 的详细字段与生命周期见 [《插件契约》](插件契约.md) §7。

| 方法与路径 | 请求 | 返回 / 说明 |
| --- | --- | --- |
| `GET /api/plugins` | — | 插件快照：`{revision, root_claimed, profile, safe_mode, route_overrides, preferred_providers, diagnostics, plugins: [...]}` |
| `GET /api/plugins/available` | — | `packages/` 下可一键安装的官方包数组 |
| `POST /api/plugins/install` | query `enable=true`、`auto_enable?`；JSON `{dir_path}` 或 `{package_id}`；或 `application/octet-stream`/`application/zip` zip 原始 body + `X-Filename` 头 | 安装并（按需）激活；上传上限 128 MB；缺参数/坏 JSON 回 `6010` |
| `POST /api/plugins/{id}/enable` | — | 启用；`startup` 立即激活；锁定回 `6029` |
| `POST /api/plugins/{id}/disable` | — | 停用；有租约或被依赖回 `6034` |
| `POST /api/plugins/{id}/reload` | — | 热重载（清 `sys.modules`、失败回滚旧版）；锁定回 `6029` |
| `POST /api/plugins/{id}/ensure-active` | — | `on-demand` 惰性激活；并发只 `register` 一次 |
| `POST /api/plugins/{id}/consent` | `{digest, confirm: true}` | 校验当前摘要后写入 `consent_digest` 并激活；不符回 `6031` |
| `PATCH /api/plugins/{id}` | `{pinned?, preferred_providers?, route_overrides?}` | 更新偏好并返回最新插件快照 |
| `GET /api/plugins/{id}/settings` | — | 插件纯偏好快照：`{pluginId, schema, revision, fingerprint, values, secrets, schemaDef}` |
| `PUT /api/plugins/{id}/settings` | `{patch, fingerprint?}` | 保存纯偏好（secret 字段剥离明文转 `Credentials`）；schema 失败 `6010`，指纹冲突 `6035` |
| `DELETE /api/plugins/{id}` | query `confirm=true`、`purge_data=false` | 卸载（默认移入 `data/.trash/` 并保留私有数据）；`confirm` 非 `true` 回 `6010` |
| `POST /api/capabilities/invoke` | `{fqn, args?, confirm?}` | 调能力注册表；未注册/属主未启用 `6025`；危险未确认 `6010`；超时 `6032`；返回值做 JSON 白名单预检 |

## 8. 健康检查、事件门面与控制台设置聚合

| 方法与路径 | 变化与口径 |
| --- | --- |
| `GET /api/health` | 在原有 `{status, uptime_s, watchdog, server_time}` 基础上新增 `plugins_revision`（整数，插件状态/提供方/路由变化时自增）、`profile`（`bare`/`standard`/`ops`）、`safe_mode`（bool）。`watchdog` 外形保持 `{running, interval_s}`，由 `apphub.service-control` 插件的可选 `health()` 提供，无则 `{running:false, interval_s:0}` |
| `GET /api/events` | 壳薄门面，不再自带事件存储。query 新增/保留 `service_id`、`source`、`kind`、`level`、`q`、`limit`（默认 80、夹在 1..300）。provider 为 `runtime.services.get("apphub.event-log")`；无 provider 回 `6025`（文案「事件日志插件未安装或未启用」）；有则返回 `{events:[...]}` |
| `GET /api/console/settings` | 聚合门面：壳只直写 3 键（`token`、`bind_host`、`bind_port`）；`apphub-theme` 可用时聚合 `app_title`/`app_subtitle`/`logo`；`apphub-services` 可用时聚合 `tick_interval_s`/`log_keep_days`/`port_labels`/`process_labels` 及 `*_default` 标记 |
| `PUT /api/console/settings` | 按字段拆给壳或插件设置；返回聚合结果 + `restart_required`（仅 `bind_host`/`bind_port` 变化为 `true`） |

除上表外，壳仍保留 `/api/auth/status`、`/api/auth/login`、`/api/icon` 三条普通路由（共 6 条壳路由 + `/api/events` 1 条 = 7 条）。

## 9. 插件静态资源与安全口径

`GET /plugin-assets/{dir_name}/{file_path}`：

- 只服务 `data/plugins/` 直属的 `<id>@<version>/web/` 子树；
- 只允许 `active` 插件，或已启用未激活的纯 Web 插件（无 `python` 入口）；`disabled`/`pending_consent`/`error`/`incompatible`/`safe_mode_skipped` 一律真 HTTP 404；
- 多版本共存时只允许当前活动版本目录；
- 路径 `resolve()` 后必须仍在 `web/` 内，拒绝 `..`、隐藏文件、反斜杠、符号链接逃逸；必须是常规文件；
- 后缀白名单 `.mjs/.js/.css/.svg/.png/.jpg/.jpeg/.webp/.woff/.woff2`；`.json/.py/.yaml/.toml` 一律 404；
- 响应头 `X-Content-Type-Options: nosniff`、`Cache-Control: no-cache`；`.svg` 加 `Content-Security-Policy: script-src 'none'; style-src 'unsafe-inline'`；
- `/plugin-assets` 与 `/plugin-assets/{rest}` 有兜底路由直接 404，避免逃逸请求落进 307。

壳后端启动时显式注册 `.mjs/.js/.css` 的 MIME 类型（`mimetypes.add_type("text/javascript", ".mjs")` 等），避免 Windows 注册表误判导致插件动态 import 失败。

## 10. 插件错误码 `6025~6035`

与 [《插件契约》](插件契约.md) §8 同一口径：

| code | 常量名 | 触发场景 |
| --- | --- | --- |
| `6025` | `CODE_PLUGIN_NOT_ENABLED` | 插件未安装/未启用/未激活/安全模式跳过；`/api/events` 无 provider；能力未注册；槽位无绑定 |
| `6026` | `CODE_PLUGIN_NOT_FOUND` | 插件 id 不存在，或 `packages/` 没有指定包 |
| `6027` | `CODE_PLUGIN_MANIFEST` | manifest 解析失败、字段非法、目录名不符、entries 越界/缺失、contributes 未知键 |
| `6028` | `CODE_PLUGIN_API_VERSION` | `apiVersion`/`requires.apiVersion` 主版本不兼容 |
| `6029` | `CODE_PLUGIN_STATE` | 当前状态不允许操作；超时锁定；`ctx` 失效后迟到写入 |
| `6030` | `CODE_PLUGIN_CONFLICT` | 路由/前缀/槽位/capability/设置 Tab 冲突、核心槽违规、依赖环、顶层包名冲突 |
| `6031` | `CODE_PLUGIN_CONSENT_REQUIRED` | 外来插件未确认或确认的摘要与当前包不一致 |
| `6032` | `CODE_PLUGIN_ACTIVATE` | `register` 抛异常、入口 import 失败、激活/能力调用超时 |
| `6033` | `CODE_PLUGIN_PACKAGE` | 应用包内插件声明非法、上传包过大等 |
| `6034` | `CODE_PLUGIN_IN_USE` | 被已启用插件依赖或存在活跃租约 |
| `6035` | `CODE_PLUGIN_CONFIG_CONFLICT` | 设置/状态文件保存时外部修改指纹不符 |

## 11. 94 条业务路由归属与槽位分发

| 归属 | 槽前缀 / 路由 | 条数 |
| --- | --- | ---: |
| 壳 | `/api/auth/status`、`/api/auth/login`、`/api/console/settings`（GET/PUT）、`/api/health`、`/api/icon`、`/api/events` | 7 |
| `apphub-services` | `/api/services`（10）、`/api/ports`（2）、`/api/groups`（1）、`/api/tick`（1）、`/api/config`（1）、`/api/admin/services`（10）、`/api/legends`（1） | 26 |
| `apphub-resource` | `/api/resource`（3） | 3 |
| `apphub-notes` | `/api/notes`（8） | 8 |
| `apphub-apps` | `/api/apps`（16）、`/api/repositories`（20，含钉盘授权 9 条）、`/api/transfers`（7）、`/api/publishing`（7） | 50 |
| **合计** | 壳 7 + 插件 87 | **94** |

槽位分发机制：启动时一次性挂载 `SlotPrefixRoute`，运行期只改内存 `RouteSlotRegistry`；精确等于前缀也返回 FULL，绝不 307；未匹配回 HTTP 200 `6010`/`6001`；插件未启用回 `6025`、`incompatible` 回 `6028`。第三方插件固定用 `/api/ext/<pluginId>`。完整机制与官方槽表见 [《插件契约》](插件契约.md) §6。

## 12. 测试与归属

- 全量后端测试：`..\..\.venv\Scripts\python.exe -m pytest -p no:warnings`，`testpaths = ["src", "plugins"]`；壳与契约测试在 `src/apphub/host/tests/`，各插件测试在 `plugins/<id>/py/<pkg>_lib/**/tests/`。
- 契约锁定：`src/apphub/host/tests/test_route_snapshot.py` 锁定 94 条路由归属与无 307；`test_architecture.py` 锁定 5 条架构门禁；`test_plugin_seams.py` 锁定 provider/路由替换与卸载清理。
- 前端测试：`cd web; npx vitest run`，收集 `web/tests/**/*.spec.ts` 与 `../plugins/*/web-tests/**/*.spec.ts`；插件类型检查由 `tools/typecheck_plugins.py` 逐个执行。
- 浏览器验收：`node tools/ui_e2e_check.mjs`（需先 `node tools/build_plugins.mjs` 与 `cd web; npm run build`），验证 full/bare 两种模式的真实交互与零错误。
