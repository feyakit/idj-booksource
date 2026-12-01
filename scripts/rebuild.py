#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""不重跑验证，直接用已有的 report.jsonl 重建 curated / rejected / STATUS。

用法：
  python3 scripts/rebuild.py ../full/report.jsonl     # 指定某次跑出的 report.jsonl
  python3 scripts/rebuild.py data/report.jsonl        # 默认仓内那份

上游候选从 upstream/ 读，规则与 verify.py 完全一致（成人标记、同名消歧、空结果保护都在 verify.build_outputs 里）。
"""
from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import verify as V  # noqa: E402

report_path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "data", "report.jsonl")
report_path = os.path.abspath(report_path)
print(f"report: {report_path}")

sources = V.load_sources(os.path.join(ROOT, "upstream"))
done = {}
with open(report_path, encoding="utf-8") as fp:
    for line in fp:
        line = line.strip()
        if not line:
            continue
        r = json.loads(line)
        done[V.norm_url(r.get("url"))] = r
print(f"= report.jsonl 里 {len(done)} 条结果")

V.build_outputs(done, sources, ROOT)
