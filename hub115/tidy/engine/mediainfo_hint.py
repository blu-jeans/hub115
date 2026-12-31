# -*- coding: utf-8 -*-
"""
MediaInfo 刮削辅助特征提取与候选匹配打分（纯标准库，115 云端与本地媒体库通用）。

仅对首轮未匹配（_unmatched）或高风险待复核（_review）单元按需触发二轮探测，提取 4 类高价值物理证据：
  1. duration_min + fps（自动兼容欧洲/英区 PAL 25fps 加速缩短约 4.17% 的片长校正）
  2. audio_langs（真实主音轨 ISO-639-1 语种，过滤评论轨，识别粤语 Cantonese -> cn / 国语 -> zh）
  3. container_title / imdb_id（容器内嵌 General.Title / Movie / Comment 中携带的真实片名或 tt 编号）
  4. encoded_date（容器编码/封装日期，用于排除上映时间明显晚于文件打包时间的未来同名新片）
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any, Optional

_IMDB_RE = re.compile(r"(?i)(?<![a-z0-9])(tt\d{6,9})(?!\d)")
_DATE_YMD_RE = re.compile(r"(?:^|[^0-9])((?:19|20)\d{2})[-/.](\d{2})[-/.](\d{2})(?:[^0-9]|$)")
_COMMENTARY_RE = re.compile(r"(?i)(?:commentary|director'?s?\s*comment|导评|评论音轨|解说|幕后评述|visual\s*impaired|audio\s*description)")
_CANTONESE_RE = re.compile(r"(?i)(?:cantonese|\byue\b|粤语|粵語|港语|廣東話|广东话)")
_MANDARIN_RE = re.compile(r"(?i)(?:mandarin|\bcmn\b|国语|國語|普通话|普通話|华语|華語)")
_JUNK_CONTAINER_TITLE_RE = re.compile(
    r"(?i)^(?:"
    r"https?://|www\.|[\w.-]+\.(?:com|net|org|cc|tv|me|xyz|top|vip|cn)\b|"
    r"encoded\s+by|muxed\s+by|ripped\s+by|created\s+by|powered\s+by|"
    r"untitled|unknown|video\s*\d*|movie\s*\d*|track\s*\d*|title\s*\d*|chapter\s*\d*|"
    r"bdmv|m2ts|mkv|mp4|h\.?26[45]|hevc|avc|1080p|2160p|720p|4k|uhd"
    r")"
)

_LANG_TO_ISO1: dict[str, str] = {
    "en": "en", "eng": "en", "english": "en",
    "zh": "zh", "chi": "zh", "zho": "zh", "cmn": "zh", "chinese": "zh", "mandarin": "zh",
    "yue": "cn", "cn": "cn", "cantonese": "cn",
    "ja": "ja", "jpn": "ja", "japanese": "ja",
    "ko": "ko", "kor": "ko", "korean": "ko",
    "fr": "fr", "fra": "fr", "fre": "fr", "french": "fr",
    "de": "de", "deu": "de", "ger": "de", "german": "de",
    "es": "es", "spa": "es", "spanish": "es",
    "it": "it", "ita": "it", "italian": "it",
    "pt": "pt", "por": "pt", "portuguese": "pt",
    "ru": "ru", "rus": "ru", "russian": "ru",
    "th": "th", "tha": "th", "thai": "th",
    "hi": "hi", "hin": "hi", "hindi": "hi",
    "ta": "ta", "tam": "ta", "tamil": "ta",
    "te": "te", "tel": "te", "telugu": "te",
    "ml": "ml", "mal": "ml",
    "bn": "bn", "ben": "bn",
    "da": "da", "dan": "da", "danish": "da",
    "sv": "sv", "swe": "sv", "swedish": "sv",
    "no": "no", "nor": "no", "nb": "no", "nob": "no", "nn": "no", "norwegian": "no",
    "fi": "fi", "fin": "fi", "finnish": "fi",
    "is": "is", "isl": "is", "ice": "is", "icelandic": "is",
    "nl": "nl", "nld": "nl", "dut": "nl", "dutch": "nl",
    "pl": "pl", "pol": "pl", "polish": "pl",
    "cs": "cs", "ces": "cs", "cze": "cs", "czech": "cs",
    "hu": "hu", "hun": "hu", "hungarian": "hu",
    "ro": "ro", "ron": "ro", "rum": "ro", "romanian": "ro",
    "tr": "tr", "tur": "tr", "turkish": "tr",
    "el": "el", "ell": "el", "gre": "el", "greek": "el",
    "ar": "ar", "ara": "ar", "arabic": "ar",
    "he": "he", "heb": "he", "hebrew": "he",
    "fa": "fa", "fas": "fa", "per": "fa", "persian": "fa",
    "vi": "vi", "vie": "vi", "vietnamese": "vi",
    "id": "id", "ind": "id", "indonesian": "id",
    "ms": "ms", "msa": "ms", "may": "ms", "malay": "ms",
    "tl": "tl", "tgl": "tl", "fil": "tl", "tagalog": "tl",
    "uk": "uk", "ukr": "uk", "ukrainian": "uk",
}


def _to_float(v: Any) -> float:
    try:
        if v is None or v == "":
            return 0.0
        f = float(str(v).strip())
        return f if math.isfinite(f) else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _to_int(v: Any) -> int:
    try:
        if v is None or v == "":
            return 0
        f = float(str(v).strip())
        return int(f) if math.isfinite(f) else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def _normalize_lang(code: Any, title: Any = "") -> str:
    """将 MediaInfo 的轨道语言码/标题归一化为 TMDB 使用的 ISO-639-1 语种码（粤语单独标为 cn）。"""
    t_str = str(title or "").strip()
    if t_str and _CANTONESE_RE.search(t_str):
        return "cn"
    raw = str(code or "").strip().lower().replace("_", "-")
    if raw in ("zh-hk", "zh-yue", "yue", "cn"):
        return "cn"
    if raw:
        if raw in _LANG_TO_ISO1:
            return _LANG_TO_ISO1[raw]
        base = raw.split("-", 1)[0]
        if base in _LANG_TO_ISO1:
            return _LANG_TO_ISO1[base]
    if t_str:
        if _MANDARIN_RE.search(t_str):
            return "zh"
        low_t = t_str.lower()
        for word in re.split(r"[^a-z]+", low_t):
            if word in _LANG_TO_ISO1 and len(word) >= 3:
                return _LANG_TO_ISO1[word]
    return ""


def _parse_valid_date(raw: Any) -> str:
    """提取合法的容器编码日期（YYYY-MM-DD，限定在 2000-01-01 ~ 今天，过滤异常系统时钟）。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    m = _DATE_YMD_RE.search(s)
    if not m:
        return ""
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        dt = date(y, mo, d)
    except ValueError:
        return ""
    today = date.today()
    if dt < date(2000, 1, 1) or dt > today + timedelta(days=2):
        return ""
    return dt.strftime("%Y-%m-%d")


def _clean_container_title(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s or len(s) < 2 or len(s) > 160:
        return ""
    if _JUNK_CONTAINER_TITLE_RE.search(s):
        return ""
    # 过滤纯数字/纯符号占位符
    if not re.search(r"[A-Za-z\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]{2,}", s):
        return ""
    return s


def extract_media_hints_from_json(mi_json: Mapping[str, Any]) -> dict[str, Any]:
    """从官方 mediainfo `--Output=JSON` 原始对象提取刮削辅助信号。"""
    media = mi_json.get("media") if isinstance(mi_json, Mapping) else {}
    tracks = (media.get("track") if isinstance(media, Mapping) else None) or []
    if not isinstance(tracks, list):
        return {}

    gen: Mapping[str, Any] = {}
    vid0: Mapping[str, Any] = {}
    audio_langs: list[str] = []
    sub_langs: list[str] = []

    for tr in tracks:
        if not isinstance(tr, Mapping):
            continue
        tt = str(tr.get("@type") or "")
        if tt == "General" and not gen:
            gen = tr
        elif tt == "Video" and not vid0:
            vid0 = tr
        elif tt == "Audio":
            a_title = str(tr.get("Title") or "")
            if a_title and _COMMENTARY_RE.search(a_title):
                continue
            lg = _normalize_lang(tr.get("Language"), a_title)
            if lg and lg not in audio_langs:
                audio_langs.append(lg)
        elif tt == "Text":
            lg = _normalize_lang(tr.get("Language"), tr.get("Title"))
            if lg and lg not in sub_langs:
                sub_langs.append(lg)

    dur_sec = _to_float(gen.get("Duration")) or _to_float(vid0.get("Duration"))
    # MediaInfo --Full 某些旧版本或特定封装可能给毫秒（> 86400 视作毫秒）
    if dur_sec > 86400:
        dur_sec = dur_sec / 1000.0
    dur_min = round(dur_sec / 60.0, 2) if dur_sec > 0 else 0.0
    fps = round(_to_float(vid0.get("FrameRate")), 3)

    raw_title = gen.get("Movie") or gen.get("Title") or ""
    container_title = _clean_container_title(raw_title)

    imdb_id = None
    for fld in (raw_title, gen.get("Comment"), gen.get("Description")):
        if fld:
            m_im = _IMDB_RE.search(str(fld))
            if m_im:
                imdb_id = m_im.group(1).lower()
                break

    enc_date = _parse_valid_date(gen.get("Encoded_Date")) or _parse_valid_date(gen.get("Tagged_Date"))
    w = _to_int(vid0.get("Width"))
    h = _to_int(vid0.get("Height"))

    if dur_min <= 0 and not audio_langs and not container_title and not imdb_id:
        return {}
    return {
        "duration_min": dur_min,
        "fps": fps,
        "audio_langs": audio_langs,
        "sub_langs": sub_langs,
        "container_title": container_title,
        "imdb_id": imdb_id,
        "encoded_date": enc_date,
        "width": w,
        "height": h,
    }


def extract_media_hints_from_summary(summary: Mapping[str, Any]) -> dict[str, Any]:
    """从 hub115 MediaProbeStore 已缓存的 summary 字典提取刮削辅助信号（0 流量、0 CLI 开销）。"""
    if not isinstance(summary, Mapping):
        return {}
    gen = summary.get("general")
    if not isinstance(gen, Mapping):
        gen = {}
    vids = summary.get("videos") or []
    auds = summary.get("audios") or []
    texts = summary.get("texts") or []

    dur_sec = _to_float(gen.get("duration_sec"))
    dur_min = round(dur_sec / 60.0, 2) if dur_sec > 0 else 0.0
    v0 = vids[0] if vids and isinstance(vids[0], Mapping) else {}
    fps = round(_to_float(v0.get("fps")), 3)

    audio_langs: list[str] = []
    for a in auds:
        if not isinstance(a, Mapping):
            continue
        at = str(a.get("title") or "")
        if at and _COMMENTARY_RE.search(at):
            continue
        lg = _normalize_lang(a.get("language"), at)
        if lg and lg not in audio_langs:
            audio_langs.append(lg)

    sub_langs: list[str] = []
    for t in texts:
        if not isinstance(t, Mapping):
            continue
        lg = _normalize_lang(t.get("language"), t.get("title"))
        if lg and lg not in sub_langs:
            sub_langs.append(lg)

    raw_title = gen.get("title") or ""
    container_title = _clean_container_title(raw_title)
    m_im = _IMDB_RE.search(str(raw_title)) if raw_title else None
    imdb_id = m_im.group(1).lower() if m_im else None

    if dur_min <= 0 and not audio_langs and not container_title and not imdb_id:
        return {}
    return {
        "duration_min": dur_min,
        "fps": fps,
        "audio_langs": audio_langs,
        "sub_langs": sub_langs,
        "container_title": container_title,
        "imdb_id": imdb_id,
        "encoded_date": _parse_valid_date(gen.get("encoded_date")),
        "width": _to_int(v0.get("width")),
        "height": _to_int(v0.get("height")),
    }


def probe_local_mediainfo(
    filepath: str,
    *,
    mediainfo_bin: str = "mediainfo",
    timeout_sec: float = 15.0,
) -> Optional[dict[str, Any]]:
    """本地文件轻量探测（供独立版 media_tidy 使用，仅读头尾元数据）。"""
    if not filepath or not os.path.isfile(filepath):
        return None
    abs_path = os.path.abspath(filepath)
    try:
        proc = subprocess.run(
            [mediainfo_bin, "--Output=JSON", "--ParseSpeed=0", abs_path],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            shell=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        jd = json.loads(proc.stdout)
        if isinstance(jd, list) and jd:
            jd = jd[0]
        if not isinstance(jd, dict):
            return None
        hints = extract_media_hints_from_json(jd)
        return hints or None
    except Exception:
        return None


def runtime_diff_minutes(mi: Mapping[str, Any], tmdb_runtime: Optional[int]) -> Optional[float]:
    """计算实际片长与 TMDB 片长差（分钟），自动兼容 25fps PAL 加速（约 4.17% 缩短）。"""
    dur = _to_float(mi.get("duration_min"))
    rt = _to_int(tmdb_runtime)
    if dur < 5.0 or rt < 5:
        return None
    diff = abs(dur - rt)
    fps = _to_float(mi.get("fps"))
    if 24.8 <= fps <= 25.2:
        diff = min(diff, abs(dur * (25.0 / 24.0) - rt))
    return diff


def audio_langs_suppress_asian_vod(mi: Optional[Mapping[str, Any]]) -> bool:
    """当 MediaInfo 明确检出非华语/非东亚音轨（如 FriDay 台区平台上的法语片）时，抑制亚洲 VOD 惩罚。"""
    if not mi:
        return False
    al = set(mi.get("audio_langs") or ())
    if not al:
        return False
    return not bool(al & {"zh", "cn", "ja", "ko", "th"})


def score_media_info_match(
    mi: Optional[Mapping[str, Any]],
    *,
    is_tv: bool,
    tmdb_runtime: Optional[int] = None,
    orig_lang: str = "",
    release_date: str = "",
    release_year: Optional[int] = None,
) -> float:
    """
    依据 MediaInfo 物理证据（片长 + 音轨语种 + 容器编码时间）给出候选打分修正量。
    仅加减合理幅度，使真实匹配明显胜出同名干扰项，同时不强行覆盖完全无关的片名。
    """
    if not mi:
        return 0.0
    bonus = 0.0

    # 1. 电影片长核验（含 PAL 25fps 校正）
    if not is_tv:
        rdiff = runtime_diff_minutes(mi, tmdb_runtime)
        if rdiff is not None:
            base = max(_to_float(mi.get("duration_min")), float(_to_int(tmdb_runtime)), 1.0)
            rrel = rdiff / base
            if rdiff <= 3.0 or rrel <= 0.03:
                bonus += 0.12
            elif rdiff <= 6.0 or rrel <= 0.06:
                bonus += 0.06
            elif rdiff >= 30.0 or rrel >= 0.30:
                bonus -= 0.24
            elif rdiff >= 12.0 and rrel >= 0.12:
                bonus -= 0.12

    # 2. 音轨语种核验
    al = set(mi.get("audio_langs") or ())
    ol = (orig_lang or "").strip().lower()
    if al and ol:
        zh_pair = (ol in ("zh", "cn")) and bool(al & {"zh", "cn"})
        if ol in al or zh_pair:
            bonus += 0.10
        elif len(al) == 1:
            # 单音轨且语种不符：非英语/普通话常见配音语种（如法/日/韩/粤/意/丹麦等）视为强冲突
            only_l = next(iter(al))
            bonus -= (0.05 if only_l in ("en", "zh") else 0.14)

    # 3. 编码时间上限守卫（文件封装于 2022-08 则不可能是 2023-06 或 2026 年上映的新片）
    enc_s = str(mi.get("encoded_date") or "").strip()
    if enc_s and len(enc_s) == 10:
        try:
            enc_dt = datetime.strptime(enc_s, "%Y-%m-%d").date()
        except ValueError:
            enc_dt = None
        if enc_dt is not None:
            rel_s = str(release_date or "").strip()[:10]
            rel_dt: Optional[date] = None
            if len(rel_s) == 10:
                try:
                    rel_dt = datetime.strptime(rel_s, "%Y-%m-%d").date()
                except ValueError:
                    rel_dt = None
            if rel_dt is not None:
                if rel_dt > enc_dt + timedelta(days=60):
                    bonus -= 0.28
            elif release_year is not None and _to_int(release_year) > enc_dt.year + 1:
                bonus -= 0.25

    return bonus


def format_media_hint_tag(mi: Optional[Mapping[str, Any]]) -> str:
    if not mi:
        return ""
    parts: list[str] = []
    dur = _to_float(mi.get("duration_min"))
    if dur >= 1.0:
        fps = _to_float(mi.get("fps"))
        if 24.8 <= fps <= 25.2:
            parts.append(f"{dur:.0f}m@25fps")
        else:
            parts.append(f"{dur:.0f}m")
    al = list(mi.get("audio_langs") or ())
    if al:
        parts.append("/".join(al[:2]))
    if mi.get("container_title"):
        parts.append("title")
    return f"MI:{'·'.join(parts)}" if parts else ""
