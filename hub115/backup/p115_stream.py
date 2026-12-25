# -*- coding: utf-8 -*-
"""
115 网盘高速 CDN 流式下载器与源目录树扫描器（backup/p115_stream.py）：
  - 面向 `115 → GD` 与 `115 → 本机` 传输方向；
  - 仅在首次建流（或直链过期重取）时经 P115ApiClient 调用一次官方取链 API，
    随后几十 GB 视频流量全程走独立直连 HTTPS 长连接，绝不占用 P115Gate 锁；
  - 支持 Range 断线自动续读、readinto 1 MiB 零拷贝与直链过期自动刷新重试。
"""

from __future__ import annotations

import hashlib
import http.client
import os
import socket
import ssl
import threading
import time
import urllib.parse
from collections import deque
from collections.abc import Callable
from typing import Any, Optional

from api115 import P115ApiClient

from .filters import BackupFileFilter

_DEFAULT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
_DUAL_LANE_MIN_SIZE = 8 * 1024 * 1024  # >= 8 MiB 启用 IDM 同款双长连接并行直写
_IO_CHUNK = 1024 * 1024                # 1 MiB 零拷贝读块


class P115DownloadError(RuntimeError):
    """115 CDN 流式下载失败。"""


class P115StreamReader:
    """
    115 文件高速 CDN 下载器：
      - `download_to_file`: IDM 同款「双长连接直写落盘」（整文件仅 2 次 HTTP GET，前半/后半各自持久长连接满速直写，
        杜绝短分段频繁重建 TLS 与 115 CDN 403 限流；若第 2 路遇 403 自动平滑回退单长连接续完）；
      - `read_exact_at`: 通用顺序流读取（供 115 → GD / SMB / SFTP 复用，单条持久长连接 + Chrome UA 去重）。
    """

    def __init__(
        self,
        api: P115ApiClient,
        pickcode: str,
        *,
        expected_size: int,
        timeout: float = 60.0,
    ) -> None:
        self._api = api
        self._pickcode = str(pickcode or "").strip()
        self._size = max(0, int(expected_size or 0))
        self._timeout = max(15.0, float(timeout))
        self._ssl_ctx = ssl.create_default_context()
        self._url: str = ""
        self._headers: dict[str, str] = {}
        self._url_lock = threading.Lock()
        self._conn: Optional[http.client.HTTPConnection] = None
        self._resp: Optional[http.client.HTTPResponse] = None
        self._pos: int = 0

    def _close_conn(self) -> None:
        if self._resp is not None:
            try:
                self._resp.close()
            except Exception:
                pass
            self._resp = None
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def close(self) -> None:
        self._close_conn()

    def _refresh_url(self, *, force_prev: str = "") -> tuple[str, dict[str, str]]:
        with self._url_lock:
            if self._url and force_prev and self._url != force_prev:
                return self._url, dict(self._headers)
            url_obj = self._api.get_download_url(self._pickcode, user_agent=_DEFAULT_UA)
            u = str(url_obj or "").strip()
            if not u or not u.startswith(("http://", "https://")):
                raise P115DownloadError(f"115 取直链失败 (pickcode={self._pickcode})")
            raw_hdrs = dict(getattr(url_obj, "headers", None) or {})
            # 按小写键去重 User-Agent，杜绝同时发 user-agent 与 User-Agent 两个冲突头
            hdrs: dict[str, str] = {}
            ua_val = _DEFAULT_UA
            for k, v in raw_hdrs.items():
                if k.lower() == "user-agent":
                    if str(v or "").strip():
                        ua_val = str(v).strip()
                else:
                    hdrs[k] = v
            hdrs["User-Agent"] = ua_val
            self._url = u
            self._headers = hdrs
            return self._url, dict(self._headers)

    def _connect_range(
        self,
        start: int,
        end: Optional[int],
        *,
        allow_403_abort: bool = False,
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse, str]:
        """建立一条持久长连接读取 [start, end]（end=None 表示到文件尾）。"""
        last_err: Optional[Exception] = None
        for attempt in range(4):
            with self._url_lock:
                cur_url = self._url
                cur_hdrs = dict(self._headers)
            if not cur_url:
                cur_url, cur_hdrs = self._refresh_url()
            orig_url = cur_url
            if end is not None:
                cur_hdrs["Range"] = f"bytes={start}-{end}"
            elif start > 0:
                cur_hdrs["Range"] = f"bytes={start}-"
            cur_hdrs["Accept-Encoding"] = "identity"
            cur_hdrs["Connection"] = "close"

            conn: Optional[http.client.HTTPConnection] = None
            resp: Optional[http.client.HTTPResponse] = None
            try:
                for _redir in range(5):
                    sp = urllib.parse.urlsplit(cur_url)
                    scheme = sp.scheme.lower()
                    host = sp.hostname or ""
                    port = sp.port or (443 if scheme == "https" else 80)
                    path = (sp.path or "/") + (f"?{sp.query}" if sp.query else "")
                    if scheme == "https":
                        conn = http.client.HTTPSConnection(host, port, timeout=self._timeout, context=self._ssl_ctx)
                    else:
                        conn = http.client.HTTPConnection(host, port, timeout=self._timeout)
                    conn.connect()
                    if conn.sock is not None:
                        try:
                            # 仅设 TCP_NODELAY；严禁调用 SO_RCVBUF，否则在 Linux 默认 rmem_max=208KB 下会
                            # 锁死 SOCK_RCVBUF_LOCK 并关闭 tcp_rmem 动态窗口自动调优，把单流限死在 ~3.5 MB/s
                            conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        except OSError:
                            pass
                    req_h = dict(cur_hdrs)
                    req_h["Host"] = host if (port in (80, 443)) else f"{host}:{port}"
                    conn.request("GET", path, headers=req_h)
                    resp = conn.getresponse()
                    st = int(resp.status)
                    if st in (301, 302, 303, 307, 308):
                        loc = resp.getheader("Location") or ""
                        resp.close()
                        conn.close()
                        resp = conn = None
                        if not loc:
                            raise P115DownloadError("115 CDN 302 缺少 Location")
                        cur_url = urllib.parse.urljoin(cur_url, loc)
                        continue
                    if st in (401, 403, 410):
                        resp.close()
                        conn.close()
                        resp = conn = None
                        if st == 403 and allow_403_abort:
                            raise PermissionError("CDN_403_FALLBACK")
                        self._refresh_url(force_prev=orig_url)
                        last_err = P115DownloadError(f"115 CDN 直链返回 HTTP {st}，已刷新直链重试")
                        time.sleep(0.5 * (attempt + 1))
                        break
                    if (start > 0 or end is not None) and st not in (200, 206):
                        resp.close()
                        conn.close()
                        resp = conn = None
                        raise P115DownloadError(f"115 CDN Range 下载异常 (HTTP {st})")
                    if start > 0 and st != 206:
                        resp.close()
                        conn.close()
                        resp = conn = None
                        raise P115DownloadError(f"115 CDN 未响应 Range 请求 (期望 206，实得 {st})")
                    if start == 0 and end is None and st not in (200, 206):
                        resp.close()
                        conn.close()
                        resp = conn = None
                        raise P115DownloadError(f"115 CDN 下载异常 (HTTP {st})")
                    return conn, resp, orig_url
            except PermissionError:
                raise
            except P115DownloadError:
                raise
            except Exception as exc:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                last_err = exc
                time.sleep(min(6.0, 0.8 * (2 ** attempt)))
        raise P115DownloadError(f"115 CDN 建立下载流失败: {last_err}")

    def download_to_file(
        self,
        dst_part_path: str,
        *,
        lanes: int = 2,
        on_bytes: Optional[Callable[[int, int], None]] = None,
        check_stop: Optional[Callable[[], str]] = None,
        rate_wait: Optional[Callable[[int], None]] = None,
    ) -> str:
        """
        IDM 同款双长连接直写落盘：
          - 文件 >= 8 MiB 且 lanes=2 时，将文件一分为二（[0, mid) 与 [mid, size)），
            每路只建 1 条持久长连接满速直写临时文件，全程仅 2 次 HTTP GET；
          - 若第 2 路建连即遭 403，自动零浪费回退由第 1 路连续拉完剩余后半段；
          - 返回完整文件的 40 位大写 SHA-1。
        """
        total = self._size
        if total <= 0:
            with open(dst_part_path, "wb"):
                pass
            return hashlib.sha1().hexdigest().upper()

        self._refresh_url()
        use_dual = int(lanes or 1) >= 2 and total >= _DUAL_LANE_MIN_SIZE

        with open(dst_part_path, "wb") as init_fp:
            init_fp.truncate(total)

        stop_ev = threading.Event()

        def _stream_range(
            lane_idx: int,
            start: int,
            end: int,
            *,
            hasher: Optional[Any] = None,
            allow_403_abort: bool = False,
        ) -> None:
            cur = start
            buf = bytearray(_IO_CHUNK)
            mv = memoryview(buf)
            retries = 0
            with open(dst_part_path, "r+b", buffering=_IO_CHUNK) as fp:
                fp.seek(cur)
                while cur <= end:
                    if stop_ev.is_set():
                        raise InterruptedError("stop")
                    if check_stop is not None:
                        st = check_stop()
                        if st:
                            stop_ev.set()
                            raise InterruptedError(st)
                    conn: Optional[http.client.HTTPConnection] = None
                    resp: Optional[http.client.HTTPResponse] = None
                    try:
                        conn, resp, _ = self._connect_range(
                            cur,
                            end,
                            allow_403_abort=allow_403_abort and cur == start,
                        )
                        retries = 0
                        while cur <= end:
                            if stop_ev.is_set():
                                raise InterruptedError("stop")
                            if check_stop is not None:
                                st = check_stop()
                                if st:
                                    stop_ev.set()
                                    raise InterruptedError(st)
                            want = min(_IO_CHUNK, end - cur + 1)
                            n = int(resp.readinto(mv[:want]) or 0)
                            if n <= 0:
                                break
                            view = mv[:n]
                            fp.write(view)
                            if hasher is not None:
                                hasher.update(view)
                            cur += n
                            if rate_wait is not None:
                                rate_wait(n)
                            if on_bytes is not None:
                                on_bytes(lane_idx, n)
                    except (InterruptedError, PermissionError):
                        raise
                    except Exception as exc:
                        retries += 1
                        if retries > 5:
                            raise P115DownloadError(f"115 下载通道 #{lane_idx} 中断 ({cur}/{end + 1}): {exc}") from exc
                        time.sleep(min(6.0, 0.8 * (2 ** (retries - 1))))
                        fp.seek(cur)
                    finally:
                        if resp is not None:
                            try:
                                resp.close()
                            except Exception:
                                pass
                        if conn is not None:
                            try:
                                conn.close()
                            except Exception:
                                pass
                    if cur <= end:
                        # 连接提前 EOF：断点续读剩余区间
                        retries += 1
                        if retries > 5:
                            raise P115DownloadError(f"115 下载流提前结束: lane={lane_idx} offset={cur}/{end + 1}")
                        time.sleep(0.5)
                        fp.seek(cur)

        sha_h = hashlib.sha1()
        if not use_dual:
            _stream_range(1, 0, total - 1, hasher=sha_h)
            return sha_h.hexdigest().upper()

        mid = total // 2
        errs: list[BaseException] = []
        lane2_fallback = [False]

        def _run_lane1() -> None:
            try:
                _stream_range(1, 0, mid - 1, hasher=sha_h)
            except BaseException as exc:
                errs.append(exc)
                stop_ev.set()

        def _run_lane2() -> None:
            try:
                _stream_range(2, mid, total - 1, hasher=None, allow_403_abort=True)
            except PermissionError:
                # 115 CDN 拒收第 2 路连接：静默交回第 1 路顺延拉完，绝不报错
                lane2_fallback[0] = True
            except BaseException as exc:
                errs.append(exc)
                stop_ev.set()

        t1 = threading.Thread(target=_run_lane1, name="p115-dl-1", daemon=True)
        t2 = threading.Thread(target=_run_lane2, name="p115-dl-2", daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        if errs:
            raise errs[0]

        if lane2_fallback[0]:
            _stream_range(1, mid, total - 1, hasher=sha_h)
            return sha_h.hexdigest().upper()

        # 第 2 路已落盘且仍在 Linux Page Cache 热内存中，顺序补算后半段 SHA-1（约 0.1~0.3s）
        buf_h = bytearray(_IO_CHUNK)
        mv_h = memoryview(buf_h)
        with open(dst_part_path, "rb") as rf:
            rf.seek(mid)
            rem = total - mid
            while rem > 0:
                n = rf.readinto(mv_h[: min(_IO_CHUNK, rem)])
                if not n:
                    raise P115DownloadError(f"校验阶段读取本地文件长度不足 ({total - rem}/{total})")
                sha_h.update(mv_h[:n])
                rem -= n
        return sha_h.hexdigest().upper()

    def _open_at(self, offset: int) -> None:
        self._close_conn()
        conn, resp, _ = self._connect_range(offset, None)
        self._conn = conn
        self._resp = resp
        self._pos = offset

    def read_exact_at(
        self,
        offset: int,
        want: int,
        dst_buf: bytearray,
        *,
        on_bytes: Optional[Callable[[int], None]] = None,
        check_stop: Optional[Callable[[], str]] = None,
    ) -> int:
        """从 offset 处精确读取 want 字节进 dst_buf（单条持久长连接 + readinto 零拷贝 + 断线自动 Range 续读）。"""
        mv = memoryview(dst_buf)
        got = 0
        retries = 0
        while got < want:
            if check_stop is not None:
                st = check_stop()
                if st:
                    raise InterruptedError(st)
            target_off = offset + got
            if self._resp is None or self._pos != target_off:
                self._open_at(target_off)
            assert self._resp is not None
            step = min(_IO_CHUNK, want - got)
            try:
                n = int(self._resp.readinto(mv[got : got + step]) or 0)
            except Exception as exc:
                self._close_conn()
                retries += 1
                if retries > 5:
                    raise P115DownloadError(f"115 下载流多次中断: {exc}") from exc
                time.sleep(min(8.0, 0.8 * (2 ** (retries - 1))))
                continue
            if n <= 0:
                self._close_conn()
                if target_off >= self._size and self._size > 0:
                    break
                retries += 1
                if retries > 4:
                    raise P115DownloadError(f"115 下载流提前结束: offset={target_off}/{self._size}")
                time.sleep(1.0)
                continue
            got += n
            self._pos += n
            if on_bytes is not None:
                on_bytes(n)
        return got


def scan_115_tree(
    api: P115ApiClient,
    root_cid: str,
    *,
    dir_mode: str = "contents",
    root_name: str = "",
    file_filter: Optional[BackupFileFilter] = None,
    check_control: Optional[Callable[[], str]] = None,
    on_progress: Optional[Callable[[str], None]] = None,
    on_short: Optional[Callable[[str], None]] = None,
) -> tuple[str, list[dict[str, Any]], list[str]]:
    """
    BFS 扫描 115 指定目录（自动支持排除目录剪枝与 BackupFileFilter），
    返回 (status='done'|'paused'|'cancelled', files_list, rel_dirs_list)。
    """
    rcid = str(root_cid or "0").strip() or "0"
    start_rel = root_name.strip("/") if (dir_mode == "keep_root" and root_name and rcid != "0") else ""
    q: deque[tuple[str, str, int]] = deque([(rcid, start_rel, 0)])
    visited: set[str] = {rcid}
    files: list[dict[str, Any]] = []
    dirs_seen: list[str] = [start_rel] if start_rel else []
    scanned_dirs = 0

    while q:
        if check_control is not None:
            ctrl = check_control()
            if ctrl in ("pause", "cancel"):
                return ("cancelled" if ctrl == "cancel" else "paused"), files, dirs_seen
        cur_cid, cur_rel, depth = q.popleft()
        scanned_dirs += 1
        if on_progress is not None and (scanned_dirs == 1 or scanned_dirs % 10 == 0):
            on_progress(f"扫描 115 目录 ({scanned_dirs} 目录 / {len(files)} 文件)…")

        offset = want = 0
        ids: set[str] = set()
        while True:
            if check_control is not None:
                ctrl = check_control()
                if ctrl in ("pause", "cancel"):
                    return ("cancelled" if ctrl == "cancel" else "paused"), files, dirs_seen
            page = api.list_dir_page(cur_cid, offset=offset, limit=200, order="file_name", asc=True)
            items = page.get("items") or []
            for it in items:
                nm = str(it.get("name") or "").strip()
                if not nm:
                    continue
                ids.add(str(it.get("id") or ""))
                if it.get("is_dir"):
                    cid_sub = str(it.get("id") or "").strip()
                    if not cid_sub or cid_sub in visited:
                        continue
                    next_rel = (f"{cur_rel}/{nm}" if cur_rel else nm) if dir_mode != "flatten" else ""
                    if file_filter is not None:
                        skip_d, _ = file_filter.should_skip_dir(nm, next_rel)
                        if skip_d:
                            continue
                    if depth >= 40:
                        if on_short is not None:
                            on_short(f"115 目录 {next_rel or nm} 超过目录层级上限")
                        continue
                    visited.add(cid_sub)
                    if next_rel:
                        dirs_seen.append(next_rel)
                    q.append((cid_sub, next_rel, depth + 1))
                else:
                    sz = max(0, int(it.get("size") or 0))
                    sha1 = str(it.get("sha1") or "").strip().upper()
                    pc = str(it.get("pickcode") or "").strip()
                    fid = str(it.get("id") or "").strip()
                    mt = int(it.get("mtime") or 0)
                    state = "pending"
                    reason = ""
                    if file_filter is not None:
                        keep, why = file_filter.evaluate_file(nm, rel_dir=cur_rel, size=sz, mtime=mt)
                        if not keep:
                            state, reason = "filtered", why
                    files.append(
                        {
                            "src_id": pc or fid,
                            "fid": fid,
                            "pickcode": pc,
                            "rel_dir": cur_rel,
                            "name": nm,
                            "size": sz,
                            "sha1": sha1,
                            "mtime": mt,
                            "state": state,
                            "reason": reason,
                        }
                    )
            cnt = int(page.get("count") or 0)
            offset += len(items)
            want = max(want, cnt)
            if not items or offset >= cnt:
                if len(ids) < want and on_short is not None:
                    on_short(f"115 目录列表不完整（{len(ids)}/{want}）")
                break

    return "done", files, dirs_seen


__all__ = ["P115DownloadError", "P115StreamReader", "scan_115_tree"]
