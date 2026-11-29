#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
直播/流媒体源有效性检查器
--------------------------------
- 拉取远程 txt（名称,地址 / 分组,#genre#）与 m3u（#EXTINF）播放列表
- 逐条探测是否真的可播：HTTP 状态 + 内容类型 + m3u8 结构 + 子播放列表 + 首个分片
- 失效条目删除，有效条目保留，重新生成一份干净的 txt 和 m3u
- 自带保护：源站拉不到 / 有效率过低时不覆盖已有文件，避免把列表清空

环境变量（都有默认值）:
  SRC_TXT    源 txt 地址
  SRC_M3U    源 m3u 地址（留空则按 SRC_TXT 同名自动推导）
  OUT_TXT    输出 txt 文件名
  OUT_M3U    输出 m3u 文件名
  WORKERS    第一阶段并发数（默认 32）
  DEEP_WORKERS 第二阶段深检并发数（默认 24）
  TIMEOUT    单次请求读超时秒（默认 8）
  CONNECT_TIMEOUT 建连超时秒（默认 4）
  RETRIES    失败重试次数（默认 1；404/403 不重试）
  SEC_PER_URL_CAP 单条 URL 总耗时上限（默认 20 秒）
  DEEP       1=深检子列表/分片（默认 1），0=只看主列表
  KEEP_NON_HTTP 1=rtmp/rtsp 等非 http 源未验证保留（默认 1）
  MIN_RATIO  有效率保护阈值（默认 0.05，设为 0 关闭）
  MIN_ITEMS  条目数达到多少才启用保护（默认 20）
  MAX_BYTES  单次拉取体积上限字节数（默认 8388608 = 8MB）
  PROTECT_EXIT_CODE 保护触发时的退出码（默认 0，CI 不标红；本地判状态可设 2）
  REPORT     报告 json 落盘路径（可选）
  FFPROBE    1=对已通过前四关的源再跑 ffprobe 验流（默认 1），0=关闭第五关
  FFPROBE_BIN ffprobe 可执行文件路径（默认 ffprobe）
  FFPROBE_TIMEOUT ffprobe 单条分析超时秒（默认 8）
  FFPROBE_WORKERS 第五关并发数（默认 12，ffprobe 比纯 HTTP 重）
  FFPROBE_MIN_WIDTH 视频流最小宽度（默认 0 不限制；设 640 可剔除低清源）
  FFPROBE_MIN_HEIGHT 视频流最小高度（默认 0，不限制）
  FFPROBE_REQUIRE_VIDEO 1=必须存在视频流，纯音频判废（默认 1）
  FFPROBE_FAIL_OPEN 1=ffprobe 超时/报错时放行（默认 1，只剔有明确证据的废源）
  LIVE_CHECK 1=启用第六关直播流判定，剔掉 mp4/mkv 这类点播文件冒充的"直播"（默认 1）
  LIVE_WORKERS 第六关并发数（默认 8）
  LIVE_TIMEOUT 第六关单条超时秒（默认 8）
  LIVE_ALLOW_VOD 1=点播文件也保留（只在报告里标记，不剔除；默认 0）
  LIVE_REQUIRE_SIZE 1=必须同时拿到"静态文件体积"证据才判点播（默认 1，防误杀分片式直播）
  LIVE_HLS_ENDLIST 1=对 HLS 列表再查 #EXT-X-ENDLIST（点播列表），默认 0，多一轮请求
  NAME_DEDUPE 1=同一个流地址只挂一个频道名（http/https、尾斜杠、空参数视为同一地址，默认 1）
  NAME_LANG_FIX 1=频道名语言与地址语言冲突时按地址纠正（CGTN法语挂西语流这类串台，默认 1）
"""

import os
import re
import sys
import json
import time
import shutil
import threading
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin, urlparse, urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

UA_BROWSER = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
UA_VLC = "VLC/3.0.20 LibVLC/3.0.20"
UA_MPV = "mpv 0.37.0"

HLS_CT = (
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
    "audio/mpegurl",
    "audio/x-mpegurl",
    "application/mpegurl",
)

# ------------------------------------------------------------------ 配置


def env(name, default=""):
    v = os.environ.get(name)
    return default if v is None or v == "" else v


def env_int(name, default):
    try:
        return int(env(name, str(default)))
    except ValueError:
        return default


def env_float(name, default):
    try:
        return float(env(name, str(default)))
    except ValueError:
        return default


SRC_TXT = env("SRC_TXT", "http://luobuqingcai.hostingem.ru/zb/juhe29.txt")
SRC_M3U = env("SRC_M3U", "")
OUT_TXT = env("OUT_TXT", "juhe29.txt")
OUT_M3U = env("OUT_M3U", "juhe29.m3u")
WORKERS = max(1, env_int("WORKERS", 32))
TIMEOUT = max(3, env_int("TIMEOUT", 8))
RETRIES = max(0, env_int("RETRIES", 1))
DEEP = env("DEEP", "1") not in ("0", "false", "False", "no")
MIN_RATIO = env_float("MIN_RATIO", 0.05)
MIN_ITEMS = env_int("MIN_ITEMS", 20)
REPORT = env("REPORT", "")
# 保护机制触发时的退出码。默认 0：这是"源站异常、原样保留"的正常保护，
# 不该让 GitHub Actions 标红并发失败邮件。本地想用脚本判状态时设成 2。
PROTECT_EXIT_CODE = max(0, env_int("PROTECT_EXIT_CODE", 0))

# 速度相关（都可用环境变量覆盖）
CONNECT_TIMEOUT = max(2, env_int("CONNECT_TIMEOUT", 4))   # 建连超时，坏域名不拖时间
DEEP_WORKERS = max(1, env_int("DEEP_WORKERS", 24))         # 第二阶段的并发
SEC_PER_URL_CAP = max(5, env_int("SEC_PER_URL_CAP", 20))   # 单条 URL 总耗时上限
FAST_BYTES = max(1024, env_int("FAST_BYTES", 4096))        # 首包只读这么多（Range 请求）
MAX_BYTES = max(65536, env_int("MAX_BYTES", 8 * 1024 * 1024))  # 单次拉取的体积上限，防源站抽风灌爆内存
KEEP_NON_HTTP = env("KEEP_NON_HTTP", "1") not in ("0", "false", "False", "no")

# 第五关：ffprobe 验流（分片读得到字节 ≠ 是能播的视频）
FFPROBE_ENABLED = env("FFPROBE", "1") not in ("0", "false", "False", "no")
FFPROBE_BIN = env("FFPROBE_BIN", "ffprobe")
FFPROBE_TIMEOUT = max(3, env_int("FFPROBE_TIMEOUT", 8))
FFPROBE_WORKERS = max(1, env_int("FFPROBE_WORKERS", 12))
# 默认 0：不按清晰度砍源。320x240 的县级台虽然低清，但它是真能播的，
# 不算"假活源"，留着比没有强。想只保留高清可以设成 640。
FFPROBE_MIN_WIDTH = max(0, env_int("FFPROBE_MIN_WIDTH", 0))
FFPROBE_MIN_HEIGHT = max(0, env_int("FFPROBE_MIN_HEIGHT", 0))
FFPROBE_REQUIRE_VIDEO = env("FFPROBE_REQUIRE_VIDEO", "1") not in ("0", "false", "False", "no")
# 默认 1：超时/调用失败一律放行。只剔"有明确证据不能播"的（无视频流、分辨率过低），
# 免得网络抖动把好源砍掉——前四关已经证明这条源能读到数据了。
FFPROBE_FAIL_OPEN = env("FFPROBE_FAIL_OPEN", "1") not in ("0", "false", "False", "no")

# 第六关：直播流判定（点播文件冒充直播）
# mp4/mkv 这类"从头发到尾的完整文件"不是直播，播放器打开就是一段固定视频循环。
# 判据取两条同时成立：ffprobe 读得到明确时长 + 源站透露静态体积（Content-Length /
# Content-Range 总量）。分片式直播（chunked、无长度）不会被误判。
LIVE_CHECK = env("LIVE_CHECK", "1") not in ("0", "false", "False", "no")
LIVE_WORKERS = max(1, env_int("LIVE_WORKERS", 8))
LIVE_TIMEOUT = max(3, env_int("LIVE_TIMEOUT", 8))
LIVE_ALLOW_VOD = env("LIVE_ALLOW_VOD", "0") not in ("0", "false", "False", "no")
LIVE_REQUIRE_SIZE = env("LIVE_REQUIRE_SIZE", "1") not in ("0", "false", "False", "no")
LIVE_HLS_ENDLIST = env("LIVE_HLS_ENDLIST", "0") not in ("0", "false", "False", "no")

# 同址归并 / 串台纠正
NAME_DEDUPE = env("NAME_DEDUPE", "1") not in ("0", "false", "False", "no")
NAME_LANG_FIX = env("NAME_LANG_FIX", "1") not in ("0", "false", "False", "no")
# 不同台共用一个地址时：0=整条丢弃（默认，避免串台）；1=保留第一个名字（不丢频道）
NAME_CONFLICT_KEEP = env("NAME_CONFLICT_KEEP", "0") not in ("0", "false", "False", "no")

# ------------------------------------------------------------------ 工具


def log(msg):
    print(msg, flush=True)


def decode_bytes(b):
    if not b:
        return ""
    if b.startswith(b"\xef\xbb\xbf"):
        return b[3:].decode("utf-8", "replace")
    for enc in ("utf-8", "gb18030", "big5", "latin-1"):
        try:
            return b.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return b.decode("utf-8", "replace")


_thread_local = threading.local()


def get_session():
    s = getattr(_thread_local, "s", None)
    if s is None:
        s = requests.Session()
        s.verify = False
        adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32, max_retries=0)
        s.mount("http://", adapter)
        s.mount("https://", adapter)
        _thread_local.s = s
    return s


def read_local_bytes(path):
    """读取本地文件（供离线复验自产列表使用），返回 (ok, bytes 或 错误说明)。"""
    p = path[len("file://"):] if path.startswith("file://") else path
    try:
        with open(p, "rb") as f:
            data = f.read(MAX_BYTES + 1)
    except OSError as e:
        return False, "本地文件不可读: %s" % e
    if len(data) > MAX_BYTES:
        log("  !! %s 超过 %dMB，已放弃" % (p, MAX_BYTES // (1024 * 1024)))
        return False, "文件过大(>%dMB)" % (MAX_BYTES // (1024 * 1024))
    return True, data


def is_local_source(url):
    """判断输入是不是本地文件：file:// 、绝对路径、相对路径都算。"""
    if url.startswith("file://") or url.startswith("/") or url.startswith("./"):
        return True
    if url.startswith("../"):
        return True
    return "://" not in url


def fetch_bytes(url, timeout=TIMEOUT, retries=RETRIES, referer=""):
    """拉取一个文本类资源，返回 (ok, bytes 或 错误说明)。

    流式读取并设上限（MAX_BYTES）：源站返回巨大文件/巨型错误页时不会把整块内容
    读进内存拖垮任务，超限按失败处理且不重试。
    支持 file:// 或本地绝对/相对路径，直接用本地文件当源。
    """
    if is_local_source(url):
        return read_local_bytes(url)

    last = "unknown"
    headers = {"User-Agent": UA_BROWSER, "Accept": "*/*"}
    if referer:
        headers["Referer"] = referer
    for attempt in range(retries + 1):
        try:
            r = get_session().get(
                url, headers=headers, timeout=(CONNECT_TIMEOUT, timeout),
                stream=True, allow_redirects=True,
            )
            try:
                if r.status_code >= 400:
                    last = "HTTP %d" % r.status_code
                    if attempt < retries:
                        time.sleep(1.0 * (attempt + 1))
                    continue
                buf = bytearray()
                for chunk in r.iter_content(65536):
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) > MAX_BYTES:
                        break
            finally:
                r.close()
            if len(buf) > MAX_BYTES:
                last = "响应过大(>%dMB)" % (MAX_BYTES // (1024 * 1024))
                log("  !! %s 返回超过 %dMB，已放弃" % (url, MAX_BYTES // (1024 * 1024)))
                return False, last
            return True, bytes(buf)
        except requests.exceptions.Timeout:
            last = "超时"
        except requests.exceptions.SSLError:
            last = "SSL 错误"
        except requests.exceptions.ConnectionError:
            last = "连接失败"
        except Exception as exc:  # noqa: BLE001
            last = type(exc).__name__
        if attempt < retries:
            time.sleep(1.0 * (attempt + 1))
    return False, last


# ------------------------------------------------------------------ 解析


class Item(object):
    __slots__ = ("name", "url", "group", "attrs", "alts")

    def __init__(self, name, url, group="", attrs=None):
        self.name = (name or "").strip()
        self.url = (url or "").strip()
        self.group = (group or "").strip()
        self.attrs = attrs or {}
        self.alts = []          # 同一路流的其它写法（http/https、末尾斜杠等），主地址挂了再用

    def key(self):
        return self.url.strip()


def looks_like_url(s):
    return bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", s or ""))


def parse_txt(text):
    """解析常见聚合直播 txt：
        分组名,#genre#
        频道名,http://xxx.m3u8
    兼容：只有 URL 的行、空格/竖线/制表符分隔、注释行。
    """
    items = []
    group = ""
    for raw in text.splitlines():
        line = raw.strip().lstrip("\ufeff")
        if not line:
            continue
        low = line.lower()
        if "#genre#" in low:
            group = line[: low.index("#genre#")].strip().strip(",").strip()
            continue
        if line.startswith("#") and not looks_like_url(line):
            continue

        name, url = "", ""
        if "," in line:
            head, tail = line.split(",", 1)
            if looks_like_url(tail.strip()):
                name, url = head.strip(), tail.strip()
            elif looks_like_url(head.strip()):
                name, url = "", head.strip()
            else:
                parts = [p.strip() for p in line.split(",") if p.strip()]
                for p in parts:
                    if looks_like_url(p):
                        url, name = p, ""
                        break
        else:
            for sep in ("\t", "|", "$", " "):
                if sep in line:
                    head, tail = line.split(sep, 1)
                    if looks_like_url(tail.strip()):
                        name, url = head.strip(), tail.strip()
                        break
                    if looks_like_url(head.strip()):
                        name, url = "", head.strip()
                        break
        if not url and looks_like_url(line):
            url = line
        if not url:
            continue
        if not name:
            name = os.path.basename(urlparse(url).path) or url
        items.append(Item(name, url, group))
    return items


EXTINF_ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)="([^"]*)"')


def parse_m3u(text):
    """解析标准 m3u/m3u8 播放列表。"""
    items = []
    if "#EXTM3U" not in text and "#EXTINF" not in text:
        return items
    pending = None
    group = ""
    for raw in text.splitlines():
        line = raw.strip().lstrip("\ufeff")
        if not line:
            continue
        if line.upper().startswith("#EXTINF"):
            attrs = dict(EXTINF_ATTR_RE.findall(line))
            q = line.rfind('"')
            if q != -1:
                title = line[q + 1:].lstrip(",").strip()
            else:
                title = line.split(",", 1)[1].strip() if "," in line else ""
            g = attrs.get("group-title", "").strip()
            if g:
                group = g
            pending = {"title": title, "attrs": attrs, "group": g or group}
            continue
        if line.startswith("#"):
            continue
        if pending is not None:
            name = pending["title"] or pending["attrs"].get("tvg-name", "")
            if not name:
                name = os.path.basename(urlparse(line).path) or line
            items.append(
                Item(name, line, pending["group"] or group, pending["attrs"])
            )
            pending = None
        elif looks_like_url(line):
            items.append(Item(os.path.basename(urlparse(line).path) or line, line, group))
    return items


# 语言别名表：用来判断"频道名说的语言"和"地址实际承载的语言"是否对得上。
# 上游聚合源里常见 CGTN法语挂到 espanol-liveali 这种串台，靠这张表能揪出来。
LANG_ALIASES = {
    "es": ("espanol", "español", "spanish", "espagnol", "西语", "西班牙语"),
    "fr": ("francais", "français", "french", "法语", "法語"),
    "ar": ("arabic", "arab", "arabi", "阿拉伯语", "阿语"),
    "en": ("english", "ingles", "英语", "英文"),
    "ru": ("russian", "russkiy", "俄语", "俄語"),
    "de": ("german", "deutsch", "德语", "德語"),
    "ja": ("japanese", "日语", "日語"),
    "ko": ("korean", "韩语", "韓語"),
}
LANG_LABELS = {
    "es": "西语", "fr": "法语", "ar": "阿语", "en": "英语",
    "ru": "俄语", "de": "德语", "ja": "日语", "ko": "韩语",
}


def detect_langs(text):
    """返回文本里出现的语言代码集合（拉丁别名 + 中文名都算）。"""
    low = (text or "").lower()
    found = set()
    for code, aliases in LANG_ALIASES.items():
        for alias in aliases:
            if alias in low:
                found.add(code)
                break
    return found


def url_langs(url):
    """只看 host + path 判断地址承载的语言，query 里常混着无关参数，不参与。"""
    try:
        parts = urlsplit(url)
    except ValueError:
        return set()
    return detect_langs((parts.netloc or "") + (parts.path or ""))


def replace_lang_token(name, target_code):
    """把频道名里的语言词换成目标语言，例如 CGTN法语 -> CGTN西语。"""
    label = LANG_LABELS.get(target_code)
    if not label:
        return ""
    low = name.lower()
    for code, aliases in LANG_ALIASES.items():
        if code == target_code:
            continue
        for alias in sorted(aliases, key=len, reverse=True):
            idx = low.find(alias)
            if idx != -1:
                return name[:idx] + label + name[idx + len(alias):]
    return ""


def normalize_stream_key(url):
    """同一路流的归一化键：忽略 scheme、末尾斜杠、空 query、锚点。

    这样 `http://a.com/x.m3u8` 和 `https://a.com/x.m3u8/` 会被当成同一个地址，
    不会在列表里冒充成两个频道。
    """
    url = (url or "").strip()
    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    netloc = (parts.netloc or "").lower()
    path = parts.path or ""
    # 只留真正的参数，`?` 结尾或 `?&` 这种空 query 不算区别
    query = parts.query.strip("&")
    if not path and not netloc:
        return url
    return "%s%s?%s" % (netloc, path.rstrip("/") or "/", query)


# 只收"通用后缀"（谁都能挂的那种）。新闻/民生/都市/生活 这些是区分不同台的词，
# 不能当后缀剥掉，否则"浙江新闻"和"浙江民生"会被当成同一家台。
STATION_SUFFIXES = (
    "新闻综合", "综合频道", "新闻频道", "综合", "频道", "电视台", "台",
)


def canonical_station(name):
    """去掉"综合/新闻/频道/电视台"这类通用后缀，留下台名本身。"""
    n = (name or "").strip()
    changed = True
    while changed:
        changed = False
        for suf in STATION_SUFFIXES:
            if n.endswith(suf) and len(n) > len(suf):
                n = n[: -len(suf)]
                changed = True
                break
    return n


def same_station(name_a, name_b):
    """两个频道名是不是同一家台的不同写法（浙江经济 / 浙江经济生活）。"""
    a = canonical_station(name_a)
    b = canonical_station(name_b)
    if not a or not b:
        return True
    if a == b:
        return True
    # "1993年春晚" 和 "春晚1993" 是同一条目的两种写法：字一样，只是顺序/个别虚字不同
    filler = set("年·・-—_ ")
    bag_a = sorted(c for c in a if c not in filler)
    bag_b = sorted(c for c in b if c not in filler)
    if bag_a == bag_b:
        return True
    return a.startswith(b) or b.startswith(a)


def same_station_group(names):
    """一组名字是不是同一家台的不同写法。

    两种情况算：两两之间满足 same_station（浙江经济 / 浙江经济生活），
    或者整组共享 3 个字以上的台名前缀（浙江经济 / 浙江经济生活 / 浙江经视）。
    3 个字的公共前缀基本只出现在"同一城市+同一台名"上，不会把两个不同的台并到一起。
    """
    names = [n for n in names if n]
    if len(names) < 2:
        return True
    if all(same_station(names[0], n) for n in names[1:]):
        return True
    prefix = os.path.commonprefix(names)
    # 前缀里至少要有两个汉字才认（"2018年春晚"/"2019年春晚" 的前缀 "201" 是数字，
    # 不同年份的内容不是同一台，不能并）
    cjk = sum(1 for ch in prefix if "\u4e00" <= ch <= "\u9fff")
    return len(prefix) >= 3 and cjk >= 2


def choose_logo(name, pairs):
    """按最终选定的频道名挑台标，挑不到就留空，不挂一张张冠李戴的图。

    pairs 是 [(频道名, 台标地址)]。上游常有"名字对了台标还是另一个台"的情况
    （CGTN西语配着 CGTN法语.png），这种宁可不显示台标。
    """
    if not name:
        return ""
    exact = [lg for nm, lg in pairs if lg and nm == name]
    if exact:
        return exact[0]
    logos = [lg for _, lg in pairs if lg]
    if not logos:
        return ""
    stems = []
    for lg in logos:
        stem = os.path.splitext(os.path.basename(urlparse(lg).path))[0]
        if stem:
            stems.append((stem, lg))
    for stem, lg in stems:
        if stem in name or name in stem:
            return lg
    if len(set(logos)) == 1:
        return logos[0]
    return ""


def pick_name(candidates, url):
    """同一个地址被挂了多个频道名时，挑最可信的一个。

    优先级：名字里的语言和地址里的语言对得上 > 出现次数多 > 先出现的。
    对不上的（把一个法语台名挂到西语流上）会被扣分，正是串台的来源。
    """
    names = [n for n in candidates if n]
    if not names:
        return ""
    distinct = []
    counts = {}
    for n in names:
        counts[n] = counts.get(n, 0) + 1
        if n not in distinct:
            distinct.append(n)
    if len(distinct) == 1:
        return distinct[0]

    langs = url_langs(url)
    best, best_score = distinct[0], None
    for idx, name in enumerate(distinct):
        name_langs = detect_langs(name)
        score = float(counts.get(name, 1))
        if langs and name_langs & langs:
            score += 3.0
        elif langs and name_langs and not (name_langs & langs):
            score -= 2.0
        # 同分时保留先出现的，保证结果稳定可复现
        score += 0.05 * len(name)   # 同等条件下留更完整的台名
        score -= idx * 0.001
        if best_score is None or score > best_score:
            best, best_score = name, score
    return best


def fix_crossed_names(items):
    """按地址纠正串台的频道名（CGTN法语挂 espanol 流 -> CGTN西语）。

    只在两边语言都明确、且完全不重叠时动手；改不动（名字里没有语言词）就保持原样。
    """
    changes = []
    if not NAME_LANG_FIX:
        return changes
    for it in items:
        name_langs = detect_langs(it.name)
        addr_langs = url_langs(it.url)
        if not name_langs or not addr_langs or (name_langs & addr_langs):
            continue
        if len(addr_langs) != 1:
            continue
        target = next(iter(addr_langs))
        new_name = replace_lang_token(it.name, target)
        if not new_name or new_name == it.name:
            continue
        changes.append((it.name, new_name, it.url))
        it.name = new_name
        logo = (it.attrs or {}).get("tvg-logo")
        if logo:
            fixed_logo = replace_lang_token(logo, target)
            if fixed_logo and fixed_logo != logo:
                it.attrs["tvg-logo"] = fixed_logo
    return changes


MERGE_DROPPED_NAMES = 0
MERGE_STATS = {"dropped_names": 0, "crossed": 0, "multi_name": [], "conflicts": []}


def merge_items(*groups):
    """合并多份源：同一个流地址只留一条，名称/分组/台标取最可信的那份。

    - 地址归一化后再比，http/https、末尾斜杠、空 query 的变体归成一条
    - 一个地址被挂多个频道名时只留一个（避免同一路流冒充成多个台）
    - 剩下的写法留作备用地址，主地址不通时会换着试
    """
    buckets = {}
    order = []
    for items in groups:
        for it in items:
            key = normalize_stream_key(it.url) if NAME_DEDUPE else it.url
            if not key:
                continue
            bucket = buckets.get(key)
            if bucket is None:
                buckets[key] = {
                    "names": [it.name] if it.name else [],
                    "urls": [it.url],
                    "groups": [it.group] if it.group else [],
                    "attrs": dict(it.attrs or {}),
                    "pairs": [(it.name, (it.attrs or {}).get("tvg-logo", ""))],
                }
                order.append(key)
                continue
            if it.name:
                bucket["names"].append(it.name)
            if it.url not in bucket["urls"]:
                bucket["urls"].append(it.url)
            if it.group and it.group not in bucket["groups"]:
                bucket["groups"].append(it.group)
            bucket["pairs"].append((it.name, (it.attrs or {}).get("tvg-logo", "")))
            for ak, av in (it.attrs or {}).items():
                bucket["attrs"].setdefault(ak, av)

    merged = []
    dropped_names = 0
    for key in order:
        bucket = buckets[key]
        urls = bucket["urls"]
        # 主地址优先 https（同一路流两种协议都能用，https 兼容性更好），其次短的
        best_url = min(urls, key=lambda u: (0 if u.lower().startswith("https://") else 1, len(u)))
        distinct_names = sorted(set(n for n in bucket["names"] if n))
        pending_alias = []

        # 先按地址里的语言排错：地址写着 espanol，那"法语"就是错标（串台），
        # 该丢的是这个名字，不是整条。
        if len(distinct_names) > 1:
            langs = url_langs(best_url)
            if langs:
                matched = [n for n in distinct_names if detect_langs(n) & langs]
                mismatched = [n for n in distinct_names if n not in matched]
                if matched and mismatched:
                    MERGE_STATS["multi_name"].append({
                        "kept": matched[0], "dropped": mismatched,
                        "url": best_url, "reason": "地址语言不符",
                    })
                    dropped_names += len(mismatched)
                    distinct_names = matched

        # 剩下的如果还是多个名字，判断是不是同一家台的不同写法
        if len(distinct_names) > 1:
            same = same_station_group(distinct_names)
            if not same:
                # 两个不同的台共用一个地址 = 必定有一个名字是错的（串台）。
                # 谁对谁错无法从数据里判定：默认整条丢掉，比留着继续串台强；
                # NAME_CONFLICT_KEEP=1 时改成保留第一个名字（不丢频道，但可能串台）。
                MERGE_STATS["conflicts"].append({
                    "names": distinct_names, "url": best_url,
                    "kept": pick_name(distinct_names, best_url) if NAME_CONFLICT_KEEP else "",
                })
                if not NAME_CONFLICT_KEEP:
                    continue
                # 保留模式：只留选中的那个名字继续发布
                distinct_names = [MERGE_STATS["conflicts"][-1]["kept"]]
            else:
                pending_alias = distinct_names

        name = pick_name(distinct_names, best_url) if distinct_names else ""
        if not name:
            name = os.path.basename(urlparse(best_url).path) or best_url
        if pending_alias:
            rec = {"kept": name, "dropped": [n for n in pending_alias if n != name],
                   "url": best_url, "reason": "同台异名"}
            MERGE_STATS["multi_name"].append(rec)
            dropped_names += len(rec["dropped"])
        attrs = dict(bucket["attrs"])
        logo = choose_logo(name, bucket["pairs"])
        if logo:
            attrs["tvg-logo"] = logo
        else:
            attrs.pop("tvg-logo", None)
        item = Item(name, best_url, bucket["groups"][0] if bucket["groups"] else "", attrs)
        item.alts = [u for u in urls if u != best_url]
        merged.append(item)
    global MERGE_DROPPED_NAMES
    MERGE_DROPPED_NAMES = dropped_names
    return merged


# ------------------------------------------------------------------ 探测


def looks_hls(url, content_type, head_text):
    if "#EXTM3U" in head_text:
        return True
    path = urlparse(url).path.lower()
    if path.endswith(".m3u8") or path.endswith(".m3u"):
        return True
    ct = (content_type or "").lower()
    return any(k in ct for k in HLS_CT)


def first_uri(text):
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            return line
    return ""


def probe_playlist(base_url, text, timeout):
    """对播放列表做一级下钻：master -> 子列表 -> 首个分片；media -> 首个分片。"""
    uri = first_uri(text)
    if not uri:
        # 纯 master 列表里第一个非注释行一定存在；为空说明列表没内容
        return False, "播放列表为空"
    target = urljoin(base_url, uri)

    ok, data = fetch_bytes(target, timeout=timeout, retries=1, referer=base_url)
    if not ok:
        return False, "子列表/分片不可用(%s)" % data
    body = decode_bytes(data[:32768])
    if not body.strip():
        return False, "子列表/分片为空"

    if "#EXTM3U" in body:
        # 还有一层（master 里套 media，或 media 里还有子列表）
        sub_uri = first_uri(body)
        if not sub_uri:
            return False, "子列表为空"
        seg_url = urljoin(target, sub_uri)
        ok2, seg = fetch_bytes(seg_url, timeout=timeout, retries=1, referer=target)
        if not ok2:
            return False, "分片不可用(%s)" % seg
        if not seg:
            return False, "分片为空"
        return True, "ok"
    return True, "ok"


def is_http_url(url):
    return urlparse(url).scheme.lower() in ("http", "https")


def quick_probe(url, timeout=TIMEOUT, retries=RETRIES):
    """第一阶段：只看主地址本身能不能拿到数据，快进快出。

    返回 (状态, 原因, 首包文本)，状态为：
      ok   —— 非 HLS 流，已确认可读
      hls  —— 是 HLS 列表，需要第二阶段下钻
      skip —— 非 http(s) 协议（rtmp/rtsp 等），无法用 HTTP 验证，按配置保留
      dead —— 确定失效
    """
    started = time.time()
    last = "unknown"

    if not is_http_url(url):
        if KEEP_NON_HTTP:
            return "skip", "非 http 协议，未验证保留", ""
        return "dead", "非 http 协议", ""

    use_range = True
    for attempt in range(retries + 1):
        if time.time() - started > SEC_PER_URL_CAP:
            return "dead", "超时(%s)" % last, ""
        ua = UA_BROWSER if attempt % 3 == 0 else (UA_VLC if attempt % 3 == 1 else UA_MPV)
        headers = {
            "User-Agent": ua,
            "Accept": "*/*",
        }
        if use_range:
            headers["Range"] = "bytes=0-%d" % (FAST_BYTES - 1)
        try:
            r = get_session().get(
                url, headers=headers, timeout=(CONNECT_TIMEOUT, timeout),
                stream=True, allow_redirects=True,
            )
            code = r.status_code
            if code >= 400:
                last = "HTTP %d" % code
                r.close()
                # 少数服务器不认 Range（403/416），去掉 Range 再试一次
                if code in (403, 416) and use_range:
                    use_range = False
                    continue
                # 404/403 这类重试也是同样结果，只有限流和 5xx 值得再试
                if code in (408, 425, 429) or code >= 500:
                    if attempt < retries:
                        time.sleep(0.6 * (attempt + 1))
                        continue
                return "dead", last, ""

            ctype = (r.headers.get("content-type") or "").lower()
            try:
                head = r.raw.read(FAST_BYTES, decode_content=True) or b""
            except Exception:  # noqa: BLE001  有的源读一半就断
                head = b""
            finally:
                r.close()

            if not head:
                last = "空响应"
                if attempt < retries:
                    time.sleep(0.6 * (attempt + 1))
                    continue
                return "dead", last, ""

            text = decode_bytes(head)
            if looks_hls(url, ctype, text):
                if "#EXTM3U" not in text:
                    last = "m3u8 结构异常"
                    if attempt < retries:
                        time.sleep(0.6 * (attempt + 1))
                        continue
                    return "dead", last, ""
                if not DEEP:
                    return "ok", "ok", text
                return "hls", "ok", text

            # 非 m3u8：flv / mp4 / ts 等，能读到数据就算活；返回网页/报错页的判死
            low = text[:512].lstrip().lower()
            # 纯文本 / JSON / XML 一律不是媒体流（HLS 上面已经按 #EXTM3U 识别过了）。
            # 有些源站把 README、报错 JSON 当响应返回，以前会被当成"能播"。
            not_media = (
                ctype.startswith("text/")
                or "json" in ctype
                or "xml" in ctype
                or "javascript" in ctype
            )
            if "text/html" in ctype or low.startswith("<!doctype") or low.startswith("<html"):
                last = "返回网页而非流"
                if attempt < retries:
                    time.sleep(0.6 * (attempt + 1))
                    continue
                return "dead", last, ""
            if not_media:
                last = "返回文本而非流(%s)" % (ctype.split(";")[0] or "text")
                if attempt < retries:
                    time.sleep(0.6 * (attempt + 1))
                    continue
                return "dead", last, ""
            return "ok", "ok", text
        except requests.exceptions.Timeout:
            last = "超时"
        except requests.exceptions.SSLError:
            last = "SSL 错误"
        except requests.exceptions.ConnectionError:
            last = "连接失败"
        except Exception as exc:  # noqa: BLE001
            last = type(exc).__name__

        # 已经耗掉一半预算就不再重试，避免个别源把整个任务拖住
        if attempt < retries and time.time() - started < SEC_PER_URL_CAP / 2.0:
            continue
        break
    return "dead", last, ""


def deep_check(url, head_text, timeout=TIMEOUT):
    """第二阶段：拿第一阶段已经读到的列表内容，直接下钻到子列表/首个分片。

    不再重复请求主地址，比原来少一次往返。
    """
    if not head_text or not first_uri(head_text):
        # 首包被截断（列表头部太长）时补拉一次完整内容
        ok, data = fetch_bytes(url, timeout=timeout, retries=0)
        if not ok:
            return False, "主列表不可用(%s)" % data
        head_text = decode_bytes(data[:32768])
        if "#EXTM3U" not in head_text:
            return False, "m3u8 结构异常"
    return probe_playlist(url, head_text, timeout)


# ------------------------------------------------------------------ 第五关


_FFPROBE_AVAILABLE = None


def ffprobe_available():
    """ffprobe 是否存在，只探测一次。"""
    global _FFPROBE_AVAILABLE
    if _FFPROBE_AVAILABLE is None:
        _FFPROBE_AVAILABLE = bool(FFPROBE_BIN) and shutil.which(FFPROBE_BIN) is not None
        if not _FFPROBE_AVAILABLE:
            log("!! 没有找到 ffprobe，第五关自动跳过（装 ffmpeg 即可启用）")
    return _FFPROBE_AVAILABLE


def _parse_ffprobe_json(raw):
    if not raw:
        return None
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        # stdout 里偶尔混着警告文本，截取最外层花括号再试一次
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(text[start:end + 1])
        except ValueError:
            return None
    return data if isinstance(data, dict) else None


def _judge_ffprobe_streams(payload):
    """按轨道信息判定：必须有视频流，且分辨率不低于阈值。"""
    streams = payload.get("streams") or []
    videos = [s for s in streams if str(s.get("codec_type") or "") == "video"]

    if not videos:
        if FFPROBE_REQUIRE_VIDEO:
            return False, "无视频流(纯音频/仅字幕)", {}
        return True, "无视频流但按配置放行", {}

    def size_of(item):
        return int(item.get("width") or 0), int(item.get("height") or 0)

    # 多码率选最高的那路
    video = max(videos, key=size_of)
    width, height = size_of(video)
    codec = str(video.get("codec_name") or "?")
    info = {"codec": codec, "width": width, "height": height}

    # 宽高读不出来（0）时不判低分辨率，避免误杀
    if FFPROBE_MIN_WIDTH and width and width < FFPROBE_MIN_WIDTH:
        return False, "分辨率过低(%s %dx%d)" % (codec, width, height), info
    if FFPROBE_MIN_HEIGHT and height and height < FFPROBE_MIN_HEIGHT:
        return False, "分辨率过低(%s %dx%d)" % (codec, width, height), info
    return True, "ok(%s %dx%d)" % (codec, width, height), info


_NET_ERROR_HINTS = (
    "timed out", "timeout", "i/o error", "io error", "connection refused",
    "connection reset", "could not resolve", "network is unreachable",
    "server returned", "error in the pull function", "stream ends prematurely",
)


def _run_ffprobe(url, timeout, analyzeduration_us, probesize):
    """跑一次 ffprobe，返回 (payload 或 None, 失败说明, 是否网络异常)。

    "解析出结果但过程中有网络错误"和"确实没有视频轨"是两回事，前者不能当判废证据。
    """
    cmd = [
        FFPROBE_BIN,
        "-v", "error",
        "-hide_banner",
        # 直播流没有时长，不限住读取时间会一直等着流结束
        "-rw_timeout", str(int(max(1.0, timeout) * 1_000_000)),
        "-analyzeduration", str(int(analyzeduration_us)),
        "-probesize", str(int(probesize)),
        "-user_agent", UA_BROWSER,
        "-show_entries", "stream=codec_type,codec_name,width,height",
        "-of", "json",
        url,
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout + 3,
        )
    except subprocess.TimeoutExpired:
        return None, "ffprobe 超时", True
    except Exception as exc:  # noqa: BLE001
        return None, "ffprobe 调用失败(%s)" % type(exc).__name__, True

    stderr = (proc.stderr or b"").decode("utf-8", "replace").strip()
    low = stderr.lower()
    net_error = any(hint in low for hint in _NET_ERROR_HINTS)

    payload = _parse_ffprobe_json(proc.stdout)
    if payload is not None:
        return payload, "", net_error

    detail = stderr.splitlines()[-1] if stderr else ""
    return None, "ffprobe 无法解析(%s)" % (detail[:80] or "exit %d" % proc.returncode), True


def ffprobe_check(url, timeout=FFPROBE_TIMEOUT):
    """第五关：用 ffprobe 真解析一遍流，确认里面有能播的视频轨道。

    前四关只能证明"拿得到字节"——会员过期页、欢迎页、纯音频流、被降级到
    144p 的垃圾流都能通过。ffprobe 会真读容器/码流，能分出这几类。

    两段式：先用短窗口快探；快探看不到视频轨时，再用长窗口复探一次确认。
    有些慢源（大 GOP、分片大）短窗口里只解析得到音频轨，直接判死会误杀好源。

    返回 (ok, reason, info)，info 形如 {"codec": "h264", "width": 1920, "height": 1080}。
    """
    if not is_http_url(url):
        return True, "非 http 协议，跳过 ffprobe", {}

    if not ffprobe_available():
        return True, "ffprobe 不可用，跳过第五关", {}

    # 第一段：快探（3 秒窗口，500KB）
    payload, last, net_error = _run_ffprobe(url, timeout, 3_000_000, 500_000)
    if payload is None:
        # 拿不到结果多半是网络抖动，不据此砍源
        if FFPROBE_FAIL_OPEN:
            return True, "%s，按配置放行" % last, {}
        return False, last, {}

    ok, reason, info = _judge_ffprobe_streams(payload)
    if ok or info:
        # 解析到视频轨了（达标或不达标都是确定结论）
        return ok, reason, info
    if net_error and FFPROBE_FAIL_OPEN:
        # 探测过程里就报错了，看到的"只有音频"不可信
        return True, "快探网络异常，未见视频轨但按配置放行", {}

    # 第二段：没看到视频轨，用长窗口复探确认，避免慢源被误杀
    payload, last, net_error = _run_ffprobe(url, max(timeout, 15), 8_000_000, 3_000_000)
    if payload is None:
        if FFPROBE_FAIL_OPEN:
            return True, "快探无视频轨，复探%s，按配置放行" % last, {}
        return False, last, {}

    ok, reason, info = _judge_ffprobe_streams(payload)
    if not ok and not info:
        if net_error and FFPROBE_FAIL_OPEN:
            return True, "复探网络异常，未见视频轨但按配置放行", {}
        reason = "无视频流(纯音频/仅字幕，已复探确认)"
    return ok, reason, info


# ------------------------------------------------------------------ 第六关


def _static_size_signal(url, timeout=LIVE_TIMEOUT):
    """看源站是否暴露"这是一个定长文件"的证据。

    206 + `Content-Range: bytes 0-1023/1845047240`，或 200 + `Content-Length` 且不是
    chunked，都说明服务端手里握着一个"从头到尾就这么多"的完整文件——直播不会是这种形状。
    拿不到就返回 0，交给调用方放行。
    """
    headers = {"User-Agent": UA_BROWSER, "Accept": "*/*", "Range": "bytes=0-1023"}
    try:
        r = get_session().get(url, headers=headers, timeout=(CONNECT_TIMEOUT, timeout),
                              stream=True, allow_redirects=True)
        try:
            if r.status_code >= 400:
                return 0
            cr = (r.headers.get("content-range") or "").strip()
            cl = (r.headers.get("content-length") or "").strip()
            te = (r.headers.get("content-type") or "").lower()
            if cr and "/" in cr:
                total = cr.rsplit("/", 1)[-1].strip()
                if total.isdigit() and int(total) > 0:
                    return int(total)
            if cl.isdigit() and int(cl) > 0 and "text/html" not in te:
                # 200 + 定长：静态文件；分片式直播一般不给长度
                return int(cl)
            return 0
        finally:
            r.close()
    except Exception:  # noqa: BLE001
        return 0


def _run_ffprobe_format(url, timeout):
    """只读容器的 format 段，用来拿时长/体积。返回 (format dict 或 None, 说明, 是否网络异常)。"""
    cmd = [
        FFPROBE_BIN,
        "-v", "error",
        "-hide_banner",
        "-rw_timeout", str(int(max(1.0, timeout) * 1_000_000)),
        "-analyzeduration", "3000000",
        "-probesize", "500000",
        "-user_agent", UA_BROWSER,
        "-show_entries", "format=duration,size,format_name",
        "-of", "json",
        url,
    ]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout + 3)
    except subprocess.TimeoutExpired:
        return None, "ffprobe 超时", True
    except Exception as exc:  # noqa: BLE001
        return None, "ffprobe 调用失败(%s)" % type(exc).__name__, True

    stderr = (proc.stderr or b"").decode("utf-8", "replace").strip()
    net_error = any(hint in stderr.lower() for hint in _NET_ERROR_HINTS)
    payload = _parse_ffprobe_json(proc.stdout)
    if not payload:
        detail = stderr.splitlines()[-1] if stderr else "exit %d" % proc.returncode
        return None, "ffprobe 无法解析(%s)" % detail[:80], True
    fmt = payload.get("format") or {}
    return fmt, "", net_error


def _hls_is_vod(url, timeout=LIVE_TIMEOUT):
    """HLS 列表里出现 #EXT-X-ENDLIST，说明这串播放列表已经"播完了"，是点播不是直播。"""
    ok, data = fetch_bytes(url, timeout=timeout, retries=0)
    if not ok:
        return False
    text = decode_bytes(data[:65536])
    return "#EXT-X-ENDLIST" in text


def live_check(url, is_hls=False, timeout=LIVE_TIMEOUT):
    """第六关：这到底是直播流，还是一个从头发到尾的点播文件？

    前五关只能证明"地址活着、里面有视频轨"。抖音 CDN 上那种 .mp4 静态文件两者全过，
    播放器打开就是一段固定视频循环，不是电视台。这一关看三件事：

      1) 非 HLS 才查（HLS 本身就是分片的，天然适合直播）
      2) ffprobe 读得出明确时长 → 说明容器里写着"总共多长"，直播流没有时长
      3) 源站同时透露静态体积（Content-Length / Content-Range 总量）

    三条同时成立才判点播。任何一条拿不到（网络抖、chunked、超时）一律放行，
    宁可留一条点播，也不误杀真直播。
    """
    if not LIVE_CHECK:
        return True, "第六关已关闭", {}

    if not is_http_url(url):
        return True, "非 http 协议，跳过直播判定", {}

    if is_hls:
        if LIVE_HLS_ENDLIST and _hls_is_vod(url, timeout):
            if LIVE_ALLOW_VOD:
                return True, "点播列表(含 ENDLIST)，按配置保留", {}
            return False, "点播列表(含 ENDLIST)，非直播", {}
        return True, "HLS 直播列表", {}

    fmt, reason, net_error = _run_ffprobe_format(url, timeout)
    if fmt is None:
        return True, "%s，按配置放行" % reason, {}

    duration = fmt.get("duration")
    try:
        secs = float(duration)
    except (TypeError, ValueError):
        secs = 0.0

    if secs <= 0:
        # 没有时长 = 流式传输，正是直播的样子
        return True, "无时长信息，按直播放行", {}

    size = _static_size_signal(url, timeout)
    if LIVE_REQUIRE_SIZE and not size:
        return True, "有时长但无静态体积证据，按直播放行(疑似点播)", {"duration": secs}

    info = {"duration": secs, "size": size}
    label = "%d:%02d:%02d" % (secs // 3600, (secs % 3600) // 60, secs % 60)
    if LIVE_ALLOW_VOD:
        return True, "点播文件(时长 %s)，按配置保留" % label, info
    return False, "点播文件冒充直播(时长 %s)" % label, info


# ------------------------------------------------------------------ 输出


def build_txt(items):
    out = []
    current = None
    for it in items:
        g = it.group or ""
        if g != current:
            if g:
                out.append("")
                out.append("%s,#genre#" % g)
            current = g
        out.append("%s,%s" % (it.name or "未命名", it.url))
    text = "\n".join(out).strip() + "\n"
    return text


def build_m3u(items):
    out = ["#EXTM3U"]
    for it in items:
        attrs = []
        name = it.name or "未命名"
        attrs.append('tvg-name="%s"' % name.replace('"', "'"))
        if it.group:
            attrs.append('group-title="%s"' % it.group.replace('"', "'"))
        logo = it.attrs.get("tvg-logo") if it.attrs else ""
        if logo:
            attrs.append('tvg-logo="%s"' % logo.replace('"', "'"))
        out.append("#EXTINF:-1 %s,%s" % (" ".join(attrs), name))
        out.append(it.url)
    return "\n".join(out) + "\n"


def write_if_changed(path, content):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            if fh.read() == content:
                log("  %s 无变化" % path)
                return False
    except FileNotFoundError:
        pass
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
    log("  已写入 %s（%d 字节）" % (path, len(content.encode("utf-8"))))
    return True


# ------------------------------------------------------------------ 主流程


def swap_ext(url, new_ext):
    """把 URL 路径部分的扩展名换成 new_ext，scheme/域名/查询参数/锚点全部原样保留。

    直接对整串做 os.path.splitext 会在 `xxx/juhe29.txt?token=abc` 这种带参数的源上
    把 query 一起吞掉，推出一个不存在的 `xxx/juhe29.m3u`。
    """
    parts = urlsplit(url)
    root, ext = os.path.splitext(parts.path)
    path = (root if ext else parts.path) + new_ext
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def derive_m3u_url(txt_url):
    return swap_ext(txt_url, ".m3u")


def derive_m3u8_url(txt_url):
    return swap_ext(txt_url, ".m3u8")


def main():
    log("=== 直播源检查开始 ===")

    txt_items = []
    txt_enabled = bool(SRC_TXT.strip()) and SRC_TXT.strip() != "-"
    if txt_enabled:
        log("txt 源: %s" % SRC_TXT)
        ok_txt, data_txt = fetch_bytes(SRC_TXT)
        if ok_txt:
            txt_items = parse_txt(decode_bytes(data_txt))
            log("txt 解析到 %d 条" % len(txt_items))
        else:
            log("!! 无法获取 txt 源: %s" % data_txt)
            if not SRC_M3U.strip():
                log("!! 没有可用的 m3u 源兜底，保留现有文件不改动，退出。")
                return 0
            log("!! 改用 m3u 源继续")
    else:
        log("txt 源已禁用（SRC_TXT 为空或 -），仅使用 m3u 源")

    m3u_items = []
    if SRC_M3U.strip():
        m3u_url = SRC_M3U.strip()
    elif txt_enabled:
        m3u_url = derive_m3u_url(SRC_TXT)
    else:
        log("!! 没有给出任何输入源，保留现有文件不改动，退出。")
        return 0
    log("m3u 源: %s" % m3u_url)
    ok_m3u, data_m3u = fetch_bytes(m3u_url)
    if not ok_m3u and not SRC_M3U.strip():
        # 同名 .m3u 不存在时再试一次 .m3u8（很多聚合站用的是这个后缀）
        alt_url = derive_m3u8_url(SRC_TXT)
        log("同名 .m3u 不可用（%s），改试 %s" % (data_m3u, alt_url))
        ok_alt, data_alt = fetch_bytes(alt_url)
        if ok_alt:
            m3u_url, ok_m3u, data_m3u = alt_url, True, data_alt
    if ok_m3u:
        m3u_items = parse_m3u(decode_bytes(data_m3u))
        log("m3u 解析到 %d 条" % len(m3u_items))
    else:
        log("!! m3u 源不可用（%s），仅按 txt 生成" % data_m3u)

    # txt 为主源（名称/分组以它为准），m3u 只用来补 logo 等元信息
    items = merge_items(txt_items, m3u_items)
    total = len(items)
    if MERGE_DROPPED_NAMES:
        log("同址归并：%d 个额外频道名被合并（同一路流不重复挂多个台）" % MERGE_DROPPED_NAMES)
    crossed = fix_crossed_names(items)
    MERGE_STATS["dropped_names"] = MERGE_DROPPED_NAMES
    MERGE_STATS["crossed"] = len(crossed)
    for rec in MERGE_STATS["multi_name"][:50]:
        log("  - 同址多台名（同台异名）：保留 %s，合并 %s" % (rec["kept"], "、".join(rec["dropped"])))
    for rec in MERGE_STATS["conflicts"][:50]:
        log("  - 同址多台名（不同台，无法判定）：丢弃 %s | %s"
            % ("、".join(rec["names"]), rec["url"]))
    if crossed:
        log("串台纠正 %d 条（按地址实际语言改频道名）：" % len(crossed))
        for old, new, url in crossed[:10]:
            log("  - %s -> %s | %s" % (old, new, url))
        if len(crossed) > 10:
            log("  ... 其余 %d 条省略" % (len(crossed) - 10))
    log("合并去重后 %d 条，开始并发探测（并发 %d，超时 %ds，深检=%s）"
        % (total, WORKERS, TIMEOUT, "开" if DEEP else "关"))

    if total == 0:
        log("!! 没有任何条目，保留现有文件不改动。")
        return 0

    results = {}
    texts = {}
    done = 0
    started = time.time()
    hls_pending = []

    log("--- 第一阶段：主地址快筛（并发 %d）---" % WORKERS)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {
            pool.submit(quick_probe, it.url, TIMEOUT, RETRIES): it for it in items
        }
        for fut in as_completed(futures):
            it = futures[fut]
            try:
                state, reason, text = fut.result()
            except Exception as exc:  # noqa: BLE001
                state, reason, text = "dead", type(exc).__name__, ""
            if state == "hls":
                hls_pending.append(it)
                texts[it.url] = text
                results[it.url] = (True, "待深检")
            elif state == "skip":
                results[it.url] = (True, reason)
            else:
                results[it.url] = (state == "ok", reason)
            done += 1
            if done % 25 == 0 or done == total:
                log("  进度 %d/%d（通过 %d，其中待深检 %d）" % (
                    done, total,
                    sum(1 for v in results.values() if v[0]), len(hls_pending)))
    log("第一阶段完成：%d 条通过，%d 条待深检，累计 %.1fs" % (
        sum(1 for v in results.values() if v[0]), len(hls_pending), time.time() - started))

    # 同一路流可能有 http/https、带不带尾斜杠几种写法，主地址不通时换着试一次，
    # 免得因为一个写法挂了就把整台丢掉。
    rescue = [it for it in items if not results.get(it.url, (False, ""))[0] and it.alts]
    if rescue:
        rescued = 0
        for it in rescue:
            for alt in list(it.alts):
                state, reason, text = quick_probe(alt, TIMEOUT, RETRIES)
                if state == "dead":
                    continue
                old = it.url
                results.pop(old, None)
                it.url = alt
                it.alts = [u for u in it.alts if u != alt]
                if state == "hls":
                    texts[alt] = text
                    hls_pending.append(it)
                results[alt] = (True, "待深检" if state == "hls" else reason)
                rescued += 1
                log("  - 主地址失效，换用备用写法：%s | %s -> %s" % (it.name, old, alt))
                break
        if rescued:
            log("备用地址救援：%d 条换了写法后可用" % rescued)

    if hls_pending:
        log("--- 第二阶段：HLS 下钻子列表/分片（并发 %d）---" % DEEP_WORKERS)
        deep_done = 0
        with ThreadPoolExecutor(max_workers=DEEP_WORKERS) as pool:
            futures = {
                pool.submit(deep_check, it.url, texts.get(it.url, ""), TIMEOUT): it
                for it in hls_pending
            }
            for fut in as_completed(futures):
                it = futures[fut]
                try:
                    ok, reason = fut.result()
                except Exception as exc:  # noqa: BLE001
                    ok, reason = False, type(exc).__name__
                results[it.url] = (ok, reason)
                deep_done += 1
                if deep_done % 25 == 0 or deep_done == len(hls_pending):
                    log("  深检 %d/%d（有效 %d）" % (
                        deep_done, len(hls_pending),
                        sum(1 for i2 in hls_pending
                            if results.get(i2.url, (False, ""))[0])))
        log("第二阶段完成，累计 %.1fs" % (time.time() - started))

    # --- 第三阶段（第五关）：ffprobe 验流 ---
    # 前四关只证明"拿得到字节"。会员过期页、欢迎页、纯音频流、144p 垃圾流都能过，
    # 用 ffprobe 真读一遍码流才能分出这几类。
    ffprobe_stats = {
        "enabled": False,
        "checked": 0,
        "passed": 0,
        "dropped": 0,
        "skipped": 0,
        "protected": False,
        "resolutions": {},
    }
    if FFPROBE_ENABLED and ffprobe_available():
        ffprobe_stats["enabled"] = True
        passed_http = [it for it in items if results.get(it.url, (False, ""))[0]]
        targets = [it for it in passed_http if is_http_url(it.url)]
        ffprobe_stats["skipped"] = len(passed_http) - len(targets)

        if targets:
            log("--- 第三阶段：ffprobe 验流（并发 %d，超时 %ds，最小宽度 %s）---"
                % (FFPROBE_WORKERS, FFPROBE_TIMEOUT,
                   FFPROBE_MIN_WIDTH or "不限"))
            judged = {}
            done = 0
            with ThreadPoolExecutor(max_workers=FFPROBE_WORKERS) as pool:
                futures = {pool.submit(ffprobe_check, it.url): it for it in targets}
                for fut in as_completed(futures):
                    it = futures[fut]
                    try:
                        ok, reason, info = fut.result()
                    except Exception as exc:  # noqa: BLE001
                        ok, reason, info = False, type(exc).__name__, {}
                    judged[it.url] = (ok, reason, info)
                    done += 1
                    if done % 25 == 0 or done == len(targets):
                        log("  验流 %d/%d（通过 %d）" % (
                            done, len(targets),
                            sum(1 for v in judged.values() if v[0])))

            failed = [u for u, v in judged.items() if not v[0]]
            ffprobe_stats["checked"] = len(judged)
            ffprobe_stats["passed"] = len(judged) - len(failed)

            # 安全阀：整批大面积判废，多半是 ffprobe 环境/网络问题，不是源真的烂了。
            # 这种情况下不砍列表，保留前四关结果，免得把整份列表清空。
            if len(failed) > max(10, int(len(judged) * 0.3)):
                ffprobe_stats["protected"] = True
                log("!! 第五关判废 %d/%d（超过 30%%），判定为 ffprobe 环境异常，"
                    "本关结果不生效，列表按前四关结论保留" % (len(failed), len(judged)))
            else:
                ffprobe_stats["dropped"] = len(failed)
                for url, (ok, reason, info) in judged.items():
                    if not ok:
                        results[url] = (False, reason)
                    elif info.get("width"):
                        key = "%dx%d" % (info["width"], info["height"])
                        ffprobe_stats["resolutions"][key] = (
                            ffprobe_stats["resolutions"].get(key, 0) + 1)

            if failed and not ffprobe_stats["protected"]:
                sample = [(it.name, judged[it.url][1]) for it in targets
                          if judged.get(it.url, (True,))[0] is False][:8]
                for name, reason in sample:
                    log("  - 第五关剔除: %s | %s" % (name, reason))
            log("第三阶段完成，累计 %.1fs" % (time.time() - started))

    # --- 第四阶段（第六关）：直播流判定 ---
    # 抖⾳ CDN 上那种 .mp4 静态文件，前五关全会放行（地址活、有视频轨、有分辨率），
    # 但播放器打开是一段固定视频循环，不是电视台。这一关把"有时长 + 有静态体积"的剔掉。
    live_stats = {
        "enabled": False,
        "checked": 0,
        "passed": 0,
        "dropped": 0,
        "skipped": 0,
        "suspicious": 0,
        "protected": False,
    }
    if LIVE_CHECK and not ffprobe_available():
        log("!! 没有 ffprobe，第六关（直播流判定）自动跳过")
    if LIVE_CHECK and ffprobe_available():
        live_stats["enabled"] = True
        hls_urls = {it.url for it in hls_pending}
        alive_now = [it for it in items if results.get(it.url, (False, ""))[0]]
        targets = []
        for it in alive_now:
            is_hls = it.url in hls_urls or looks_hls(it.url, "", texts.get(it.url, ""))
            if is_hls and not LIVE_HLS_ENDLIST:
                live_stats["skipped"] += 1
                continue
            targets.append((it, is_hls))

        if targets:
            log("--- 第四阶段：直播流判定（并发 %d，查点播文件冒充直播）---" % LIVE_WORKERS)
            judged = {}
            done = 0
            with ThreadPoolExecutor(max_workers=LIVE_WORKERS) as pool:
                futures = {pool.submit(live_check, it.url, is_hls): it
                           for it, is_hls in targets}
                for fut in as_completed(futures):
                    it = futures[fut]
                    try:
                        ok, reason, info = fut.result()
                    except Exception as exc:  # noqa: BLE001
                        ok, reason, info = True, type(exc).__name__, {}
                    judged[it.url] = (ok, reason, info)
                    done += 1
                    if done % 25 == 0 or done == len(targets):
                        log("  判定 %d/%d（通过 %d）" % (
                            done, len(targets),
                            sum(1 for v in judged.values() if v[0])))

            failed = [u for u, v in judged.items() if not v[0]]
            live_stats["checked"] = len(judged)
            live_stats["passed"] = len(judged) - len(failed)
            live_stats["suspicious"] = sum(
                1 for v in judged.values() if v[0] and v[2].get("duration"))

            if len(judged) >= 20 and len(failed) > int(len(judged) * 0.6):
                live_stats["protected"] = True
                log("!! 第六关判废 %d/%d（超过 60%%），判定为探测环境异常，"
                    "本关结果不生效，列表按前五关结论保留" % (len(failed), len(judged)))
            else:
                live_stats["dropped"] = len(failed)
                for url in failed:
                    results[url] = (False, judged[url][1])

            if failed and not live_stats["protected"]:
                for it, _ in targets:
                    if judged.get(it.url, (True,))[0] is False:
                        log("  - 第六关剔除: %s | %s | %s"
                            % (it.name, judged[it.url][1], it.url))
            log("第四阶段完成，累计 %.1fs" % (time.time() - started))

    alive = [it for it in items if results.get(it.url, (False, ""))[0]]
    dead = [it for it in items if not results.get(it.url, (False, ""))[0]]
    elapsed = time.time() - started
    log("=== 探测完成：有效 %d / 共 %d，耗时 %.1fs ===" % (len(alive), total, elapsed))

    ratio = len(alive) / float(total) if total else 0.0
    protected = total >= MIN_ITEMS and MIN_RATIO > 0 and ratio < MIN_RATIO
    if len(alive) == 0 or protected:
        log("!! 有效率 %.1f%% 低于保护阈值 %.1f%%（或全部失效），判定为源站/网络异常。"
            % (ratio * 100, MIN_RATIO * 100))
        log("!! 本次不覆盖已有文件（这是正常保护，不是故障）。确认是源本身大量失效的话，"
            "把 MIN_RATIO 环境变量设为 0 再跑一次。")
        write_report(total, alive, dead, results, ratio, protected=True,
                     ffprobe_stats=ffprobe_stats, live_stats=live_stats)
        log("退出码 %d（PROTECT_EXIT_CODE，默认 0 避免 CI 误报失败）" % PROTECT_EXIT_CODE)
        return PROTECT_EXIT_CODE

    log("删除失效 %d 条，保留有效 %d 条" % (len(dead), len(alive)))
    for it, (_, reason) in sorted(
        ((it, results[it.url]) for it in dead), key=lambda x: x[0].name
    )[:30]:
        log("  - 删除: %s | %s | %s" % (it.name, it.url, reason))
    if len(dead) > 30:
        log("  ... 其余 %d 条省略" % (len(dead) - 30))

    changed_txt = write_if_changed(OUT_TXT, build_txt(alive))
    changed_m3u = write_if_changed(OUT_M3U, build_m3u(alive))
    write_report(total, alive, dead, results, ratio, protected=False,
                 ffprobe_stats=ffprobe_stats, live_stats=live_stats)

    log("完成：%s%s" % (
        "已更新" if (changed_txt or changed_m3u) else "内容无变化",
        "" if (changed_txt or changed_m3u) else "（全量条目与上次一致）",
    ))
    return 0


def write_report(total, alive, dead, results, ratio, protected,
                 ffprobe_stats=None, live_stats=None):
    summary = "有效 %d / 共 %d（%.1f%%）" % (len(alive), total, ratio * 100)
    if protected:
        summary += " —— 低于保护阈值，本次未覆盖文件"
    probe_line = ""
    stats = ffprobe_stats or {}
    if stats.get("enabled"):
        if stats.get("protected"):
            probe_line = "ffprobe 验流：判废 %d/%d 超过 30%%，判定为环境异常，本关未生效" % (
                stats["checked"] - stats["passed"], stats["checked"])
        else:
            probe_line = "ffprobe 验流：检查 %d 条，判废 %d 条" % (
                stats.get("checked", 0), stats.get("dropped", 0))
    live_line = ""
    live = live_stats or {}
    if live.get("enabled"):
        if live.get("protected"):
            live_line = "直播流判定：判废 %d/%d 超过 60%%，判定为环境异常，本关未生效" % (
                live.get("checked", 0) - live.get("passed", 0), live.get("checked", 0))
        else:
            live_line = "直播流判定：检查 %d 条，剔除点播文件 %d 条" % (
                live.get("checked", 0), live.get("dropped", 0))
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        try:
            with open(step_summary, "a", encoding="utf-8") as fh:
                fh.write("### 直播源检查结果\n\n")
                fh.write("- %s\n" % summary)
                if probe_line:
                    fh.write("- %s\n" % probe_line)
                if live_line:
                    fh.write("- %s\n" % live_line)
                fh.write("- 删除失效：%d 条\n\n" % len(dead))
                if dead:
                    fh.write("| 频道 | 地址 | 原因 |\n|---|---|---|\n")
                    for it in dead[:40]:
                        fh.write("| %s | `%s` | %s |\n" %
                                 (it.name, it.url, results[it.url][1]))
                    if len(dead) > 40:
                        fh.write("\n（其余 %d 条省略）\n" % (len(dead) - 40))
        except Exception:  # noqa: BLE001
            pass
    if REPORT:
        try:
            payload = {
                "total": total,
                "alive": len(alive),
                "dead": len(dead),
                "ratio": round(ratio, 4),
                "protected": protected,
                "ffprobe": stats or None,
                "live": live or None,
                "merge": MERGE_STATS,
                "items": [
                    {
                        "name": it.name,
                        "url": it.url,
                        "group": it.group,
                        "ok": results[it.url][0],
                        "reason": results[it.url][1],
                    }
                    for it in alive + dead
                ],
            }
            with open(REPORT, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            log("报告已写入 %s" % REPORT)
        except Exception as exc:  # noqa: BLE001
            log("报告写入失败: %s" % exc)


if __name__ == "__main__":
    sys.exit(main())
