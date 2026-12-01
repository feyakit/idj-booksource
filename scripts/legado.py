# -*- coding: utf-8 -*-
"""Legado 书源规则解析（HTTP 侧轻量子集）。

够用于"这个源能不能真的搜到书 / 出目录 / 出正文"的判定，不是完整 Legado 实现。
刻意不支持的：java.getString()/getElements() 之类 JS 内部取元素（返回空），
以及需要登录态、验证码、JS 渲染站点的内容 —— 这些会被明确标成 skip 而不是误判死源。

选择器/索引语义对齐 Legado（class./tag./id./text.、@ 链式、.N 索引、!N 排除、[a:b] 切片），
索引拆分规则参考了 MIT 授权的 luanmuc/legado-book-sources 的测试口径。
"""
from __future__ import annotations

import base64
import hashlib
import html as htmlmod
import json
import re
import subprocess
import tempfile
import urllib.parse
from lxml import html as LH

JS_TIMEOUT = 12

# ---------------------------------------------------------------- 选择器 -> XPath


def _css_attr_eq(attr: str, val: str) -> str:
    return f'contains(concat(" ",normalize-space(@{attr})," "),"{val}")'


def _css_simple_to_xpath(sel: str) -> str:
    """把单个 CSS 简单选择器（tag / .cls / #id / tag.cls / [attr=v]）转成相对 XPath。"""
    sel = sel.strip()
    sel = re.sub(r":(first-child|last-child|nth-child\([^)]*\)|first-of-type|last-of-type|not\([^)]*\))", "", sel)
    if sel == "*":
        return "*"
    m = re.match(r"^([a-zA-Z][\w-]*|\*)?((?:[.#][\w-]+)*)((?:\[[^\]]+\])*)$", sel)
    if not m:
        return sel  # 实在不认识就原样交给 lxml（多半会失败）
    tag = m.group(1) or "*"
    conds = []
    for kind, name in re.findall(r"([.#])([\w-]+)", m.group(2) or ""):
        conds.append(f"@{name}" if kind == "#" else _css_attr_eq("class", name))
    for exp in re.findall(r"\[([^\]]+)\]", m.group(3) or ""):
        if "=" in exp:
            k, v = exp.split("=", 1)
            v = v.strip().strip('"\'')
            conds.append(f"@{k.strip()}=\"{v}\"")
        else:
            conds.append(f"@{exp.strip()}")
    return f"{tag}[" + " and ".join(conds) + "]" if conds else tag


def _split_css_parts(css: str):
    """按空白/'>' 切 CSS，但不切进 [] 或引号里（[class="a b"] 必须保持完整）。"""
    parts, cur, depth, quote = [], "", 0, None
    for ch in css:
        if quote:
            cur += ch
            if ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch
            cur += ch
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth = max(0, depth - 1)
        if depth == 0 and ch in " >":
            if cur.strip():
                parts.append((ch if ch == ">" else " ", cur.strip()))
                cur = ""
            elif ch == ">":
                parts.append((">", ""))
            continue
        cur += ch
    if cur.strip():
        parts.append((" ", cur.strip()))
    return [(sep, sel) for sep, sel in parts if sel]


def _css_to_xpath(css: str, root_self: bool = False) -> str:
    """后代选择器（空格）+ 子代（>），够覆盖书源里绝大多数写法。
    root_self=True 时首段用 descendant-or-self，用于「元素本身即命中」的场景
    （Legado 把子元素 outerHtml 重新解析后根节点也能被选到）。"""
    css = css.strip()
    if css.startswith(",") or "," in css and "[" not in css.split(",")[0]:
        css = css.split(",")[0]
    out, sep_prev = [], ("descendant-or-self::" if root_self else ".//")
    for sep, sel in _split_css_parts(css):
        if sel == "":
            continue
        out.append((sep_prev if sep_prev in (".//", "descendant-or-self::") else "/") + _css_simple_to_xpath(sel))
        sep_prev = "/" if sep == ">" else ".//"
    return "".join(out) or ".//*"


ACTION_RE = re.compile(r"@(text|ownText|textNodes|html|all|href|src|value|content|title|alt|[\w-]+)$")


def split_actions(rule: str):
    """拆出尾部动作，返回 (主体, [动作...])。"""
    actions = []
    while True:
        m = ACTION_RE.search(rule)
        if not m:
            break
        # 只有前面还有选择器时才当动作
        head = rule[: m.start()]
        if not head.strip():
            break
        actions.insert(0, m.group(1))
        rule = head
    return rule, actions


def _apply_index(els, mode, param):
    if mode == "index":
        if -len(els) <= param < len(els):
            return [els[param]]
        return []
    if mode == "exclude":
        drop = param if param >= 0 else len(els) + param
        return [e for i, e in enumerate(els) if i != drop]
    if mode == "slice":
        a, b = param
        return els[a:b]
    if mode == "indices":
        return [e for i, e in enumerate(els) if i in param]
    return els


def parse_index(seg: str):
    """返回 (选择器, mode, param)，mode: index/exclude/slice/None。"""
    s = seg.strip()
    m = re.match(r"^(.*?)\s*!(-?\d+):(-?\d+)$", s)
    if m and m.group(1).strip():
        a, b = int(m.group(2)), int(m.group(3))
        return m.group(1).strip(), "slice", (a, b + 1)
    m = re.match(r"^(.*?)\s*\[(-?\d*):(-?\d*)\]$", s)
    if m and m.group(1).strip():
        a = int(m.group(2)) if m.group(2) else 0
        b = int(m.group(3)) if m.group(3) else None
        return m.group(1).strip(), "slice", (a, b)
    m = re.match(r"^(.*?)\s*\[(-?\d+)\]$", s)
    if m and m.group(1).strip():
        return m.group(1).strip(), "index", int(m.group(2))
    m = re.match(r"^(.*?)\s*\[([\d,\-\s]+)\]$", s)
    if m and m.group(1).strip():
        idx = [int(x) for x in re.split(r"[,\s]+", m.group(2).strip()) if x not in ("", "-")]
        if len(idx) > 1:
            return m.group(1).strip(), "indices", idx
    m = re.match(r"^(.+?)\s*!(-?\d+)$", s)
    if m and m.group(1).strip():
        return m.group(1).strip(), "exclude", int(m.group(2))
    m = re.match(r"^(.*?)[.](-?\d+)$", s)
    if m:
        head = m.group(1).strip()
        if head and head != "." and not re.fullmatch(r"[\d.]+", head):
            return head, "index", int(m.group(2))
    return s, None, None


def selector_to_xpath(seg: str, root_self: bool = False) -> str:
    s = seg.strip()
    pre = "descendant-or-self::" if root_self else ".//"
    if s.startswith("class."):
        return pre + "*[" + _css_attr_eq("class", s[6:]) + "]"
    if s.startswith("id."):
        return f'{pre}*[@id="{s[3:]}"]'
    if s.startswith("tag."):
        return pre + s[4:]
    if s.startswith("text."):
        t = s[5:]
        return f'{pre}*[contains(text(),"{t}")]'
    return _css_to_xpath(s, root_self)


# ---------------------------------------------------------------- JSON 路径


def json_path(doc, path: str):
    """极简 JSONPath：$ . $.a.b $.a[*].c $..key [N] [*]"""
    p = path.strip()
    if p.startswith("@json:"):
        p = p[6:].strip()
    p = p.lstrip("$").lstrip(".")
    toks = []
    for part in re.split(r"\.(?![^\[]*\])", p):
        if not part:
            continue
        for m in re.finditer(r"\[\*\]|\[\d+\]|\[\'([^\']*)\'\]|\[\"([^\"]*)\"\]|([^.\[\]]+)", part):
            if m.group(0) == "[*]":
                toks.append("*")
            elif m.group(0).startswith("["):
                v = m.group(1) or m.group(2) or m.group(0)[1:-1]
                toks.append(v)
            else:
                toks.append(m.group(3))
    cur = [doc]
    for t in toks:
        nxt = []
        for c in cur:
            if t == "*":
                if isinstance(c, list):
                    nxt.extend(c)
                elif isinstance(c, dict):
                    nxt.extend(c.values())
            elif isinstance(c, list):
                if t.isdigit() and int(t) < len(c):
                    nxt.append(c[int(t)])
            elif isinstance(c, dict) and t in c:
                nxt.append(c[t])
        cur = nxt
        if not cur:
            return []
    out = []
    for c in cur:
        if isinstance(c, str):
            out.append(c)
        elif isinstance(c, (int, float)):
            out.append(str(c))
        else:
            out.append(json.dumps(c, ensure_ascii=False))
    return out


# ---------------------------------------------------------------- JS


_JS_TPL = r"""
const {execFileSync} = require('child_process');
const crypto = require('crypto');
const UA = 'Mozilla/5.0 (Linux; Android 11; MI 9) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36';
function ajax(url, opt) {
  try {
    const args = ['-sSL','--max-time','10','-A',UA];
    const o = opt ? (typeof opt === 'string' ? JSON.parse(opt) : opt) : {};
    if (o.headers) for (const k in o.headers) args.push('-H', k + ': ' + o.headers[k]);
    if (o.body) { args.push('--data-raw', o.body); }
    if (o.method === 'POST' && !o.body) args.push('-X','POST');
    const out = execFileSync('curl', args.concat([url]), {maxBuffer: 20*1024*1024});
    return out.toString('utf8');
  } catch (e) { return ''; }
}
const java = {
  ajax, connect: ajax,
  log: function(){},
  base64Decode: s => Buffer.from(String(s), 'base64').toString('utf8'),
  base64Encode: s => Buffer.from(String(s), 'utf8').toString('base64'),
  md5Encode: s => crypto.createHash('md5').update(String(s)).digest('hex'),
  md5Encode16: s => crypto.createHash('md5').update(String(s)).digest('hex').slice(8,24),
  encodeURI: s => encodeURIComponent(String(s)),
  timeFormat: (t) => { const d = t ? new Date(t) : new Date(); const p = n => String(n).padStart(2,'0');
    return d.getFullYear()+'-'+p(d.getMonth()+1)+'-'+p(d.getDate())+' '+p(d.getHours())+':'+p(d.getMinutes())+':'+p(d.getSeconds()); },
  strToBytes: s => Buffer.from(String(s)),
  getString: function(){ return ''; },
  getElements: function(){ return {size:()=>0, get:()=>null}; },
  getElement: function(){ return null; },
  put: function(){}, get: function(){ return ''; },
  androidId: () => '', deviceID: () => '', getCookie: () => '', toast: () => {},
  htmlFormat: s => String(s), t2s: s => String(s), s2t: s => String(s),
  hexDecodeToString: s => Buffer.from(String(s), 'hex').toString('utf8'),
  hexEncodeToString: s => Buffer.from(String(s), 'utf8').toString('hex'),
  unescape: s => String(s), escape: s => String(s),
  queryTTF: () => '',
};
const cookie = { getCookie: () => '', setCookie: () => {}, getKey: () => '', replaceCookie: () => '' };
const _req = __REQ__;
try {
  const fn = new Function('result','baseUrl','key','page','book','source','java','cookie','src','base_url', _req.code);
  let r = fn(_req.result, _req.baseUrl, _req.key, _req.page, _req.book || {}, _req.source || {}, java, cookie, _req.source || {}, _req.baseUrl);
  if (r && typeof r === 'object') { try { r = JSON.stringify(r); } catch(e) { r = String(r); } }
  process.stdout.write(JSON.stringify({ok: true, value: r === undefined || r === null ? '' : String(r)}));
} catch (e) {
  process.stdout.write(JSON.stringify({ok: false, error: String(e && e.message || e)}));
}
"""


def js_eval(code: str, result: str = "", base_url: str = "", key: str = "",
            page: str = "1", book=None, source=None) -> str:
    req = json.dumps({"code": code, "result": result, "baseUrl": base_url, "key": key,
                      "page": page, "book": book or {}, "source": source or {}})
    js = _JS_TPL.replace("__REQ__", json.dumps(req))
    try:
        p = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=JS_TIMEOUT)
        out = (p.stdout or "").strip()
        if not out:
            return ""
        o = json.loads(out)
        return o.get("value", "") if o.get("ok") else ""
    except Exception:
        return ""


# ---------------------------------------------------------------- 规则求值


class Doc:
    def __init__(self, text: str, url: str = ""):
        self.text = text or ""
        self.url = url
        self._tree = None
        self._json = None

    @property
    def tree(self):
        if self._tree is None:
            try:
                self._tree = LH.fromstring(self.text)
            except Exception:
                self._tree = LH.fromstring("<html></html>")
        return self._tree

    @property
    def json(self):
        if self._json is None:
            try:
                self._json = json.loads(self.text)
            except Exception:
                self._json = None
        return self._json

    def looks_json(self):
        t = self.text.lstrip()[:1]
        return t in "[{" and self.json is not None


def text_of(el) -> str:
    if isinstance(el, str):
        return el
    try:
        return htmlmod.unescape("".join(el.itertext()))
    except Exception:
        return ""


def html_of(el) -> str:
    if isinstance(el, str):
        return el
    try:
        return LH.tostring(el, encoding="unicode")
    except Exception:
        return ""


def _unwrap(el):
    """子规则作用域：元素 -> Doc(html,url) 或 字符串。"""
    return el


def _eval_body(rule: str, ctx, doc: Doc, depth=0):
    """返回 list[str]（选择结果）。ctx 里放 book/source/key 等变量。"""
    rule = rule.strip()
    if not rule:
        return []

    # 纯动作规则（chapterName: "text" / chapterUrl: "href"）：直接作用于当前元素
    if rule in ("text", "html", "ownText", "href", "src", "all", "textNodes"):
        if isinstance(doc, Doc):
            v = _action_value(doc.tree, [rule], doc)
            return [str(v).strip()] if v is not None and str(v).strip() else []
        return [str(doc).strip()] if rule in ("text", "html") and str(doc).strip() else []

    # 字符串模板 / 变量
    if rule.startswith("@put:"):
        return []
    if rule.startswith("@get:") or rule.startswith("@set:"):
        return [ctx.get("vars", {}).get(rule.split(":", 1)[1].strip(), "")]

    if rule.startswith("@js:") or rule.startswith("<js>"):
        code = rule[4:] if rule.startswith("@js:") else rule[4:-5]
        res = js_eval(code, result=doc.text if not isinstance(doc, str) else doc,
                      base_url=doc.url if not isinstance(doc, str) else ctx.get("url", ""),
                      key=ctx.get("key", ""), page=str(ctx.get("page", 1)),
                      book=ctx.get("book"), source=ctx.get("source"))
        return [res] if res != "" else []

    # 前缀式
    for pref in ("@json:", "@XPath:", "@xpath:", "@css:", "@CSS:", "@regex:"):
        if rule.lower().startswith(pref.lower()):
            body = rule[len(pref):].strip()
            return _eval_by_kind(body, pref.lower().strip("@:"), ctx, doc, depth)

    if rule.startswith("/") or rule.startswith(".//") or rule.startswith("//") or "//" in rule.split("@")[0]:
        return _eval_xpath(rule, ctx, doc)
    if rule.startswith("$.") or rule.startswith("$["):
        if isinstance(doc, str):
            return []
        return json_path(doc.json, rule) if doc.json is not None else []
    if re.fullmatch(r"[a-zA-Z_$][\w$]*(\.[\w$]+)+", rule) and isinstance(doc, Doc) and doc.looks_json():
        # data.list 这种：JSON 站点常见写法
        got = json_path(doc.json, rule)
        if got:
            return got
    return _eval_css(rule, ctx, doc)


def _eval_by_kind(body, kind, ctx, doc, depth):
    if kind == "json":
        return json_path(doc.json, "$." + body if not body.startswith("$") else body) if isinstance(doc, Doc) and doc.json is not None else []
    if kind == "xpath":
        return _eval_xpath(body, ctx, doc)
    if kind == "css":
        return _eval_css(body, ctx, doc)
    if kind == "regex":
        txt = doc.text if isinstance(doc, Doc) else str(doc)
        return [m.group(0) for m in re.finditer(body, txt)]
    return []


def _eval_xpath(rule, ctx, doc):
    if isinstance(doc, str):
        return []
    body, actions = split_actions(rule)
    res = []
    try:
        els = doc.tree.xpath(body)
    except Exception:
        return []
    if not isinstance(els, list):
        els = [els]
    for el in els[:300]:
        v = _action_value(el, actions, doc)
        if v is not None and str(v).strip() != "":
            res.append(v if isinstance(v, str) else str(v))
    return res


def _action_value(el, actions, doc):
    if not actions:
        return text_of(el) if not isinstance(el, str) else el
    val = el
    for a in actions:
        if isinstance(val, str):
            base = val
            if a == "text":
                val = re.sub(r"<[^>]+>", "", base)
            elif a in ("html", "all"):
                val = base
            elif a == "ownText":
                val = re.sub(r"<[^>]+>", "", base)
            elif a in ("href", "src"):
                m = re.search(r'(?:href|src)="([^"]+)"', base)
                val = m.group(1) if m else ""
            else:
                m = re.search(a + r'="([^"]+)"', base)
                val = m.group(1) if m else ""
            continue
        if a == "text":
            val = text_of(el)
        elif a == "ownText":
            own = el.text or ""
            val = own.strip() or text_of(el)
        elif a in ("html", "all"):
            val = html_of(el)
        elif a == "textNodes":
            val = text_of(el)
        elif a in ("href", "src", "value", "content", "title", "alt"):
            val = el.get(a, "")
        else:
            val = el.get(a, "")
    if isinstance(val, str):
        v = val.strip()
        if v and not v.startswith("http") and doc is not None and getattr(doc, "url", ""):
            pass
        return v
    return text_of(val)


def _eval_css(rule, ctx, doc):
    if isinstance(doc, str):
        return []
    body, actions = split_actions(rule)
    segs = [s for s in re.split(r"@(?![\[(])", body)] if body else []
    cur = [doc.tree]
    for seg in segs:
        sel, mode, param = parse_index(seg)
        nxt = []
        for c in cur:
            try:
                els = c.xpath(selector_to_xpath(sel))
            except Exception:
                els = []
            if not els and c is not None:
                try:
                    els = c.xpath(selector_to_xpath(sel, root_self=True))
                except Exception:
                    els = []
            els = _apply_index(els, mode, param) if mode else els
            nxt.extend(els)
        cur = nxt
        if not cur:
            return []
        if len(cur) > 300:
            cur = cur[:300]
    out = []
    for el in cur:
        v = _action_value(el, actions, doc)
        if v is not None and str(v).strip() != "":
            out.append(str(v).strip())
    return out


def select_elements(rule, ctx, doc):
    """把列表型规则（bookList/chapterList）解析成元素列表；非元素型返回 None。"""
    r = (rule or "").strip()
    rev = False
    if r.startswith("-") and len(r) > 1 and not r.startswith("--"):
        r, rev = r[1:].strip(), True
    if not r or r.startswith("@js:") or r.startswith("<js>"):
        return None
    if "##" in r:
        r = r.split("##")[0].strip()
    if "||" in r and not r.lower().startswith("@js"):
        for alt in r.split("||"):
            e = select_elements(alt.strip(), ctx, doc)
            if e:
                return e
        return None
    if r.lower().startswith("@json:") or r.startswith("$."):
        return None
    if r.lower().startswith("@xpath:"):
        r = r[7:]
    body, actions = split_actions(r)
    if r.startswith("/") or r.startswith(".//") or "//" in body:
        if actions:
            return None
        try:
            els = doc.tree.xpath(body)
        except Exception:
            return None
        return [e for e in els if not isinstance(e, str)] if isinstance(els, list) else None
    if r.lower().startswith("@css:"):
        r = r[5:]
    segs = [s for s in re.split(r"@(?![\[(])", r) if s]
    cur = [doc.tree]
    for seg in segs:
        sel, mode, param = parse_index(seg)
        nxt = []
        for c in cur:
            try:
                els = c.xpath(selector_to_xpath(sel))
            except Exception:
                els = []
            if not els:
                try:
                    els = c.xpath(selector_to_xpath(sel, root_self=True))
                except Exception:
                    els = []
            if mode:
                els = _apply_index(els, mode, param)
            nxt.extend(els)
        if not nxt:
            return []
        cur = nxt[:400]
    return list(reversed(cur)) if rev else cur


SPLIT_ALT = re.compile(r"\|\|")


def eval_rule(rule, ctx: dict, doc):
    """顶层求值：处理 || / && / %% / {{}} / ## 正则替换 / 变量插值。"""
    if rule is None:
        return []
    if not isinstance(rule, str):
        return []
    rule = rule.strip()
    if not rule:
        return []
    if rule.startswith("@js:") or rule.startswith("<js>"):
        return _eval_body(rule, ctx, doc)

    rev = False
    if rule.startswith("-") and len(rule) > 1 and not rule.startswith("--"):
        rule, rev = rule[1:].strip(), True

    # 正则替换
    parts = rule.split("##")
    core, subs = parts[0], parts[1:]

    # 变量插值
    core = _interp(core, ctx, doc)

    results = None
    if "||" in core and "@js:" not in core:
        for alt in SPLIT_ALT.split(core):
            r = _eval_body(alt.strip(), ctx, doc)
            if r:
                results = r
                break
        results = results or []
    elif "&&" in core and "@js:" not in core:
        results = []
        for part in core.split("&&"):
            results += _eval_body(part.strip(), ctx, doc)
    elif "%%" in core and "@js:" not in core:
        alt_list = [_eval_body(a.strip(), ctx, doc) for a in core.split("%%")]
        results = []
        for i in range(max((len(a) for a in alt_list), default=0)):
            for a in alt_list:
                if i < len(a):
                    results.append(a[i])
    else:
        results = _eval_body(core, ctx, doc)

    if subs and results:
        for i in range(0, len(subs) - 0, 1):
            pat = subs[i] if i < len(subs) else ""
            if not pat:
                continue
            m = re.fullmatch(r"/?([^/]*)/?([^/]*)", pat, re.S)
            if m:
                rgx, rep = m.group(1), m.group(2)
                if rgx:
                    try:
                        results = [re.sub("(?s)" + rgx, rep.replace("$", "\\"), r) for r in results]
                    except re.error:
                        pass
    results = [r for r in results if r is not None]
    return list(reversed(results)) if rev else results


def _interp(s: str, ctx: dict, doc) -> str:
    def rep(m):
        expr = m.group(1).strip()
        if expr.startswith("java."):
            inner = expr
            if inner.startswith("java.encodeURI("):
                arg = inner[len("java.encodeURI("):-1]
                return urllib.parse.quote(arg.strip().strip('"'))
            return ""
        v = ctx.get(expr)
        if v is None and expr.startswith("$") and isinstance(doc, Doc) and doc.json is not None:
            got = json_path(doc.json, expr)
            v = got[0] if got else ""
        if isinstance(v, (dict, list)):
            return json.dumps(v, ensure_ascii=False)
        return "" if v is None else str(v)
    s = re.sub(r"\{\{\s*([^{}]+?)\s*\}\}", rep, s)
    s = re.sub(r"\$\{\s*(?:book|source)\.(\w+)\s*\}", lambda m: str((ctx.get("book") or {}).get(m.group(1), "")), s)
    return s


def first(rule, ctx, doc) -> str:
    r = eval_rule(rule, ctx, doc)
    return r[0] if r else ""


def join_all(rule, ctx, doc) -> str:
    return "\n".join(eval_rule(rule, ctx, doc))


def strip_text(s: str) -> str:
    if not s:
        return ""
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = htmlmod.unescape(s)
    s = re.sub(r"[ \t\u3000]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


def meaningful_len(s: str) -> int:
    return len(re.sub(r"\s", "", strip_text(s)))
