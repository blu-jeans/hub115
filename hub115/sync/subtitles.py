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


def download_verified(
    api: P115ApiClient,
    rf: RemoteFile,
    *,
    prefetched_url: Optional[str] = None,
    on_fast_result: Optional[Callable[[bool], None]] = None,
) -> tuple[Optional[bytes], str]:
    """拉取非空小文件并严格校验长度与 sha1（支持 <=50MB 预取直链加速，任一不匹配自动回退常规单文件拉取）。"""
    if prefetched_url and 0 < rf.size <= _SMALL_BATCH_MAX_BYTES and len(rf.sha1) == 40:
        read_fn = getattr(api, "read_url_bytes", None)
        if callable(read_fn):
            try:
                fast_data = read_fn(prefetched_url, max_bytes=rf.size)
                if fast_data and len(fast_data) == rf.size:
                    if hashlib.sha1(fast_data).hexdigest().upper() == rf.sha1:
                        if on_fast_result is not None:
                            on_fast_result(True)
                        return fast_data, "ok"
            except (BudgetExceededError, BatchFatalError, CallAbortedError):
                raise
            except Exception:
                pass
            if on_fast_result is not None:
                on_fast_result(False)

    if not rf.pickcode:
        return None, "missing_pickcode"

    try:
        data = api.read_small_file(rf.pickcode, max_bytes=rf.size)
    except (BudgetExceededError, BatchFatalError, CallAbortedError):
        raise
    except Exception as exc:
        return None, f"download_error:{type(exc).__name__}:{exc}"

    if not data:
        return None, "empty_response"

    if len(data) != rf.size:
        return None, f"size_mismatch:{len(data)}!={rf.size}"

    if rf.sha1:
        actual_sha1 = hashlib.sha1(data).hexdigest().upper()
        if actual_sha1 != rf.sha1:
            return None, f"sha1_mismatch:{actual_sha1}!={rf.sha1}"

    return data, "ok"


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
