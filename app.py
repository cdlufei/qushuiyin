# -*- coding: utf-8 -*-
"""
解析去水印 · 本地工作台
零第三方 Web 框架依赖：Python 标准库 http.server + httpx + sqlite3

启动：python app.py  （或双击「启动工作台.bat」）
访问：http://127.0.0.1:8765

设计说明：
- 仅监听 127.0.0.1，数据全部留在本机；
- 解析层采用「多引擎故障转移」：平台专用引擎 -> 通用聚合引擎 -> 本地原生解析；
- 所有上游引擎均可在工作台设置页启停、排序、替换或新增（支持自建 media-parser 等）；
- 下载走本机代理，按平台自动补齐 UA / Referer / Cookie，规避 CDN 防盗链。
"""

import argparse
import gzip
import json
import mimetypes
import os
import random
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = BASE_DIR / "data"
CONFIG_PATH = DATA_DIR / "config.json"
DB_PATH = DATA_DIR / "history.db"
DATA_DIR.mkdir(exist_ok=True)
STATIC_DIR.mkdir(exist_ok=True)

# 手机端下载令牌：服务端先落盘（补齐防盗链头），再以标准附件响应下发给手机
# 避免手机浏览器/微信内置浏览器直连 CDN 流式转发时中断或无反应
DOWNLOAD_TOKENS = {}
TOKEN_LOCK = threading.Lock()

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)

# 平台识别规则（按匹配优先级排序）
PLATFORM_RULES = [
    ("weixin", ["channels.weixin.qq.com", "weixin.qq.com/sph/", "weixin.qq.com/s/", "wx.qlogo.cn", "finder.video.qq.com"]),
    ("xiaohongshu", ["xiaohongshu.com", "xhslink.com", "xhslink.cn", "xhscdn.com"]),
    ("douyin", ["douyin.com", "iesdouyin.com", "douyin.cn", "byteimg.com", "tiktokcdn.com"]),
    ("kuaishou", ["kuaishou.com", "kuaishou.cn", "chenzhongtech.com", "gifshow.com", "kwaicdn.com"]),
    ("bilibili", ["bilibili.com", "b23.tv", "bilivideo.com"]),
    ("weibo", ["weibo.com", "weibo.cn", "sinaimg.cn"]),
    ("toutiao", ["toutiao.com", "ies.toutiao.com", "ixigua.com"]),
    ("tiktok", ["tiktok.com"]),
    ("youtube", ["youtube.com", "youtu.be"]),
]

PLATFORM_LABELS = {
    "douyin": "抖音",
    "kuaishou": "快手",
    "weixin": "视频号",
    "xiaohongshu": "小红书",
    "bilibili": "B站",
    "weibo": "微博",
    "toutiao": "头条",
    "tiktok": "TikTok",
    "youtube": "YouTube",
    "unknown": "未知平台",
}

PLATFORM_COLORS = {
    "douyin": "#161823",
    "kuaishou": "#ff4906",
    "weixin": "#07c160",
    "xiaohongshu": "#ff2442",
}

PLATFORM_REFERER = {
    "douyin": "https://www.douyin.com/",
    "kuaishou": "https://www.kuaishou.com/",
    "weixin": "https://channels.weixin.qq.com/",
    "xiaohongshu": "https://www.xiaohongshu.com/",
    "bilibili": "https://www.bilibili.com/",
    "weibo": "https://weibo.com/",
    "toutiao": "https://www.toutiao.com/",
}

URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+", re.I)

DEFAULT_ENGINES = [
    # 视频号优先走内置原生解析（匿名拿元数据 / 元宝 Cookie 拿无水印直链）
    {"id": "native_wechat_channels", "name": "内置 · 视频号原生解析", "platforms": ["weixin"],
     "url": "", "enabled": True, "priority": 5},
    # 平台专用引擎优先，避免通用聚合源不稳定时误伤
    {"id": "bugpk_douyin", "name": "BugPk · 抖音原画", "platforms": ["douyin"],
     "url": "https://api.bugpk.com/api/douyin?url={url}", "enabled": True, "priority": 10},
    {"id": "bugpk_ksjx", "name": "BugPk · 快手聚合", "platforms": ["kuaishou"],
     "url": "https://api.bugpk.com/api/ksjx?url={url}", "enabled": True, "priority": 10},
    {"id": "bugpk_kuaishou", "name": "BugPk · 快手备用", "platforms": ["kuaishou"],
     "url": "https://api.bugpk.com/api/kuaishou?url={url}", "enabled": True, "priority": 20},
    {"id": "bugpk_xhsjx", "name": "BugPk · 小红书聚合", "platforms": ["xiaohongshu"],
     "url": "https://api.bugpk.com/api/xhsjx?url={url}", "enabled": True, "priority": 10},
    {"id": "bugpk_xhs", "name": "BugPk · 小红书备用", "platforms": ["xiaohongshu"],
     "url": "https://api.bugpk.com/api/xhs?url={url}", "enabled": True, "priority": 20},
    {"id": "bugpk_xhsimg", "name": "BugPk · 小红书图文", "platforms": ["xiaohongshu"],
     "url": "https://api.bugpk.com/api/xhsimg?url={url}", "enabled": True, "priority": 30},
    {"id": "bugpk_wxsph", "name": "BugPk · 微信视频号", "platforms": ["weixin"],
     "url": "https://api.bugpk.com/api/wxsph?url={url}", "enabled": True, "priority": 10},
    {"id": "bugpk_svparse", "name": "BugPk · 聚合2", "platforms": ["douyin", "xiaohongshu"],
     "url": "https://api.bugpk.com/api/svparse?url={url}", "enabled": True, "priority": 40},
    {"id": "bugpk_short_videos", "name": "BugPk · 20+平台通用聚合", "platforms": ["*"],
     "url": "https://api.bugpk.com/api/short_videos?url={url}", "enabled": True, "priority": 50},
    # 自建服务示例（默认关闭，按需启用并修改地址）
    {"id": "self_media_parser", "name": "自建 media-parser（可选）", "platforms": ["*"],
     "url": "http://127.0.0.1:8051/api/v1/parse?url={url}", "enabled": False, "priority": 5},
    # 内置本地原生解析（兜底）
    {"id": "local_native", "name": "内置本地原生解析", "platforms": ["*"],
     "url": "", "enabled": True, "priority": 90},
]

DEFAULT_CONFIG = {
    "port": 8765,
    "download_dir": str(BASE_DIR / "downloads"),
    "auto_save_local": True,
    "auto_clipboard": False,
    "filename_template": "{platform}_{date}_{author}_{title}",
    "proxy": "",
    "cookies": {"douyin": "", "kuaishou": "", "weixin": "", "xiaohongshu": "", "yuanbao": ""},
    "engines": DEFAULT_ENGINES,
}


# ---------------------------------------------------------------- 配置与数据库

def deep_merge(default, user):
    out = dict(default)
    for k, v in (user or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config():
    if CONFIG_PATH.exists():
        try:
            cfg = deep_merge(DEFAULT_CONFIG, json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
            # 兼容旧配置：补齐新增的内置视频号原生引擎，不覆盖用户已有删改
            engines = cfg.get("engines") or []
            if not any(e.get("id") == "native_wechat_channels" for e in engines):
                native = next(e for e in DEFAULT_ENGINES if e["id"] == "native_wechat_channels")
                engines.insert(0, dict(native))
            cfg["engines"] = engines
            return cfg
        except Exception as e:
            print(f"[warn] 配置读取失败，使用默认配置: {e}")
    cfg = json.loads(json.dumps(DEFAULT_CONFIG, ensure_ascii=False))
    save_config(cfg)
    return cfg


def save_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


CONFIG = load_config()


def init_db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            platform TEXT NOT NULL,
            raw_url TEXT NOT NULL,
            title TEXT DEFAULT '',
            author TEXT DEFAULT '',
            result_json TEXT DEFAULT '{}',
            engine TEXT DEFAULT '',
            downloaded INTEGER DEFAULT 0,
            local_path TEXT DEFAULT ''
        )
    """)
    conn.commit()
    conn.close()


init_db()
DB_LOCK = threading.Lock()


def db_add(platform, raw_url, title, author, result, engine):
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH, timeout=10)
        cur = conn.execute(
            "INSERT INTO history(created_at,platform,raw_url,title,author,result_json,engine) VALUES(?,?,?,?,?,?,?)",
            (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), platform, raw_url, title, author,
             json.dumps(result, ensure_ascii=False), engine),
        )
        hid = cur.lastrowid
        conn.commit()
        conn.close()
    return hid


def db_list(limit=60):
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH, timeout=10)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM history ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        conn.close()
    items = []
    for r in rows:
        d = dict(r)
        try:
            d["result"] = json.loads(d.pop("result_json") or "{}")
        except Exception:
            d["result"] = {}
        items.append(d)
    return items


def db_get(hid):
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH, timeout=10)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM history WHERE id=?", (hid,)).fetchone()
        conn.close()
    if not row:
        return None
    d = dict(row)
    try:
        d["result"] = json.loads(d.pop("result_json") or "{}")
    except Exception:
        d["result"] = {}
    return d


def db_mark_downloaded(hid, local_path):
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH, timeout=10)
        conn.execute("UPDATE history SET downloaded=1, local_path=? WHERE id=?", (local_path, hid))
        conn.commit()
        conn.close()


def db_delete(hid):
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH, timeout=10)
        conn.execute("DELETE FROM history WHERE id=?", (hid,))
        conn.commit()
        conn.close()


# ---------------------------------------------------------------- 工具函数

def extract_urls(text):
    """从整段分享文案 / 口令 / 多行文本中提取并去重 URL。"""
    if not text:
        return []
    out, seen = [], set()
    for raw in URL_RE.findall(text):
        u = raw.rstrip(".,;:!?)]}>，。！？；：】》")
        # 中文分享口令常把中文紧贴在 URL 后，URL_RE 已限定 ASCII 集合
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def detect_platform(url):
    u = (url or "").lower()
    for name, keywords in PLATFORM_RULES:
        for kw in keywords:
            if kw in u:
                return name
    return "unknown"


def platform_from_media_url(url):
    """根据视频/图片 CDN 域名反推平台，用于补齐防盗链请求头。"""
    return detect_platform(url)


def make_client():
    proxy = (CONFIG.get("proxy") or "").strip()
    return httpx.Client(
        timeout=httpx.Timeout(20.0, connect=8.0),
        follow_redirects=True,
        verify=False,
        proxy=proxy or None,
    )


def headers_for(url, platform=None, cookie=None):
    plt = platform or platform_from_media_url(url) or "unknown"
    h = {
        "User-Agent": MOBILE_UA if plt in ("xiaohongshu", "weixin") else DESKTOP_UA,
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    referer = PLATFORM_REFERER.get(plt)
    if referer:
        # 仅对非本平台 CDN 补 Referer，避免跨站 Referer 触发 403
        h["Referer"] = referer
    c = (cookie if cookie is not None else CONFIG.get("cookies", {}).get(plt, "") or "").strip()
    if c:
        h["Cookie"] = c
    return h


def safe_filename(s, max_len=60):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(s or "")).strip(" ._")
    s = re.sub(r"\s+", " ", s)
    if len(s) > max_len:
        s = s[:max_len].rstrip()
    return s or "media"


def build_filename(template, platform, title, author, ext):
    ctx = {
        "platform": PLATFORM_LABELS.get(platform, platform),
        "date": datetime.now().strftime("%Y%m%d"),
        "time": datetime.now().strftime("%H%M%S"),
        "author": safe_filename(author, 24) or "未知作者",
        "title": safe_filename(title, 45) or "作品",
    }
    try:
        name = template.format(**ctx)
    except Exception:
        name = f"{ctx['platform']}_{ctx['date']}_{ctx['title']}"
    name = safe_filename(name, 120)
    return name if name.lower().endswith("." + ext) else f"{name}.{ext}"


def download_dir_for(platform):
    d = Path(CONFIG.get("download_dir") or (BASE_DIR / "downloads"))
    d = d.resolve()
    # 安全约束：禁止把保存目录设到系统根目录
    if d == Path(d.anchor):
        d = BASE_DIR / "downloads"
    folder = d / PLATFORM_LABELS.get(platform, platform) / datetime.now().strftime("%Y-%m-%d")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def pick_first(d, keys, default=None):
    for k in keys:
        v = d.get(k) if isinstance(d, dict) else None
        if v not in (None, "", [], {}):
            return v
    return default


def as_list(v):
    if v is None:
        return []
    if isinstance(v, list):
        return v
    return [v]


# ---------------------------------------------------------------- 解析结果归一化

def normalize_result(payload, engine_name, raw_url, platform):
    """
    兼容常见开源解析服务的 JSON 结构（jiuhunwl/short_videos、media-parser、
    Douyin_TikTok_Download_API、BugPk 各类封装等），统一输出工作台契约。
    """
    if not isinstance(payload, dict):
        raise ValueError("上游返回不是 JSON 对象")
    code = payload.get("code", payload.get("status", 200))
    if isinstance(code, int) and code not in (0, 200, 1, "200"):
        raise ValueError(payload.get("msg") or payload.get("message") or payload.get("error") or f"上游状态码 {code}")
    if payload.get("error"):
        raise ValueError(str(payload["error"]))

    d = payload.get("data")
    if d is None:
        d = payload
    if isinstance(d, list):
        d = d[0] if d else {}
    if not isinstance(d, dict):
        raise ValueError("上游 data 字段不可用")

    author = d.get("author") or d.get("user") or {}
    if isinstance(author, str):
        author = {"name": author}
    author_name = pick_first(author, ["name", "nickname", "nick", "username"], "") or d.get("author_name", "")
    author_id = pick_first(author, ["id", "uid", "user_id"], "")

    # 视频候选（主地址 + 备用线路）
    videos = []
    seen_urls = set()

    def add_video(url, label="", quality="", width=0, height=0, size=0):
        if not isinstance(url, str) or not url.startswith("http"):
            return
        if url in seen_urls:
            return
        seen_urls.add(url)
        videos.append({
            "url": url,
            "label": str(label or quality or "默认"),
            "quality": str(quality or label or ""),
            "width": width or 0,
            "height": height or 0,
            "size": size or 0,
        })

    main_url = pick_first(d, [
        "url", "video_url", "video", "play_url", "play_addr", "download_url",
        "mp4", "origin_url", "video_url_no_watermark", "no_watermark_url",
    ])
    if isinstance(main_url, dict):
        main_url = pick_first(main_url, ["url", "uri", "src", "play_addr", "master_url"])
    if isinstance(main_url, list) and main_url:
        main_url = main_url[0] if isinstance(main_url[0], str) else pick_first(main_url[0], ["url", "uri"])
    if isinstance(main_url, str) and main_url.startswith("//"):
        main_url = "https:" + main_url
    add_video(main_url, "无水印原画", d.get("quality", ""))

    # 备用线路 / 多清晰度
    for key in ["video_backup", "backup_urls", "backups", "video_list", "url_list", "links", "videos"]:
        arr = d.get(key)
        if isinstance(arr, dict):
            arr = list(arr.values())
        for item in as_list(arr):
            if isinstance(item, str):
                add_video(item, "备用线路")
            elif isinstance(item, dict):
                u = pick_first(item, ["url", "uri", "src", "play_url", "video_url"])
                if isinstance(u, str) and u.startswith("//"):
                    u = "https:" + u
                add_video(u, item.get("label") or item.get("quality") or "备用线路",
                          item.get("quality", ""), item.get("width", 0), item.get("height", 0),
                          item.get("size", 0))

    # 图集 / 实况
    images = []
    for key in ["images", "image_list", "imageList", "pics", "photos"]:
        for item in as_list(d.get(key)):
            u = item if isinstance(item, str) else pick_first(item, ["url", "src", "origin", "image_url"])
            if isinstance(u, str) and u.startswith("//"):
                u = "https:" + u
            if isinstance(u, str) and u.startswith("http") and u not in images:
                images.append(u)

    cover = pick_first(d, ["cover", "cover_url", "thumbnail", "pic", "image"])
    if isinstance(cover, list) and cover:
        cover = cover[0] if isinstance(cover[0], str) else pick_first(cover[0], ["url", "src"])
    if isinstance(cover, str) and cover.startswith("//"):
        cover = "https:" + cover

    music = d.get("music") or {}
    if not isinstance(music, dict):
        music = {}

    ctype = str(d.get("type") or ("video" if videos else ("image" if images else "unknown"))).lower()
    if ctype in ("live", "live_photo") and not videos:
        # 实况图按图集 + 视频处理
        pass

    if not videos and not images and not cover:
        raise ValueError("上游未返回可用的视频或图片地址")

    return {
        "type": ctype,
        "title": str(d.get("title") or d.get("desc") or d.get("caption") or "").strip(),
        "desc": str(d.get("desc") or d.get("title") or "").strip(),
        "author": author_name,
        "author_id": str(author_id or ""),
        "avatar": pick_first(author, ["avatar", "avatar_url", "head"], ""),
        "cover": cover or "",
        "videos": videos,
        "images": images,
        "music": {
            "title": music.get("title", ""),
            "author": music.get("author", ""),
            "url": pick_first(music, ["url", "play_url", "src"], ""),
        },
        "duration": d.get("duration") or 0,
        "size": d.get("size") or (videos[0]["size"] if videos else 0),
        "size_label": d.get("size_label", ""),
        "publish_time": d.get("publish_time", ""),
        "video_id": d.get("video_id", ""),
    }


# ---------------------------------------------------------------- 本地原生解析（兜底）

def wechat_channels_native_parse(url):
    """
    视频号官方分享页原生解析：
    - 匿名模式：POST /finder-preview/api/feed/get_feed_info，可拿作者、头像、封面、描述；
      微信官方返回「此内容暂时无法播放」时给出明确原因，不再笼统报「全部引擎失败」。
    - 元宝授权模式：配置腾讯元宝 Cookie 后，调 get_parse_result 换取临时 token/exportId，
      再请求 get_feed_info 获取无水印视频直链、图集原图、背景音乐与标题。
    """
    UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36")
    FEED_API = "https://channels.weixin.qq.com/finder-preview/api/feed/get_feed_info"
    FEED_PAGE = "https://channels.weixin.qq.com/finder-preview/pages/feed"
    SPH_PAGE = "https://channels.weixin.qq.com/finder-preview/pages/sph"
    YUANBAO_API = "https://yuanbao.tencent.com/api/weixin/get_parse_result"

    with make_client() as client:
        # 1. 提取短链 ID
        short_uri = ""
        m = re.search(r"(?:^|/)sph/([A-Za-z0-9]+)", urllib.parse.urlparse(url).path)
        if m:
            short_uri = m.group(1)
        if not short_uri:
            short_uri = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("id", [""])[0]
        if not short_uri:
            r = client.get(url, headers={"User-Agent": UA})
            short_uri = urllib.parse.parse_qs(urllib.parse.urlparse(str(r.url)).query).get("id", [""])[0]
        if not short_uri:
            raise ValueError("链接不是可识别的视频号分享链接")

        def call_feed(payload, referer, page_url):
            rid = f"{random.randrange(16**8):08x}"
            target = FEED_API + "?_rid=" + rid + "&_pageUrl=" + urllib.parse.quote(page_url, safe="")
            resp = client.post(target, json=payload, headers={
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Content-Type": "application/json",
                "Origin": "https://channels.weixin.qq.com",
                "Referer": referer,
                "User-Agent": UA,
            })
            if resp.status_code not in (200, 201):
                raise ValueError(f"视频号接口 HTTP {resp.status_code}")
            out = resp.json()
            if out.get("errCode") not in (0, None):
                raise ValueError(out.get("errMsg") or "视频号接口返回错误")
            return out

        def normalize_feed(out):
            d = out.get("data") or {}
            feed = d.get("feedInfo") or {}
            author = d.get("authorInfo") or {}
            err_msg = d.get("errMsg") or {}
            if isinstance(err_msg, dict) and err_msg.get("title"):
                raise ValueError("微信官方反馈：" + str(err_msg["title"]) + "（作品可能已删除、过期或不可公开访问）")
            vurl = (feed.get("videoUrl")
                    or (feed.get("h264VideoInfo") or {}).get("videoUrl")
                    or (feed.get("h265VideoInfo") or {}).get("videoUrl"))
            videos = []
            if isinstance(vurl, str) and vurl.startswith("http"):
                videos.append({"url": vurl, "label": "无水印原画", "quality": "origin",
                               "width": 0, "height": 0, "size": 0})
            images = [it["url"] for it in (feed.get("picInfo") or [])
                      if isinstance(it, dict) and isinstance(it.get("url"), str)]
            bgm = (feed.get("bgmInfo") or {}).get("bgmUrl") or ""
            return {
                "type": "video" if videos else ("image" if images else "unknown"),
                "title": feed.get("title") or "",
                "desc": feed.get("description") or feed.get("title") or "",
                "author": author.get("nickname") or "",
                "author_id": str(author.get("id") or ""),
                "avatar": author.get("headImgUrl") or "",
                "cover": feed.get("coverUrl") or (images[0] if images else ""),
                "videos": videos,
                "images": images,
                "music": {"title": "", "author": "", "url": bgm},
                "duration": 0, "size": 0, "size_label": "", "publish_time": "", "video_id": "",
            }

        # 2. 元宝授权模式：换取临时 generalToken 与 exportId
        yc = (CONFIG.get("cookies", {}).get("yuanbao") or "").strip()
        auth_error = ""
        if yc:
            try:
                yr = client.post(YUANBAO_API, json={"type": "video_channel_url", "url": url, "scene": 1}, headers={
                    "Accept": "application/json, text/plain, */*",
                    "Content-Type": "application/json",
                    "Origin": "https://yuanbao.tencent.com",
                    "Referer": "https://yuanbao.tencent.com/chat",
                    "User-Agent": UA,
                    "Cookie": yc,
                    "x-source": "web",
                })
                yr.raise_for_status()
                ydata = yr.json() or {}
                yinfo = ydata.get("data") or {}
                playable = yinfo.get("playable_url") or yinfo.get("playableUrl") or ""
                q = urllib.parse.parse_qs(urllib.parse.urlparse(playable).query)
                token, eid = q.get("token", [""])[0], q.get("eid", [""])[0]
                if not token or not eid:
                    raise ValueError("元宝响应缺少临时凭证（Cookie 可能已过期）")
                referer = FEED_PAGE + "?" + urllib.parse.urlencode({
                    "entry_card_type": 48, "comment_scene": 39, "appid": 0,
                    "token": token, "entry_scene": 0, "eid": eid,
                })
                res = normalize_feed(call_feed(
                    {"baseReq": {"generalToken": token}, "exportId": eid}, referer, FEED_PAGE))
                if res["videos"] or res["images"]:
                    return res
            except Exception as e:
                auth_error = str(e)[:120]

        # 3. 匿名兜底：仅作者/封面/描述
        res = normalize_feed(call_feed(
            {"baseReq": {"generalToken": ""}, "shortUri": short_uri},
            f"{SPH_PAGE}?id={urllib.parse.quote(short_uri, safe='')}", SPH_PAGE))
        if not res["videos"] and not res["images"]:
            tip = "匿名模式仅能获取作者与封面；视频号无水印直链需在「引擎设置 → 网络与 Cookie」配置腾讯元宝 Cookie"
            res["notice"] = ("元宝授权失败（" + auth_error + "）；" + tip) if auth_error else tip
        return res


def local_native_parse(url, platform):
    if platform == "weixin":
        return wechat_channels_native_parse(url)
    """
    不依赖外部解析站点的兜底方案：
    - 小红书：移动端 UA 跟随分享短链，提取 og:video / __INITIAL_STATE__ 中的
      originVideoKey 拼出无水印原画（sns-video-qc.xhscdn.com/<key>），以及图集原图；
    - 其他平台：从分享页提取 og:video / play_addr / mp4 / og:image 等元数据。
    """
    with make_client() as client:
        resp = client.get(url, headers=headers_for(url, platform))
        html = resp.text
        final_url = str(resp.url)

    payload = {}
    # 提取 __INITIAL_STATE__ 中的 JSON（小红书）
    m = re.search(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})</script>", html, re.S)
    if m:
        raw_json = m.group(1).replace("undefined", "null")
        try:
            payload = json.loads(raw_json)
        except Exception:
            payload = {}

    videos, images = [], []
    title = ""
    author = ""
    cover = ""

    og_title = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)', html, re.I)
    if og_title:
        title = og_title.group(1)
    og_image = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', html, re.I)
    if og_image:
        cover = og_image.group(1)
    og_video = re.search(r'<meta[^>]+property=["\']og:video["\'][^>]+content=["\']([^"\']+)', html, re.I)

    # 小红书 originVideoKey -> 无水印原画
    if platform == "xiaohongshu" and payload:
        try:
            note = payload.get("note", {})
            note_map = note.get("noteDetailMap", {})
            detail = next(iter(note_map.values()), {}) if isinstance(note_map, dict) else {}
            note_obj = detail.get("note", {}) if isinstance(detail, dict) else {}
            user = note_obj.get("user", {})
            author = user.get("nickname", "")
            title = note_obj.get("title") or title
            cover = pick_first(note_obj.get("cover", {}), ["url", "urlPre"], cover)
            v = note_obj.get("video", {}) or {}
            consumer = v.get("consumer", {}) or {}
            origin_key = consumer.get("originVideoKey") or ""
            if origin_key:
                key = origin_key if origin_key.startswith("http") else f"https://sns-video-qc.xhscdn.com/{origin_key.lstrip('/')}"
                videos.append({"url": key, "label": "无水印原画", "quality": "origin", "width": v.get("width", 0), "height": v.get("height", 0), "size": 0})
            stream = consumer.get("stream", {}) or {}
            master = pick_first(stream, ["masterUrl", "backupUrls"], "")
            if isinstance(master, list) and master:
                master = master[0]
            if master:
                videos.append({"url": master, "label": "播放流（可能含水印）", "quality": "stream", "width": 0, "height": 0, "size": 0})
            img_list = note_obj.get("imageList", []) or []
            for im in img_list:
                u = pick_first(im, ["url", "urlPre"])
                if isinstance(u, str) and u.startswith("http"):
                    images.append({"url": u, "width": im.get("width", 0), "height": im.get("height", 0)})
        except Exception:
            pass

    # 通用 HTML 中的直链探测
    if not videos:
        candidates = []
        if og_video:
            candidates.append(og_video.group(1))
        for pat in [r'"play_addr"\s*:\s*\{[^}]*?"url"\s*:\s*"([^"]+)"',
                    r'https?://[^"\'\s<>]+?\.mp4(?:\?[^"\'\s<>]*)?']:
            candidates.extend(re.findall(pat, html))
        for u in candidates:
            u = u.replace("\\/", "/").replace("\\u002F", "/")
            if u.startswith("//"):
                u = "https:" + u
            if u.startswith("http") and u not in [v["url"] for v in videos]:
                videos.append({"url": u, "label": "页面提取", "quality": "", "width": 0, "height": 0, "size": 0})
            if len(videos) >= 3:
                break

    if not videos and not images:
        raise ValueError("本地解析未从分享页找到直链；建议启用或配置上游解析引擎")

    return {
        "type": "video" if videos else "image",
        "title": title or "",
        "desc": title or "",
        "author": author or "",
        "author_id": "",
        "avatar": "",
        "cover": cover or (images[0]["url"] if images else ""),
        "videos": videos,
        "images": images,
        "music": {"title": "", "author": "", "url": ""},
        "duration": 0,
        "size": 0,
        "size_label": "",
        "publish_time": "",
        "video_id": "",
        "final_url": final_url,
    }


# ---------------------------------------------------------------- 解析调度

def parse_one(raw_url, engine_id=None):
    t0 = time.time()
    platform = detect_platform(raw_url)
    errors = []
    engines = CONFIG.get("engines", [])

    if engine_id:
        engines = [e for e in engines if e.get("id") == engine_id]
        if not engines:
            raise ValueError(f"未找到引擎: {engine_id}")
    else:
        engines = sorted(
            [e for e in engines if e.get("enabled", True) and
             ("*" in (e.get("platforms") or []) or platform in (e.get("platforms") or []))],
            key=lambda e: e.get("priority", 50),
        )

    for eng in engines:
        name = eng.get("name") or eng.get("id")
        try:
            if eng.get("id") == "native_wechat_channels":
                result = wechat_channels_native_parse(raw_url)
                return {
                    "ok": True, "platform": platform, "raw_url": raw_url,
                    "result": result, "engine": eng.get("id"), "engine_name": name,
                    "elapsed": round(time.time() - t0, 2), "errors": errors,
                }
            if eng.get("id") == "local_native" or not (eng.get("url") or "").strip():
                result = local_native_parse(raw_url, platform)
                return {
                    "ok": True, "platform": platform, "raw_url": raw_url,
                    "result": result, "engine": "local_native", "engine_name": name,
                    "elapsed": round(time.time() - t0, 2), "errors": errors,
                }
            tpl = eng["url"].strip()
            target = tpl.replace("{url}", urllib.parse.quote(raw_url, safe=""))
            if "{raw}" in tpl:
                target = tpl.replace("{raw}", raw_url)
            with make_client() as client:
                r = client.get(target, headers={
                    "User-Agent": DESKTOP_UA,
                    "Accept": "application/json, text/plain, */*",
                    "Referer": "https://api.bugpk.com/",
                })
            if r.status_code != 200:
                raise ValueError(f"HTTP {r.status_code}")
            try:
                data = r.json()
            except Exception:
                raise ValueError("上游返回非 JSON")
            result = normalize_result(data, name, raw_url, platform)
            return {
                "ok": True, "platform": platform, "raw_url": raw_url,
                "result": result, "engine": eng.get("id"), "engine_name": name,
                "elapsed": round(time.time() - t0, 2), "errors": errors,
            }
        except Exception as e:
            msg = str(e)[:180]
            errors.append({"engine": name, "error": msg})
            # 微信官方明确判定内容不可播放时，换其它上游也不会有结果，直接短路给出准确原因
            if eng.get("id") == "native_wechat_channels" and "微信官方反馈" in msg:
                return {
                    "ok": False, "platform": platform, "raw_url": raw_url,
                    "result": None, "engine": "", "engine_name": "",
                    "elapsed": round(time.time() - t0, 2), "errors": errors,
                }

    return {
        "ok": False, "platform": platform, "raw_url": raw_url,
        "result": None, "engine": "", "engine_name": "",
        "elapsed": round(time.time() - t0, 2), "errors": errors,
    }


# ---------------------------------------------------------------- 文件下载

def stream_save(url, dest: Path, platform=None):
    """流式保存到本地，自动补齐防盗链请求头。"""
    headers = headers_for(url, platform)
    with make_client() as client:
        with client.stream("GET", url, headers=headers) as r:
            r.raise_for_status()
            tmp = dest.with_suffix(dest.suffix + ".part")
            with open(tmp, "wb") as f:
                for chunk in r.iter_bytes(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
            tmp.replace(dest)
    return dest.stat().st_size


# ---------------------------------------------------------------- HTTP 服务

class Handler(BaseHTTPRequestHandler):
    server_version = "LocalParser/1.0"

    def log_message(self, fmt, *args):
        ts = datetime.now().strftime("%H:%M:%S")
        print(f"[{ts}] {self.client_address[0]} {fmt % args}")

    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def send_bytes(self, body, content_type, status=200, extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        if self.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            return self.serve_static("index.html")
        if path.startswith("/static/"):
            return self.serve_static(path[len("/static/"):])

        if path == "/api/health":
            return self.send_json({
                "ok": True, "service": "解析去水印 · 本地工作台",
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "python": sys.version.split()[0],
                "download_dir": CONFIG.get("download_dir"),
                "engines_enabled": sum(1 for e in CONFIG.get("engines", []) if e.get("enabled", True)),
            })

        if path == "/api/config":
            return self.send_json({"ok": True, "config": CONFIG})

        if path == "/api/history":
            limit = min(int((qs.get("limit") or ["60"])[0]), 200)
            return self.send_json({"ok": True, "items": db_list(limit)})

        if path == "/api/proxy":
            return self.handle_proxy(qs)

        if path == "/api/fetch_file":
            return self.handle_fetch_file(qs)

        if path == "/api/open_folder":
            target = (qs.get("path") or [""])[0]
            return self.handle_open_folder(target)

        return self.send_json({"ok": False, "error": "接口不存在"}, 404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            body = self.read_json()
        except Exception as e:
            return self.send_json({"ok": False, "error": f"请求体解析失败: {e}"}, 400)

        try:
            if path == "/api/parse":
                text = (body.get("url") or body.get("text") or "").strip()
                urls = extract_urls(text)
                if not urls:
                    return self.send_json({"ok": False, "error": "未识别到有效链接，请粘贴完整的分享链接"})
                out = parse_one(urls[0], body.get("engine"))
                if out["ok"]:
                    out["history_id"] = db_add(
                        out["platform"], urls[0],
                        out["result"].get("title", ""), out["result"].get("author", ""),
                        out["result"], out["engine_name"],
                    )
                return self.send_json(out)

            if path == "/api/batch":
                text = (body.get("text") or "").strip()
                urls = extract_urls(text)
                if not urls:
                    return self.send_json({"ok": False, "error": "未识别到有效链接"})
                items = []
                for u in urls[:20]:
                    try:
                        out = parse_one(u, body.get("engine"))
                        if out["ok"]:
                            out["history_id"] = db_add(
                                out["platform"], u,
                                out["result"].get("title", ""), out["result"].get("author", ""),
                                out["result"], out["engine_name"],
                            )
                        items.append(out)
                    except Exception as e:
                        items.append({"ok": False, "raw_url": u, "error": str(e)})
                return self.send_json({"ok": True, "items": items})

            if path == "/api/config":
                new_cfg = body.get("config") or {}
                if not isinstance(new_cfg, dict):
                    return self.send_json({"ok": False, "error": "配置格式错误"}, 400)
                merged = deep_merge(CONFIG, new_cfg)
                save_config(merged)
                CONFIG.clear()
                CONFIG.update(merged)
                return self.send_json({"ok": True, "config": CONFIG})

            if path == "/api/download":
                return self.handle_download(body)

            if path == "/api/prepare_download":
                return self.handle_prepare_download(body)

            if path == "/api/download_images":
                return self.handle_download_images(body)

            if path == "/api/delete_history":
                db_delete(int(body.get("id")))
                return self.send_json({"ok": True})

            if path == "/api/check_engines":
                return self.handle_check_engines()

            return self.send_json({"ok": False, "error": "接口不存在"}, 404)
        except Exception as e:
            return self.send_json({"ok": False, "error": str(e)}, 500)

    def serve_static(self, rel):
        rel = rel.lstrip("/")
        fp = (STATIC_DIR / rel).resolve()
        if not str(fp).startswith(str(STATIC_DIR.resolve())) or not fp.is_file():
            return self.send_bytes(b"Not Found", "text/plain; charset=utf-8", 404)
        ctype = mimetypes.guess_type(str(fp))[0] or "application/octet-stream"
        if ctype.startswith("text/") or "javascript" in ctype or "json" in ctype:
            ctype += "; charset=utf-8"
        return self.send_bytes(fp.read_bytes(), ctype)

    def handle_proxy(self, qs):
        """流式转发媒体直链，自动补齐防盗链头，透传 Range 以支持进度拖动。"""
        url = (qs.get("url") or [""])[0]
        platform = (qs.get("platform") or [""])[0] or None
        download = (qs.get("download") or ["0"])[0] == "1"
        filename = (qs.get("filename") or ["media.mp4"])[0]
        if not url.startswith(("http://", "https://")):
            return self.send_json({"ok": False, "error": "非法地址"}, 400)

        headers = headers_for(url, platform)
        rng = self.headers.get("Range")
        if rng:
            headers["Range"] = rng
        try:
            with make_client() as client:
                with client.stream("GET", url, headers=headers) as r:
                    status = r.status_code
                    self.send_response(status)
                    for k in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                        v = r.headers.get(k)
                        if v:
                            self.send_header(k, v)
                    if download:
                        cn = urllib.parse.quote(filename)
                        self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{cn}")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    for chunk in r.iter_bytes(chunk_size=65536):
                        if not chunk:
                            continue
                        try:
                            self.wfile.write(chunk)
                        except (BrokenPipeError, ConnectionResetError):
                            break
        except Exception as e:
            print(f"[proxy error] {e}")
            try:
                self.send_json({"ok": False, "error": f"代理读取失败: {e}"}, 502)
            except Exception:
                pass

    def save_media_to_disk(self, body):
        """把单个视频/封面/音频流式保存到服务端目录，返回 (路径, 大小, 错误)。"""
        url = (body.get("url") or "").strip()
        platform = body.get("platform") or detect_platform(url)
        if not url.startswith(("http://", "https://")):
            return None, 0, "无效下载地址"
        hid = body.get("history_id")
        kind = body.get("kind") or "video"
        ext = body.get("ext") or ("jpg" if kind == "cover" else ("mp3" if kind == "music" else "mp4"))
        tpl = CONFIG.get("filename_template", "{platform}_{date}_{author}_{title}")
        # 封面/音频在文件名后加后缀，避免与主视频重名
        if kind != "video":
            tpl = tpl + "_" + kind
        fname = build_filename(tpl, platform, body.get("title", ""), body.get("author", ""), ext)
        dest = download_dir_for(platform) / fname
        n = 1
        while dest.exists():
            dest = dest.with_name(f"{dest.stem}_{n}{dest.suffix}")
            n += 1
        try:
            size = stream_save(url, dest, platform)
        except Exception as e:
            return None, 0, f"保存失败: {e}"
        if hid:
            try:
                db_mark_downloaded(int(hid), str(dest))
            except Exception:
                pass
        return dest, size, None

    def handle_download(self, body):
        """把单个视频/封面/音频保存到服务端本机目录。"""
        dest, size, err = self.save_media_to_disk(body)
        if err:
            return self.send_json({"ok": False, "error": err})
        return self.send_json({
            "ok": True, "path": str(dest), "filename": dest.name,
            "size": size, "size_label": format_size(size),
            "folder": str(dest.parent),
        })

    def handle_prepare_download(self, body):
        """手机端专用：服务端先落盘，再签发一次性附件下载地址。"""
        dest, size, err = self.save_media_to_disk(body)
        if err:
            return self.send_json({"ok": False, "error": err})
        token = secrets.token_urlsafe(18)
        now = time.time()
        with TOKEN_LOCK:
            for k, v in list(DOWNLOAD_TOKENS.items()):
                if v["expire"] < now:
                    DOWNLOAD_TOKENS.pop(k, None)
            DOWNLOAD_TOKENS[token] = {"path": dest, "expire": now + 1800}
        return self.send_json({
            "ok": True, "filename": dest.name, "size": size,
            "size_label": format_size(size),
            "download_url": f"/api/fetch_file?token={token}",
        })

    def handle_fetch_file(self, qs):
        """以标准附件响应把服务端文件下发给手机，支持 Range 断点续传。"""
        token = (qs.get("token") or [""])[0]
        with TOKEN_LOCK:
            item = DOWNLOAD_TOKENS.get(token)
            if not item:
                return self.send_json({"ok": False, "error": "下载链接已失效，请重新点击保存"}, 404)
            if time.time() > item["expire"]:
                DOWNLOAD_TOKENS.pop(token, None)
                return self.send_json({"ok": False, "error": "下载链接已过期，请重新点击保存"}, 410)
            dest = item["path"]
        if not dest.is_file():
            return self.send_json({"ok": False, "error": "文件不存在"}, 404)
        size = dest.stat().st_size
        # 手机浏览器对 application/octet-stream + attachment 的下载兼容性最好
        ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", dest.name)[:80] or "media" + dest.suffix
        disp = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{urllib.parse.quote(dest.name)}"
        start, end, status = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng:
            m = re.match(r"bytes=(\d+)-(\d*)", rng.strip())
            if m:
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                if start >= size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self.send_header("Content-Disposition", disp)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with open(dest, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def handle_download_images(self, body):
        """批量下载图集到本机目录。"""
        urls = [u for u in as_list(body.get("urls")) if isinstance(u, str) and u.startswith("http")]
        if not urls:
            return self.send_json({"ok": False, "error": "没有可下载的图片"})
        platform = body.get("platform") or "xiaohongshu"
        folder = download_dir_for(platform) / safe_filename(body.get("title") or "图集", 40)
        folder.mkdir(parents=True, exist_ok=True)
        saved, failed = [], []
        for idx, u in enumerate(urls, 1):
            ext = "jpg"
            m = re.search(r"\.(png|webp|jpeg|jpg)(?:\?|$)", u, re.I)
            if m:
                ext = m.group(1).lower()
            dest = folder / f"{idx:02d}.{ext}"
            try:
                size = stream_save(u, dest, platform)
                saved.append({"name": dest.name, "size": size})
            except Exception as e:
                failed.append({"url": u, "error": str(e)})
        return self.send_json({
            "ok": bool(saved), "folder": str(folder),
            "count": len(saved), "saved": saved, "failed": failed,
        })

    def handle_open_folder(self, target):
        if not target:
            return self.send_json({"ok": False, "error": "缺少路径"})
        root = Path(CONFIG.get("download_dir") or (BASE_DIR / "downloads")).resolve()
        p = Path(target).resolve()
        if p != root and root not in p.parents:
            return self.send_json({"ok": False, "error": "仅允许打开下载目录内的文件夹"}, 403)
        if not p.exists():
            return self.send_json({"ok": False, "error": "目录不存在"})
        try:
            os.startfile(str(p))
            return self.send_json({"ok": True})
        except Exception as e:
            return self.send_json({"ok": False, "error": f"打开失败: {e}"})

    def handle_check_engines(self):
        """粗略检测各上游引擎的连通性与响应格式。"""
        probe = "https://www.kuaishou.com/f/X7XA0IJXjQwr5mQ"
        out = []
        for eng in CONFIG.get("engines", []):
            if eng.get("id") in ("local_native", "native_wechat_channels"):
                out.append({"id": eng["id"], "name": eng.get("name"), "status": "local", "ms": 0})
                continue
            url_tpl = (eng.get("url") or "").strip()
            if not url_tpl:
                continue
            try:
                t0 = time.time()
                with make_client() as client:
                    r = client.get(url_tpl.replace("{url}", urllib.parse.quote(probe, safe="")),
                                   headers={"User-Agent": DESKTOP_UA}, timeout=8)
                ok = r.status_code == 200 and r.text.lstrip().startswith("{")
                out.append({"id": eng["id"], "name": eng.get("name"),
                            "status": "ok" if ok else "error",
                            "http": r.status_code, "ms": round((time.time() - t0) * 1000)})
            except Exception as e:
                out.append({"id": eng["id"], "name": eng.get("name"),
                            "status": "error", "error": str(e)[:80]})
        return self.send_json({"ok": True, "items": out})


def format_size(n):
    try:
        n = float(n or 0)
    except Exception:
        return ""
    if n <= 0:
        return ""
    for unit in ["B", "KB", "MB", "GB"]:
        if n < 1024 or unit == "GB":
            return f"{n:.1f}{unit}"
        n /= 1024


def main():
    ap = argparse.ArgumentParser(description="解析去水印 · 本地工作台")
    ap.add_argument("--port", type=int, default=int(CONFIG.get("port", 8765)))
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    CONFIG["port"] = args.port
    save_config(CONFIG)

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{args.port}"
    print("=" * 56)
    print("  解析去水印 · 本地工作台已启动")
    print(f"  访问地址: {url}")
    print(f"  保存目录: {CONFIG.get('download_dir')}")
    print("  关闭方式: 直接关闭本窗口 或 Ctrl+C")
    print("=" * 56)
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n工作台已停止")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
