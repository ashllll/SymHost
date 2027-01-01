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
