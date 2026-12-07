# Gemini Local MCP Hub

一个轻量级的本地 MCP（Model Context Protocol）服务端，让 **Gemini 网页版** 可以通过官方 Developer Mode 接入本机能力，在受限白名单内完成文件浏览、文档读取、代码编辑、命令执行、结构化数据检查，以及可选的远程主机操作。

## 为什么做这个项目

Gemini 网页版默认运行在浏览器和 Google 云端，不能直接访问本机文件，也不能直接执行本地脚本。对于已经有网页版额度、但不想额外购买 API 或本地 IDE 订阅的用户，可以通过一个本地 MCP 服务把受控能力暴露给网页端。

这个项目的目标不是做一个无限制的远程控制工具，而是提供一组带边界的实用能力：

- 工作区路径必须在白名单内。
- 文件读取、搜索和媒体处理都有大小和时间限制。
- 命令执行包含高危操作拦截和超时控制。
- 真实配置、凭据、私钥和本地说明文件不进入提交。
- 远程主机配置由用户自己维护，服务端不内置真实主机信息。

## 工作原理

```text
Gemini 网页版 / MCP 客户端
        │  HTTPS（Streamable HTTP / JSON）
        ▼
公网隧道或端口转发
        │  转发到本机端口
        ▼
本地 MCP Server（src/server.py）
    ├── 白名单工作区读写
    ├── 本地 PowerShell 命令执行
    ├── 结构化数组与媒体文件检查
    └── 可选远程主机（通过本机 SSH 配置）
```

本地服务默认监听 `127.0.0.1`。如果需要从 Gemini 网页端访问，需要使用隧道工具把本地端口暴露成 HTTPS 地址。公网入口只应在使用时开启，不用时关闭。

## 功能清单

### 文件与目录

- `list_workspaces`：列出允许访问的工作区。
- `list_dir`：浏览目录，支持 1–3 层展开，默认使用紧凑文本输出。
- `find_files`：按文件名通配符递归查找文件。
- `search_in_files`：按关键词或正则搜索文件内容，返回文件、行号和匹配内容。
- `read_file`：按行读取文本文件，单次默认最多 200 行，支持续读。
- `read_document`：提取 PDF 和 DOCX 文档文本，带字符上限。
- `write_file`：写入新文件，默认不覆盖已存在文件。
- `edit_file`：精确替换文本，支持单次替换和批量替换。
- `preview_file_patch`：先预览补丁、哈希和 diff。
- `apply_file_patch`：校验预期哈希后再应用修改，并保留备份。

### 本地命令

- `run_local_command`：执行本地 PowerShell 命令，适合短任务。
- `start_command_job`：后台启动长任务，立即返回任务编号。
- `get_command_job`：轮询后台任务状态、退出码和日志。
- 命令输出只保留有限长度，避免长日志占满上下文。
- 超时后会终止进程树，防止任务继续在后台运行。

### 结构化数据与媒体文件

- `inspect_npz`：查看 NPZ 压缩包内的数组名称、形状、数据类型和小型元数据。
- `read_npz_slice`：按偏移量分页读取数组，支持选择列，避免一次性输出大量数值。
- `view_png`：读取白名单内的 PNG 图片并返回给客户端。
- `inspect_video_frames`：从通用视频文件中抽取 4–24 帧，生成带时间标记的预览图。

相关限制包括：NPZ 压缩包和单数组解压大小限制、PNG 文件大小限制、视频时长和文件大小限制、FFmpeg 解码超时限制。工具不会修改原文件，也不会在媒体目录中保留中间产物。

### 远程主机

- `run_remote_ssh_command`：通过用户配置的远程主机执行一次命令。
- `start_remote_job`：在远程主机上启动后台任务。
- `get_remote_job`：按偏移量分页读取远程日志。
- `cancel_remote_job`：取消由本服务登记的远程任务。
- `list_remote_jobs`：查看本地索引中的远程任务。
- `get_remote_hosts_status`：检查已配置主机的基础可用性和最近任务。

远程连接复用本机 SSH 配置或用户在 `config.json` 中给出的参数。服务端不保存私钥，也不内置真实用户名、主机名或 IP。

## 安装与初始化

要求本机已安装 Python 和 uv。

```powershell
git clone <你的仓库地址>
cd gemini-mcp-hub
uv sync
```

复制配置模板：

```powershell
copy config.example.json config.json
```

编辑 `config.json`：

```json
{
  "port": 8765,
  "auth_token": "",
  "allowed_roots": [
    "C:\\Users\\yourname\\Documents\\my-project"
  ],
  "ssh_hosts": {},
  "search_time_limit_seconds": 8,
  "search_file_limit": 10000
}
```

字段说明：

- `port`：本地 MCP 服务端口。
- `auth_token`：可选令牌；Gemini 网页端自定义 MCP 对简单 Bearer Token 的支持有限，不需要时留空。
- `allowed_roots`：允许访问的目录列表，必须使用真实本机路径。
- `ssh_hosts`：远程主机配置；不需要时保留空对象。
- `search_time_limit_seconds`：搜索时间预算，防止大范围扫描卡住。
- `search_file_limit`：搜索文件数量预算。
- `search_exclude_dirs`、`search_exclude_paths`：额外排除的目录和绝对路径。

## 启动本地服务

```powershell
uv run python src/server.py
```

也可以指定目录启动：

```powershell
uv run --directory "<项目路径>\gemini-mcp-hub" python src/server.py
```

健康检查地址为本机的 `/health`，MCP 路径为 `/mcp`。

## 配置公网隧道

以 ngrok 为例，先安装并初始化：

```powershell
winget install ngrok.ngrok
ngrok update
ngrok config add-authtoken <你的-authtoken>
```

在 ngrok 控制台创建固定域名后，启动隧道：

```powershell
ngrok http --domain=<你的固定域名> 8765
```

推荐使用固定域名。如果使用每次重启都会变化的随机域名，Gemini 旧对话里保存的 MCP 地址会失效，需要重新创建连接。

也可以使用 Cloudflare Tunnel 或其他可信隧道。需要确认隧道支持 HTTP 转发，并且不会缓冲或截断 JSON 请求。

## 在 Gemini 网页版中连接

1. 启动本地 MCP 服务。
2. 启动公网隧道。
3. 打开 Gemini 网页版。
4. 进入 **Settings → Developer Mode**。
5. 选择 **Create new**。
6. 填入 MCP 地址，注意末尾必须包含 `/mcp`：

```text
https://<你的固定域名>/mcp
```

7. 按提示完成连接。
8. 连接成功后，客户端应能获取工具列表。

如果客户端支持本地地址，也可以在本机测试：

```text
http://127.0.0.1:8765/mcp
```

## 常见问题排查

### 1. 提示认证方式不支持

现象：客户端提示需要标准 OAuth，或者不接受简单 Bearer Token。

原因：部分网页端 MCP 入口只支持无鉴权或标准 OAuth，不提供固定令牌输入框。

处理：

- 本地测试时可将 `auth_token` 留空。
- 公网暴露时不要长期打开无认证入口。
- 不用时关闭隧道。
- 如需长期公网使用，应实现完整 OAuth 或使用隧道平台自身的访问控制。

### 2. 提示 URL 不是有效 MCP 服务，服务端看到 Host 校验错误

现象：浏览器提示连接无效，服务端日志出现类似 `Invalid Host header` 或 `421 Misdirected Request`。

原因：MCP SDK 默认带有 DNS rebinding 保护，只允许本机 Host。通过隧道访问时，请求 Host 会变成公网域名。

处理：服务端在创建应用时显式关闭该项保护：

```python
TransportSecuritySettings(enable_dns_rebinding_protection=False)
```

关闭后应配合路径白名单、认证或隧道访问控制使用，不要把无保护端口暴露到不可信网络。

### 3. 返回 404，或只能访问根路径

现象：填入不带 `/mcp` 的地址后出现 404。

原因：服务默认挂载路径是 `/mcp`，不是根路径 `/`。

处理：客户端地址末尾加上 `/mcp`。

### 4. PowerShell 提示找不到命令

现象：安装工具后，终端提示无法识别 `ngrok`、`git` 等命令。

原因：安装程序修改 PATH 后，已经打开的终端不会自动刷新环境变量。

处理：关闭并重新打开 PowerShell，再重新执行命令。

### 5. 隧道模式下连接不稳定

现象：并发调用时断开、响应延迟或工具调用没有返回。

处理：

- 使用 `stateless_http=True` 和 `json_response=True`，减少长连接依赖。
- 检查隧道是否缓冲 SSE 或限制并发连接。
- 长任务改用后台任务和轮询，不要使用短命令等待几分钟。
- 缩小搜索目录，避免扫描整个磁盘。

### 6. 目录列表只显示一条

现象：客户端只显示列表中的第一个条目。

原因：某些客户端对复杂列表结构解析不稳定。

处理：目录、搜索和文件列表使用紧凑文本字符串返回，每行一个条目，避免嵌套 JSON 被客户端丢弃。

### 7. 本地回调页面显示无法访问

现象：OAuth 授权后浏览器跳转到 `127.0.0.1`，页面空白或显示拒绝连接。

原因：这是本地凭据管理器的临时回调端口。代理、TUN 模式或回调监听关闭时机都可能影响页面显示。

处理：

- 先查看终端里的推送或认证命令是否已经结束。
- 代理设置中绕过 `localhost` 和 `127.0.0.1`。
- 必要时临时关闭 TUN/虚拟网卡，改用普通系统代理。
- 如果终端已经成功，空白页面可以忽略。

## 安全注意事项

- 不要把 `config.json`、`.env`、私钥、凭据或内部文档提交到公开仓库。
- 白名单只限制工具访问路径，不绕过操作系统权限。
- 命令执行工具会以当前系统用户身份运行命令。
- 公网暴露前应确认认证、隧道访问控制和主机校验设置。
- 不要允许 MCP 访问整个用户目录或整个磁盘。
- 对删除、重启、批量修改等操作保留人工确认。

## 测试

```powershell
uv run python -m unittest discover -s tests
```

测试覆盖文件读写、路径边界、命令超时、后台任务、补丁应用、NPZ 分页、图片返回、视频抽帧和 HTTP 初始化。
