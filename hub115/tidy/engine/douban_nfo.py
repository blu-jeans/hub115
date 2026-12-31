# -*- coding: utf-8 -*-
"""
纯豆瓣（TMDB 未收录）影片的标准 Emby/Kodi NFO 生成与海报下载工具（纯标准库，115 与本地通用）。

功能：
  1. render_movie_nfo_xml(meta): 生成 UTF-8 标准 <movie> NFO，带 <uniqueid type="douban" default="true">、
     <doubanid> 及 <lockdata>true</lockdata>（防止 Emby 扫库时被空 TMDB 结果覆盖）；
  2. is_valid_douban_poster_url(url): 过滤豆瓣默认占位图与非法链接；
  3. download_douban_poster(url, proxy=""): 尝试按合规 Referer 拉取海报字节并校验图片魔数，失败静默返回 None，绝不阻塞主流程。
"""

from __future__ import annotations

import re
import urllib.parse
import urllib.request
from typing import Any, Mapping, Optional
from xml.etree import ElementTree as ET

_INVALID_POSTER_MARKERS = (
    "movie_default_large",
    "tv_default_large",
    "default_large",
    "default_medium",
    "no_poster",
)
_POSTER_EXT_RE = re.compile(r"\.(?:jpe?g|png|webp)$", re.I)
_ISO_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_CJK_START_BILINGUAL_RE = re.compile(r"^([\u3400-\u4dbf\u4e00-\u9fff·•・]+)\s+[A-Za-z][A-Za-z0-9 .,'\-]+$")
_XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff\ufffe\uffff]")


def _clean_xml_text(raw: Any) -> str:
    s = str(raw if raw is not None else "").strip()
    if not s:
        return ""
    return _XML_ILLEGAL_RE.sub("", s).strip()


def _clean_person_name(raw: Any) -> str:
    """将离线库常见的 '张大勇 Dayong Zhang' 规整为干净中文名 '张大勇'；纯外文保持原样。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    m = _CJK_START_BILINGUAL_RE.match(s)
    if m:
        return m.group(1).strip()
    return s


def is_valid_douban_poster_url(url: Any) -> bool:
    s = str(url or "").strip()
    if not s or len(s) > 512:
        return False
    low = s.lower()
    if any(mk in low for mk in _INVALID_POSTER_MARKERS):
        return False
    try:
        u = urllib.parse.urlsplit(s)
    except ValueError:
        return False
    if u.scheme.lower() not in ("http", "https"):
        return False
    if u.username is not None or u.password is not None or u.port is not None:
        return False
    host = (u.hostname or "").strip().lower().rstrip(".")
    if not host or ".." in host:
        return False
    if host != "doubanio.com" and not host.endswith(".doubanio.com"):
        return False
    return bool(_POSTER_EXT_RE.search(u.path or ""))


class _SafeDoubanRedirectHandler(urllib.request.HTTPRedirectHandler):
    """仅允许在 doubanio.com 白名单内最多跳转 3 次，阻断重定向 SSRF。"""

    def __init__(self, max_hops: int = 3):
        self._max_hops = max_hops
        self._hops = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._hops += 1
        if self._hops > self._max_hops:
            raise urllib.error.HTTPError(newurl, code, "too many redirects", headers, fp)
        target = urllib.parse.urljoin(req.full_url, str(newurl or "").strip())
        if not is_valid_douban_poster_url(target):
            raise urllib.error.HTTPError(target, 403, "blocked redirect outside doubanio.com", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, target)


def _is_valid_image_bytes(data: bytes) -> bool:
    if not data or len(data) < 1024 or len(data) > 8 * 1024 * 1024:
        return False
    if data[:3] == b"\xff\xd8\xff":
        return True
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return True
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    return False


def download_douban_poster(
    url: Any,
    *,
    proxy: str = "",
    timeout: float = 12.0,
) -> Optional[tuple[bytes, str]]:
    """
    下载豆瓣海报，返回 (bytes, ext)（如 '.jpg' / '.png' / '.webp'）；任何网络/防盗链/校验失败均静默返回 None。
    """
    s = str(url or "").strip()
    if not is_valid_douban_poster_url(s):
        return None
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Referer": "https://movie.douban.com/",
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    req = urllib.request.Request(s, headers=headers, method="GET")
    handlers: list[Any] = [_SafeDoubanRedirectHandler(max_hops=3)]
    px = str(proxy or "").strip()
    if px:
        handlers.append(urllib.request.ProxyHandler({"http": px, "https": px}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=float(timeout)) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            final_url = str(resp.geturl() or s)
            if not is_valid_douban_poster_url(final_url):
                return None
            data = resp.read(8 * 1024 * 1024 + 1)
    except Exception:
        return None
    if not _is_valid_image_bytes(data):
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        ext = ".png"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        ext = ".webp"
    else:
        ext = ".jpg"
    return data, ext


def _add_text(parent: ET.Element, tag: str, val: Any, attrib: Optional[dict[str, str]] = None) -> Optional[ET.Element]:
    s = _clean_xml_text(val)
    if not s:
        return None
    clean_attr = {str(k): _clean_xml_text(v) for k, v in (attrib or {}).items()}
    el = ET.SubElement(parent, tag, clean_attr)
    el.text = s
    return el


def render_movie_nfo_xml(meta: Mapping[str, Any]) -> str:
    """
    将纯豆瓣电影元信息渲染为标准 Kodi / Emby 兼容的 movie NFO XML 字符串。
    """
    root = ET.Element("movie")

    title = str(meta.get("title") or meta.get("title_best") or "").strip()
    orig_title = str(meta.get("original_title") or title).strip()
    year = meta.get("year")
    release_date = str(meta.get("release_date") or "").strip()
    runtime = meta.get("runtime")
    overview = str(meta.get("overview") or "").strip()
    douban_id = meta.get("douban_id")
    imdb_id = str(meta.get("imdb_id") or "").strip()

    _add_text(root, "title", title)
    if orig_title:
        _add_text(root, "originaltitle", orig_title)
    if title:
        _add_text(root, "sorttitle", title)

    if year:
        try:
            yr_i = int(year)
            if 1880 <= yr_i <= 2100:
                _add_text(root, "year", str(yr_i))
        except (TypeError, ValueError):
            pass

    m_dt = _ISO_DATE_RE.search(release_date)
    if m_dt:
        _add_text(root, "premiered", m_dt.group(1))
        _add_text(root, "releasedate", m_dt.group(1))

    if runtime:
        try:
            rt_i = int(round(float(runtime)))
            if rt_i > 0:
                _add_text(root, "runtime", str(rt_i))
        except (TypeError, ValueError):
            pass

    if overview:
        _add_text(root, "plot", overview)
        _add_text(root, "outline", overview)

    # 评分（优先豆瓣评分，其次 IMDb 评分）
    db_rat = meta.get("douban_rating")
    db_votes = meta.get("douban_votes")
    im_rat = meta.get("imdb_rating")
    im_votes = meta.get("imdb_votes")
    ratings_entries: list[tuple[str, float, int, bool]] = []
    try:
        if db_rat is not None and float(db_rat) > 0:
            ratings_entries.append(("douban", float(db_rat), max(0, int(db_votes or 0)), True))
    except (TypeError, ValueError):
        pass
    try:
        if im_rat is not None and float(im_rat) > 0:
            ratings_entries.append(("imdb", float(im_rat), max(0, int(im_votes or 0)), not ratings_entries))
    except (TypeError, ValueError):
        pass
    if ratings_entries:
        _add_text(root, "rating", f"{ratings_entries[0][1]:.1f}")
        ratings_el = ET.SubElement(root, "ratings")
        for rname, rval, rcnt, is_def in ratings_entries:
            att = {"name": rname, "max": "10"}
            if is_def:
                att["default"] = "true"
            rel = ET.SubElement(ratings_el, "rating", att)
            _add_text(rel, "value", f"{rval:.1f}")
            if rcnt > 0:
                _add_text(rel, "votes", str(rcnt))

    def _iter_list(raw: Any) -> list[Any]:
        if raw is None or isinstance(raw, (str, bytes)):
            return [raw] if isinstance(raw, str) and raw.strip() else []
        return list(raw) if isinstance(raw, (list, tuple, set)) else []

    seen_g: set[str] = set()
    for g in _iter_list(meta.get("genres")):
        gs = _clean_xml_text(g)
        if gs and gs not in seen_g:
            seen_g.add(gs)
            _add_text(root, "genre", gs)

    seen_c: set[str] = set()
    for c in _iter_list(meta.get("countries")):
        cs = _clean_xml_text(c)
        if cs and cs not in seen_c:
            seen_c.add(cs)
            _add_text(root, "country", cs)

    seen_d: set[str] = set()
    for d in _iter_list(meta.get("directors")):
        ds = _clean_xml_text(_clean_person_name(d))
        if ds and ds not in seen_d:
            seen_d.add(ds)
            _add_text(root, "director", ds)

    seen_a: set[str] = set()
    for a in _iter_list(meta.get("cast")):
        if len(seen_a) >= 15:
            break
        as_nm = _clean_xml_text(_clean_person_name(a))
        if as_nm and as_nm not in seen_a:
            seen_a.add(as_nm)
            ael = ET.SubElement(root, "actor")
            _add_text(ael, "name", as_nm)
            _add_text(ael, "order", str(len(seen_a) - 1))

    if douban_id:
        try:
            did_i = int(douban_id)
        except (TypeError, ValueError):
            did_i = 0
        if did_i > 0:
            did_s = str(did_i)
            _add_text(root, "uniqueid", did_s, {"type": "douban", "default": "true"})
            _add_text(root, "doubanid", did_s)
    if imdb_id:
        _add_text(root, "uniqueid", imdb_id, {"type": "imdb"})
        _add_text(root, "imdbid", imdb_id)

    poster_url = str(meta.get("poster_url") or "").strip()
    if is_valid_douban_poster_url(poster_url):
        _add_text(root, "thumb", poster_url, {"aspect": "poster"})

    # 锁定元数据，防止 Emby 扫库时用空 TMDB 刮削结果覆盖掉 NFO
    _add_text(root, "lockdata", "true")

    if hasattr(ET, "indent"):
        ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode")
    return '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n' + body + "\n"
