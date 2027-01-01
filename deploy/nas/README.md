# SymHost · 飞牛 NAS (fnOS) + Windows PC + Mac 局域网三端互通部署指南

采用**「飞牛 NAS 7×24h 中心汇聚 + PC / Mac 边缘主动同步」**星型架构：
- **零入站配置**：无需在 Windows PC 安装配置 `sshd` 或开放入站防火墙端口，MacBook 随时合盖休眠或 DHCP 换 IP 亦不会导致同步阻塞。
- **一处镜像、三处复用**：PC 与 Mac 的会话原档（含 **Orca `agy-sessions`**、Antigravity、Claude Code、Codex CLI）按字节偏移增量同步至 NAS 本地 SSD 卷，同时驱动 **三端记忆双向互搜**、**全网 Token 9 维平账看板 (`:8795`)** 与 **日光硬件/会话总控台 (`:8880`)**。

## 1. 飞牛 NAS 端一键拉起中心服务

将仓库同步至飞牛 NAS（建议放在 SSD 卷，如 `<NAS_SSD_ROOT>/docker/symhost`），按需配置 `.env` 后执行：

```bash
cd deploy/nas
mkdir -p data/mirrors data/local-empty/ag
docker compose up -d
```

启动后局域网直接访问：
- **三端算力与会话日光总控台**：`http://<NAS局域网IP>:8880`
- **全平台合并 Token 账单看板**：`http://<NAS局域网IP>:8795`

## 2. Windows PC 端接入（自动发现 Orca `agy-sessions`）

在 Windows PowerShell 中运行：

```powershell
powershell -ExecutionPolicy Bypass -File .\deploy\nas\setup-edge.ps1 -HubUrl "http://192.0.2.10:8880" -HostId "pc" -HostName "Windows PC" -Schedule
```

- 首次运行即完成硬件心跳上报、本地会话增量上云与跨端记忆拉取；
- `-Schedule` 会注册无窗口后台定时任务 `SymHostEdgeSync`（每 2 分钟静默增量同步）。
- 如需在局域网其他设备浏览器打开这台 PC 的三栏工作台，在 `agy-suite/agy-web` 下运行 `.\setup.ps1; .\ops.ps1 start`（`:8889`，已自动支持 Orca 守护进程发现）。

## 安全环境变量（可选）

- `FLEET_BIND_HOST`：`fleet_server.py` / `fleet_agent.py` 监听地址，默认 `127.0.0.1`（容器/跨机直连时显式设为局域网接口 IP 或配合反向代理）。
- `FLEET_AGENT_TOKEN` / `AITOWN_EDGE_TOKEN` / `SYMHOST_EDGE_TOKEN`：启用 Bearer Token 校验；未配置 Token 时默认仅放行直连 loopback，`AITOWN_ALLOW_INSECURE_LAN=1` 可显式放行无代理头的直连 RFC1918 局域网主机。
- `LEDGER_REQUIRE_TOKEN_ON_DIRECT_LAN`：`:8795` 账单看板默认允许直连无代理头的 RFC1918/loopback 浏览器只读 `GET /`；设为 `1` 后即使直连局域网也强制要求 Bearer Token（经反向代理或公网 IP 始终强制鉴权）。

## 3. Mac 端接入

在 macOS 终端运行：

```bash
chmod +x deploy/nas/setup-edge.sh
./deploy/nas/setup-edge.sh "http://192.0.2.10:8880" "mac" "Mac Workstation"
```

- 自动注册 `~/Library/LaunchAgents/com.symhost.edgesync.plist` 常驻后台每 60 秒增量同步，并自动写入 `CHAT_RECALL_HUB_URL`。
- 同步完成后，在 PC 或 Mac 任一端执行 `recall search "关键词"` 即可毫秒级检索双端全部历史灵感。

### 内网看护

在 NAS 的 Compose 环境中设置 `AITOWN_PORTAL_URL` 为内网导航的 `/api/portal` 地址。重建 Hub 后，带令牌的总控台可在「内网看护」查看服务状态。工作站须更新独立运行目录的 `edge_sync.py`。它读取本地规则同步回执和 Orca 统计，不在看护摘要中上传对话、任务名或项目路径。DSH 插件只表示配置中已启用，授权有效性需要另行验证。

只读访客模式需要配置 `SYMHOST_EDGE_TOKEN`，并将直接访问的主机名和可信客户端网段分别填入 `AITOWN_WATCH_HOSTS` 和 `AITOWN_WATCH_SUBNETS`，各项用逗号分隔。仅在可信网络直连使用，不要通过反向代理转发，尤其要排除不携带转发标记的可信网段代理。访客只能读取看护摘要。服务名称来自导航中已有的公开标签，管理链接仅接受本地域名和简单路径，受 VLAN 限制的项目仅展示状态。故障及恢复记录保存在数据卷内的 `watch-history.json`，最多保留七天、两百条状态变化。未配置导航地址时维持原有入口。

NAS 容量按文件系统去重。需在本地配置中同时指定真实卷源和容器挂载点（例如 `SYMHOST_VOL_1` 和 `SYMHOST_VOL_1_MNT`），目标使用根目录下的 vol 或 volume 加数字。默认占位目录不参与统计。

### 详情只读登录

设置独立的高熵随机查看密钥，客户端保管原文。只把密钥原文（不含换行）的 SHA-256 小写十六进制摘要存入部署环境的 `AITOWN_VIEW_KEY_SHA256`。不要使用人类口令、管理令牌或 URL 参数。设置 `AITOWN_VIEW_HOSTS` 与 `AITOWN_VIEW_SUBNETS` 为获准访问详情的浏览器主机名和服务端实际看到的来源网段。确保来源无法被其他网关或代理冒用。与免登录摘要分开配置，默认关闭。

推荐用受限 SSH 本地转发连接总控端口，仅绑定本机回环地址，使用独立浏览器来源。点击「查看详情」输入查看密钥。授权按浏览器和访问地址长期保存，重启后仍有效。浏览器只保留随机会话令牌，服务端数据卷的 `viewer-sessions` 只保留指纹。退出会撤销本次授权。清除浏览器数据只会移除本地副本。更换密钥并重建服务可使原授权失效。内网直接使用 HTTP 会明文传输密钥、会话令牌和详情，务必限制来源并优先使用加密通道。不授予任务操作、同步、记忆导出或镜像读取权限。会话预览和项目内容仍属于敏感信息，不在公共设备上登录。

可选的 `AITOWN_VIEW_AUTO=1` 允许匹配上述查看来源的浏览器直接读取详情，无需输入密钥。仍需配置查看密钥摘要和管理令牌。前端只在原有只读接口发送同源请求标记，不下发密钥、不创建会话，写操作仍走原有认证。默认关闭。启用后，允许网段内的任何设备都能查看会话预览和项目内容。不要包含访客网络，避免将代理或端口转发来源加入白名单。要恢复密钥登录，关闭此选项并重建服务。
