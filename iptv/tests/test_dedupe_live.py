"""同址归并 / 串台纠正 / 第六关直播流判定 自测。

跑法：python3 tests/test_dedupe_live.py

前两组是纯逻辑（离线可跑）；直播判定那组要联网，连不上时会放行，
用例里对"网络异常放行"的期望也写清楚了。
"""
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

spec = importlib.util.spec_from_file_location(
    "check_streams", os.path.join(os.path.dirname(ROOT), "scripts", "check_streams.py")
)
cs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cs)

fails = 0


def check(label, cond, detail=""):
    global fails
    if not cond:
        fails += 1
    print("[%s] %s%s" % ("PASS" if cond else "FAIL", label, (" " + detail) if detail else ""))


def test_normalize():
    same = [
        "http://a.com/x.m3u8",
        "https://a.com/x.m3u8",
        "http://a.com/x.m3u8/",
        "http://a.com/x.m3u8?",
        "http://A.COM/x.m3u8#frag",
    ]
    keys = {cs.normalize_stream_key(u) for u in same}
    check("归一化：协议/尾斜杠/空参数/锚点视为同一地址", len(keys) == 1, str(keys))
    check("归一化：不同参数不合并",
          cs.normalize_stream_key("http://a.com/x.m3u8?a=1")
          != cs.normalize_stream_key("http://a.com/x.m3u8?a=2"))


def test_merge():
    txt = """央视频道,#genre#
CGTN法语,http://espanol-liveali.cgtn.com/hls/abc.m3u8
CGTN西语,http://espanol-liveali.cgtn.com/hls/abc.m3u8
东方卫视4K,https://bp.bestv.cn/148/3/video.m3u8
东方卫视4K,http://bp.bestv.cn/148/3/video.m3u8
"""
    items = cs.parse_txt(txt)
    merged = cs.merge_items(items)
    check("归并：4 条进 2 条（同址只留一条）", len(merged) == 2, "实际 %d" % len(merged))
    names = [it.name for it in merged]
    check("归并：西语地址留下 CGTN西语，不挂法语名", "CGTN西语" in names and "CGTN法语" not in names,
          str(names))
    df = [it for it in merged if it.name == "东方卫视4K"]
    check("归并：http/https 变体合成一条，另一种写法存为备用",
          len(df) == 1 and df[0].url.startswith("https://") and len(df[0].alts) == 1)


def test_merge_conflict():
    check("同台判断：浙江经济 / 浙江经济生活 算同一家台",
          cs.same_station("浙江经济", "浙江经济生活"))
    check("同台判断：沐川综合 / 营山电视台 不是同一家台",
          not cs.same_station("沐川综合", "营山电视台"))
    check("同台判断：1993年春晚 / 春晚1993 是同一条目的两种写法",
          cs.same_station("1993年春晚", "春晚1993"))
    check("同台判断：浙江经济 / 浙江经济生活 / 浙江经视 算同一家台",
          cs.same_station_group(["浙江经济", "浙江经济生活", "浙江经视"]))
    check("同台判断：浙江新闻 / 浙江民生 是不同台", not cs.same_station_group(["浙江新闻", "浙江民生"]))
    check("同台判断：2018年春晚 / 2019年春晚 不是同一条目",
          not cs.same_station_group(["2018年春晚", "2019年春晚"]))

    txt = (
        "地方台,#genre#\n"
        "沐川综合,http://file.ysxtv.cn/channel4/playlist.m3u8\n"
        "营山电视台,http://file.ysxtv.cn/channel4/playlist.m3u8\n"
        "浙江经济,http://ali.cztv.com/channel003/1080p.m3u8\n"
        "浙江经济生活,http://ali.cztv.com/channel003/1080p.m3u8\n"
    )
    merged = cs.merge_items(cs.parse_txt(txt))
    names = [it.name for it in merged]
    check("归并：不同台共用地址的整条丢弃", names == ["浙江经济生活"], str(names))
    check("归并：丢弃记录进报告", len(cs.MERGE_STATS["conflicts"]) == 1,
          str(cs.MERGE_STATS["conflicts"]))

    # NAME_CONFLICT_KEEP=1 时改成保留一个名字（不丢频道，可能串台）
    keep_txt = "地方台,#genre#\n东方卫视,http://a.com/x.m3u8\n新纪实,http://a.com/x.m3u8\n"
    cs.NAME_CONFLICT_KEEP = True
    try:
        kept = cs.merge_items(cs.parse_txt(keep_txt))
    finally:
        cs.NAME_CONFLICT_KEEP = False
    check("归并：保留模式下冲突条目仍发布（名字二选一）",
          len(kept) == 1 and kept[0].name == "东方卫视", str([i.name for i in kept]))


def test_crossed():
    items = cs.merge_items(cs.parse_txt("央视频道,#genre#\nCGTN法语,http://espanol-liveali.cgtn.com/hls/a.m3u8\n"))
    items[0].attrs["tvg-logo"] = "https://live.fanmingming.cn/tv/CGTN法语.png"
    changes = cs.fix_crossed_names(items)
    check("串台：唯一名字挂错语言时按地址改名", len(changes) == 1 and items[0].name == "CGTN西语",
          str(changes))
    check("串台：台标同步纠正", items[0].attrs.get("tvg-logo") == "https://live.fanmingming.cn/tv/CGTN西语.png",
          items[0].attrs.get("tvg-logo", ""))

    ok_items = cs.merge_items(cs.parse_txt("央视频道,#genre#\nCGTN阿语,http://arabic-live.cgtn.com/hls/a.m3u8\n"))
    check("串台：语言对得上时不动", not cs.fix_crossed_names(ok_items))

    plain = cs.merge_items(cs.parse_txt("央视频道,#genre#\n浙江经济生活,http://x.com/a.m3u8\n"))
    check("串台：名字里没语言词时不乱改", not cs.fix_crossed_names(plain) and plain[0].name == "浙江经济生活")


def test_logo():
    txt = (
        "央视频道,#genre#\n"
        "#EXTINF:-1 tvg-name=\"CGTN法语\" tvg-logo=\"https://x/tv/CGTN法语.png\",CGTN法语\n"
        "http://espanol-liveali.cgtn.com/hls/a.m3u8\n"
        "#EXTINF:-1 tvg-name=\"CGTN西语\" tvg-logo=\"https://x/tv/CGTN西语.png\",CGTN西语\n"
        "http://espanol-liveali.cgtn.com/hls/a.m3u8\n"
    )
    items = cs.merge_items(cs.parse_m3u(txt))
    check("台标：选中的名字配自己的台标，不挂错台", items[0].name == "CGTN西语"
          and items[0].attrs.get("tvg-logo") == "https://x/tv/CGTN西语.png",
          "%s | %s" % (items[0].name, items[0].attrs.get("tvg-logo")))
    check("台标：对不上又无从判断时留空", cs.choose_logo("某某台", [("另一台", "https://x/a.png"),
                                                              ("第三台", "https://x/b.png")]) == "")


def test_live():
    # 抖音 CDN 上的静态 mp4：有时长 + 有静态体积 -> 判点播
    mp4 = ("https://txmov2.a.kwimgs.com/upic/2023/01/26/09/"
           "BMjAyMzAxMjYwOTE3NDVfNzM5MzQzNzIyXzk0NjI1OTUwNTA3XzBfMw==_b_B81ddda927d33445d544befd008e60109.mp4")
    ok, reason, info = cs.live_check(mp4)
    if info.get("duration"):
        check("直播判定：静态 mp4 判为点播", ok is False, reason)
    else:
        print("[SKIP] 直播判定：拿不到这条 mp4 的信息（%s）" % reason)

    # 虎牙转发出来的 flv 直播流：没有时长 -> 直播
    ok2, reason2, _ = cs.live_check("http://cfss.cc/cdn/huya/30080236.flv")
    check("直播判定：flv 直播流不被误杀", ok2 is True, reason2)

    # 连不上：放行，不误杀
    ok3, reason3, _ = cs.live_check("http://127.0.0.1:9/live.mp4")
    check("直播判定：探测失败放行", ok3 is True, reason3)

    # 非 http 协议：跳过
    ok4, reason4, _ = cs.live_check("rtmp://example.com/live/x")
    check("直播判定：非 http 协议跳过", ok4 is True, reason4)


def main():
    print("=== 归一化/归并 ===")
    test_normalize()
    test_merge()
    test_merge_conflict()
    print("\n=== 串台纠正 ===")
    test_crossed()
    print("\n=== 台标 ===")
    test_logo()
    print("\n=== 第六关 直播流判定 ===")
    test_live()
    print("\nRESULT:", "ALL PASS" if fails == 0 else "%d FAILED" % fails)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
