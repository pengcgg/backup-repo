#!/usr/bin/env python3
"""往仓库根目录 zb.txt 追加一条直播源：`名称,视频源链接`

用法：
    python3 scripts/add_zb_source.py --name "某聚合源" --url "https://example.com/list.txt"
    NAME="某聚合源" URL="https://example.com/list.txt" python3 scripts/add_zb_source.py

路径默认是仓库根目录的 zb.txt（相对本脚本位置推导，不受当前目录影响）。

规则：
- 一行一个源，格式 `名称,地址`（半角逗号分隔，名称里的逗号会被清掉）
- 地址相同 → 同一条（忽略末尾斜杠）；名字不一样就更新名字，不重复追加
- 名字相同、地址不同 → 视为两个源，各自一行
- 注释行（# 开头）和空行保留原样，不会被改写
- 只做追加/更新，不删除已有条目；要删直接在 zb.txt 里删
"""
import argparse
import os
import re
import sys
from urllib.parse import urlparse

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_FILE = os.path.join(REPO_ROOT, "zb.txt")

HEADER = """# 直播源清单（采集流水线的唯一入口）
# 每行一个源，格式：名称,视频源链接
# 名称只用来在日志/报告里区分源；如果填的是单条流地址（m3u8/flv/ts/mp4），名称会直接当频道名。
# 增源：Actions → 添加直播源（写入 zb.txt）→ Run workflow，填名称和地址，会自动追加到这里。
# 也可以直接编辑本文件；空行和 # 开头的行会被忽略，同一地址只认第一条。
"""


def clean_name(raw: str) -> str:
    name = re.sub(r"[\r\n\t]+", " ", str(raw or ""))
    name = name.replace(",", " ").replace("，", " ")
    name = re.sub(r"\s+", " ", name).strip()
    return name


def clean_url(raw: str) -> str:
    url = str(raw or "").strip().strip("\"'")
    url = url.rstrip("，,")
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    if "," in url or " " in url:
        return ""
    return url


def _url_key(url: str) -> str:
    return url.rstrip("/")


def add_source(path: str, name: str, url: str):
    """追加一条源，返回 (状态, 行号, 有效条目数)。

    状态：added / updated / unchanged
    """
    name = clean_name(name)
    url = clean_url(url)
    if not name:
        raise ValueError("名称不能为空")
    if not url:
        raise ValueError("视频源链接必须是 http/https 地址，且不能带逗号或空格")

    if os.path.exists(path):
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
        if not any(line.strip().startswith("#") for line in lines):
            lines = HEADER.splitlines() + lines
    else:
        lines = HEADER.splitlines()

    key = _url_key(url)
    status = "added"
    target = -1
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "," in stripped or "，" in stripped:
            old_name, old_url = re.split(r"[,，]", stripped, 1)
        else:
            old_name, old_url = "", stripped
        if _url_key(old_url.strip()) == key:
            target = idx
            if clean_name(old_name) == name:
                status = "unchanged"
            else:
                lines[idx] = "%s,%s" % (name, url)
                status = "updated"
            break

    if target < 0:
        lines.append("%s,%s" % (name, url))

    while lines and not lines[-1].strip():
        lines.pop()
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")

    total = 0
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and ("://" in stripped):
            total += 1
    return status, target + 1 if target >= 0 else len(lines), total


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="往 zb.txt 追加一条直播源")
    parser.add_argument("--name", default=os.getenv("NAME", ""), help="源名称")
    parser.add_argument("--url", default=os.getenv("URL", ""), help="视频源链接")
    parser.add_argument("--file", default=os.getenv("ZB_FILE") or DEFAULT_FILE, help="zb.txt 路径")
    args = parser.parse_args(argv)

    try:
        status, line_no, total = add_source(args.file, args.name, args.url)
    except ValueError as exc:
        print("ERROR: %s" % exc)
        return 2

    label = {"added": "已追加", "updated": "已更新名称", "unchanged": "已存在，未改动"}[status]
    print("%s：%s,%s" % (label, clean_name(args.name), clean_url(args.url)))
    print("文件：%s（第 %d 行），当前共 %d 个源" % (args.file, line_no, total))
    return 0


if __name__ == "__main__":
    sys.exit(main())
