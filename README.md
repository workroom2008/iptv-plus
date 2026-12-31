# IPTV Plus

聚合最新直播源、**在本机实测可用后才发布**的 IPTV 服务，Docker 一键部署。
朋友拿到镜像就能自己跑，不依赖任何人的服务器。

## 为什么可用率比直接订一份 m3u 高

直播源的可用性取决于你所在的网络：同一条源在别人家能播、在你家可能就是死的。
所以本项目不在云端测速，而是**在你的 NAS / 电脑上实测**：

1. 每 6 小时从多个持续维护的上游源拉取最新频道列表
   （Guovin/iptv-api、zbds、Kimentanm/aptv、iptv-org、fanmingming/live）
2. 频道名规范化合并（`CCTV1`、`CCTV-1综合高清`、`央视1` 合并成同一个频道），
   每频道收集多条候选线路
3. **逐条实测**：拉播放列表 + 第一个分片，能真正下到数据才保留，按延迟排序，
   每频道保留最快的 3 条线路
4. 只发布实测能通的频道；网页播放时某条线路失败会自动切下一条

## 快速开始

```bash
mkdir iptv-plus && cd iptv-plus
curl -O https://raw.githubusercontent.com/workroom2008/iptv-plus/main/compose.yaml
docker compose up -d
```

或者直接：

```bash
docker run -d --name iptv-plus --restart unless-stopped \
  -p 18081:8080 -v ./data:/data \
  ghcr.io/workroom2008/iptv-plus:latest
```

首次启动会拉源并逐条实测，频道边测边出，几分钟内齐全；之后重启直接用缓存。

## 使用

| 地址 | 说明 |
|---|---|
| `http://NAS_IP:18081/` | 网页播放：分组、搜索、收藏、多线路切换、失败自动换线 |
| `http://NAS_IP:18081/live.m3u` | M3U 订阅（带台标、分组、EPG），填到 Emby / TVBox / VLC / APTV |
| `http://NAS_IP:18081/live.m3u?proxy=1` | 代理版订阅，线路经本机转发 |
| `http://NAS_IP:18081/api/status` | 状态：可用频道数、实测通过率、各上游源情况 |

网页播放走服务端代理转发，解决浏览器跨域和 http 混合内容问题，点开就能看。

## 配置（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `REFRESH_HOURS` | `6` | 自动刷新间隔（小时） |
| `IPTV_SOURCES` | 内置 5 个源 | 自定义上游 m3u 地址，逗号分隔 |
| `MAX_LINES` | `3` | 每频道保留线路数 |
| `TEST_CONCURRENCY` | `64` | 实测并发 |
| `TEST_TIMEOUT` | `5` | 单条线路实测超时（秒） |
| `ADMIN_TOKEN` | 空 | 设置后「立即刷新」接口需要请求头 `X-Admin-Token` |

## 说明

- 频道源来自公开上游项目，版权归各电视台及上游作者所有，仅供个人学习使用。
- IPv6 源需要你的网络和容器支持 IPv6 才会测通（Docker 默认 bridge 无 IPv6 时自动过滤，不影响 IPv4 频道）。
- 镜像只发布 `latest` 标签，版本号见网页状态接口与 Release。

## 本地开发

```bash
python3 -m unittest discover -s tests -v
PORT=18081 DATA_DIR=./data python3 app.py
```
