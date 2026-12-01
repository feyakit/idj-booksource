# idj-booksource · iDuanJu 书源订阅源

给 **[iDuanJu](https://github.com/feyakit/iDuanJu)**（及任何兼容 Legado 的阅读器）用的小说书源订阅。

本仓只做三件事：**镜像公开合集 → 逐条跑四步验证 → 只把真的能看的源放进 `curated.json`**。
仓里只有规则 JSON，**不抓存任何正文**。

## 一键导入

在 App 里：**小说 → 书源 → 右上「+」→ 粘贴地址 → 导入书源**。

| 用途 | 地址（按顺序试，第一条不通换下一条） |
|---|---|
| 全部可用源 | `https://raw.githubusercontent.com/feyakit/idj-booksource/main/curated.json` |
| 只导成人向 | `https://raw.githubusercontent.com/feyakit/idj-booksource/main/curated-adult.json` |
| GitHub 慢/被墙时 | `https://ghfast.top/https://raw.githubusercontent.com/feyakit/idj-booksource/main/curated.json` |
| Pages（浏览器能开就行） | `https://feyakit.github.io/idj-booksource/curated.json` |
| 完整验证报告 | `https://feyakit.github.io/idj-booksource/data/report.json` |
| 网页版入口 | `https://feyakit.github.io/idj-booksource/` |

> 实机经验（小米9 / MIUI 12.5，2026-12）：同一个 `feyakit.github.io` 地址用 curl 能 3.7s 拉下来，
> 但粘进 App 会直接报 `timeout`（App 自己的请求超时更短、TLS 握手更慢）。**首选 raw.githubusercontent**，
> 不通再用 `ghfast.top` 中转；`cdn.jsdelivr.net/gh/...@main/...` 也能用，但会缓存约 12 小时，换版本后不立刻生效。

## 验证口径（四步）

每条源都必须走完，缺一步就进 `rejected.json`：

1. **搜索**：用关键词真搜，且结果里必须能看到关键词（防止站点忽略关键词、返回同一批推荐书）
2. **详情**：进书籍页取到书名 + 简介
3. **目录**：解析出 ≥ 10 章
4. **正文**：抽章节正文（去掉标签后）> 500 字

关键词三类（命中任一即继续跑完四步，全部关键词的命中情况都会记录）：

| 类别 | 关键词 |
|---|---|
| 成人向 | 金鳞岂是池中物、门房老秦 |
| 普通网文 | 诡秘之主、剑来 |
| 冷门玄幻 | 蛊真人 |

失败分类：`DEAD` 站点已死 · `BLOCKED_CF` Cloudflare/人机验证 · `BLOCKED_LOGIN` 要登录/付费 ·
`NO_RESULT` 搜索解析不出书（规则过期或站小）· `RULE_STALE` 规则过期 · `SHORT` 正文被截断 ·
`TIMEOUT`/`ERROR` 验证超时/出错。

## 成人向

`curated.json` 里同时包含成人向与普通源，**每一条都带 `"adult": true/false`**（同一个字段在 `curated.meta.json` 里也有），
`bookSourceGroup` 里也带「成人」分组，导入后可以按分组筛选。只想导成人向就用 `curated-adult.json`。


## 成人向可用源（本轮实测）

四步全过、并且**搜索结果里真的出现这几个书名**的源（结果名含关键词才算，站点回显关键词但给别的书的假命中已剔除）：

| 书源 | 站点 | 能搜到 | 目录 | 正文 | 要登录 |
|---|---|---|---|---|---|
| 天式从横 | m.po18wx.com | 《金鳞岂是池中物》1 条、《诡秘之主》7 条 | 125 章 | 12702 字 | 否 |
| 新御书屋6 | m.yushuwu.club | 《金鳞岂是池中物》1 条、《诡秘之主》6 条 | 126 章 | 12700 字 | 否 |
| 搜小说网 | wap.sou78.com | 《金鳞岂是池中物》1 条、《诡秘之主》7 条、《蛊真人》1 条 | 20 章 | 12689 字 | 否 |
| 琦书网啦1 | www.7shuwu.org | 《金鳞岂是池中物》2 条、《诡秘之主》12 条、《蛊真人》3 条 | 20 章 | 3945 字 | 否 |
| ㊣飞卢小说 | b.faloo.com | 《金鳞岂是池中物》2 条、《诡秘之主》11 条、《蛊真人》11 条 | 15 章 | 1920 字 | 否 |

另有 6 条成人向源（PO18 系列 / 御书屋系列 / 耽美小说 / 寂寞书库 等）四步能过、能搜到《诡秘之主》等，
但**搜不到《金鳞》**，全部列在 `curated-adult.json` 里。

⚠️ 还有 **40 条源搜索能返回《金鳞岂是池中物》，但详情/目录/正文走不通**（`rejected.json` 里 `RULE_STALE`）——
这正是成人站「搜得到、正文要登录/要积分」的典型情况，没有计入可用。

注：`m.po18wx.com`、`m.yushuwu.club` 这两个站点的正文是站点自身 HTML（含少量站点提示语），阅读器里能正常显示小说文字。

## 目录

```
upstream/            各合集原样镜像（不改一个字节）+ sources.json 记录来源/条数/抓取时间/sha256
curated.json         四步全过，App 导入用
curated-adult.json   四步全过且属成人向
curated.meta.json    上面两份的元数据（成人标记、命中关键词、章数、正文字数）
rejected.json        未通过 + 原因（不删源，便于复查哪条复活了）
data/report.json     每条候选的完整验证记录
data/summary.json    统计（网页版用）
scripts/legado.py    Legado 规则的 HTTP 侧解析子集
scripts/verify.py    四步验证
scripts/rebuild.py   不重跑验证，用已有 report.jsonl 重建 curated（改名/成人标记改了以后用）
scripts/sync.py      拉上游 + 跑验证 + 重建 curated
index.html           Pages 入口
```

## 自动刷新

`.github/workflows/sync.yml` 每天 UTC 19:37 重拉上游合集、重跑验证、重建 `curated.json` 并提交。
上游挂掉时沿用仓内旧文件，不会把订阅清空。

## 已知限制（别当 bug）

- 验证是 **HTTP 层**：`@js:` 规则里的 `java.getString()/getElements()` 无法复现，这类源可能被误判为
  `RULE_STALE`；要登录、要验证码、要 JS 渲染的站点同样过不了。**「没进 curated」≠「一定不能用」**，
  `rejected.json` 里带 `RULE_STALE` 的仍值得在 App 里手动试一次。
- 源站会随时改版、跑路；本仓每天重跑，`curated.json` 是当天的结论，不是永久保证。
- 只做小说（`bookSourceType=0`）；漫画/听书/影视/音乐源不在范围内。

## 版权

`scripts/` 与文档 MIT。`upstream/`、`curated.json` 里的规则 JSON 版权归各合集作者
（YCK / Yiove / luanmuc 等），本仓只做镜像与筛选；不含任何正文内容。详见 `NOTICE.md`。
