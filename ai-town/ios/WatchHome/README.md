# 小镇看护

用 Xcode 打开 `TownWatch.xcodeproj`，选择 `TownWatch`。这个轻量应用与中号 WidgetKit 扩展共用同一张汇总卡，不需要登录。未配置地址时应用提供明确标注的示例卡。

实机部署时，在本地构建设置中为两个目标指定自己的开发团队、唯一的 `TOWN_BUNDLE_ID` 和局域网总控的基础地址 `TOWN_WATCH_URL`。不要把地址、签名或密钥写回工程。构建参数的形式如下：

```sh
xcodebuild -project TownWatch.xcodeproj -scheme TownWatch \
  -destination 'generic/platform=iOS' DEVELOPMENT_TEAM="$TEAM" \
  TOWN_BUNDLE_ID="$BUNDLE" TOWN_WATCH_URL="$HUB" build
```

使用 HTTP 时，建议在本机构建参数中填入固定的内网 IPv4 地址，并确保该地址已列入服务端的 `AITOWN_WATCH_HOSTS`。即使允许本地网络访问，系统仍可能阻止普通内网域名的明文请求。

应用仅在本地网络访问 `/api/watch/summary`，不使用浏览器会话或同步凭据，不接受重定向。首次打开应用时允许本地网络访问。长按主屏空白处，打开「编辑」中的「添加小组件」，搜索「小镇看护」。系统决定实际刷新时间。请求失败显示未连接，旧快照到期后不再展示在线数。

## Mac 后台续签

`renew.py` 在已登录开发者账户的 Mac 上使用 Xcode 自动签名。将审核过的 WatchHome 和相邻 AITown 资源目录复制到用户专属的持久目录，保留相对路径。请勿对自动拉取的外部代码直接启用签名。配置文件与工作目录应仅供当前用户访问，放在仓库之外。

为脚本准备私有 JSON 配置。字段 `team`、`bundle`、`url` 分别是开发团队、原应用标识和内网基础地址。`profiles` 指向 Xcode 本机描述文件缓存目录。`devices` 是设备标签到已配对设备 UDID 的映射，接受一到两台不同的设备。设备、团队、应用标识或内网地址改变时，原安装记录失效。`lead_hours` 是提前更新的小时数。私有配置与脚本所在目录均应保持稳定。

在用户 LaunchAgent 中用绝对路径运行 `python3 renew.py <配置文件>`，以环境变量 `DEVELOPER_DIR` 指定 Xcode。建议登录时及每三小时执行一次，提前三天续签。首次运行或显式传入 `--force` 时立即尝试签名。脚本只临时移开当前应用及扩展的匹配描述文件，请求新签名后恢复缓存。检查两个描述文件的较早到期时间，并逐台核对安装版本。已经安装当前版本的设备不会被重复安装。

配置文件旁的 `renewal/status.json` 记录最近检查时间、到期时间（Unix 秒）、已安装设备标签和错误类别。离线或锁定时保留已签名的安装包，下一次检查重试。需要保持 Mac 用户已登录、Xcode 账户有效，设备可通过有线或配对的局域网连接。停用时卸载该 LaunchAgent 即可，不会移除设备上的应用。

### 在内网看护中显示状态

将私有配置中的 `interval_seconds` 设为续签 LaunchAgent 的 `StartInterval` 秒数，并将 Mac 心跳进程的环境变量 `SYMHOST_RENEW_STATUS` 指向 `renewal/status.json`。下一次续签检查后，面板会按 iPhone 和 iPad 两个设备标签显示上次更新结果、已安装签名的到期时间与预计下次更新或重试时间。安装失败时保留设备的旧到期时间，未执行续签的日常检查不覆盖上次结果。Mac 睡眠或离线可能推迟执行。心跳只上报时间、结果和任务异常标记，设备标识、构建配置和原始错误保留在 Mac 上。

将私有配置中的 `notify` 设为 `true` 可启用 macOS 通知。相同故障持续期间只提醒一次，恢复后重新计数。需允许系统显示脚本通知。服务端的免登录小组件汇总仍只返回设备和服务计数及探测状态。
