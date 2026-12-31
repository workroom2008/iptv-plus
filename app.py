#!/usr/bin/env python3
"""iptv-plus: 聚合最新直播源，在本机实测可用后才发布。

- 定时从多个上游源拉取频道列表（默认每 6 小时）
- 逐条实测：拉播放列表 + 第一个分片，能通才保留，按延迟排序
- 网页播放（服务端代理转发，解决跨域/混合内容）+ M3U 订阅 + JSON API
只用 Python 标准库，无第三方依赖。
"""
import base64
import concurrent.futures
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = os.environ.get("APP_VERSION", "1.0.0")
PORT = int(os.environ.get("PORT", "8080"))
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
REFRESH_HOURS = float(os.environ.get("REFRESH_HOURS", "6"))
TEST_CONCURRENCY = int(os.environ.get("TEST_CONCURRENCY", "16"))
TEST_TIMEOUT = float(os.environ.get("TEST_TIMEOUT", "8"))
MAX_LINES = int(os.environ.get("MAX_LINES", "3"))
MAX_CANDIDATES = int(os.environ.get("MAX_CANDIDATES", "10"))
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
DEFAULT_UA = ("Mozilla/5.0 (SMART-TV; Linux; Tizen 6.0) AppleWebKit/537.36 "
              "(KHTML, like Gecko) SamsungBrowser/4.0 TV Safari/537.36")

DEFAULT_SOURCES = [
    ("Guovin IPv4", "https://raw.githubusercontent.com/Guovin/iptv-api/gd/output/ipv4/result.m3u"),
    ("zbds IPv4", "https://live.zbds.top/tv/iptv4.m3u"),
    ("Kimentanm", "https://raw.githubusercontent.com/Kimentanm/aptv/master/m3u/iptv.m3u"),
    ("iptv-org CN", "https://iptv-org.github.io/iptv/countries/cn.m3u"),
    ("fanmingming IPv6", "https://raw.githubusercontent.com/fanmingming/live/main/tv/m3u/ipv6.m3u"),
]
EPG_URL = "http://epg.51zmt.top:8000/e.xml"
SSL_CTX = ssl._create_unverified_context()

state_lock = threading.Lock()
state = {
    "channels": [],          # [{name, group, logo, lines:[{url, latency_ms, source, ua}]}]
    "updated_at": None,
    "refreshing": False,
    "progress": "",
    "sources": [],           # [{name, url, ok, channels, error}]
    "tested": 0,
    "passed": 0,
}


def sources_from_env():
    raw = os.environ.get("IPTV_SOURCES", "").strip()
    if not raw:
        return list(DEFAULT_SOURCES)
    out = []
    for i, url in enumerate(u.strip() for u in raw.split(",") if u.strip()):
        out.append((f"自定义源{i + 1}", url))
    return out


# ---------------- 频道名规范化与分组 ----------------

CCTV_NAMES = {
    "1": "CCTV-1 综合", "2": "CCTV-2 财经", "3": "CCTV-3 综艺",
    "4": "CCTV-4 中文国际", "5": "CCTV-5 体育", "5+": "CCTV-5+ 体育赛事",
    "6": "CCTV-6 电影", "7": "CCTV-7 国防军事", "8": "CCTV-8 电视剧",
    "9": "CCTV-9 纪录", "10": "CCTV-10 科教", "11": "CCTV-11 戏曲",
    "12": "CCTV-12 社会与法", "13": "CCTV-13 新闻", "14": "CCTV-14 少儿",
    "15": "CCTV-15 音乐", "16": "CCTV-16 奥林匹克", "17": "CCTV-17 农业农村",
}
DROP_PATTERNS = [
    r"\[Not 24/7\]", r"\(\d{3,4}[pi]\)", r"(?i)HD$", r"(?i)SD$", r"高清", r"标清",
    r"超清", r"蓝光", r"4K", r"8K", r"\[.*?\]", r"\(.*?\)",
]


def normalize_name(raw):
    name = (raw or "").strip()
    name = name.replace("＋", "+").replace("－", "-").replace("—", "-")
    for pat in DROP_PATTERNS:
        name = re.sub(pat, "", name, flags=re.I)
    name = re.sub(r"\s+", "", name).strip("-_·|")
    m = re.match(r"(?i)CCTV-?(\d+\+?)(.*)$", name)
    if m and m.group(1) in CCTV_NAMES:
        return CCTV_NAMES[m.group(1)]
    m = re.match(r"央视(\d+\+?)(.*)$", name)
    if m and m.group(1) in CCTV_NAMES:
        return CCTV_NAMES[m.group(1)]
    return name


def classify(name, group_title=""):
    g = group_title or ""
    if name.startswith("CCTV") or "央视" in g or name.startswith("CGTN"):
        return "央视"
    if name.endswith("卫视") or "卫视" in g:
        return "卫视"
    if any(k in name + g for k in ("凤凰", "港", "澳", "台", "TVB", "翡翠", "明珠")):
        return "港澳台"
    if any(k in name + g for k in ("电影", "剧场", "轮播", "动漫", "纪录", "少儿", "体育")):
        return "影视轮播"
    return "地方及其他"


GROUP_ORDER = {"央视": 0, "卫视": 1, "港澳台": 2, "影视轮播": 3, "地方及其他": 4}


def channel_sort_key(ch):
    name = ch["name"]
    m = re.match(r"CCTV-(\d+)", name)
    cctv_no = int(m.group(1)) if m else 999
    return (GROUP_ORDER.get(ch["group"], 9), cctv_no, name)


# ---------------- M3U 解析 ----------------

ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')


def parse_m3u(text, source_name=""):
    channels = []
    name, logo, group, ua, referer = "", "", "", "", ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("#EXTINF"):
            attrs = dict(ATTR_RE.findall(line))
            logo = attrs.get("tvg-logo", "")
            group = attrs.get("group-title", "")
            name = line.rsplit(",", 1)[-1].strip()
        elif line.startswith("#EXTVLCOPT:http-user-agent="):
            ua = line.split("=", 1)[1].strip()
        elif line.startswith("#EXTVLCOPT:http-referrer="):
            referer = line.split("=", 1)[1].strip()
        elif line.startswith("http://") or line.startswith("https://"):
            if name:
                channels.append({
                    "name": normalize_name(name),
                    "raw_name": name,
                    "group_title": group,
                    "logo": logo,
                    "url": line,
                    "ua": ua,
                    "referer": referer,
                    "source": source_name,
                })
            name, logo, group, ua, referer = "", "", "", "", ""
    return [c for c in channels if c["name"]]


# ---------------- 拉取与实测 ----------------

def http_get(url, timeout=TEST_TIMEOUT, ua="", referer="", max_bytes=262144):
    req = urllib.request.Request(url, headers={
        "User-Agent": ua or DEFAULT_UA,
        **({"Referer": referer} if referer else {}),
    })
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
        return resp.status, resp.geturl(), resp.headers.get_content_type(), resp.read(max_bytes)


def fetch_source(name, url):
    last_error = ""
    for attempt in range(2):
        try:
            _, _, _, body = http_get(url, timeout=15, max_bytes=8 * 1024 * 1024)
            channels = parse_m3u(body.decode("utf-8", errors="ignore"), name)
            if channels:
                return {"name": name, "url": url, "ok": True,
                        "channels": len(channels), "error": ""}, channels
            last_error = "解析出 0 个频道"
        except Exception as e:  # noqa: BLE001
            last_error = f"{type(e).__name__}: {e}"[:200]
        time.sleep(2 * (attempt + 1))
    return {"name": name, "url": url, "ok": False, "channels": 0,
            "error": last_error}, []


def first_segment_url(playlist_text, base_url):
    for line in playlist_text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            return urllib.parse.urljoin(base_url, line)
    return None


TS_STREAM_TYPES = {
    0x1B: "h264", 0x24: "h265", 0x42: "avs", 0xD2: "avs2",
    0x0F: "aac", 0x11: "aac", 0x03: "mp3", 0x04: "mp3",
    0x81: "ac3", 0x87: "eac3", 0x06: "private",
}


def probe_ts_codecs(data):
    """解析 TS 的 PAT/PMT，返回 (编码集合, 节目数)。浏览器只认 h264+aac 单节目。"""
    if len(data) < 188 or data[0] != 0x47:
        return set(), 0
    pmt_pids, codecs = set(), set()
    for off in range(0, len(data) - 187, 188):
        pkt = data[off:off + 188]
        if pkt[0] != 0x47:
            continue
        pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
        payload_start = pkt[1] & 0x40
        adaptation = (pkt[3] >> 4) & 0x3
        pos = 4
        if adaptation in (2, 3):
            pos += 1 + pkt[4]
        if adaptation == 2 or pos >= 188:
            continue
        if payload_start:
            pos += 1 + pkt[pos]
        if pos >= 188:
            continue
        payload = pkt[pos:]
        if pid == 0 and payload and payload[0] == 0x00:  # PAT
            section_length = ((payload[1] & 0x0F) << 8) | payload[2]
            end = min(3 + section_length - 4, len(payload))
            for i in range(8, end - 3, 4):
                program = (payload[i] << 8) | payload[i + 1]
                if program:
                    pmt_pids.add(((payload[i + 2] & 0x1F) << 8) | payload[i + 3])
        elif pid in pmt_pids and payload and payload[0] == 0x02:  # PMT
            section_length = ((payload[1] & 0x0F) << 8) | payload[2]
            end = min(3 + section_length - 4, len(payload))
            if end < 12:
                continue
            program_info_length = ((payload[10] & 0x0F) << 8) | payload[11]
            i = 12 + program_info_length
            while i + 5 <= end:
                stream_type = payload[i]
                es_info_length = ((payload[i + 3] & 0x0F) << 8) | payload[i + 4]
                if stream_type in TS_STREAM_TYPES:
                    codecs.add(TS_STREAM_TYPES[stream_type])
                i += 5 + es_info_length
    return codecs, len(pmt_pids)


def browser_friendly(line):
    codecs = set(line.get("codecs", []))
    return "h264" in codecs and "aac" in codecs and line.get("programs", 1) <= 1


def test_stream(cand):
    """实测一条线路：播放列表可达且第一个分片能下到数据才算可用。"""
    start = time.time()
    try:
        status, final_url, ctype, body = http_get(
            cand["url"], ua=cand.get("ua", ""), referer=cand.get("referer", ""))
        if status != 200 or not body:
            return None
        text = body.decode("utf-8", errors="ignore")
        if "#EXTM3U" in text or "#EXT-X" in text:
            seg = first_segment_url(text, final_url)
            if not seg:
                return None
            # 变体列表再进一层
            if "#EXT-X-STREAM-INF" in text:
                s2, f2, _, b2 = http_get(seg, ua=cand.get("ua", ""),
                                         referer=cand.get("referer", ""))
                if s2 != 200:
                    return None
                seg = first_segment_url(b2.decode("utf-8", errors="ignore"), f2)
                if not seg:
                    return None
            seg_start = time.time()
            s3, _, _, b3 = http_get(seg, ua=cand.get("ua", ""),
                                    referer=cand.get("referer", ""),
                                    max_bytes=262144)
            if s3 != 200 or len(b3) < 1024:
                return None
            # 分片下载速度太慢的线路播起来必卡，直接淘汰
            kbps = int(len(b3) * 8 / max(time.time() - seg_start, 0.01) / 1000)
            if kbps < 800:
                return None
            codecs, programs = probe_ts_codecs(b3)
        elif len(body) < 1024:
            return None
        return {**cand, "latency_ms": int((time.time() - start) * 1000),
                "kbps": locals().get("kbps", 0),
                "codecs": sorted(locals().get("codecs", [])),
                "programs": locals().get("programs", 0)}
    except Exception:  # noqa: BLE001
        return None


def merge_candidates(all_channels):
    """按规范化频道名合并，URL 去重，每频道限制待测线路数。"""
    by_name = {}
    seen_urls = set()
    for c in all_channels:
        if any(k in c["name"] for k in ("支持作者", "公众号", "微信", "扫码", "打赏")):
            continue
        if c["url"] in seen_urls:
            continue
        seen_urls.add(c["url"])
        entry = by_name.setdefault(c["name"], {
            "name": c["name"],
            "group": classify(c["name"], c.get("group_title", "")),
            "logo": c.get("logo", ""),
            "candidates": [],
        })
        if not entry["logo"] and c.get("logo"):
            entry["logo"] = c["logo"]
        entry["candidates"].append(c)
    for entry in by_name.values():
        # 按来源轮询取候选，避免上限内全是某一个源的死线路；IPv6 排后
        by_source = {}
        for c in entry["candidates"]:
            by_source.setdefault(c["source"], []).append(c)
        picked = []
        while len(picked) < MAX_CANDIDATES and any(by_source.values()):
            for queue in by_source.values():
                if queue and len(picked) < MAX_CANDIDATES:
                    picked.append(queue.pop(0))
        picked.sort(key=lambda c: "[" in c["url"])
        entry["candidates"] = picked
    return sorted(by_name.values(), key=channel_sort_key)


def publish(channels, sources_meta, tested, passed, progress=""):
    channels = sorted(channels, key=channel_sort_key)
    with state_lock:
        state["channels"] = channels
        state["sources"] = sources_meta
        state["tested"] = tested
        state["passed"] = passed
        state["progress"] = progress
        if not progress:
            state["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    save_state()


def save_state():
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with state_lock:
            snapshot = {k: state[k] for k in
                        ("channels", "updated_at", "sources", "tested", "passed")}
        tmp = DATA_DIR / "state.json.tmp"
        tmp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
        tmp.replace(DATA_DIR / "state.json")
    except Exception as e:  # noqa: BLE001
        print(f"[iptv-plus] 保存状态失败: {e}", flush=True)


def load_state():
    try:
        data = json.loads((DATA_DIR / "state.json").read_text(encoding="utf-8"))
        with state_lock:
            state.update({k: data.get(k, state[k]) for k in
                          ("channels", "updated_at", "sources", "tested", "passed")})
        print(f"[iptv-plus] 已载入缓存: {len(state['channels'])} 个频道 "
              f"(更新于 {state['updated_at']})", flush=True)
    except Exception:  # noqa: BLE001
        pass


def refresh():
    with state_lock:
        if state["refreshing"]:
            return False
        state["refreshing"] = True
        state["progress"] = "正在拉取上游源…"
    try:
        sources_meta, all_channels = [], []
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda nu: fetch_source(*nu),
                                    sources_from_env()))
        for meta, channels in results:
            sources_meta.append(meta)
            all_channels.extend(channels)
            print(f"[iptv-plus] 源 {meta['name']}: "
                  f"{'OK' if meta['ok'] else '失败'} "
                  f"{meta['channels']} 条 {meta['error']}", flush=True)
        with state_lock:
            previous = {c["name"]: c for c in state["channels"]}
        for name, ch in previous.items():
            for line in ch.get("lines", []):
                all_channels.insert(0, {
                    "name": name, "url": line["url"],
                    "source": line.get("source", "上次可用"),
                    "logo": ch.get("logo", ""), "group_title": ch.get("group", ""),
                    "ua": line.get("ua", ""), "referer": line.get("referer", ""),
                })
        merged = merge_candidates(all_channels)
        total_candidates = sum(len(e["candidates"]) for e in merged)
        print(f"[iptv-plus] 合并后 {len(merged)} 个频道, 待测 {total_candidates} 条线路",
              flush=True)

        # 央视/卫视优先测，边测边发布，首屏不用等全部测完
        published, tested, passed = [], 0, 0
        batch_size = 60
        for i in range(0, len(merged), batch_size):
            batch = merged[i:i + batch_size]
            jobs = [c for e in batch for c in e["candidates"]]
            results = {}
            with concurrent.futures.ThreadPoolExecutor(TEST_CONCURRENCY) as pool:
                for cand, result in zip(jobs, pool.map(test_stream, jobs)):
                    tested += 1
                    if result:
                        passed += 1
                        results.setdefault(cand["name"], []).append(result)
            for entry in batch:
                # 浏览器能播的（h264+aac 单节目）排前面，再按延迟
                lines = sorted(results.get(entry["name"], []),
                               key=lambda r: (not browser_friendly(r),
                                              -r.get("kbps", 0)))[:MAX_LINES]
                if lines:
                    published.append({
                        "name": entry["name"], "group": entry["group"],
                        "logo": entry["logo"],
                        "lines": [{"url": l["url"], "latency_ms": l["latency_ms"],
                                   "kbps": l.get("kbps", 0),
                                   "codecs": l.get("codecs", []),
                                   "programs": l.get("programs", 0),
                                   "source": l["source"], "ua": l.get("ua", ""),
                                   "referer": l.get("referer", "")} for l in lines],
                    })
            progress = f"实测中 {min(i + batch_size, len(merged))}/{len(merged)} 个频道"
            # 已有完整列表时不发布半成品，避免刷新期间频道数暴跌；
            # 首次启动没有缓存才边测边出
            with state_lock:
                has_existing = bool(state["channels"]) and state["updated_at"]
            if has_existing:
                with state_lock:
                    state["progress"] = progress
            else:
                publish(published, sources_meta, tested, passed, progress=progress)
        published_names = {c["name"] for c in published}
        retry_entries = [e for e in merged if e["name"] not in published_names]
        if retry_entries:
            print(f"[iptv-plus] 复测 {len(retry_entries)} 个首轮全灭频道", flush=True)
            with state_lock:
                state["progress"] = f"复测 {len(retry_entries)} 个频道…"
            jobs = [c for e in retry_entries for c in e["candidates"]]
            results = {}
            with concurrent.futures.ThreadPoolExecutor(8) as pool:
                for cand, result in zip(jobs, pool.map(test_stream, jobs)):
                    tested += 1
                    if result:
                        passed += 1
                        results.setdefault(cand["name"], []).append(result)
            for entry in retry_entries:
                lines = sorted(results.get(entry["name"], []),
                               key=lambda r: (not browser_friendly(r),
                                              -r.get("kbps", 0)))[:MAX_LINES]
                if lines:
                    published.append({
                        "name": entry["name"], "group": entry["group"],
                        "logo": entry["logo"],
                        "lines": [{"url": l["url"], "latency_ms": l["latency_ms"],
                                   "kbps": l.get("kbps", 0),
                                   "codecs": l.get("codecs", []),
                                   "programs": l.get("programs", 0),
                                   "source": l["source"], "ua": l.get("ua", ""),
                                   "referer": l.get("referer", "")} for l in lines],
                    })
        publish(published, sources_meta, tested, passed)
        print(f"[iptv-plus] 刷新完成: {len(published)} 个可用频道, "
              f"测 {tested} 条通 {passed} 条", flush=True)
        return True
    finally:
        with state_lock:
            state["refreshing"] = False
            state["progress"] = ""


def refresh_loop():
    while True:
        try:
            refresh()
        except Exception as e:  # noqa: BLE001
            print(f"[iptv-plus] 刷新异常: {e}", flush=True)
        time.sleep(max(REFRESH_HOURS, 0.25) * 3600)


# ---------------- 代理转发（网页播放解决跨域） ----------------

def b64e(s):
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode()


def proxy_url(url, ua="", referer=""):
    q = f"/proxy?u={b64e(url)}"
    if ua:
        q += f"&ua={b64e(ua)}"
    if referer:
        q += f"&ref={b64e(referer)}"
    return q


def rewrite_playlist(text, base_url, ua="", referer=""):
    out = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            def repl(m):
                return 'URI="' + proxy_url(
                    urllib.parse.urljoin(base_url, m.group(1)), ua, referer) + '"'
            out.append(re.sub(r'URI="([^"]+)"', repl, line))
        elif stripped:
            out.append(proxy_url(urllib.parse.urljoin(base_url, stripped), ua, referer))
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def build_m3u(use_proxy=False, host=""):
    with state_lock:
        channels = list(state["channels"])
    lines = [f'#EXTM3U x-tvg-url="{EPG_URL}"']
    for ch in channels:
        for idx, line in enumerate(ch["lines"]):
            suffix = "" if idx == 0 else f" 线路{idx + 1}"
            lines.append(
                f'#EXTINF:-1 tvg-name="{ch["name"]}" tvg-logo="{ch["logo"]}" '
                f'group-title="{ch["group"]}",{ch["name"]}{suffix}')
            if line.get("ua"):
                lines.append(f'#EXTVLCOPT:http-user-agent={line["ua"]}')
            if line.get("referer"):
                lines.append(f'#EXTVLCOPT:http-referrer={line["referer"]}')
            if use_proxy:
                lines.append(f'http://{host}' + proxy_url(
                    line["url"], line.get("ua", ""), line.get("referer", "")))
            else:
                lines.append(line["url"])
    return "\n".join(lines) + "\n"


STATIC_DIR = Path(__file__).parent / "static"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def send_body(self, body, content_type, status=200, extra=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path, query = parsed.path, urllib.parse.parse_qs(parsed.query)
        try:
            if path in ("/", "/index.html"):
                self.send_body((STATIC_DIR / "index.html").read_bytes(),
                               "text/html; charset=utf-8")
            elif path == "/static/hls.min.js":
                self.send_body((STATIC_DIR / "hls.min.js").read_bytes(),
                               "application/javascript",
                               extra={"Cache-Control": "public, max-age=86400"})
            elif path in ("/live.m3u", "/MyTVlist.m3u8", "/iptv.m3u"):
                use_proxy = query.get("proxy", ["0"])[0] == "1"
                self.send_body(build_m3u(use_proxy, self.headers.get("Host", "")),
                               "application/vnd.apple.mpegurl; charset=utf-8")
            elif path == "/api/channels":
                with state_lock:
                    data = {"channels": state["channels"],
                            "updated_at": state["updated_at"],
                            "refreshing": state["refreshing"],
                            "progress": state["progress"]}
                self.send_body(json.dumps(data, ensure_ascii=False),
                               "application/json; charset=utf-8")
            elif path == "/api/status":
                with state_lock:
                    data = {"version": VERSION,
                            "channels": len(state["channels"]),
                            "updated_at": state["updated_at"],
                            "refreshing": state["refreshing"],
                            "progress": state["progress"],
                            "tested": state["tested"], "passed": state["passed"],
                            "sources": state["sources"],
                            "refresh_hours": REFRESH_HOURS}
                self.send_body(json.dumps(data, ensure_ascii=False),
                               "application/json; charset=utf-8")
            elif path == "/healthz":
                self.send_body("ok", "text/plain")
            elif path == "/proxy":
                self.handle_proxy(query)
            else:
                self.send_body("not found", "text/plain", status=404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            try:
                self.send_body(f"error: {e}", "text/plain", status=502)
            except Exception:  # noqa: BLE001
                pass

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/refresh":
            if ADMIN_TOKEN and self.headers.get("X-Admin-Token") != ADMIN_TOKEN:
                self.send_body(json.dumps({"ok": False, "error": "需要 ADMIN_TOKEN"}),
                               "application/json", status=403)
                return
            started = not state["refreshing"]
            if started:
                threading.Thread(target=refresh, daemon=True).start()
            self.send_body(json.dumps({"ok": True, "started": started}),
                           "application/json")
        else:
            self.send_body("not found", "text/plain", status=404)

    def handle_proxy(self, query):
        url = b64d(query["u"][0])
        ua = b64d(query["ua"][0]) if "ua" in query else ""
        referer = b64d(query["ref"][0]) if "ref" in query else ""
        if not url.startswith(("http://", "https://")):
            self.send_body("bad url", "text/plain", status=400)
            return
        req = urllib.request.Request(url, headers={
            "User-Agent": ua or DEFAULT_UA,
            **({"Referer": referer} if referer else {}),
            **({"Range": self.headers["Range"]} if self.headers.get("Range") else {}),
        })
        with urllib.request.urlopen(req, timeout=15, context=SSL_CTX) as resp:
            ctype = resp.headers.get_content_type()
            final_url = resp.geturl()
            peek = resp.read(4096)
            is_playlist = (b"#EXTM3U" in peek or b"#EXT-X" in peek
                           or "mpegurl" in ctype)
            if is_playlist:
                text = (peek + resp.read()).decode("utf-8", errors="ignore")
                self.send_body(rewrite_playlist(text, final_url, ua, referer),
                               "application/vnd.apple.mpegurl")
                return
            self.send_response(resp.status)
            self.send_header("Content-Type", ctype or "video/mp2t")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-cache")
            length = resp.headers.get("Content-Length")
            if length:
                self.send_header("Content-Length", length)
            else:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(peek)
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)


def main():
    load_state()
    threading.Thread(target=refresh_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"[iptv-plus] v{VERSION} 监听 :{PORT}, 每 {REFRESH_HOURS} 小时刷新", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
