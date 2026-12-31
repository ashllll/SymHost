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
