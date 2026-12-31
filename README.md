<div align="center">

# hub115

**直连网盘官方 API · 100% 纯 Python 标准库的开源多云管理、防封备份与 Emby 302 播放全栈中枢**

[![Version](https://img.shields.io/badge/Release-v0.12.15-2563EB?style=flat-square)](https://github.com/blu-jeans/hub115/releases/latest)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](#原生-python-部署无-docker)
[![Zero Dependencies](https://img.shields.io/badge/Dependencies-0%20pip%20packages-10B981?style=flat-square)](#核心特性与界面预览)
[![Docker Multi-Arch](https://img.shields.io/badge/Docker-amd64%20%7C%20arm64-2496ED?style=flat-square&logo=docker&logoColor=white)](#一分钟-docker-开箱即用推荐)
[![License: MIT](https://img.shields.io/badge/License-MIT%20永远开源免费-6366F1?style=flat-square)](LICENSE)

[🌐 在线展示官网](https://blu-jeans.github.io/hub115/) · [✨ 功能与截图](#核心特性与界面预览) · [🚀 一分钟部署](#一分钟-docker-开箱即用推荐) · [📊 实测性能](#实测性能与架构) · [📦 更新日志](CHANGELOG.md) · [🧭 架构速查](docs/ARCHITECTURE.md) · [🧩 api115 SDK](api115/README.md)

<br>

<img src="docs/images/drive-dual.png" alt="hub115 多云双栏文件面板" width="100%" />

</div>

> **开源宣言 · MIT 协议 · 永远免费**：无任何闭源组件、授权墙或商业限制，欢迎自由部署、二次开发与提交 PR。把繁琐的底层协议与工程细节交给代码与 AI，把时间真正还给光影与媒体本身。

---

## 为什么选择 hub115？

无需任何 FUSE 网盘挂载、闭源客户端或多套拼接脚本——`hub115` 以 **0 第三方 pip 依赖、~45 MiB 常驻内存** 的单容器，将 **多云双栏文件管理（115 / Google Drive / 本机 / SMB / SFTP）、防封互备计划、115 云端智能整理与洗版、生活事件实时增量 STRM、Emby 海报墙、大号冷库隔离 302 秒播、fMP4 1.5s 秒扫、跨机加密配置迁移与面板一键在线更新** 全部原生融合，开箱即用。

- **无 Emby 机器也能单独使用**：只挂 `./config` 即可启动（仅 ~25 MiB），立刻拥有桌面级多云文件面板与防封备份中心；
- **日后接入 Emby 零重装**：在网页填入 Emby 地址与 API Key 后，`:8097` 播放反代与 `:8098` MediaInfo 网关 2 秒内自动热拉起。

---

## 核心特性与界面预览

### 1. 桌面级多云双栏文件面板 · 虚拟滚动 · 筛选 · 星标 · 本地海报墙

统一管理 **115 主/副账号、Google Drive（独立 HTTP/SOCKS5 代理 + OAuth PKCE / `rclone.conf` 导入）与本机 / SMB / SFTP 挂载**：
- **双栏差异对比 & 10 标签页**：垂直 / 水平双栏独立标签、目录差异高亮、一键跨盘直传与导航锁，表头自由拖拽列宽；
- **万级目录丝滑滚动**：默认固定视口虚拟滚动 + 一键切分页，Emby 大库直读本地 SQLite 0ms 秒开，静态归档支持设 `0` 永久落盘缓存；统一自然排序与简体中文拼音序，后台子树预热原地补全文件夹大小**不跳序防误点**；
- **星标文件 · 官方同款筛选 · 回收站**：内置账号级「星标文件」独立视图与多视图一键星标（`S` 快捷键）、7 大官方分类 + 自定义后缀递归筛选（`Shift+F`）、带 6 位本地安全密码的 115 回收站与离线下载/分享转存；
- **0-API 本地 2:3 影视海报墙**：网格视图直读本地落盘海报（零 115 API 消耗），同时提供 GD 与挂载盘图片缩略图懒加载代理。

<table>
  <tr>
    <td width="50%"><img src="docs/images/drive-dual.png" alt="多云双栏文件管理与差异对比" /></td>
    <td width="50%"><img src="docs/images/drive-poster.png" alt="网格视图 0-API 本地影视海报墙" /></td>
  </tr>
  <tr>
    <td align="center"><sub><b>多云双栏管理</b> · 115 / GD / 本地挂载并排对比 · 虚拟滚动 · 星标与筛选</sub></td>
    <td align="center"><sub><b>0-API 本地海报墙</b> · 网格 2:3 海报墙直读 · 星标角标 · 实时递归大小</sub></td>
  </tr>
</table>

---

### 2. 115 生活事件实时增量 · Emby 16:9 媒体库墙 · 精准局部扫描

- **分钟级实时增量 + 夜间全量兜底**：纯标准库接入 115 生活事件（App / Web / 自动双通道），严格只监控已启用 Emby 目录（外部目录 0 内存剔除 + 24h 负缓存），增删改移自动同步本地 STRM，**零影响 302 播放延迟**；
- **极速 STRM 写盘 & 实时进度**：本地压缩目录树缓存 + 8 线程并行扫盘 + Linux `dir_fd` 多进程写盘 + SQLite 差量更新；元数据与外挂字幕下载具备 SSE 实时进度卡与防风控暂停感知；
- **Emby 精准局部扫描（永不扫全库）**：按变更目录分批提交 `/Library/Media/Updated`（内置空目录祖先回退与父目录自动折叠），旧 STRM 原地升级为去路径 SHA-1 格式精确保留原 `mtime`，Emby 零全库重扫。

<img src="docs/images/sync-wall.png" alt="STRM 同步与 Emby 16:9 媒体库海报墙" width="100%" />

---

### 3. 全能多存储防封备份计划（800 GB 硬熔断）& 全屏系统任务中心

- **全存储矩阵互备**：支持 **`Google Drive ↔ 115 ↔ 本机 / SMB / SFTP`** 自由组合，4 步可视化向导、完整正则/通配符过滤与在线测试器、Cron / 间隔定时调度与安全镜像清理守卫；
- **秒传优先 + 流式 OSS 分片 + 800 GB 防封硬熔断**：目标为 115 时自动走 4.0 纯秒传优先（0 实体配额消耗）+ 零本地临时大盘的流式阿里云 OSS 分片兜底（长连接劣化自动轮换、实测 80~120+ MB/s），配合 **滚动 24h 750 GB 硬熔断**（触顶自动挂起到点续传，彻底规避 115 超 800 GB 封禁上传 5 天）；
- **全屏系统任务中心**：5 色 KPI 卡片 + 源端读取 / 目标写入双轨实时速率进度条 + 并发/分片/限速运行中热调 + 毫秒级取消中断。

<table>
  <tr>
    <td width="50%"><img src="docs/images/backup-plan.png" alt="多存储防封备份计划与 24h 配额仪表" /></td>
    <td width="50%"><img src="docs/images/tasks-center.png" alt="全屏系统任务中心与双轨实时速率" /></td>
  </tr>
  <tr>
    <td align="center"><sub><b>防封备份计划</b> · 滚动 24h 750 GB 硬熔断仪表 · 定时镜像与增量规则</sub></td>
    <td align="center"><sub><b>全屏系统任务中心</b> · 源端读取/目标写入双轨进度 · 并发热调</sub></td>
  </tr>
</table>

---

### 4. 官方 MediaInfo CLI 跨云洗版对比 & 115 云端智能整理

- **1~2 MiB 零落盘洗版对比**：内置官方 MediaArea MediaInfo CLI + `127.0.0.1` 回环 Range 代理，仅拉取 1~2 MiB 头尾流并跨云 SHA-1 缓存，一键高亮对比 **Dolby Vision / HDR10+ / TrueHD Atmos / DTS:X / 内封中字 / 码率**；
- **115 云端智能整理与跨库合并洗版**：支持一键导入公开离线元数据库（[MetaDB v2](https://github.com/blu-jeans/hub115/releases/tag/metadb-v2)）+ SHA-1 四层本地沉淀 + 两步只读预览与一键回滚，并支持已整理目录 0-API 直查 Emby SQLite 跨库合并与自动洗版。

<img src="docs/images/mediainfo-compare.png" alt="官方 MediaInfo CLI 跨云双栏洗版对比" width="100%" />

---

### 5. 实时控制台 · 大号冷库 302 秒播 · 跨机加密迁移 · 一键在线更新

- **大号 0 播放隔离 & 13ms 秒播**：主账号仅作冷库只读，播放全走小号池 / 中转护盾 / 用户自备（`/hub/` 零知识 ChaCha20-Poly1305 密封，管理员侧不可见明文），双 Keep-Alive 长连接池 + `PlaybackInfo` 异步预热；
- **独创 fMP4 1.5s 秒扫 MediaInfo**：攻克无索引分片 4K `.mp4` 在传统方案下 `ffprobe` 必撞 35s 超时的顽疾，复用长连接 1.5 秒内存补全精准时长，零修改云端文件；
- **开箱级运维闭环**：内置 **跨机口令加密配置迁移包（`.h115cfg`）与本机回滚快照**（一键带走全部云盘、凭据、映射与规则）、**面板侧栏一键自更新/回退**、Telegram 入库汇总/机器人命令、Webhook 告警与 Emby 删片联动。

<img src="docs/images/dashboard.png" alt="hub115 实时控制台与 302 播放监控" width="100%" />

---

## 实测性能与架构

> 基于 2 PB / 36 万+ 视频生产媒体库实测：

| 指标 | hub115 表现 | 核心工程设计 |
|---|---|---|
| **运行依赖与内存** | **0 pip 依赖 · ~45 MiB** | 100% 纯 Python 3.10+ 标准库（无 Emby 模式仅 ~25 MiB），内置 `api115` 底层 SDK |
| **302 直链首播延迟** | **~13 ms**（缓存命中） | 双端 Keep-Alive 池 + `PlaybackInfo` 黄金窗口预热 + 副本优先四级调度 |
| **分片 fMP4 扫 MediaInfo** | **~1.5 s**（原 35s+ 超时） | `:8098` 独创内存补全 `mvhd/tkhd/mdhd/mehd` 通道，不改云盘文件、零影响播放 |
| **跨云防封实体上传** | **80 ~ 120+ MB/s** | 4.0 秒传优先 + 零落盘流式 OSS 分片 + 滚动 24h 750 GB 防封硬熔断 |
| **大号风控安全** | **大号 0 播放流量** | 全局跨进程限速 ≤ 3.0 req/s + 小号池 / 中转护盾 / `/hub/` 零知识自备隔离 |

```mermaid
flowchart LR
    C["Infuse / SenPlayer / VidHub<br/>Emby 全端播放器"] --> P["hub115-proxy :8097<br/>Keep-Alive + PlaybackInfo 预热 + 302"]
    P -- "API / 本地盘直通" --> E["Emby Server :8096"]
    E -- "ffprobe 扫 MediaInfo" --> G["hub115-gateway :8098<br/>含 fMP4 1.5s 极速通道"]
    P -- "L1 副本 → L2 全域 SHA-1<br/>→ L3 分段无锁 4.0 秒传" --> W["115 小号池 / 护盾号 / 自备 /hub/"]
    GD["Google Drive / 本地 / SMB / SFTP"] -- "4.0 秒传优先 + OSS 流式分片<br/>24h 750GB 防封硬熔断" --> M["115 大号（冷库只读）"]
    M -. "生活事件增量 / 0-API SQLite 浏览" .-> W
    S["hub115-web :8115<br/>多云双栏 / 备份 / 整理 / 海报墙"] --> E
```

---

## 一分钟 Docker 开箱即用（推荐）

支持 `linux/amd64` 与 `linux/arm64`，单镜像内置 `Web :8115` / `Proxy :8097` / `Gateway :8098`（后两项按需自动热拉起）：

```yaml
services:
  hub115:
    image: ghcr.io/blu-jeans/hub115:latest
    container_name: hub115
    init: true
    restart: unless-stopped
    network_mode: host              # 推荐：无 Emby 仅开 :8115；网页填 Emby 后自动开 :8097/:8098
    ulimits:
      nofile: { soft: 65536, hard: 65536 }
    environment:
      - TZ=Asia/Shanghai
      # - EMBY_URL=http://127.0.0.1:8096   # 可选，也可启动后在网页「系统设置」填写
    volumes:
      - ./config:/config            # 唯一必需挂载：配置、Cookie、加密金库、SQLite 与缓存
      # - /mnt/strm:/strm           # 可选：接入 Emby 生成本地 STRM 时挂载
```

```bash
# 1. 启动容器并查看首次生成的随机管理员密码
docker compose up -d && docker logs hub115
```

2. 浏览器访问 `http://<你的IP>:8115` 登录，扫码绑定 115（可选接入 Google Drive / SMB / SFTP），立即可用多云文件面板、星标、筛选与防封备份计划。
3. *(可选 · 接入 Emby)* 在「系统设置」填入 Emby 地址与 API Key、在「STRM 同步」添加目录映射并开启「115 实时增量」，`:8097` 播放反代与 `:8098` 扫库网关将在 2 秒内自动拉起。

| 端口 | 服务 | 启动策略 | 说明 |
|---|---|---|---|
| **`8115`** | `hub115-web` | 始终启动 | Web 管理面板（多云双栏、防封备份、STRM 同步、任务中心、设置与迁移） |
| **`8097`** | `hub115-proxy` | `auto` 按需拉起 | Emby 302 播放反代 & `/hub/` 用户自备绑定中心 |
| **`8098`** | `hub115-gateway` | `auto` 按需拉起 | 供同机 Emby `ffprobe` 极速扫描 MediaInfo（含 fMP4 1.5s 通道） |

### 原生 Python 部署（无 Docker）

仅需 **Python ≥ 3.10**（Linux / Windows 均可），无需虚拟环境、无需 `pip install`：

```bash
git clone https://github.com/blu-jeans/hub115.git && cd hub115
cp hub115/config.example.json hub115/config.json
python3 -m hub115 web                           # :8115 管理面板（独立可用）
# 按需接入 Emby 时追加：
python3 -m hub115 proxy                         # :8097 Emby 302 播放反代
python3 -m hub115 serve --allow-master-temp     # :8098 MediaInfo 网关
```

---

## 进阶功能与运维参考（按需展开）

<details>
<summary><b>1. 环境变量与 Docker Bridge 网络说明</b></summary>

- 若使用 `bridge` 网络，注释 `network_mode: host`，按需映射 `8115:8115`（接入 Emby 时追加 `8097:8097`、`127.0.0.1:8098:8098`）。

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `TZ` | `Asia/Shanghai` | 容器时区 |
| `WEB_PORT` | `8115` | 自定义 Web 管理面板监听端口 |
| `EMBY_URL` | *(空)* | 上游 Emby 地址（留空不启反代，也可日后网页填写） |
| `GATEWAY_HOST` | `127.0.0.1` | MediaInfo 网关监听地址（bridge 网络可设 `0.0.0.0`） |
| `ENABLE_PROXY` / `ENABLE_GATEWAY` | `auto` | `auto`（按需热拉起）/ `true`（强制）/ `false`（禁用） |
| `ENABLE_WEB` / `ENABLE_LIFE` | `true` / `false` | 按需单独启停面板，或无面板仅跑生活事件守护 |

</details>

<details>
<summary><b>2. 离线元数据库（MetaDB v2 公开数据集）</b></summary>

115 云端媒体智能整理支持直接下载社区公开的 **Schema v2.0 离线元数据库**（零网盘路径、零私密信息、已通过全库防泄漏审计与 `content_sha256` 校验）：
- **发布页**：[`metadb-v2` Release](https://github.com/blu-jeans/hub115/releases/tag/metadb-v2)
- **核心元数据包（必选，~900 MiB `.sqlite.gz`）**：含 47.7 万+ 影视主记录、多语言别名与 FTS5 索引；
- **文件指纹包（可选，~165 MiB `.sqlite.gz`）**：含 69.1 万+ 视频与原盘 SHA-1 指纹，用于 L0 秒级命中；
- 在面板 **「系统设置 → 媒体整理」** 自动检测官方最新版本并支持一键流式下载、校验、防泄漏审计与原子切换；本地沉淀独立写入 `ctmdb_local.sqlite`，升级公开包零合并、永不覆盖本机数据。

</details>

<details>
<summary><b>3. 跨机加密配置迁移与 CLI 命令（.h115cfg）</b></summary>

- **Web 入口**：在「系统设置 → 备份迁移」可一键导出**口令加密完整迁移包**（ChaCha20-Poly1305 + `scrypt`，覆盖 115 主/副账号、GD、本地/SMB/SFTP 挂载、STRM 映射、备份规则、缓存策略、反代小号池与用户自备账号等 12 大模块）或**严格白名单脱敏 JSON**；新机导入支持四步预演、跨 Windows/Linux 本地路径替换、自动留存本机回滚快照与单事务原子切换。
- **CLI 入口**：`hub115 config export` / `hub115 config import` / `hub115 config snapshots list|restore|delete`。

</details>

<details>
<summary><b>4. 健康检查 /health、Webhook 告警、Telegram 通知与机器人命令</b></summary>

- **免登录健康检查 `:8115/health`**：恒返 HTTP `200`，输出 `status`、`version`、`boot_id`、`task_running` 与脱敏组件枚举（`life` / `master_cookie` / `last_task` / `risk_pause`），只读本地状态零 115 请求。
- **状态通知 Webhook（默认关闭）**：在「系统设置 → STRM 同步」配置接收地址，每 20s 检测组件异常（`alert`）与恢复（`recovery`），支持自定义鉴权请求头与重试。
- **Telegram 通知与机器人命令（默认关闭）**：支持组件告警、任务摘要、按剧季合并的入库汇总（支持私聊、群组与话题），并可选开启长轮询机器人命令（`/status`、`/sync [库名]`、`/tasks`、`/id`、`/help` 及直接发送磁力/ed2k/HTTP/115 分享链接二次确认提交，严格按白名单用户 ID 与会话 ID 鉴权）。

</details>

<details>
<summary><b>5. Emby 删片联动 115 回收站 & 离线下载/分享转存</b></summary>

- **Emby 删片联动（默认关闭）**：配合神医助手或 MediaInfoKeeper 的 `deep.delete` Webhook，逐项核对 pickcode、SHA-1、本地 STRM 消失与云端现状后将 115 源文件安全移入回收站（不彻底删除，具备 15s 聚合、上限熔断与掉盘防护）；原生 `library.deleted` 仅进「待确认」由人工决策。
- **云下载与分享转存**：面板「云盘文件 → 云下载 / 链接分享」支持磁力、ed2k、HTTP(S) 离线下载（单次 ≤50 条）与 115 分享链接勾选转存（≤500 项），提交结果内存防重、超时绝不盲目重发。

</details>

<details>
<summary><b>6. 仓库目录结构（v0.12.14 · SQLite WAL v10）</b></summary>

```text
hub115/
├── api115/               # 零依赖 115 统一 SDK（Keep-Alive 池、限速门控、目录树、4.0 秒传、OSS V1 分片、星标/回收站/生活事件）
├── hub115/
│   ├── core/             # 配置校验、SQLite WAL v10 DAO、跨进程锁、dir_fd 多进程写盘
│   ├── sync/             # 目录树缓存 v2、115 生活事件实时增量、元数据进度引擎、Emby 局部刷新
│   ├── drive/            # 多云浏览服务、Emby 0-API 索引、子树快照、账号级星标索引、自然拼音排序、文件筛选、0-API 海报墙
│   ├── clouds/           # 多云加密注册表、独立代理隧道与 Google Drive v3 客户端
│   ├── storages/         # 本机 / SMB / SFTP 挂载驱动、有界后台筛选扫描器与大文件直传
│   ├── rapid/ & backup/  # 全能多存储互备、4.0 秒传 + OSS 流式分片、滚动 24h 750 GB 防封硬熔断、Cron 调度
│   ├── tidy/ & media/    # 115 云端智能整理、MetaDB v2 离线库、跨库合并洗版、官方 MediaInfo CLI 探测对比
│   ├── proxy/ & gateway/ # Emby 302 播放反代、/hub/ 自助中心、MediaInfo 302 网关（含 fMP4 1.5s 秒扫）
│   ├── playback/ & vault/# 小号池/护盾号调度、纯标准库 ChaCha20-Poly1305 + HKDF 加密金库
│   ├── configpack/       # 跨机加密配置迁移包 (.h115cfg)、脱敏导出、四步预演与回滚快照
│   └── web/              # 零构建原生 Web 面板、自更新/回退引擎、Telegram/Webhook/删片联动
├── docker/entrypoint.py  # 单容器多进程看护与按需热拉起入口
├── docs/                 # 零构建静态官网（GitHub Pages）与架构速查文档
└── tests/                # 760+ 项全离线单元测试套件（零外网依赖）
```

</details>

---

## 致谢与安全说明

- **特别致谢 [`p115client`](https://github.com/ChenyangGao/p115client) 作者 [ChenyangGao](https://github.com/ChenyangGao)**：没有 `p115client` 对 115 网盘协议与接口生态的长期开源探索与无私分享，就没有这套纯标准库 `api115` 与 `hub115`。
- **隐私与安全**：所有凭据、Cookie、OpenAPI Token、密钥、数据库与日志仅保存在你本地挂载的 `./config` 目录，已被 [`.gitignore`](.gitignore) 与 [`.dockerignore`](.dockerignore) 强制排除，绝不混入代码仓或镜像。本项目仅供个人网盘媒体库自动化整理与自托管播放使用，请遵守相关服务条款合法合规使用。
