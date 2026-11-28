"""第五关（ffprobe 验流）自测。

跑法：python3 tests/test_ffprobe.py

只验证判定逻辑本身：能播的流要识别出视频轨和分辨率；
连不上/超时的要放行（不误杀）；非 http 协议直接跳过。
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

CASES = [
    # (地址, 期望通过, 期望有视频轨, 说明)
    (
        "https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_4x3/bipbop_4x3_variant.m3u8",
        True, True, "真实 HLS(master 多码率)",
    ),
    (
        "https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8",
        True, True, "真实 HLS(media 列表)",
    ),
    ("http://127.0.0.1:9/live.m3u8", True, False, "连不上：放行，不误杀"),
    ("rtmp://example.com/live/stream", True, False, "非 http 协议：跳过"),
]


def main():
    if not cs.ffprobe_available():
        print("SKIP: 环境里没有 ffprobe，装 ffmpeg 后再跑")
        return 0

    fails = 0
    for url, expect_ok, expect_info, label in CASES:
        ok, reason, info = cs.ffprobe_check(url)
        has_info = bool(info)
        passed = (ok == expect_ok) and (has_info == expect_info)
        if not passed:
            fails += 1
        print("[%s] %-22s ok=%-5s 有视频轨=%-5s 原因=%s"
              % ("PASS" if passed else "FAIL", label, ok, has_info, reason))

    print("\nRESULT:", "ALL PASS" if fails == 0 else "%d FAILED" % fails)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
