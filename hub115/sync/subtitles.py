# -*- coding: utf-8 -*-
"""
外挂字幕按需拉取与完整性校验（唯一 115 出口：api115.P115ApiClient.read_small_file）。

边界保障：
  - 0 字节字幕直接原子写空文件，0 次 API 请求（避免 Range: bytes=0-0 触发 HTTP 416）；
  - 严格传 max_bytes=rf.size，并强制校验 len(data) == rf.size；
  - 若云端提供 40 位 sha1，强制比对本地计算 SHA-1 一致后再原子替换；
  - 单文件下载失败隔离返回错误详情，绝不中断整批 STRM 同步；仅 BudgetExceededError / BatchFatalError 向上抛出。
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from pathlib import Path
from typing import Optional

from api115 import BatchFatalError, BudgetExceededError, CallAbortedError, P115ApiClient

from ..core.fsutil import FilePerms, atomic_write_bytes
from .remote import RemoteFile


_SMALL_BATCH_MAX_BYTES = P115ApiClient.SMALL_FILE_BATCH_MAX_BYTES
_SMALL_WEB_MAX_BYTES = P115ApiClient.SMALL_FILE_WEB_MAX_BYTES


def _api_method(api: P115ApiClient, name: str):
    if isinstance(api, P115ApiClient):
        fn = getattr(api, name, None)
        return fn if callable(fn) else None
    cls_fn = getattr(type(api), name, None)
    if callable(cls_fn):
        fn = getattr(api, name, None)
        return fn if callable(fn) else None
    return None


def _verify_bytes(data: Optional[bytes], rf: RemoteFile) -> tuple[bool, str]:
    if not data:
        return False, "empty_response"
    if len(data) != rf.size:
        return False, f"size_mismatch:{len(data)}!={rf.size}"
    if rf.sha1:
        actual_sha1 = hashlib.sha1(data).hexdigest().upper()
        if actual_sha1 != rf.sha1:
            return False, f"sha1_mismatch:{actual_sha1}!={rf.sha1}"
    return True, "ok"


def download_verified(
    api: P115ApiClient,
    rf: RemoteFile,
    *,
    prefetched_url: Optional[str] = None,
    on_fast_result: Optional[Callable[[bool], None]] = None,
) -> tuple[Optional[bytes], str]:
    """拉取非空小文件并严格校验长度与 sha1（支持 <=50MB 预取加速；常规通道失败时自动触发两级小文件兜底救活）。"""
    tried_sha1_fast = False
    if prefetched_url and 0 < rf.size <= _SMALL_BATCH_MAX_BYTES and len(rf.sha1) == 40:
        read_fn = getattr(api, "read_url_bytes", None)
        if callable(read_fn):
            tried_sha1_fast = True
            try:
                fast_data = read_fn(prefetched_url, max_bytes=rf.size)
                ok_fast, _ = _verify_bytes(fast_data, rf)
                if ok_fast:
                    if on_fast_result is not None:
                        on_fast_result(True)
                    return fast_data, "ok"
            except (BudgetExceededError, BatchFatalError, CallAbortedError):
                raise
            except Exception:
                pass
            if on_fast_result is not None:
                on_fast_result(False)

    primary_detail = "missing_pickcode"
    primary_not_found = False
    if rf.pickcode:
        try:
            if isinstance(api, P115ApiClient):
                # 由外层 download_verified 统一做带完整长度+SHA-1 校验的两级救活，关闭内层重复兜底
                data = api.read_small_file(rf.pickcode, max_bytes=rf.size, allow_fallback=False)
            else:
                data = api.read_small_file(rf.pickcode, max_bytes=rf.size)
            ok_pri, primary_detail = _verify_bytes(data, rf)
            if ok_pri:
                return data, "ok"
        except (BudgetExceededError, BatchFatalError, CallAbortedError):
            raise
        except Exception as exc:
            primary_detail = f"download_error:{type(exc).__name__}:{exc}"
            primary_not_found = P115ApiClient._is_not_found_small_error(exc)

    # 明确已删除/不存在时直接返回，不做无效救活
    if primary_not_found:
        return None, primary_detail

    # 常规单文件拉取失败时，按体积依次触发两级严格校验兜底（单条受限/异常小文件同样可救活）
    read_url_fn = _api_method(api, "read_url_bytes")
    if callable(read_url_fn):
        # 第一级兜底：<=50MB 按 40 位 SHA-1 取直链（免 Cookie）
        if not tried_sha1_fast and 0 < rf.size <= _SMALL_BATCH_MAX_BYTES and len(rf.sha1) == 40:
            batch_fn = _api_method(api, "batch_small_file_urls")
            if callable(batch_fn):
                try:
                    u_map = batch_fn([rf.sha1], batch_size=1)
                    u1 = u_map.get(rf.sha1) if isinstance(u_map, dict) else None
                    if isinstance(u1, str) and u1.startswith(("http://", "https://")):
                        d1 = read_url_fn(u1, max_bytes=rf.size)
                        ok1, _ = _verify_bytes(d1, rf)
                        if ok1:
                            return d1, "ok"
                except (BudgetExceededError, BatchFatalError, CallAbortedError):
                    raise
                except Exception:
                    pass

        # 第二级兜底：<=200MB 免 Cookie 小文件直链（覆盖 50~200MB 或缺 SHA-1 场景）
        if rf.pickcode and 0 < rf.size <= _SMALL_WEB_MAX_BYTES:
            web_fn = _api_method(api, "get_small_file_web_url")
            if callable(web_fn):
                try:
                    u2 = web_fn(rf.pickcode)
                    u2_str = str(u2 or "").strip()
                    if u2_str.startswith(("http://", "https://")):
                        hdrs2 = getattr(u2, "headers", None)
                        if rf.size > _SMALL_BATCH_MAX_BYTES:
                            d2 = read_url_fn(u2_str, max_bytes=rf.size, headers=hdrs2, hard_limit=_SMALL_WEB_MAX_BYTES)
                        else:
                            d2 = read_url_fn(u2_str, max_bytes=rf.size, headers=hdrs2)
                        ok2, _ = _verify_bytes(d2, rf)
                        if ok2:
                            return d2, "ok"
                except (BudgetExceededError, BatchFatalError, CallAbortedError):
                    raise
                except Exception:
                    pass

    return None, primary_detail


def fetch_subtitle(
    api: P115ApiClient,
    rf: RemoteFile,
    dst_path: Path,
    *,
    fsync: bool = False,
    perms: Optional[FilePerms] = None,
    prefetched_url: Optional[str] = None,
    on_fast_result: Optional[Callable[[bool], None]] = None,
) -> tuple[bool, Optional[os.stat_result], str]:
    """
    拉取单个外挂字幕并原子写入 dst_path。
    返回 (ok, stat_result | None, detail)。
    """
    if rf.size == 0:
        try:
            st = atomic_write_bytes(dst_path, b"", tag=rf.fid, fsync=fsync, perms=perms)
            return True, st, "empty_zero_api"
        except OSError as exc:
            return False, None, f"write_empty_failed:{type(exc).__name__}:{exc}"

    if prefetched_url:
        data, detail = download_verified(api, rf, prefetched_url=prefetched_url, on_fast_result=on_fast_result)
    else:
        data, detail = download_verified(api, rf)
    if data is None:
        return False, None, detail

    try:
        st = atomic_write_bytes(dst_path, data, tag=rf.fid, fsync=fsync, perms=perms)
    except OSError as exc:
        return False, None, f"write_failed:{type(exc).__name__}:{exc}"

    return True, st, "ok"


__all__ = ["download_verified", "fetch_subtitle"]
