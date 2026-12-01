#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""拉上游合集 -> 跑四步验证 -> 重建 curated.json。

每天由 .github/workflows/sync.yml 调用；也可本地跑：
    python3 scripts/sync.py            # 全量
    python3 scripts/sync.py --limit 50 # 抽样
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MANIFEST = os.path.join(ROOT, "upstream", "sources.json")
UA = ("Mozilla/5.0 (Linux; Android 11; MI 9) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/120.0.0.0 Mobile Safari/537.36")


def fetch(url: str, tries: int = 3) -> bytes:
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"下载失败 {url}: {last}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--concurrency", type=int, default=32)
    ap.add_argument("--skip-download", action="store_true")
    ap.add_argument("--fresh", action="store_true", help="忽略 data/report.jsonl 断点，全部重新验证")
    a = ap.parse_args()

    man = json.load(open(MANIFEST, encoding="utf-8"))
    report = []
    for c in man["collections"]:
        dest = os.path.join(ROOT, "upstream", c["file"])
        if not a.skip_download:
            try:
                raw = fetch(c["url"])
                data = json.loads(raw.decode("utf-8-sig"))
                if not isinstance(data, list) or not data:
                    raise ValueError("不是 JSON 数组")
                with open(dest, "wb") as fp:
                    fp.write(raw)
                print(f"✓ {c['file']}: {len(data)} 条 / {len(raw)//1024} KB")
            except Exception as e:  # noqa: BLE001
                print(f"! {c['file']} 拉取失败，沿用仓内旧文件：{e}")
        if os.path.exists(dest):
            raw = open(dest, "rb").read()
            try:
                n = len(json.loads(raw.decode("utf-8-sig")))
            except Exception:
                n = 0
            report.append({**c, "count": n, "bytes": len(raw),
                           "sha256": hashlib.sha256(raw).hexdigest(),
                           "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})

    man["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    man["collections"] = [{**c, "count": r.get("count"), "bytes": r.get("bytes"),
                           "sha256": r.get("sha256"), "fetchedAt": r.get("fetchedAt")}
                          for c, r in zip(man["collections"], report)]
    with open(MANIFEST, "w", encoding="utf-8") as fp:
        json.dump(man, fp, ensure_ascii=False, indent=2)

    cmd = [sys.executable, os.path.join(ROOT, "scripts", "verify.py"),
           "--upstream", os.path.join(ROOT, "upstream"), "--out", ROOT,
           "--concurrency", str(a.concurrency)]
    if a.limit:
        cmd += ["--limit", str(a.limit)]
    if a.fresh:
        cmd += ["--fresh"]
    print("=" * 60)
    print(" ".join(cmd))
    r = subprocess.run(cmd)
    sys.exit(r.returncode)


if __name__ == "__main__":
    main()
