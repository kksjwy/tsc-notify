#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
唐山学院官网通知监控 -> 微信推送

只用 Python 标准库，不需要 pip install。
由 GitHub Actions 定时调用（见 .github/workflows/notify.yml）。

环境变量（至少配一个推送通道）：
  PUSHPLUS_TOKEN        PushPlus 令牌，主推通道
  SERVERCHAN_SENDKEY    Server酱 SendKey，备用
  WECOM_WEBHOOK         企业微信群机器人 Webhook，备用

调试用：
  DRY_RUN=1      只打印、不真发
  TEST_MODE=1    发一条测试消息
  SEED_ONLY=1    只用当前列表初始化「已读」，不推送
"""

import html as html_mod
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=8))
ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(ROOT, "config.json")
STATE_PATH = os.path.join(ROOT, "state.json")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MAX_SEEN = 800          # 记住最近多少条已读 ID
FAIL_ALERT_AFTER = 3    # 连续失败几次才报警


def log(*args):
    print(*args, flush=True)


# ---------------------------------------------------------------- 网络

def http_get(url, timeout=25, retries=3):
    """GET 一个 URL 返回 bytes。失败重试；证书链不全时降级重试一次。"""
    last_err = None
    for attempt in range(retries):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except ssl.SSLCertVerificationError as exc:
            # 部分校园网/代理会破坏证书链，这里按「拿公开页面」的用途降级处理
            log(f"! TLS 证书校验失败，改用不校验证书重试：{exc}")
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            try:
                with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                    return resp.read()
            except Exception as exc2:  # noqa: BLE001
                last_err = exc2
        except Exception as exc:  # noqa: BLE001
            last_err = exc

        log(f"! 第 {attempt + 1}/{retries} 次请求失败：{type(last_err).__name__}: {last_err}")
        if attempt < retries - 1:
            time.sleep(3 * (attempt + 1))

    raise RuntimeError(f"请求失败：{url} -> {last_err}")


def decode_html(raw):
    """这个网站群系统大量页面是 GBK，先看 meta 再决定解码方式。"""
    m = re.search(rb"charset=[\"']?([\w-]+)", raw[:3000], re.I)
    enc = m.group(1).decode("ascii", "ignore") if m else "utf-8"
    if enc.lower() in ("gb2312", "gbk", "gb18030"):
        enc = "gb18030"
    try:
        return raw.decode(enc, "replace")
    except LookupError:
        return raw.decode("utf-8", "replace")


# ---------------------------------------------------------------- 解析

def _clean(text):
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_mod.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_list(page_html, base, col_id=None):
    """
    解析通知列表页。返回 [{id, title, summary, date, url}]。

    唐山学院这套网站群 CMS 各子站模板不一样，但文章链接长得一样：
        /col/<栏目ID>/<年>/<月>/<日>/<毫秒时间戳>.html
    所以不去猜 DOM 结构，只按链接特征取，再用锚点文本/title 属性拿标题。

    col_id 用于过滤：只认当前栏目的文章，避免把侧边栏别的栏目的稿子混进来。
    """
    items = {}
    want = f"/col/{col_id}/" if col_id else "/col/"
    id_re = re.compile(r"/col/\d+/(\d{4})/(\d{1,2})/(\d{1,2})/(\d+)\.html$")

    for a in re.finditer(r"<a\b([^>]*)>(.*?)</a>", page_html, re.S | re.I):
        attrs, inner = a.group(1), a.group(2)
        href_m = re.search(r"href\s*=\s*[\"']([^\"']+)[\"']", attrs, re.I)
        if not href_m:
            continue
        href = href_m.group(1).strip()
        if not href or href.startswith(("javascript:", "#", "mailto:")):
            continue

        full = urllib.parse.urljoin(base.rstrip("/") + "/", href)
        if want not in full:
            continue
        m = id_re.search(full)
        if not m:
            continue
        aid = m.group(4)
        if aid in items:
            continue

        title_attr = re.search(r"title\s*=\s*[\"']([^\"']*)[\"']", attrs, re.I)
        text = _clean(inner)
        title = _clean(title_attr.group(1)) if title_attr else ""
        # title 属性通常是完整标题；锚文本可能被截断成「...」
        if len(title) < len(text):
            title = text
        title = re.sub(r"^(?:\[?置顶\]?\s*)", "", title).strip()
        if len(title) < 6 or "更多" in title[:4]:
            continue

        # 日期：优先锚点里显式写的（如 <span>2026-11-02</span>），否则用 URL 里的发布时间
        dm = re.search(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})", _clean(inner))
        if dm:
            date = f"{dm.group(1)}-{int(dm.group(2)):02d}-{int(dm.group(3)):02d}"
        else:
            date = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"

        items[aid] = {
            "id": int(aid),
            "title": title,
            "summary": "",
            "date": date,
            "url": full if full.startswith("http") else base.rstrip("/") + full,
        }

    # 通知公告那套模板有摘要，顺手补上（失败也无所谓）
    for sm in re.finditer(
        r"<h3[^>]*>\s*<a[^>]+href=\"[^\"]*/(\d+)\.html\"[^>]*>.*?</a>\s*</h3>\s*<p>\s*<a[^>]*>(.*?)</a>",
        page_html,
        re.S | re.I,
    ):
        if sm.group(1) in items:
            items[sm.group(1)]["summary"] = _clean(sm.group(2))[:90]

    return sorted(items.values(), key=lambda x: x["id"], reverse=True)


def collect(cfg):
    """抓取所有配置的通知栏目，合并去重。返回 (items, 失败列表, 各栏目是否成功)。"""
    found = {}
    errors = []
    status = {}
    for src in cfg["sources"]:
        name = src.get("name") or src["url"]
        col = re.search(r"/col/(\d+)/", src["url"])
        try:
            raw = http_get(src["url"])
            page = decode_html(raw)
            got = parse_list(page, src.get("base", ""), col.group(1) if col else None)
            if len(got) < 2:
                raise RuntimeError(f"只解析到 {len(got)} 条，页面结构可能变了")
            for it in got:
                it["source"] = name
                found.setdefault(it["id"], it)
            status[name] = True
            log(f"✓ {name}：{len(got)} 条（最新 {got[0]['date']} ｜ {got[0]['title'][:28]}）")
        except Exception as exc:  # noqa: BLE001
            log(f"✗ {name}：{exc}")
            errors.append(f"{name}: {exc}")
            status[name] = False

    if not found:
        raise RuntimeError("所有栏目都没抓到内容：" + "；".join(errors))
    return list(found.values()), errors, status


# ---------------------------------------------------------------- 推送

def _post_json(url, payload, timeout=25):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": UA},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def send_pushplus(token, title, content):
    res = _post_json(
        "https://www.pushplus.plus/send",
        {"token": token, "title": title, "content": content, "template": "html"},
    )
    data = json.loads(res)
    if data.get("code") != 200:
        raise RuntimeError(f"PushPlus 返回异常：{res[:200]}")
    return f"PushPlus ok {data.get('data', '')[:12]}"


def send_serverchan(sendkey, title, content):
    body = urllib.parse.urlencode({"title": title, "desp": content}).encode("utf-8")
    req = urllib.request.Request(
        f"https://sctapi.ftqq.com/{sendkey}.send",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": UA},
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    if data.get("code") not in (0, 200):
        raise RuntimeError(f"Server酱返回异常：{data}")
    return "Server酱 ok"


def send_wecom(webhook, title, content):
    """企业微信群机器人：markdown 内容上限 4096 字节。"""
    md = f"**{title}**\n{content}"
    if len(md.encode("utf-8")) > 3800:
        md = md.encode("utf-8")[:3700].decode("utf-8", "ignore") + "…"
    res = _post_json(webhook, {"msgtype": "markdown", "markdown": {"content": md}})
    data = json.loads(res)
    if data.get("errcode") != 0:
        raise RuntimeError(f"企业微信返回异常：{res[:200]}")
    return "企业微信 ok"


def channels(cfg):
    chans = []
    token = os.environ.get("PUSHPLUS_TOKEN", "").strip()
    if token:
        chans.append(("PushPlus", lambda t, c: send_pushplus(token, t, c)))
    key = os.environ.get("SERVERCHAN_SENDKEY", "").strip()
    if key:
        chans.append(("Server酱", lambda t, c: send_serverchan(key, t, c)))
    hook = os.environ.get("WECOM_WEBHOOK", "").strip()
    if hook:
        chans.append(("企业微信", lambda t, c: send_wecom(hook, t, c)))
    return chans


def push(cfg, title, content, dry_run):
    chans = channels(cfg)
    if dry_run:
        log("---- DRY RUN，以下内容本应推送 ----")
        log(title)
        log(content)
        log("----------------------------------")
        return
    if not chans:
        raise RuntimeError(
            "没有配置任何推送通道。请在 Secrets 里加 PUSHPLUS_TOKEN（或 SERVERCHAN_SENDKEY / WECOM_WEBHOOK）"
        )
    ok = 0
    for name, fn in chans:
        try:
            log(f"→ {name}：{fn(title, content)}")
            ok += 1
        except Exception as exc:  # noqa: BLE001
            log(f"→ {name} 失败：{exc}")
    if ok == 0:
        raise RuntimeError("所有推送通道都失败了")


def build_message(new_items):
    """把新增通知拼成 PushPlus 的 HTML。"""
    n = len(new_items)
    srcs = {it["source"] for it in new_items}
    label = next(iter(srcs)) if len(srcs) == 1 else "学校"
    title = f"📢 {label} · {n} 条新通知"
    parts = []
    for it in new_items:
        summary = f"<div style=\"color:#666;font-size:13px;margin-top:4px\">{html_mod.escape(it['summary'])}</div>" if it["summary"] else ""
        parts.append(
            "<div style=\"margin:0 0 14px 0\">"
            f"<div style=\"color:#888;font-size:12px\">{html_mod.escape(it['date'])} · {html_mod.escape(it['source'])}</div>"
            f"<div style=\"font-size:16px;line-height:1.5;margin-top:2px\">"
            f"<a href=\"{html_mod.escape(it['url'])}\" style=\"color:#1a5fb4;text-decoration:none\">"
            f"{html_mod.escape(it['title'])}</a></div>{summary}"
            f"<div style=\"font-size:12px;margin-top:4px\"><a href=\"{html_mod.escape(it['url'])}\" style=\"color:#999\">查看原文 →</a></div>"
            "</div>"
        )
    return title, "".join(parts)


# ---------------------------------------------------------------- 状态

def load_state():
    if not os.path.exists(STATE_PATH):
        return {"seen": [], "fail_streak": 0}
    try:
        # utf-8-sig：Windows 记事本/PowerShell 存出来的文件常带 BOM
        with open(STATE_PATH, "r", encoding="utf-8-sig") as f:
            st = json.load(f)
    except Exception:  # noqa: BLE001
        return {"seen": [], "fail_streak": 0}
    st.setdefault("seen", [])
    st.setdefault("fail_streak", 0)
    return st


def save_state(st):
    st["seen"] = st["seen"][-MAX_SEEN:]
    st["last_run"] = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------- 主流程

def main():
    cfg = load_config()
    dry_run = os.environ.get("DRY_RUN", "") == "1"
    test_mode = os.environ.get("TEST_MODE", "").lower() in ("1", "true", "yes")
    seed_only = os.environ.get("SEED_ONLY", "").lower() in ("1", "true", "yes")

    if test_mode:
        push(
            cfg,
            "✅ 唐山学院通知监控 · 连通性测试",
            "<p>收到这条，说明推送链路已经打通。</p><p>之后有新的通知公告，会自动推到这里。</p>",
            dry_run,
        )
        log("测试消息已发送")
        return

    state = load_state()

    try:
        items, errors, status = collect(cfg)
    except Exception as exc:  # noqa: BLE001
        state["fail_streak"] = int(state.get("fail_streak", 0)) + 1
        save_state(state)
        log(f"✗ 抓取失败（连续第 {state['fail_streak']} 次）：{exc}")
        if state["fail_streak"] == FAIL_ALERT_AFTER:
            push(
                cfg,
                "⚠️ 通知监控抓取失败",
                f"<p>已经连续 {FAIL_ALERT_AFTER} 次抓不到学校官网的通知列表。</p>"
                "<p>可能是官网改版、临时维护，或者 GitHub 访问不到学校站点。</p>"
                f"<p style=\"color:#888\">最后错误：{html_mod.escape(str(exc)[:300])}</p>",
                dry_run,
            )
        raise

    if state.get("fail_streak", 0) >= FAIL_ALERT_AFTER:
        push(cfg, "✅ 通知监控已恢复", "<p>抓取重新正常了。</p>", dry_run)
    state["fail_streak"] = 0

    # 单个栏目连续失败：每个栏目只在第 3 次失败时提醒一次，避免刷屏
    src_fail = state.setdefault("src_fail", {})
    broken = []
    for name, ok in status.items():
        if ok:
            src_fail[name] = 0
        else:
            src_fail[name] = int(src_fail.get(name, 0)) + 1
            if src_fail[name] == FAIL_ALERT_AFTER:
                broken.append(name)
    save_state(state)

    if broken:
        push(
            cfg,
            f"⚠️ 栏目「{broken[0]}」抓取失败",
            "<p>这些栏目已经连续 3 次抓不到内容：</p><ul>"
            + "".join(f"<li>{html_mod.escape(n)}</li>" for n in broken)
            + "</ul><p style=\"color:#888\">其他栏目仍在正常监控。多半是官网改版了，需要调整 config.json 里的地址。</p>",
            dry_run,
        )

    seen = set(state["seen"])
    new_items = [it for it in items if it["id"] not in seen]

    if not seen or seed_only:
        # 第一次跑：把当前列表记为已读，避免一上来就推十几条历史通知
        state["seen"] = [it["id"] for it in sorted(items, key=lambda x: x["id"])]
        save_state(state)
        log(f"已初始化：记住 {len(items)} 条历史通知，不推送")
        if not seed_only:
            names = "、".join(s["name"] for s in cfg["sources"])
            push(
                cfg,
                "✅ 唐山学院通知监控已启动",
                f"<p>正在监控：<b>{html_mod.escape(names)}</b></p>"
                f"<p>当前最新一条：{html_mod.escape(items[0]['title'])}（{items[0]['date']}）</p>"
                "<p style=\"color:#888\">以后每 10 分钟检查一次，有新通知就推到这里。</p>",
                dry_run,
            )
        return

    if new_items:
        new_items.sort(key=lambda x: x["id"])
        title, content = build_message(new_items)
        push(cfg, title, content, dry_run)
        log(f"✓ 推送 {len(new_items)} 条新通知")
        state["seen"].extend(it["id"] for it in new_items)
        save_state(state)
    else:
        log("没有新通知")

    if errors:
        log(f"! 本次有栏目失败：{errors}")


def load_config():
    cfg = {
        "sources": [
            {
                "name": "通知公告",
                "url": "https://www.tsc.edu.cn/col/1421216934829/index.html",
                "base": "https://www.tsc.edu.cn",
            }
        ]
    }
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
            cfg.update(json.load(f))
    return cfg

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        log(f"FATAL: {exc}")
        sys.exit(1)
