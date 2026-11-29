"""zb.txt 源清单自测（离线可跑）。

跑法：python3 tests/test_zb_sources.py

覆盖：
- 解析 `名称,地址`、半角/全角逗号、只有地址的老格式、注释、重复地址、非法地址
- scripts/add_zb_source.py 的追加/更新/去重行为
"""
import importlib.util
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REPO = os.path.dirname(ROOT)


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


iptv = load_module("iptv_main", os.path.join(ROOT, "iptv.py"))
addzb = load_module("add_zb_source", os.path.join(REPO, "scripts", "add_zb_source.py"))

fails = 0


def check(label, cond, detail=""):
    global fails
    if not cond:
        fails += 1
    print("[%s] %s%s" % ("PASS" if cond else "FAIL", label, (" " + detail) if detail else ""))


def test_parse():
    text = """
# 注释行
某聚合源,https://example.com/a.txt
另一个源，https://example.com/b.m3u
https://example.com/c.m3u
https://example.com/a.txt/
不是地址的源,ftp://example.com/x.txt

重复名称但不同地址,https://example.com/d.txt
"""
    items = iptv.parse_zb_lines(text)
    urls = [i["url"] for i in items]
    check("解析：条目数为 4（注释/空行/非 http 地址/重复地址都被跳过）", len(items) == 4, str(urls))
    check("解析：半角逗号", items[0] == {"name": "某聚合源", "url": "https://example.com/a.txt"}, str(items[0]))
    check("解析：全角逗号", items[1]["name"] == "另一个源" and items[1]["url"] == "https://example.com/b.m3u", str(items[1]))
    check("解析：只有地址时名称取域名", items[2] == {"name": "example.com", "url": "https://example.com/c.m3u"}, str(items[2]))
    check("解析：末尾斜杠视为同一地址，不重复", urls.count("https://example.com/a.txt") == 1, str(urls))
    check("解析：名字里有逗号不会切错 URL", all(i["url"].startswith("http") for i in items), str(urls))


def test_add_source():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "zb.txt")

        status, line_no, total = addzb.add_source(path, "源A", "https://example.com/a.txt")
        check("追加：新文件写入成功", status == "added" and total == 1, "%s/%s/%s" % (status, line_no, total))

        status, _, total = addzb.add_source(path, "源A", "https://example.com/a.txt/")
        check("追加：同名同址不重复（忽略末尾斜杠）", status == "unchanged" and total == 1, "%s/%s" % (status, total))

        status, _, total = addzb.add_source(path, "源A改名", "https://example.com/a.txt")
        check("追加：同址换名称则更新", status == "updated" and total == 1, "%s/%s" % (status, total))

        status, _, total = addzb.add_source(path, "源B", "https://example.com/b.txt")
        check("追加：新地址追加一行", status == "added" and total == 2, "%s/%s" % (status, total))

        with open(path, encoding="utf-8") as fh:
            body = fh.read()
        check("追加：格式为 名称,地址", "源A改名,https://example.com/a.txt" in body, body.replace("\n", " | "))
        check("追加：注释头保留", body.lstrip().startswith("#"), body[:20])

        for bad in (("", "https://example.com/x.txt"), ("名字", "ftp://example.com/x.txt"), ("名字", "不是地址")):
            try:
                addzb.add_source(path, bad[0], bad[1])
                check("追加：非法输入被拒 %s" % (bad,), False)
            except ValueError:
                check("追加：非法输入被拒 %s" % (bad[0] or "空名称",), True)


def test_repo_zb_file():
    path = os.path.join(REPO, "zb.txt")
    items = iptv.load_zb_sources(path)
    check("仓库 zb.txt：解析出源", len(items) >= 1, "%d 个" % len(items))
    check("仓库 zb.txt：每条都有名称和地址",
          all(i["name"] and i["url"].startswith("http") for i in items), "")


def test_single_stream_detect():
    rtp_list = """#EXTM3U
#EXTINF:-1 group-title="央视",CCTV-1 综合
rtp://239.3.1.129:8008
#EXTINF:-1 group-title="央视",CCTV-2 财经
rtp://239.3.1.60:8084
"""
    check("单条流判定：rtp 组播列表算列表，不算单条流",
          iptv._looks_like_single_stream(rtp_list, "https://x/IPTV.m3u") is False)

    media = """#EXTM3U
#EXT-X-TARGETDURATION:6
#EXTINF:6.0,
http://a/1.ts
#EXTINF:6.0,
http://a/2.ts
"""
    check("单条流判定：媒体列表（EXTINF 只有时长）算单条流",
          iptv._looks_like_single_stream(media, "http://a/live.m3u8") is True)

    check("单条流判定：网页错误页不算流",
          iptv._looks_like_single_stream("<!DOCTYPE html><html>404</html>", "http://a/live.m3u8") is False)
    check("单条流判定：flv 直接地址算单条流",
          iptv._looks_like_single_stream("", "http://a/x.flv") is True)
    check("单条流判定：txt 频道列表不算单条流",
          iptv._looks_like_single_stream("央视,http://a/1.m3u8", "http://a/list.txt") is False)


def main():
    test_parse()
    test_add_source()
    test_single_stream_detect()
    test_repo_zb_file()
    print("")
    print("ALL PASS" if fails == 0 else "%d FAILURES" % fails)
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
