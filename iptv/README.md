# 📡 Collect-IPTV（验真增强版）

> 本目录位于 **backup-repo** 仓库的 `iptv/` 下，与原有的 juhe29 清洗流水线并存，互不影响。

采集多个公开聚合源 → 频道分类与台标 → **两阶段验真 + ffprobe 验流** → 每频道保留多条备用源 → 生成
`best_sorted.m3u` / `best_sorted.m3u8`，并由 GitHub Actions 每 4 小时自动跑一轮。

本项目把两套方案的优点合在了一起：

- **采集/分类/台标/网页**来自 [Collect-IPTV](https://github.com/zilong7728/Collect-IPTV) 这一支
- **验真/保护/重试**借鉴了 juhe-stream-checker 那套两阶段探测的做法

> ⚠️ **特别说明：** 因使用 GitHub 服务器，**不保证国内网络环境下的链接速度与可用性**。
> ⚠️ **部分节目源来自互联网公开资源，上游源可能自行添加广告、弹窗、二维码或“赞助”提示。此类内容由上游节目源提供，与本项目及项目作者本人无关，本项目未主动添加、推广或收取相关赞助。**
> ⚠️ 所有频道的完整性与有效性高度依赖上游网络资源；若上游频道源大面积失效，本轮会触发保护、保留上一版列表，而不是把列表清空。

---

## 🔬 验真流程（和原版的区别）

原版只判断「HTTP 返回 200」，于是会员过期页、欢迎页、错误页这些同样返回 200 的假活源会被当成好源放进列表。现在改成两阶段下钻 + 一道 ffprobe 验流：

1. **第一阶段（快）**：带 `Range` 只读首包 4KB，UA 在 Chrome / VLC / mpv 之间轮换（不少源对 `python-requests` 默认 UA 直接 403），按内容类型和扩展名判断是不是 HLS。
2. **第二阶段（下钻）**：如果是 HLS，继续往下抓一层——`master` 列表 → 子列表 → 首个分片，任何一层拿不到就判死；不是 HLS 的（flv/mp4/ts）则要求真读到数据，返回网页的判死。
3. **第五关（ffprobe 验流）**：前两关只能证明「拿得到字节」，但纯音频流、只有字幕的流、被降级到 320×240 的垃圾流一样能过。这一关用 `ffprobe` 真解析一遍码流，确认里面存在视频轨，并把分辨率记进报告。
4. **多源备用**：每个频道按延迟排序，保留前 `MAX_PER_CHANNEL` 条（默认 3）。一条挂了播放器可以换下一条，不会整台消失。
5. **有效率保护**：本轮有效率低于 `MIN_RATIO`（默认 5%）或有效条目少于 `MIN_ITEMS`（默认 20），**不覆盖**上一版产物，避免上游抽风把列表清空。
6. **体积上限**：单次拉取超过 `MAX_BYTES`（默认 8MB）直接放弃，源站返回巨型错误页不会拖垮任务。
7. **推送重试**：生成物提交失败会先 `fetch` + 合并远端再重推，最多 3 次；冲突时保留本次生成物。

### 第五关的判定策略（为什么默认几乎不砍源）

`ffprobe` 慢、而且比 HTTP 探测更容易受网络影响，所以这一关的原则是**只剔「有明确证据」的废源，宁可留着也不错杀**：

- **快探 + 慢探确认**：先用 3 秒窗口快探；看不到视频轨时，再用 8 秒窗口复探一次。有些慢源（大 GOP、分片大）短窗口里只解析得到音频轨，直接判死会误杀好源。
- **网络异常不判废**：探测过程中出现超时 / IO error / 5XX，即使只看到音频轨也按「未判定」放行——那是网络问题，不是源的问题。
- **两级安全阀**：整批大面积判废（超过 30%）时判定为 `ffprobe` 环境异常，本关结果整批不生效，列表按前两关结论保留。
- **默认不按清晰度砍源**：`FFPROBE_MIN_WIDTH` 默认 `0`。320×240 的县级台虽然糊，但它是真能播的，不算假活源。想只留高清把它设成 `640` 即可。

报告里的 `ffprobe` 段会给出实测分辨率分布，你能直接看到列表里有多少 1080P、多少是低清源。

### 第二轮复验（只发布复验通过的）

采集脚本跑完后，同一份 `best_sorted.m3u` 会再被 `scripts/check_streams.py` 走一遍完整的两阶段下钻：

```
采集 + 首轮验真 → best_sorted.m3u
        ↓
二级复验（主地址 → 内容类型 → 主列表 → 子列表 → 首个分片 → ffprobe 验流）
        ↓
只保留复验通过的 → 覆盖 best_sorted.m3u / .m3u8
```

- 复验会顺带按 URL 去重：同一个地址挂了多个频道名（串台）的，只保留第一条。
- 复验后条数低于原来的 `MIN_KEEP_RATIO`（默认 50%）或一条不剩时，**判定为复验器/网络抽风，不替换**，保留本轮采集结果，避免把列表砍空。
- 台标、分组、多源备用全部原样保留（同一频道多条不同地址不会被合并）。
- 复验结果写在 `verify-report.json`，采集阶段的源抓取情况写在 `check-report.json`。

每轮会写一份 `check-report.json`：各源抓取情况、有效/失效数、失效率、失效原因 TOP、本轮参数。Actions 里也会作为 artifact 上传。

## ⚙️ 可调参数（环境变量）

都在 `.github/workflows/iptv-merged.yml` 的 `env:` 里，删掉也能跑（有默认值）。

| 变量 | 默认 | 说明 |
|---|---|---|
| `WORKERS` | 40 | 第一阶段并发 |
| `DEEP_WORKERS` | 30 | 下钻并发 |
| `DEEP` | 1 | 1=下钻验真，0=只验主地址（快，但假活源会多） |
| `TIMEOUT` | 10 | 单次读取超时（秒） |
| `CONNECT_TIMEOUT` | 5 | 建连超时（秒） |
| `RETRIES` | 1 | 每个地址重试次数 |
| `FAST_BYTES` | 4096 | 首包读取字节数 |
| `MAX_BYTES` | 8MB | 单次拉取体积上限 |
| `MAX_PER_CHANNEL` | 3 | 每频道保留几条源 |
| `MIN_RATIO` | 0.05 | 有效率低于此值触发保护 |
| `MIN_ITEMS` | 20 | 有效条目少于此值触发保护 |
| `PROTECT_EXIT_CODE` | 0 | 保护时是否让 CI 标红 |
| `MIN_KEEP_RATIO` | 0.5 | 二级复验后条数占原条数的比例，低于此值不替换产物 |
| `FFPROBE` | 1 | 1=开启第五关 ffprobe 验流，0=关闭 |
| `FFPROBE_TIMEOUT` | 8 | ffprobe 快探窗口（秒） |
| `FFPROBE_WORKERS` | 12 | 第五关并发数 |
| `FFPROBE_MIN_WIDTH` | 0 | 视频最小宽度；0=不按清晰度砍源，设 640 只留高清 |
| `FFPROBE_MIN_HEIGHT` | 0 | 视频最小高度，0=不限制 |
| `FFPROBE_REQUIRE_VIDEO` | 1 | 1=剔除确定没有画面（纯音频/仅字幕）的源 |
| `FFPROBE_FAIL_OPEN` | 1 | 1=探测超时/网络异常时放行，不误杀好源；0=按废源处理 |
| `EXTRA_SOURCES` | 空 | 追加源，逗号分隔 |

手动 Run 时也可以在 `sources` 输入框里临时追加源。

## 📺 网页

https://pengcgg.github.io/backup-repo/

网页会自动识别当前仓库，fork 之后读的是自己仓库的数据，不会串到上游。

## ⏱️ Last Run Time

<!-- Last Run Time --> 2026-11-29 00:55:32 CST

## 🔗 Generated File Link

<!-- Generated File Link M3U --> [View M3U File](https://raw.githubusercontent.com/pengcgg/backup-repo/refs/heads/main/iptv/best_sorted.m3u)

<!-- Generated File Link M3U8 --> [View M3U8 File](https://raw.githubusercontent.com/pengcgg/backup-repo/refs/heads/main/iptv/best_sorted.m3u8)

## 💡 使用说明

1. 点上方链接获取最新播放列表
2. 导入支持 IPTV 的播放器（Kodi、PotPlayer、Perfect Player、TiviMate 等）
3. 每 4 小时自动更新，建议定期重新拉取
4. 同一频道会出现多条（最多 `MAX_PER_CHANNEL` 条），按顺序是从快到慢，播不动就换下一条

## 🧪 本地自测

```bash
cd iptv
pip install aiohttp requests

# 验真器单测：好源判活、死链/网页/404 判死
python3 tests/test_probe.py

# 第五关自测：真流要识别出视频轨，连不上/非 http 要放行不误杀
python3 tests/test_ffprobe.py

# 端到端：需要先在 tests/fixtures 起一个静态服务（另开一个终端）
cd tests/fixtures && python3 -m http.server 8765 &
cd .. && python3 tests/test_pipeline.py
```

---

## 📢 免责声明（个人学习测试专用）

本项目仅用于**网络协议、爬虫技术、自动化脚本开发等个人学习与测试用途**，不用于任何商业、盈利及违规用途。

- 所有节目源均来自互联网公开可访问链接，项目本身不生产、不存储、不篡改任何媒体内容。
- **本项目仅对收集到的公开链接进行整理、去重、可用性检测及延迟筛选，不对上游链接所提供的内容负责。**
- 部分上游节目源可能包含广告、弹窗、二维码、赞助信息或其他推广内容，**这些内容由对应的上游源自行提供，与本项目及项目作者本人无关。**
- **本项目及项目作者不代表、不授权、也不参与任何上游节目源所显示的赞助、捐赠、广告或其他商业活动。**
- 如上游页面或播放源出现要求扫码赞助、捐赠、付费等提示，请使用者自行判断，**项目作者不会以任何方式要求用户进行上述操作。**
- 严禁将本项目及生成的播放列表用于商业传播、二次分发、公开分享等行为。
- 所有频道版权均归原版权方所有，使用前请确保符合当地法律法规。
- 因违规使用本项目产生的任何法律责任、版权纠纷，均由使用者自行承担。

详细免责声明请参阅 [`DISCLAIMER.md`](./DISCLAIMER.md)。

---

## ⭐️ Star History

[![Star History Chart](https://api.star-history.com/svg?repos=pengcgg/backup-repo&type=Date)](https://star-history.com/#pengcgg/backup-repo&Date)
