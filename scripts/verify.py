# -*- coding: utf-8 -*-
"""书源四步验证：搜索 -> 详情 -> 目录(≥10章) -> 正文(>500字)。

用法：
  python3 scripts/verify.py --upstream upstream --out data --concurrency 32
  python3 scripts/verify.py --only some.json --limit 20      # 抽样调试

产出：
  data/report.jsonl   每条源一行（可断点续跑，已存在的 url 跳过）
  data/report.json    汇总 + 每条源明细
  curated.json        四步全过（App 导入用）
  curated-adult.json  四步全过且属成人向
  rejected.json       未通过（附原因，不删源）
  data/summary.json   统计
只做 HTTP 层取页 + 规则求值，不落任何正文。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
import urllib.parse
from collections import Counter, defaultdict

import httpx

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import legado as LG  # noqa: E402

UA = ("Mozilla/5.0 (Linux; Android 11; MI 9 Build/RKQ1.200826.002) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36")

KEYWORDS = [
    ("adult", "金鳞岂是池中物"),
    ("adult", "门房老秦"),
    ("normal", "诡秘之主"),
    ("normal", "剑来"),
    ("niche", "蛊真人"),
]
# 默认每个源打这 3 个（1 成人 + 1 普通 + 1 冷门玄幻），命中任意一个即继续跑四步
DEFAULT_KW = [("adult", "金鳞岂是池中物"), ("normal", "诡秘之主"), ("niche", "蛊真人")]

SKIP_GROUP = ("漫画", "听书", "影视", "音乐", "视频", "游戏", "特殊", "rss", "订阅")
ADULT_HINT = ("成人", "H", "情色", "色情", "18+", "肉文", "黄色", "刘备", "艳情", "HSP")

DEAD_MARKS = ("该域名已过期", "域名已停止", "站点已关闭", "404 Not Found", "页面不存在")
CF_MARKS = ("just a moment", "cf-browser-verification", "checking your browser",
            "attention required", "cloudflare", "访问验证", "安全验证", "人机验证", "验证码",
            "__jsl_clearance", "slider")
LOGIN_MARKS = ("请先登录", "登录后查看", "会员登录", "购买本章", "订阅本章", "余额不足",
               "需要登录", "login required")
JS_MARKS = ("enable javascript", "请开启javascript", "需要启用javascript", "启用javascript")

HARD_DEAD = {"DEAD", "BLOCKED_CF", "BLOCKED_LOGIN"}


def norm_url(u: str) -> str:
    u = (u or "").strip().lower()
    u = re.sub(r"^https?://", "", u)
    return u.rstrip("/")


def is_adult(src: dict) -> bool:
    blob = " ".join(str(src.get(k) or "") for k in ("bookSourceGroup", "bookSourceName", "bookSourceComment"))
    if "成人" in blob or "情色" in blob or "色情" in blob:
        return True
    grp = (src.get("bookSourceGroup") or "").upper()
    return any(re.search(rf"\b{h}\b", grp) for h in ("H", "HSP"))


def is_novel(src: dict) -> bool:
    t = src.get("bookSourceType")
    if t not in (None, 0, "0"):
        return False
    grp = (src.get("bookSourceGroup") or "")
    if any(g in grp for g in SKIP_GROUP):
        return False
    if src.get("mainJs") or src.get("rssRules"):
        return False
    if not (src.get("searchUrl") or "").strip():
        return False
    return True


def decode_body(resp: httpx.Response) -> str:
    raw = resp.content
    for enc in ("utf-8", "gb18030", "big5"):
        try:
            t = raw.decode(enc)
            if enc == "utf-8":
                return t
            # 只有 utf-8 解出大量替换符时才换编码
        except Exception:
            continue
    try:
        return raw.decode("utf-8", "replace")
    except Exception:
        return ""


def smarter_decode(resp: httpx.Response) -> str:
    raw = resp.content
    head = raw[:2048].decode("latin-1", "ignore").lower()
    m = re.search(r'charset=["\']?([\w-]+)', head)
    encs = []
    if m:
        encs.append(m.group(1))
    encs += ["utf-8", "gb18030"]
    for enc in encs:
        try:
            t = raw.decode(enc)
            return t
        except Exception:
            continue
    return raw.decode("utf-8", "replace")


class Fetcher:
    def __init__(self, concurrency: int):
        self.sem = asyncio.Semaphore(concurrency)
        self.host_sem: dict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(3))
        self.client = None

    async def __aenter__(self):
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=10.0),
            follow_redirects=True,
            headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
            verify=False, http2=False, limits=httpx.Limits(max_connections=64),
        )
        return self

    async def __aexit__(self, *a):
        await self.client.aclose()

    async def get(self, url: str, method="GET", body=None, headers=None):
        url = str(url)
        if "#" in url:
            url = url.split("#")[0]
        url = url.replace("\uff03", "#").split("#")[0]
        try:
            host = urllib.parse.urlparse(url).netloc
        except ValueError:
            host = "_"
        hs = self.host_sem[host]
        async with self.sem, hs:
            for attempt in range(2):
                try:
                    if method.upper() == "POST":
                        hh2 = {"Content-Type": "application/x-www-form-urlencoded"}
                        if headers:
                            hh2.update(headers)
                        r = await self.client.post(url, content=body.encode() if isinstance(body, str) else body,
                                                   headers=hh2)
                    else:
                        r = await self.client.get(url, headers=headers)
                    return r, smarter_decode(r)
                except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout,
                        httpx.RemoteProtocolError, httpx.TooManyRedirects) as e:
                    if attempt == 1:
                        return None, f"__ERR__:{type(e).__name__}"
                    await asyncio.sleep(1.0)
                except Exception as e:  # SSL 等
                    if attempt == 1:
                        return None, f"__ERR__:{type(e).__name__}"
                    await asyncio.sleep(0.5)
        return None, "__ERR__:unknown"


def _lenient_opt(opt: str) -> dict:
    """searchUrl 后面的 {…} 常写单引号/尾逗号，json.loads 会挂，先宽松化再解析。"""
    try:
        return json.loads(opt)
    except Exception:
        pass
    s = opt.replace("'", '"')
    s = re.sub(r",\s*([}\]])", r"\1", s)
    try:
        o = json.loads(s)
        return o if isinstance(o, dict) else {}
    except Exception:
        return {}


def quote_key(key: str, charset: str = "") -> str:
    """站点是 GBK 时，关键词要按 GBK 字节百分号编码，否则搜不到。"""
    cs = (charset or "").lower()
    if cs in ("gbk", "gb2312", "gb18030"):
        try:
            return urllib.parse.quote(key.encode("gbk"))
        except Exception:
            pass
    return urllib.parse.quote(key)


def build_search(url_tpl: str, key: str, page: int = 1, base: str = ""):
    """searchUrl 支持 ,{json} 后缀（method/body/charset）与 {{key}} {{page}}。"""
    method, body, headers, charset = "GET", None, None, ""
    u = url_tpl
    if u.startswith("@js:"):
        return "JS", None, None, None
    m = re.match(r"^(.*?),\s*(\{.*\})\s*$", u, re.S)
    if m:
        u, opt = m.group(1), m.group(2)
        try:
            o = _lenient_opt(opt)
            charset = str(o.get("charset") or "")
            method = o.get("method", "GET")
            body = o.get("body")
            headers = o.get("headers")
            if body is not None and not isinstance(body, (str, bytes)):
                body = json.dumps(body)
            if not isinstance(headers, dict):
                headers = None
        except Exception:
            pass
    enc = quote_key(key, charset)
    u = u.replace("{{key}}", enc)
    u = u.replace("{{page}}", str(page))
    u = re.sub(r"\{\{\s*java\.encodeURI\(key\)\s*\}\}", enc, u)
    u = u.replace("{{baseUrl}}", base or "")
    if body:
        body = body.replace("{{key}}", enc).replace("{{page}}", str(page))
        body = re.sub(r"\{\{\s*java\.encodeURI\(key\)\s*\}\}", enc, body)
    if u.startswith("//"):
        u = "https:" + u
    if not re.match(r"^https?://", u) and base:
        # 相对路径（含 s/xxx 这种不以 / 开头的）都按 searchUrl 所在站点补全
        u = urllib.parse.urljoin((base.rstrip("/") + "/") if not base.endswith("/") else base, u)
    if body and not body.isascii():
        # 非 ASCII 的表单值必须百分号编码，原样发中文会被站点当成空查询
        body = urllib.parse.quote(body, safe="=&%")
    return method, u, body, headers


async def verify_source(f: Fetcher, src: dict, kws, target_only: bool = False, deep: bool = False) -> dict:
    name = src.get("bookSourceName") or src.get("bookSourceUrl")
    base = (src.get("bookSourceUrl") or "").strip()
    rec = {
        "name": name, "url": base, "group": src.get("bookSourceGroup") or "",
        "adult": is_adult(src), "hits": {}, "stage": None, "reason": "", "code": "",
        "checkedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    hdrs = None
    if src.get("header"):
        try:
            h = json.loads(src["header"])
            if isinstance(h, dict):
                hdrs = {str(k): str(v) for k, v in h.items()}
                hdrs.pop("User-Agent", None)
        except Exception:
            pass

    rule_search = src.get("ruleSearch") or {}
    book_list_rule = rule_search.get("bookList") or ""

    # ---- step 1: 搜索
    pages = {}
    errs = []
    for kind, kw in kws:
        method, url, body, s_headers = build_search((src.get("searchUrl") or "").strip(), kw, 1, base)
        if method is None:
            errs.append("searchUrl 无法解析")
            continue
        hh = dict(hdrs or {})
        if isinstance(s_headers, dict):
            hh.update({str(k): str(v) for k, v in s_headers.items()})
        if method == "JS":
            url = base
        resp, text = await f.get(url, method if method != "JS" else "GET", body, hh or None)
        if resp is None:
            errs.append(text)
            continue
        status = resp.status_code
        low = (text or "").lower()[:4000]
        if status == 200 and not text.startswith("__ERR__"):
            pages[kw] = (text, url)
            if any(m in low for m in CF_MARKS) and ("验证" in text[:3000] or "just a moment" in low):
                rec.setdefault("_flags", []).append(f"cf:{kw}")
        else:
            if any(m in low for m in CF_MARKS):
                rec.setdefault("_flags", []).append(f"cf:{kw}")
            errs.append(f"HTTP{status}")

    if not pages:
        if any("cf:" in x for x in rec.get("_flags", [])):
            rec.update(code="BLOCKED_CF", reason="Cloudflare/人机验证拦截，HTTP 层拿不到搜索结果")
        else:
            rec.update(code="DEAD", reason="搜索请求全部失败：" + "、".join(errs[:3]))
        return rec

    # 每个关键词内提取书籍列表
    best = None
    for kind, kw in kws:
        if kw not in pages:
            continue
        text, url = pages[kw]
        doc = LG.Doc(text, url)
        ctx = {"key": kw, "page": 1, "source": src, "book": {}, "url": url, "vars": {}}
        try:
            els = LG.select_elements(book_list_rule, ctx, doc)
        except Exception:
            els = None
        try:
            raw_items = LG.eval_rule(book_list_rule, ctx, doc) if not els else []
        except Exception:
            raw_items = []
        # 元素列表 -> 逐个书名/作者
        items = []
        if els:
            for el in els[:12]:
                sub = LG.Doc(el if isinstance(el, str) else LG.html_of(el), url)
                nm = LG.first(rule_search.get("name"), ctx, sub) or ""
                au = LG.first(rule_search.get("author"), ctx, sub) or ""
                bu = LG.first(rule_search.get("bookUrl"), ctx, sub) or ""
                if nm:
                    items.append({"name": nm.strip(), "author": au.strip(), "bookUrl": bu.strip()})
        else:
            # 字符串型结果：JSON 列表逐项取字段；纯文本就退化为按行切
            for chunk in [x for x in raw_items if isinstance(x, str)][:40]:
                if chunk[:1] in "{[":
                    try:
                        obj = json.loads(chunk)
                    except Exception:
                        obj = None
                    if isinstance(obj, dict):
                        sub = LG.Doc(chunk, url)
                        nm = LG.first(rule_search.get("name"), ctx, sub) or ""
                        au = LG.first(rule_search.get("author"), ctx, sub) or ""
                        bu = LG.first(rule_search.get("bookUrl"), ctx, sub) or ""
                        if nm:
                            items.append({"name": nm.strip(), "author": au.strip(), "bookUrl": bu.strip()})
                        continue
                nm = re.sub(r"[\s|｜/]+.*$", "", chunk).strip()
                if nm:
                    items.append({"name": nm, "author": "", "bookUrl": ""})
        # 相关性门：站点若忽略关键词，会返回同一批推荐书 —— 必须能在结果里看到关键词
        probe = kw[:4]
        # 「命中」只认结果条目名里含关键词：站点把关键词原样回显却返回另一批推荐书时不算命中。
        # 但四步能不能跑通与命中无关 —— 搜到别的书也能证明这条源的详情/目录/正文规则是活的，
        # 所以 curated 只要求四步全过，命中情况单列在 hits 里。
        hit_items = [it for it in items if probe in (it.get("name") or "")]
        rec["hits"][kw] = {"kind": kind, "n": len(items), "hit": len(hit_items),
                           "first": (hit_items or items)[:3], "relevant": bool(hit_items)}
        if hit_items:
            rec.setdefault("_hitItems", {})[kw] = hit_items[:10]
        if items and best is None or (hit_items and best is not None and not best[3]):
            if hit_items:
                best = (kw, kind, items, True)
            elif best is None:
                best = (kw, kind, items, False)

    if not best:
        # 有没有“搜到了但没有书”的：规则过期 或 站点无此书
        rec.update(code="NO_RESULT", reason="搜索页能开但三个关键词都解析不出书籍（规则过期或站小）")
        return rec

    kw, kind, items, kw_hit = best
    if target_only:
        # 只验「书名里真的含关键词」的条目，而不是搜索页第一条（首页常是广告/推荐位）
        cand = []
        for _kind, kk in kws:
            cand += rec.get("_hitItems", {}).get(kk, [])
        cand = [it for it in cand if it.get("bookUrl")]
        if not cand:
            rec.update(code="NO_HIT", reason="搜索页能开，但结果里没有书名含关键词的条目")
            return rec
        items = cand
        rec["matched"] = {"keyword": kw, "name": items[0]["name"],
                          "author": items[0].get("author", ""), "bookUrl": items[0]["bookUrl"]}
    # 优先挑一个 bookUrl 能取到的条目（有些站首条是广告/块头）
    usable = [it for it in items if it.get("bookUrl")]
    if not usable:
        for kind2, kw2 in kws:
            if kw2 in pages and rec["hits"].get(kw2, {}).get("n"):
                text2, url2 = pages[kw2]
                doc2 = LG.Doc(text2, url2)
                ctx2 = {"key": kw2, "page": 1, "source": src, "book": {}, "url": url2, "vars": {}}
                els2 = LG.select_elements(book_list_rule, ctx2, doc2) or []
                for el in els2[:12]:
                    sub = LG.Doc(LG.html_of(el), url2)
                    bu = LG.first(rule_search.get("bookUrl"), ctx2, sub) or ""
                    nm = LG.first(rule_search.get("name"), ctx2, sub) or ""
                    if bu:
                        kw, items = kw2, [{"name": nm, "author": "", "bookUrl": bu}]
                        usable = items
                        break
                if usable:
                    break
    if not usable:
        rec.update(code="RULE_STALE", reason=f"搜索命中但 bookUrl 规则取不到链接（{kw}）")
        return rec
    items = usable
    rec["stage"] = "search"
    rec["matchedKeyword"] = kw

    # ---- step 2: 详情
    rbi = src.get("ruleBookInfo") or {}
    detail_url = _abs(items[0]["bookUrl"], base)
    resp, text = await f.get(detail_url, headers=hdrs)
    if resp is None:
        rec.update(code="DEAD", reason="详情页打不开")
        return rec
    if resp.status_code != 200:
        rec.update(code="RULE_STALE", reason=f"详情页 HTTP{resp.status_code}")
        return rec
    ddoc = LG.Doc(text, detail_url)
    bctx = {"key": kw, "source": src, "book": {"bookUrl": detail_url}, "url": detail_url, "vars": {}}
    bname = LG.first(rbi.get("name"), bctx, ddoc) or items[0]["name"]
    site_author = LG.first(rbi.get("author"), bctx, ddoc) or ""
    intro = LG.join_all(rbi.get("intro"), bctx, ddoc)
    toc_rel = LG.first(rbi.get("tocUrl"), bctx, ddoc)
    if not intro.strip():
        low = text.lower()[:5000]
        if any(m in text[:3000] for m in LOGIN_MARKS):
            rec.update(code="BLOCKED_LOGIN", reason="详情页要登录")
            return rec
        rec.update(code="RULE_STALE", reason="详情页取不到简介")
        return rec
    rec["book"] = {"name": bname[:40], "introLen": LG.meaningful_len(intro), "detailUrl": detail_url,
                   "author": (rec.get("matched") or {}).get("author") or (items[0].get("author") or ""),
                   "siteAuthor": site_author}
    rec["stage"] = "detail"

    # ---- step 3: 目录
    rtc = src.get("ruleToc") or {}
    toc_url = _abs(toc_rel, detail_url) if toc_rel else detail_url
    if toc_url != detail_url:
        resp, text = await f.get(toc_url, headers=hdrs)
        if resp is None:
            rec.update(code="DEAD", reason="目录页打不开")
            return rec
    tdoc = LG.Doc(text, toc_url)
    tctx = {"key": kw, "source": src, "book": {"bookUrl": detail_url, "name": bname}, "url": toc_url, "vars": {}}
    cl_rule = rtc.get("chapterList") or ""
    chapters = []
    try:
        ch_els = LG.select_elements(cl_rule, tctx, tdoc)
    except Exception:
        ch_els = None
    if ch_els:
        for el in ch_els[:400]:
            sub = LG.Doc(el if isinstance(el, str) else LG.html_of(el), toc_url)
            cname = LG.first(rtc.get("chapterName"), tctx, sub) or ""
            curl = LG.first(rtc.get("chapterUrl"), tctx, sub) or ""
            if cname:
                chapters.append({"name": cname.strip()[:40], "url": _abs(curl, toc_url)})
    if len(chapters) < 10:
        low = text.lower()
        if any(m in text[:4000] for m in LOGIN_MARKS):
            rec.update(code="BLOCKED_LOGIN", reason=f"目录页要登录/付费（仅 {len(chapters)} 章）")
        else:
            rec.update(code="RULE_STALE", reason=f"目录只解析出 {len(chapters)} 章（需 ≥10）")
        return rec
    rec["toc"] = {"n": len(chapters), "first": chapters[0]["name"]}
    rec["stage"] = "toc"

    # ---- step 4: 正文（deep 模式跳过公告/感言，取开头+中段章节，避免只验到上架公告）
    rct = src.get("ruleContent") or {}
    best_len, best_name, err = 0, "", ""
    tried = []
    if deep:
        SKIP_CH = ("公告", "感言", "上架", "请假", "必看", "作品相关", "序章", "后记", "新书")
        pool = [ch for ch in chapters if not any(s in ch["name"] for s in SKIP_CH) and ch["url"]]
        picks = pool[:2] + pool[len(pool) // 2:len(pool) // 2 + 1]
    else:
        picks = chapters[:3]
    for ch in picks:
        if not ch["url"]:
            continue
        resp, text2 = await f.get(ch["url"], headers=hdrs)
        if resp is None or resp.status_code != 200:
            err = f"章节页 HTTP{getattr(resp,'status_code','ERR')}"
            continue
        cdoc = LG.Doc(text2, ch["url"])
        cctx = {"key": kw, "source": src, "book": {"bookUrl": detail_url, "name": bname},
                "url": ch["url"], "vars": {}}
        content = LG.join_all(rct.get("content"), cctx, cdoc)
        n = LG.meaningful_len(content)
        tried.append({"chapter": ch["name"], "chars": n})
        if n > best_len:
            best_len, best_name = n, ch["name"]
        if best_len > 500 and not deep:
            break
    if tried:
        rec["contentTried"] = tried
    if best_len > 500:
        rec.update(code="OK", reason="四步全过", stage="content")
        rec["content"] = {"chars": best_len, "chapter": best_name}
        # 顺便记录该源在其它关键词上的命中，便于报告
        return rec

    if best_len == 0:
        low = text2.lower() if text2 else ""
        if any(m in text2[:4000] for m in LOGIN_MARKS) if text2 else False:
            rec.update(code="BLOCKED_LOGIN", reason="正文要登录/付费")
        elif any(m in low for m in JS_MARKS):
            rec.update(code="NEED_JS", reason="正文靠 JS 渲染或反爬脚本")
        else:
            rec.update(code="RULE_STALE", reason=f"正文规则取不到内容（{err or '空'}）")
    else:
        rec.update(code="SHORT", reason=f"正文仅 {best_len} 字（可能被截断/付费）")
    return rec


def _looks_like_element_list(rule, doc, ctx) -> bool:
    """bookList 返回的是元素列表还是整段文本。"""
    r = (rule or "").strip()
    if r.startswith("@js:") or r.startswith("<js>"):
        return False
    if "//" in r or r.startswith(".") or r.startswith("class.") or r.startswith("tag.") or r.startswith("@css"):
        return True
    if r.startswith("$") or "data" in r[:8]:
        return False
    return True


def _abs(u: str, base: str) -> str:
    u = (u or "").strip()
    if not u:
        return ""
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("http"):
        return u
    return urllib.parse.urljoin(base or "", u)


MAINSTREAM_GROUPS = ("玄幻", "都市", "出版", "武侠", "言情", "综合", "笔趣阁", "仙侠", "科幻", "历史")


def priority_key(s: dict):
    """优先集排序：成人源 > 主流分组 > 其他。"""
    adult = is_adult(s)
    grp = s.get("bookSourceGroup") or ""
    mainstream = any(g in grp for g in MAINSTREAM_GROUPS)
    coll = s.get("_collection", "")
    return (0 if adult else 1, 0 if mainstream else 1, 0 if "luanmuc" not in coll else 1)


def load_sources(upstream_dir: str, only=None, limit=None, priority=False):
    out = []
    files = sorted(os.listdir(upstream_dir))
    if only:
        files = [f for f in files if f in only]
    for fn in files:
        if not fn.endswith(".json"):
            continue
        try:
            data = json.load(open(os.path.join(upstream_dir, fn), encoding="utf-8"))
        except Exception as e:
            print(f"! {fn} 解析失败 {e}")
            continue
        if isinstance(data, dict):
            data = data.get("bookSources") or data.get("sources") or []
        n0 = len(out)
        for s in data:
            if not isinstance(s, dict):
                continue
            if not is_novel(s):
                continue
            s = dict(s)
            s["_collection"] = fn
            out.append(s)
        print(f"· {fn}: 收 {len(out)-n0} / 共 {len(data)}")
    # 去重（按 url）
    seen, uniq = {}, []
    for s in out:
        k = norm_url(s.get("bookSourceUrl"))
        if not k:
            continue
        if k in seen:
            # 保留成人标记更强的那条
            if is_adult(s) and not is_adult(seen[k]):
                uniq[uniq.index(seen[k])] = s
                seen[k] = s
            continue
        seen[k] = s
        uniq.append(s)
    if priority:
        uniq.sort(key=priority_key)
    if limit:
        uniq = uniq[:limit]
    print(f"= 去重后候选 {len(uniq)} 条")
    return uniq


async def main_async(args):
    sources = load_sources(args.upstream, args.only, args.limit, args.priority)
    os.makedirs(args.out, exist_ok=True)
    os.makedirs(os.path.join(args.out, "data"), exist_ok=True)
    done_path = os.path.join(args.out, "data", "report.jsonl")
    done = {}
    if os.path.exists(done_path) and not args.fresh:
        for line in open(done_path, encoding="utf-8"):
            try:
                r = json.loads(line)
                done[norm_url(r["url"])] = r
            except Exception:
                pass
        print(f"· 断点续跑：已有 {len(done)} 条结果")
    todo = [s for s in sources if norm_url(s.get("bookSourceUrl")) not in done]
    print(f"· 本轮验证 {len(todo)} 条（跳过已完成 {len(sources)-len(todo)}）")

    kws = DEFAULT_KW
    if getattr(args, "keywords", None):
        kws = [tuple(x.split("=", 1)) if "=" in x else ("target", x) for x in args.keywords]
        print(f"· 自定义关键词：{'、'.join(k for _, k in kws)}" + ("（只验命中条目）" if getattr(args, "target_only", False) else ""))
    done_n = 0
    t0 = time.time()
    lock = asyncio.Lock()

    src_sem = asyncio.Semaphore(args.concurrency)

    async with Fetcher(args.concurrency * 2) as f:
        async def one(src):
            nonlocal done_n
            try:
                async with src_sem:
                    r = await asyncio.wait_for(
                        verify_source(f, src, kws, getattr(args, "target_only", False), getattr(args, "deep", False)),
                        timeout=args.per_source_timeout)
            except asyncio.TimeoutError:
                r = {"name": src.get("bookSourceName"), "url": src.get("bookSourceUrl"),
                     "code": "TIMEOUT", "reason": f"单源超过 {args.per_source_timeout}s", "stage": None}
            except Exception as e:
                r = {"name": src.get("bookSourceName"), "url": src.get("bookSourceUrl"),
                     "code": "ERROR", "reason": f"{type(e).__name__}: {e}", "stage": None}
            r["adult"] = r.get("adult", is_adult(src))
            r.pop("_hitItems", None)
            async with lock:
                done_n += 1
                done[norm_url(src.get("bookSourceUrl"))] = r
                with open(done_path, "a", encoding="utf-8") as fp:
                    fp.write(json.dumps(r, ensure_ascii=False) + "\n")
                if done_n % 25 == 0:
                    ok = sum(1 for x in done.values() if x.get("code") == "OK")
                    print(f"  {done_n}/{len(todo)} · OK {ok} · {time.time()-t0:.0f}s", flush=True)

        await asyncio.gather(*(one(s) for s in todo))

    return done, sources


def _host(url):
    try:
        return urllib.parse.urlparse(url or "").netloc.lower()
    except Exception:  # noqa: BLE001
        return ""


def disambiguate_names(entries):
    """同名书源加「· 站点域名」后缀，App 里才分得清；只动 bookSourceName，不动 bookSourceUrl。"""
    counts = Counter(e.get("bookSourceName", "") for e in entries)
    used = Counter()
    for e in entries:
        name = e.get("bookSourceName", "")
        if counts[name] <= 1:
            continue
        host = _host(e.get("bookSourceUrl", ""))
        cand = f"{name} · {host}" if host else name
        used[cand] += 1
        if used[cand] > 1:
            cand = f"{cand} #{used[cand]}"
        e["bookSourceName"] = cand
    return entries


def build_outputs(done, sources, out_dir):
    by_url = {norm_url(s.get("bookSourceUrl")): s for s in sources}
    records = list(done.values())
    ok = [r for r in records if r.get("code") == "OK"]

    curated, adult_cur, meta = [], [], []
    for r in ok:
        src = by_url.get(norm_url(r["url"]))
        if not src:
            continue
        s = {k: v for k, v in src.items() if not k.startswith("_")}
        s["adult"] = bool(r.get("adult"))
        curated.append(s)
        if r.get("adult"):
            adult_cur.append(s)
        hits = {k: (v or {}).get("hit", 0) for k, v in (r.get("hits") or {}).items()}
        meta.append({
            "name": r.get("name"), "url": r.get("url"), "group": r.get("group", ""),
            "adult": bool(r.get("adult")), "collection": src.get("_collection", ""),
            "matchedKeyword": r.get("matchedKeyword"), "book": r.get("book"),
            "chapters": (r.get("toc") or {}).get("n"), "contentChars": (r.get("content") or {}).get("chars"),
            "hits": {k: n for k, n in hits.items() if n},
            "golden": bool(((r.get("hits") or {}).get("金鳞岂是池中物", {}) or {}).get("relevant")),
        })

    disambiguate_names(curated)

    codes = Counter(r.get("code") for r in records)
    rejected = [r for r in records if r.get("code") != "OK"]
    summary = {
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "candidates": len(sources), "checked": len(records),
        "usable": len(curated), "adultUsable": len(adult_cur),
        "codes": dict(codes.most_common()),
        "adultCandidates": sum(1 for s in sources if is_adult(s)),
        "adultOk": sum(1 for r in ok if r.get("adult")),
        "keywords": [k for _, k in DEFAULT_KW],
        "collections": dict(Counter(s.get("_collection") for s in sources)),
        "byAdultHit": dict(Counter(
            ("adult" if ((r.get("hits") or {}).get("金鳞岂是池中物", {}) or {}).get("relevant") else "no")
            for r in ok)),
        "goldenHits": sum(1 for r in ok if ((r.get("hits") or {}).get("金鳞岂是池中物", {}) or {}).get("relevant")),
        "goldenRejected": sum(1 for r in records if r.get("code") != "OK"
                              and ((r.get("hits") or {}).get("金鳞岂是池中物", {}) or {}).get("relevant")),
    }

    def dump(fn, obj):
        p = os.path.join(out_dir, fn)
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        with open(p, "w", encoding="utf-8") as fp:
            json.dump(obj, fp, ensure_ascii=False, indent=1)
        print(f"→ {fn}: {len(obj) if isinstance(obj,list) else 'obj'}")

    def write_status(note=""):
        reason_cn = {"OK": "四步全过", "DEAD": "站点已死/打不开", "BLOCKED_CF": "Cloudflare/人机验证",
                     "BLOCKED_LOGIN": "需要登录/付费", "NO_RESULT": "搜索解析不出书（规则过期/站小）",
                     "RULE_STALE": "规则过期（详情/目录/正文取不到）", "SHORT": "正文过短",
                     "NEED_JS": "需要 JS 渲染", "TIMEOUT": "单源超时", "ERROR": "验证出错"}
        lines = [f"# 当前状态\n", f"生成时间：{summary['generatedAt']}（UTC）\n",
                 f"- 上游候选（去重后小说源）：**{summary['candidates']}**",
                 f"- 本轮已验证：**{summary['checked']}**（未覆盖 {max(0, summary['candidates'] - summary['checked'])} 条）",
                 f"- 四步全过：**{summary['usable']}** 条，其中成人向 **{summary['adultUsable']}** 条",
                 f"- 能搜到《金鳞岂是池中物》：**{summary.get('goldenHits', 0)}** 条",
                 f"- 验证关键词：{'、'.join('《'+k+'》' for k in summary['keywords'])}\n"]
        if note:
            lines.append(f"> {note}\n")
        lines += ["## 失败分布\n", "| 原因 | 条数 |", "|---|---|"]
        for k, n in (summary.get("codes") or {}).items():
            lines.append(f"| {reason_cn.get(k, k)} | {n} |")
        open(os.path.join(out_dir, "STATUS.md"), "w", encoding="utf-8").write("\n".join(lines) + "\n")
        print("→ STATUS.md")

    # 上游全挂 / 网络抽风时本轮可能 0 条可用：不能把上一版订阅冲成空
    old_curated = []
    old_path = os.path.join(out_dir, "curated.json")
    if os.path.exists(old_path):
        try:
            old_curated = json.load(open(old_path, encoding="utf-8"))
        except Exception:  # noqa: BLE001
            old_curated = []
    if not curated and old_curated:
        print(f"! 本轮 0 条可用，保留上一版 curated.json（{len(old_curated)} 条）不覆盖")
        dump("rejected.json", rejected)
        dump("data/report.json", records)
        dump("data/summary.json", summary)
        write_status(f"本轮 0 条可用，线上仍是上一版 {len(old_curated)} 条（未覆盖）")
        return

    dump("curated.json", curated)
    dump("curated-adult.json", adult_cur)
    dump("curated.meta.json", meta)
    dump("rejected.json", rejected)
    dump("data/report.json", records)
    dump("data/summary.json", summary)
    write_status()
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild-only", action="store_true", help="不联网，只按已有 report.jsonl 重建 curated")
    ap.add_argument("--upstream", default="upstream")
    ap.add_argument("--out", default=".")
    ap.add_argument("--concurrency", type=int, default=32)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--only", nargs="*", default=None)
    ap.add_argument("--per-source-timeout", type=float, default=120)
    ap.add_argument("--fresh", action="store_true")
    ap.add_argument("--priority", action="store_true", help="成人源+主流分组优先，配合 --limit 出优先集")
    ap.add_argument("--keywords", nargs="*", default=None,
                    help="自定义搜索关键词，空格分隔；可写 kind=关键词（默认 kind=target）")
    ap.add_argument("--target-only", action="store_true", dest="target_only",
                    help="只对书名含关键词的条目跑详情/目录/正文（查某本书能不能搜到+能不能读）")
    ap.add_argument("--deep", action="store_true",
                    help="正文验收跳过公告/感言章节，取开头+中段章节（防只验到上架公告）")
    a = ap.parse_args()
    if a.rebuild_only:
        sources = load_sources(a.upstream, a.only, a.limit, a.priority)
        done = {}
        for line in open(os.path.join(a.out, "report.jsonl"), encoding="utf-8"):
            try:
                r = json.loads(line)
                done[norm_url(r["url"])] = r
            except Exception:
                pass
        build_outputs(done, sources, a.out)
    else:
        done, sources = asyncio.run(main_async(a))
        build_outputs(done, sources, a.out)
