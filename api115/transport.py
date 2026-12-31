# -*- coding: utf-8 -*-
"""
115 网盘原生零依赖 HTTP 协议传输层（纯 Python 标准库，彻底脱离 p115client）。

包含：
  - P115URL          : 下载直链对象（str 子类，附带 headers / id / pickcode / name / size / sha1）
  - NativeOpenClient : 115 官方 OpenAPI 原生客户端（Authorization: Bearer <access_token>）
  - NativeCookieClient: 115 Cookie 原生客户端（支撑 3 处高倍效接口、扫码登录、双 Cookie 自动续登、免扫码签发 OpenAPI 与降级兜底）

兼容 Python 3.10+，零第三方依赖（仅使用 urllib.request / ssl / gzip / zlib / json / hashlib / base64）。
"""

from __future__ import annotations

import atexit
import base64
import collections
import gzip
import hashlib
import html
import http.client
import json
import os
import re
import select
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, Optional

from .cipher import ecdh_aes_decrypt, ecdh_aes_encrypt, ecdh_encode_token, make_upload_payload, rsa_decrypt, rsa_encrypt
from .errors import BatchError, HttpApiError
from .pickcode import get_stable_point, to_id, to_pickcode
from .recycle import RB_MAX_LIMIT, TID_JOINED_RE, validate_tids
from .utils import LOGIN_PAT, RISK_PAT

OPEN_BASE_URL = "https://proapi.115.com"
WEB_BASE_URL = "https://webapi.115.com"
QRCODE_BASE_URL = "https://qrcodeapi.115.com"
UPLB_BASE_URL = "https://uplb.115.com"
LIFE_BASE_URL = "https://life.115.com"
DEFAULT_UPLOAD_APP_VERSION = "30.5.1"

LIXIAN_APP_VERSION = "27.0.5.7"  # 云下载加密接口使用的客户端版本号

DEFAULT_HTTP_TIMEOUT = 60.0
BATCH_HTTP_TIMEOUT = 120.0

DEFAULT_HEADERS: dict[str, str] = {
    "Accept": "*/*",
    "Accept-Encoding": "gzip, deflate",
    "Connection": "keep-alive",
    "User-Agent": "Mozilla/5.0",
}

_DEFAULT_CODE_VERIFIER = "0" * 64
_DEFAULT_CODE_CHALLENGE = base64.b64encode(hashlib.md5(_DEFAULT_CODE_VERIFIER.encode("ascii")).digest()).decode("ascii")
_DEFAULT_CODE_CHALLENGE_METHOD = "md5"

_CRE_SET_COOKIE = re.compile(r"[0-9a-f]{32}=[0-9a-f]{32}[^;]*", re.I)
_UID_RE = re.compile(r"(?:^|;\s*)UID=(\d+)(?:_([A-Za-z0-9]+))?", re.I)

_SSL_CTX = ssl.create_default_context()

# 进程级缓存：user_id -> stable_point（同一账号永久不变）
_STABLE_POINT_CACHE: dict[str, str] = {}
_USER_KEY_CACHE: dict[str, str] = {}
_CACHE_LOCK = threading.Lock()


class _KeepAlivePool:
    """
    纯标准库线程安全按 Host HTTP/HTTPS Keep-Alive 长连接池（供 115 API 调用复用 TLS 1.3 连接）：
      - 消除每次请求新建 TCP + TLS 握手（单次节省 50~150ms）；
      - 启动时缓存系统代理配置，避免 Windows 每次调用读注册表；
      - 取用前零等待 select 检测对端 FIN，半开死连接自动丢弃；
      - 仅在复用连接发送阶段（未送达服务端）遇断连时换新重发，接收阶段绝不隐式重试（严守 <=3/s 限速）；
      - 不自动跟随 3xx 重定向，杜绝 Cookie/Authorization 跨域泄漏；
      - 注册 fork 清理与 atexit 关闭，安全兼容多进程。
    """

    def __init__(self, *, max_idle: int = 4, idle_ttl: float = 15.0):
        self._lock = threading.Lock()
        self._idle: dict[
            tuple[str, str, int, Optional[tuple[str, int, Optional[str]]]],
            collections.deque[tuple[http.client.HTTPConnection, float]],
        ] = {}
        self._max_idle = max(1, int(max_idle))
        self._idle_ttl = max(3.0, float(idle_ttl))
        try:
            self._proxies = urllib.request.getproxies()
        except Exception:
            self._proxies = {}

    def _resolve_proxy(self, scheme: str, host: str) -> Optional[tuple[str, int, Optional[str]]]:
        raw = self._proxies.get(scheme) or self._proxies.get("all") or ""
        if not raw:
            return None
        try:
            if urllib.request.proxy_bypass(host):
                return None
        except Exception:
            pass
        pu = urllib.parse.urlsplit(raw if "://" in raw else f"http://{raw}")
        if pu.hostname:
            auth_hdr: Optional[str] = None
            if pu.username is not None or pu.password is not None:
                user = urllib.parse.unquote(pu.username or "")
                pwd = urllib.parse.unquote(pu.password or "")
                tok = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
                auth_hdr = f"Basic {tok}"
            return (pu.hostname, int(pu.port or (443 if pu.scheme == "https" else 80)), auth_hdr)
        return None

    @staticmethod
    def _is_dead(conn: http.client.HTTPConnection) -> bool:
        sock = getattr(conn, "sock", None)
        if sock is None:
            return True
        try:
            r, _, _ = select.select([sock], [], [], 0.0)
            return bool(r)
        except Exception:
            return True

    @staticmethod
    def _new_conn(
        scheme: str,
        host: str,
        port: int,
        proxy: Optional[tuple[str, int, Optional[str]]],
        timeout: float,
    ) -> http.client.HTTPConnection:
        if proxy is not None:
            if scheme == "https":
                c: http.client.HTTPConnection = http.client.HTTPSConnection(
                    proxy[0], proxy[1], timeout=timeout, context=_SSL_CTX
                )
                tun_hdrs = {"Proxy-Authorization": proxy[2]} if proxy[2] else None
                c.set_tunnel(host, port, headers=tun_hdrs)
                return c
            return http.client.HTTPConnection(proxy[0], proxy[1], timeout=timeout)
        if scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=timeout, context=_SSL_CTX)
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def _acquire(
        self,
        key: tuple[str, str, int, Optional[tuple[str, int, Optional[str]]]],
        timeout: float,
    ) -> tuple[http.client.HTTPConnection, bool]:
        now = time.monotonic()
        with self._lock:
            dq = self._idle.get(key)
            while dq:
                conn, ts = dq.pop()
                if (now - ts) < self._idle_ttl and not self._is_dead(conn):
                    try:
                        conn.timeout = timeout
                        if conn.sock is not None:
                            conn.sock.settimeout(timeout)
                        return conn, True
                    except Exception:
                        pass
                try:
                    conn.close()
                except Exception:
                    pass
        scheme, host, port, proxy = key
        return self._new_conn(scheme, host, port, proxy, timeout), False

    def _release(
        self, key: tuple[str, str, int, Optional[tuple[str, int, Optional[str]]]], conn: http.client.HTTPConnection
    ) -> None:
        with self._lock:
            dq = self._idle.setdefault(key, collections.deque())
            if len(dq) >= self._max_idle:
                try:
                    conn.close()
                except Exception:
                    pass
            else:
                dq.append((conn, time.monotonic()))

    def clear(self) -> None:
        with self._lock:
            for dq in self._idle.values():
                while dq:
                    conn, _ = dq.pop()
                    try:
                        conn.close()
                    except Exception:
                        pass
            self._idle.clear()

    def send(
        self,
        method: str,
        url: str,
        *,
        body: Optional[bytes],
        headers: dict[str, str],
        timeout: float,
        reuse: bool = True,
    ) -> tuple[int, str, Any, bytes]:
        pu = urllib.parse.urlsplit(url)
        scheme = (pu.scheme or "https").lower()
        host = pu.hostname or ""
        if not host:
            raise ValueError(f"非法 URL: {url!r}")
        port = int(pu.port or (443 if scheme == "https" else 80))
        proxy = self._resolve_proxy(scheme, host)
        key = (scheme, host, port, proxy)
        req_target = (url if (proxy is not None and scheme == "http") else ((pu.path or "/") + ("?" + pu.query if pu.query else "")))
        send_headers = headers
        if proxy is not None and scheme == "http" and proxy[2] and not any(k.lower() == "proxy-authorization" for k in headers):
            send_headers = dict(headers)
            send_headers["Proxy-Authorization"] = proxy[2]

        # reuse=False 用于不可重放的写请求：新建连接，断连时绝不换连接重发
        conn, reused = self._acquire(key, timeout) if reuse else (self._new_conn(scheme, host, port, proxy, timeout), False)
        try:
            try:
                conn.request(method, req_target, body=body, headers=send_headers)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, http.client.RemoteDisconnected):
                if not reused:
                    raise
                try:
                    conn.close()
                except Exception:
                    pass
                conn = self._new_conn(scheme, host, port, proxy, timeout)
                conn.request(method, req_target, body=body, headers=send_headers)
            resp = conn.getresponse()
            raw = resp.read()
            status = int(resp.status)
            reason = str(resp.reason or "")
            resp_headers = resp.msg
            if resp.will_close or status >= 500:
                try:
                    conn.close()
                except Exception:
                    pass
            else:
                self._release(key, conn)
            return status, reason, resp_headers, raw
        except BaseException:
            try:
                conn.close()
            except Exception:
                pass
            raise


    def send_bounded(
        self,
        method: str,
        url: str,
        *,
        body: Optional[bytes] = None,
        headers: Optional[Mapping[str, str]] = None,
        timeout: float = 20.0,
        max_bytes: Optional[int] = None,
        reuse: bool = True,
        follow_redirects: int = 0,
    ) -> tuple[int, str, Any, bytes]:
        """支持按字节上限读取与安全跟随重定向的 Keep-Alive 请求；未读完响应体时自动关闭连接避免串包。"""
        cur_method = method.upper()
        cur_url = str(url)
        cur_body = body
        cur_headers: dict[str, str] = {str(k): str(v) for k, v in (headers or {}).items() if v is not None}
        max_hops = max(0, int(follow_redirects or 0))

        for hop in range(max_hops + 1):
            pu = urllib.parse.urlsplit(cur_url)
            scheme = (pu.scheme or "https").lower()
            host = pu.hostname or ""
            if not host:
                raise ValueError(f"非法 URL: {cur_url!r}")
            port = int(pu.port or (443 if scheme == "https" else 80))
            proxy = self._resolve_proxy(scheme, host)
            key = (scheme, host, port, proxy)
            req_target = (
                cur_url
                if (proxy is not None and scheme == "http")
                else ((pu.path or "/") + ("?" + pu.query if pu.query else ""))
            )
            send_headers = cur_headers
            if proxy is not None and scheme == "http" and proxy[2] and not any(k.lower() == "proxy-authorization" for k in cur_headers):
                send_headers = dict(cur_headers)
                send_headers["Proxy-Authorization"] = proxy[2]

            conn, reused = (
                self._acquire(key, timeout) if reuse else (self._new_conn(scheme, host, port, proxy, timeout), False)
            )
            try:
                try:
                    conn.request(cur_method, req_target, body=cur_body, headers=send_headers)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, http.client.RemoteDisconnected):
                    if not reused:
                        raise
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = self._new_conn(scheme, host, port, proxy, timeout)
                    conn.request(cur_method, req_target, body=cur_body, headers=send_headers)
                resp = conn.getresponse()
                status = int(resp.status)
                reason = str(resp.reason or "")
                resp_headers = resp.msg
                loc = str(resp_headers.get("Location") or "").strip() if resp_headers is not None else ""

                if status in (301, 302, 303, 307, 308) and loc and max_hops > 0:
                    # 尽量排空小体积重定向体以复用源连接
                    try:
                        _redir_body = resp.read(65536)
                        drained = bool(resp.isclosed() or (resp.length is not None and resp.length == 0))
                    except Exception:
                        drained = False
                    if resp.will_close or not drained:
                        try:
                            conn.close()
                        except Exception:
                            pass
                    else:
                        self._release(key, conn)
                    if hop >= max_hops:
                        raise HttpApiError(
                            f"HTTP 重定向次数过多 ({max_hops})",
                            status_code=status,
                            url=str(url).split("?", 1)[0],
                        )
                    loc_safe = urllib.parse.quote(loc, safe=":/?#[]@!$&'()*+,;=-._~%")
                    next_url = urllib.parse.urljoin(cur_url, loc_safe)
                    next_pu = urllib.parse.urlsplit(next_url)
                    next_scheme = (next_pu.scheme or "").lower()
                    next_host = (next_pu.hostname or "").lower()
                    next_port = int(next_pu.port or (443 if next_scheme == "https" else 80))
                    if next_host != host.lower() or next_scheme != scheme or next_port != port:
                        cur_headers = {
                            k: v
                            for k, v in cur_headers.items()
                            if k.lower()
                            not in (
                                "authorization",
                                "cookie",
                                "proxy-authorization",
                                "x-emby-token",
                                "x-mediabrowser-token",
                            )
                        }
                    if status == 303 or (status in (301, 302) and cur_method == "POST"):
                        cur_method = "GET"
                        cur_body = None
                        cur_headers = {
                            k: v
                            for k, v in cur_headers.items()
                            if k.lower() not in ("content-length", "content-type")
                        }
                    cur_url = next_url
                    continue

                if cur_method == "HEAD":
                    # 显式 read() 让 http.client 完成响应关闭状态机，避免复用连接时报 ResponseNotReady
                    resp.read()
                    raw = b""
                    drained = True
                elif max_bytes is None:
                    raw = resp.read()
                    drained = True
                else:
                    lim = max(0, int(max_bytes))
                    raw = resp.read(lim) if lim > 0 else b""
                    drained = bool(resp.isclosed() or (resp.length is not None and resp.length == 0))

                if resp.will_close or status >= 500 or not drained:
                    try:
                        conn.close()
                    except Exception:
                        pass
                else:
                    self._release(key, conn)
                return status, reason, resp_headers, raw
            except BaseException:
                try:
                    conn.close()
                except Exception:
                    pass
                raise

        raise HttpApiError(f"HTTP 重定向次数过多 ({max_hops})", status_code=310, url=str(url).split("?", 1)[0])


KeepAlivePool = _KeepAlivePool
_POOL = _KeepAlivePool(max_idle=4, idle_ttl=15.0)
_CDN_POOL = _KeepAlivePool(max_idle=8, idle_ttl=30.0)
atexit.register(_POOL.clear)
atexit.register(_CDN_POOL.clear)
if hasattr(os, "register_at_fork"):
    try:
        os.register_at_fork(after_in_child=lambda: (_POOL.clear(), _CDN_POOL.clear()))
    except Exception:
        pass


class P115URL(str):
    """下载直链字符串（兼容 str，附带请求头与文件元信息）。"""

    id: int
    pickcode: str
    name: str
    size: int
    sha1: str
    is_dir: bool
    headers: dict[str, str]

    def __new__(
        cls,
        url: str,
        *,
        id: int = 0,
        pickcode: str = "",
        name: str = "",
        size: int = 0,
        sha1: str = "",
        is_dir: bool = False,
        headers: Optional[Mapping[str, str]] = None,
    ) -> "P115URL":
        obj = super().__new__(cls, str(url or ""))
        obj.id = int(id or 0)
        obj.pickcode = str(pickcode or "")
        obj.name = str(name or "")
        obj.size = int(size or 0)
        obj.sha1 = str(sha1 or "").upper()
        obj.is_dir = bool(is_dir)
        obj.headers = {str(k): str(v) for k, v in (headers or {}).items()}
        return obj

    @property
    def url(self) -> str:
        return str(self)

    def geturl(self) -> str:
        return str(self)


def _decompress_body(raw: bytes, encoding: str) -> bytes:
    enc = (encoding or "").strip().lower()
    if not raw or not enc or enc == "identity":
        return raw
    if "gzip" in enc:
        return gzip.decompress(raw)
    if "deflate" in enc:
        try:
            return zlib.decompress(raw)
        except zlib.error:
            return zlib.decompress(raw, -zlib.MAX_WBITS)
    return raw


def _parse_json_bytes(raw: bytes, *, status_code: int = 200, url: str = "") -> dict[str, Any]:
    text = raw.decode("utf-8", errors="replace").lstrip("\ufeff").strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
    except ValueError as exc:
        snippet = text[:200].replace("\n", " ")
        endpoint = url.split("?", 1)[0] if url else ""
        raise HttpApiError(
            f"HTTP {status_code} 非 JSON 响应 ({endpoint}): {snippet}",
            status_code=status_code,
            url=endpoint,
            body_snippet=snippet,
            non_json=True,
        ) from exc
    if isinstance(data, dict):
        return data
    return {"state": True, "data": data}


def _extract_set_cookie_header(resp_headers: Any) -> str:
    if resp_headers is None:
        return ""
    values: list[str] = []
    if hasattr(resp_headers, "get_all"):
        values = list(resp_headers.get_all("Set-Cookie") or ())
    elif isinstance(resp_headers, Mapping):
        v = resp_headers.get("Set-Cookie") or resp_headers.get("set-cookie")
        if v:
            values = [str(v)]
    for v in reversed(values):
        m = _CRE_SET_COOKIE.search(str(v))
        if m:
            return m.group(0)
    return ""


def _build_url(base_url: str, path: str, params: Optional[Mapping[str, Any]] = None) -> str:
    url = base_url.rstrip("/") + "/" + path.lstrip("/")
    if params:
        pairs = [(str(k), "" if v is None else str(v)) for k, v in params.items() if v is not None]
        if pairs:
            qs = urllib.parse.urlencode(pairs)
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}{qs}"
    return url


def _http_json(
    url: str,
    *,
    method: str = "GET",
    params: Optional[Mapping[str, Any]] = None,
    data: Optional[Mapping[str, Any] | bytes] = None,
    headers: Optional[Mapping[str, str]] = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT,
    return_headers: bool = False,
    reuse: bool = True,
) -> Any:
    """使用纯标准库 urllib.request 执行一次 115 HTTP JSON 请求。"""
    method_u = method.upper()
    if params:
        pairs = [(str(k), "" if v is None else str(v)) for k, v in params.items() if v is not None]
        if pairs:
            qs = urllib.parse.urlencode(pairs)
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}{qs}"

    req_headers: dict[str, str] = dict(DEFAULT_HEADERS)
    if headers:
        # 按小写键去重，确保调用方显式头覆盖默认头（如 User-Agent / Cookie / Authorization）
        lower_to_key = {k.lower(): k for k in req_headers}
        for k, v in headers.items():
            if v is None:
                continue
            kl = str(k).lower()
            if kl in lower_to_key:
                del req_headers[lower_to_key[kl]]
            req_headers[str(k)] = str(v)
            lower_to_key[kl] = str(k)

    body_bytes: Optional[bytes] = None
    if data is not None:
        if isinstance(data, (bytes, bytearray)):
            body_bytes = bytes(data)
        else:
            pairs = [(str(k), "" if v is None else str(v)) for k, v in data.items() if v is not None]
            body_bytes = urllib.parse.urlencode(pairs).encode("utf-8")
            if not any(k.lower() == "content-type" for k in req_headers):
                req_headers["Content-Type"] = "application/x-www-form-urlencoded; charset=utf-8"

    endpoint = url.split("?", 1)[0]
    status, reason, resp_headers, raw_body = _POOL.send(
        method_u, url, body=body_bytes, headers=req_headers, timeout=timeout, reuse=reuse
    )
    encoding = resp_headers.get("Content-Encoding", "") if resp_headers is not None else ""
    if 200 <= status < 300:
        raw = _decompress_body(raw_body, encoding)
        parsed = _parse_json_bytes(raw, status_code=status, url=endpoint)
        if return_headers:
            return parsed, resp_headers
        return parsed

    err_raw = b""
    try:
        err_raw = _decompress_body(raw_body, encoding)
    except Exception:
        err_raw = raw_body
    # 115 某些业务错误（如 token 过期）会带 HTTP 401/403 返回 JSON；405/429/5xx 一律视为可风控暂停或重试的 HttpApiError
    if status not in (405, 429) and 400 <= status < 500 and err_raw:
        try:
            parsed = _parse_json_bytes(err_raw, status_code=status, url=endpoint)
            if isinstance(parsed, dict) and parsed:
                if status == 401:
                    parsed["state"] = False
                else:
                    parsed.setdefault("state", False)
                if all(parsed.get(k) in (None, "", 0, "0") for k in ("code", "errno", "errNo", "statuscode")):
                    parsed["code"] = status
                parsed["_http_status"] = status
                if return_headers:
                    return parsed, resp_headers
                return parsed
        except Exception:
            pass
    snippet = err_raw.decode("utf-8", errors="replace")[:200].strip().replace("\n", " ")
    is_non_json = bool(snippet and not snippet.lstrip().startswith(("{", "[")))
    raise HttpApiError(
        f"HTTP {status} ({method_u} {endpoint}): {snippet or reason}",
        status_code=status,
        url=endpoint,
        body_snippet=snippet,
        non_json=is_non_json,
    )


def _http_bytes(
    url: str,
    *,
    method: str = "GET",
    params: Optional[Mapping[str, Any]] = None,
    data: Optional[bytes] = None,
    headers: Optional[Mapping[str, str]] = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT,
) -> tuple[int, bytes, Any]:
    """使用纯标准库按 Host Keep-Alive 连接池发送/接收原始二进制 HTTP 报文（供 4.0 秒传加密通信与二维码拉取使用）。"""
    method_u = method.upper()
    if params:
        pairs = [(str(k), "" if v is None else str(v)) for k, v in params.items() if v is not None]
        if pairs:
            qs = urllib.parse.urlencode(pairs)
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}{qs}"
    req_headers: dict[str, str] = dict(DEFAULT_HEADERS)
    if headers:
        lower_to_key = {k.lower(): k for k in req_headers}
        for k, v in headers.items():
            if v is None:
                continue
            kl = str(k).lower()
            if kl in lower_to_key:
                del req_headers[lower_to_key[kl]]
            req_headers[str(k)] = str(v)
            lower_to_key[kl] = str(k)
    endpoint = url.split("?", 1)[0]
    status, reason, resp_headers, raw_body = _POOL.send(
        method_u, url, body=data, headers=req_headers, timeout=timeout
    )
    encoding = resp_headers.get("Content-Encoding", "") if resp_headers is not None else ""
    if 200 <= status < 300:
        raw = _decompress_body(raw_body, encoding)
        return status, raw, resp_headers
    err_raw = b""
    try:
        err_raw = _decompress_body(raw_body, encoding)
    except Exception:
        err_raw = raw_body
    snippet = err_raw.decode("utf-8", errors="replace")[:200].strip().replace("\n", " ")
    raise HttpApiError(
        f"HTTP {status} ({method_u} {endpoint}): {snippet or reason}",
        status_code=status,
        url=endpoint,
        body_snippet=snippet,
        non_json=True,
    )


def fetch_qrcode_image(uid: str, *, base_url: str = QRCODE_BASE_URL, timeout: float = 15.0) -> bytes:
    """经由 api115 统一通道拉取 115 扫码登录二维码 PNG 字节。"""
    url = _build_url(base_url, "/api/1.0/web/1.0/qrcode", {"uid": str(uid)})
    _st, raw, _hdrs = _http_bytes(url, method="GET", headers={"Accept": "image/png,*/*"}, timeout=timeout)
    return raw


def download_range_bytes(
    url: str,
    byte_range: str,
    *,
    headers: Optional[Mapping[str, str]] = None,
    timeout: float = 30.0,
    max_bytes: int = 4 * 1024 * 1024,
) -> bytes:
    """按 HTTP Range（如 '0-4095'）经 Keep-Alive 连接池仅拉取极小区间字节，严格校验 206 与起始偏移。"""
    br = str(byte_range or "").strip()
    if br.lower().startswith("bytes="):
        br = br[6:].strip()
    if not br or "-" not in br:
        raise ValueError(f"非法 byte_range: {byte_range!r}")
    start_s, _, end_s = br.partition("-")
    expected_start = int(start_s) if start_s.isdigit() else None
    req_len = (
        (int(end_s) - expected_start + 1)
        if (expected_start is not None and end_s.isdigit() and int(end_s) >= expected_start)
        else max_bytes
    )
    read_cap = min(max_bytes, max(1, req_len))
    req_headers: dict[str, str] = {
        "Range": f"bytes={br}",
        "Accept": "*/*",
        "Connection": "keep-alive",
        "User-Agent": DEFAULT_HEADERS["User-Agent"],
    }
    if headers:
        lower_to_key = {k.lower(): k for k in req_headers}
        for k, v in headers.items():
            if v is None:
                continue
            kl = str(k).lower()
            if kl == "range":
                continue
            if kl in lower_to_key:
                del req_headers[lower_to_key[kl]]
            req_headers[str(k)] = str(v)
            lower_to_key[kl] = str(k)
    endpoint = str(url).split("?", 1)[0]
    status, reason, resp_headers, raw = _CDN_POOL.send_bounded(
        "GET",
        str(url),
        headers=req_headers,
        timeout=float(timeout),
        max_bytes=read_cap,
        reuse=True,
        follow_redirects=5,
    )
    if status >= 400:
        snippet = raw[:200].decode("utf-8", errors="replace").strip()
        raise HttpApiError(
            f"Range 下载 HTTP {status}: {snippet or reason}",
            status_code=status,
            url=endpoint,
            body_snippet=snippet,
        )
    if status != 206:
        raise HttpApiError(
            f"Range 下载未返回 206 (HTTP {status})",
            status_code=status,
            url=endpoint,
        )
    cr = str(resp_headers.get("Content-Range") or "") if resp_headers is not None else ""
    if expected_start is not None and cr:
        m_cr = re.match(r"bytes\s+(\d+)-", cr, re.I)
        if m_cr and int(m_cr.group(1)) != expected_start:
            raise HttpApiError(
                f"Range 起始偏移不匹配: 期望 {expected_start}, 返回 {cr}",
                status_code=status,
                url=endpoint,
            )
    return raw


def download_url_bytes(
    url: str,
    *,
    max_bytes: int,
    headers: Optional[Mapping[str, str]] = None,
    timeout: float = 20.0,
    byte_range: Optional[str] = None,
) -> bytes:
    """经 CDN Keep-Alive 连接池按字节上限拉取直链内容（支持可选 Range，失败抛 HttpApiError）。"""
    url_str = str(url or "").strip()
    if not url_str or not url_str.startswith(("http://", "https://")):
        return b""
    req_headers: dict[str, str] = {
        "Accept": "*/*",
        "Connection": "keep-alive",
        "User-Agent": DEFAULT_HEADERS["User-Agent"],
    }
    if byte_range:
        br = str(byte_range).strip()
        if not br.lower().startswith("bytes="):
            br = f"bytes={br}"
        req_headers["Range"] = br
    if headers:
        lower_to_key = {k.lower(): k for k in req_headers}
        for k, v in headers.items():
            if v is None:
                continue
            kl = str(k).lower()
            if kl in lower_to_key:
                del req_headers[lower_to_key[kl]]
            req_headers[str(k)] = str(v)
            lower_to_key[kl] = str(k)
    endpoint = url_str.split("?", 1)[0]
    status, reason, _resp_headers, raw = _CDN_POOL.send_bounded(
        "GET",
        url_str,
        headers=req_headers,
        timeout=float(timeout),
        max_bytes=max(1, int(max_bytes)),
        reuse=True,
        follow_redirects=5,
    )
    if status >= 300:
        snippet = raw[:200].decode("utf-8", errors="replace").strip()
        raise HttpApiError(
            f"HTTP {status} (GET {endpoint}): {snippet or reason}",
            status_code=status,
            url=endpoint,
            body_snippet=snippet,
        )
    return raw


def _check_resp_ok(resp: Any, op: str) -> dict[str, Any]:
    if not isinstance(resp, dict):
        raise BatchError(f"{op} 响应非 JSON 对象: {resp!r}")
    state = resp.get("state")
    code = resp.get("errno")
    if code in (None, "", 0, "0"):
        code = resp.get("errNo")
    if code in (None, "", 0, "0"):
        code = resp.get("code")
    is_false_state = (state is False) or (state == 0) or (state == "0")
    has_err_code = code not in (None, "", 0, "0")
    if is_false_state or (state not in (True, 1) and has_err_code):
        msg = resp.get("error") or resp.get("message") or resp.get("msg") or ""
        prefix = f"{op} 失败 (HTTP 401):" if resp.get("_http_status") == 401 else f"{op} 失败:"
        raise BatchError(f"{prefix} code={code} msg={msg}".strip())
    return resp


def _parse_cookie_dict(cookies: str | Mapping[str, Any]) -> dict[str, str]:
    if isinstance(cookies, Mapping):
        return {str(k).strip(): str(v).strip() for k, v in cookies.items() if str(k).strip() and v is not None}
    out: dict[str, str] = {}
    for seg in str(cookies or "").split(";"):
        seg = seg.strip()
        if not seg or "=" not in seg:
            continue
        k, _, v = seg.partition("=")
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


def _format_cookie_str(cookie_map: Mapping[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookie_map.items() if k and v is not None)


def _normalize_app_path(app: str) -> str:
    a = (app or "android").strip().lower()
    if a in ("windows", "mac", "linux"):
        return "os_" + a
    if a in ("ios", "115ios", "115ipad", "android", "115android", "harmony", "os_windows", "os_mac", "os_linux"):
        return a
    if a.endswith("ios"):
        return "ios"
    if a.endswith("ipad"):
        return "115ipad"
    return "android"


# ---------------------------------------------------------------- 1. 官方 OpenAPI 原生客户端

class NativeOpenClient:
    """115 官方开放平台 API 原生客户端（纯标准库，零依赖）。"""

    def __init__(
        self,
        access_token: str = "",
        refresh_token: str = "",
        *,
        app_id: int = 100195125,
        timeout: float = DEFAULT_HTTP_TIMEOUT,
        base_url: str = OPEN_BASE_URL,
    ):
        self.access_token = str(access_token or "").strip()
        self.refresh_token = str(refresh_token or "").strip()
        self.app_id = int(app_id or 100195125)
        self.timeout = float(timeout)
        self.base_url = base_url.rstrip("/")

    def _auth_headers(self, extra: Optional[Mapping[str, str]] = None) -> dict[str, str]:
        h: dict[str, str] = {}
        if self.access_token:
            h["Authorization"] = f"Bearer {self.access_token}"
        if extra:
            h.update({str(k): str(v) for k, v in extra.items() if v is not None})
        return h

    def request_open(
        self,
        path: str,
        *,
        method: str = "GET",
        params: Optional[Mapping[str, Any]] = None,
        data: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
        base_url: Optional[str] = None,
    ) -> dict[str, Any]:
        url = _build_url(base_url or self.base_url, path)
        return _http_json(
            url,
            method=method,
            params=params,
            data=data,
            headers=self._auth_headers(headers),
            timeout=self.timeout if timeout is None else float(timeout),
        )

    # ---- OAuth / PKCE 静态方法（无需 Authorization 头）

    @staticmethod
    def login_qrcode_token_open(
        payload: int | str | Mapping[str, Any],
        *,
        base_url: str = QRCODE_BASE_URL,
        timeout: float = DEFAULT_HTTP_TIMEOUT,
    ) -> dict[str, Any]:
        """POST https://qrcodeapi.115.com/open/authDeviceCode"""
        if isinstance(payload, (int, str)):
            body: dict[str, Any] = {
                "client_id": payload,
                "code_challenge": _DEFAULT_CODE_CHALLENGE,
                "code_challenge_method": _DEFAULT_CODE_CHALLENGE_METHOD,
            }
        else:
            body = dict(payload)
        return _http_json(_build_url(base_url, "/open/authDeviceCode"), method="POST", data=body, timeout=timeout)

    @staticmethod
    def login_qrcode_access_token_open(
        payload: str | Mapping[str, Any],
        *,
        base_url: str = QRCODE_BASE_URL,
        timeout: float = DEFAULT_HTTP_TIMEOUT,
    ) -> dict[str, Any]:
        """POST https://qrcodeapi.115.com/open/deviceCodeToToken"""
        if isinstance(payload, str):
            body: dict[str, Any] = {"uid": payload, "code_verifier": _DEFAULT_CODE_VERIFIER}
        else:
            body = dict(payload)
        return _http_json(_build_url(base_url, "/open/deviceCodeToToken"), method="POST", data=body, timeout=timeout)

    @staticmethod
    def login_refresh_token_open(
        payload: str | Mapping[str, Any],
        *,
        base_url: str = QRCODE_BASE_URL,
        timeout: float = DEFAULT_HTTP_TIMEOUT,
    ) -> dict[str, Any]:
        """POST https://qrcodeapi.115.com/open/refreshToken"""
        body = {"refresh_token": payload} if isinstance(payload, str) else dict(payload)
        return _http_json(_build_url(base_url, "/open/refreshToken"), method="POST", data=body, timeout=timeout)

    # ---- 官方 OpenAPI 文件与目录方法

    def user_info_open(self) -> dict[str, Any]:
        """GET https://proapi.115.com/open/user/info"""
        return self.request_open("/open/user/info", method="GET")

    def fs_info_open(self, payload: int | str | Mapping[str, Any], *, method: str = "GET") -> dict[str, Any]:
        """GET/POST https://proapi.115.com/open/folder/get_info"""
        if isinstance(payload, int):
            p: dict[str, Any] = {"file_id": payload}
        elif isinstance(payload, str):
            p = {"path": payload} if (payload.startswith("0") or not payload.isdigit()) else {"file_id": payload}
        else:
            p = dict(payload)
        if p.get("path"):
            raw_p = str(p["path"])
            if raw_p.startswith(("/", ">")):
                sep = raw_p[0]
                p["path"] = sep + raw_p.strip(sep)
            elif ">" in raw_p:
                p["path"] = "/" + raw_p.rstrip("/")
            else:
                p["path"] = "/" + raw_p.strip("/")
        if method.upper() == "POST":
            return self.request_open("/open/folder/get_info", method="POST", data=p)
        return self.request_open("/open/folder/get_info", method="GET", params=p)

    def fs_files_open(self, payload: int | str | Mapping[str, Any] | None = 0) -> dict[str, Any]:
        """GET https://proapi.115.com/open/ufile/files"""
        if payload is None:
            return self.request_open("/open/ufile/files", method="GET")
        if isinstance(payload, (int, str)):
            raw = {"cid": payload}
        else:
            raw = dict(payload)
        params: dict[str, Any] = {
            "aid": 1,
            "count_folders": 1,
            "limit": 32,
            "offset": 0,
            "record_open_time": 1,
            "show_dir": 1,
            "cid": 0,
            **raw,
        }
        if params.keys() & {"asc", "fc_mix", "o"}:
            params.setdefault("custom_order", 2)
        return self.request_open("/open/ufile/files", method="GET", params=params)

    def fs_mkdir_open(self, payload: str | Mapping[str, Any], *, pid: int | str = 0) -> dict[str, Any]:
        """POST https://proapi.115.com/open/folder/add"""
        body = {"pid": pid, "file_name": payload} if isinstance(payload, str) else dict(payload)
        body.setdefault("pid", pid)
        return self.request_open("/open/folder/add", method="POST", data=body)

    def fs_update_open(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """POST https://proapi.115.com/open/ufile/update"""
        return self.request_open("/open/ufile/update", method="POST", data=dict(payload))

    def fs_rename_open(self, payload: tuple[int | str, str] | Mapping[str, Any]) -> dict[str, Any]:
        """单文件/目录重命名（POST /open/ufile/update）。"""
        if isinstance(payload, tuple):
            body: dict[str, Any] = {"file_id": payload[0], "file_name": payload[1]}
        else:
            body = dict(payload)
        return self.fs_update_open(body)

    def fs_move_open(self, payload: int | str | Iterable[int | str] | Mapping[str, Any], *, pid: int | str = 0) -> dict[str, Any]:
        """POST https://proapi.115.com/open/ufile/move（单批最多 50,000）"""
        if isinstance(payload, (int, str)):
            body: dict[str, Any] = {"file_ids": str(payload)}
        elif isinstance(payload, Mapping):
            body = dict(payload)
        else:
            body = {"file_ids": ",".join(str(x) for x in payload)}
        body.setdefault("to_cid", pid)
        return self.request_open("/open/ufile/move", method="POST", data=body, timeout=BATCH_HTTP_TIMEOUT)

    def fs_delete_open(self, payload: int | str | Iterable[int | str] | Mapping[str, Any]) -> dict[str, Any]:
        """POST https://proapi.115.com/open/ufile/delete"""
        if isinstance(payload, (int, str)):
            body: dict[str, Any] = {"file_ids": str(payload)}
        elif isinstance(payload, Mapping):
            body = dict(payload)
        else:
            body = {"file_ids": ",".join(str(x) for x in payload)}
        return self.request_open("/open/ufile/delete", method="POST", data=body, timeout=BATCH_HTTP_TIMEOUT)

    def fs_copy_open(self, payload: int | str | Iterable[int | str] | Mapping[str, Any], *, pid: int | str = 0) -> dict[str, Any]:
        """POST https://proapi.115.com/open/ufile/copy"""
        if isinstance(payload, (int, str)):
            body: dict[str, Any] = {"file_id": str(payload)}
        elif isinstance(payload, Mapping):
            body = dict(payload)
        else:
            body = {"file_id": ",".join(str(x) for x in payload)}
        body.setdefault("pid", pid)
        return self.request_open("/open/ufile/copy", method="POST", data=body, timeout=BATCH_HTTP_TIMEOUT)

    def fs_search_open(self, payload: str | Mapping[str, Any]) -> dict[str, Any]:
        """GET https://proapi.115.com/open/ufile/search"""
        params = {"search_value": payload} if isinstance(payload, str) else dict(payload)
        return self.request_open("/open/ufile/search", method="GET", params=params)

    def recycle_list_open(self, offset: int = 0, limit: int = 50) -> dict[str, Any]:
        """GET https://proapi.115.com/open/rb/list"""
        lim = max(1, min(int(limit), RB_MAX_LIMIT))
        off = max(0, int(offset))
        return self.request_open("/open/rb/list", method="GET", params={"offset": off, "limit": lim})

    def recycle_revert_open(self, tids: Iterable[Any]) -> dict[str, Any]:
        """POST https://proapi.115.com/open/rb/revert（还原指定回收站条目）"""
        ids = validate_tids(tids)
        joined = ",".join(ids)
        if not TID_JOINED_RE.fullmatch(joined):
            raise ValueError("回收站还原 tid 参数非法")
        return self.request_open("/open/rb/revert", method="POST", data={"tid": joined}, timeout=BATCH_HTTP_TIMEOUT)

    def recycle_delete_open(self, tids: Iterable[Any]) -> dict[str, Any]:
        """POST https://proapi.115.com/open/rb/del（仅定点彻底删除；空或非法 tid 立即抛 ValueError，严防误清空）。"""
        ids = validate_tids(tids)
        joined = ",".join(ids)
        if not TID_JOINED_RE.fullmatch(joined):
            raise ValueError("回收站删除 tid 参数非法，已拒绝发送（防止误清空）")
        return self.request_open("/open/rb/del", method="POST", data={"tid": joined}, timeout=BATCH_HTTP_TIMEOUT)

    def recycle_clear_open(self) -> dict[str, Any]:
        """POST https://proapi.115.com/open/rb/del（清空整个回收站；刻意不接受任何参数）。"""
        return self.request_open("/open/rb/del", method="POST", data={}, timeout=BATCH_HTTP_TIMEOUT)

    def download_url_info_open(
        self,
        payload: str | Mapping[str, Any],
        *,
        user_agent: Optional[str] = None,
    ) -> dict[str, Any]:
        """POST https://proapi.115.com/open/ufile/downurl"""
        body = {"pick_code": str(payload)} if isinstance(payload, str) else dict(payload)
        ua = DEFAULT_HEADERS["User-Agent"] if user_agent is None else str(user_agent)
        req_headers = {"User-Agent": ua}
        resp = self.request_open("/open/ufile/downurl", method="POST", data=body, headers=req_headers)
        resp["headers"] = {"user-agent": ua}
        return resp

    def download_url_open(
        self,
        pickcode: str,
        *,
        strict: bool = True,
        user_agent: Optional[str] = None,
    ) -> P115URL:
        """获取文件官方 OpenAPI 直链，返回 P115URL（str 子类，附带 headers）。"""
        pc = str(pickcode or "").strip()
        resp = self.download_url_info_open(pc, user_agent=user_agent)
        _check_resp_ok(resp, "download_url_open")
        data = resp.get("data")
        if not isinstance(data, Mapping) or not data:
            raise BatchError(f"download_url_open 未返回下载链接 (pickcode={pc!r}): {resp}")
        for fid, info in data.items():
            if not isinstance(info, Mapping):
                continue
            url_obj = info.get("url")
            if strict and not url_obj:
                raise IsADirectoryError(f"fid={fid} 是目录，无法获取下载直链")
            url_str = str(url_obj.get("url") or "") if isinstance(url_obj, Mapping) else str(url_obj or "")
            return P115URL(
                url_str,
                id=int(fid) if str(fid).isdigit() else 0,
                pickcode=str(info.get("pick_code") or pc),
                name=str(info.get("file_name") or ""),
                size=int(info.get("file_size") or 0),
                sha1=str(info.get("sha1") or ""),
                is_dir=not bool(url_str),
                headers=resp.get("headers") or {},
            )
        raise FileNotFoundError(f"未找到 pickcode={pc!r} 对应的下载直链")

    def fs_video_open(
        self,
        payload: str | Mapping[str, Any],
        *,
        local: int = 1,
        user_agent: Optional[str] = None,
    ) -> dict[str, Any]:
        """GET https://proapi.115.com/open/video/play（local=1 返回 c=0 原画直链，免 Cookie 仅锁 UA）。"""
        params = {"pick_code": str(payload).strip()} if isinstance(payload, str) else dict(payload)
        if "pick_code" not in params and "pickcode" in params:
            params["pick_code"] = params.pop("pickcode")
        params.setdefault("local", int(local))
        ua = DEFAULT_HEADERS["User-Agent"] if user_agent is None else str(user_agent)
        resp = self.request_open("/open/video/play", method="GET", params=params, headers={"User-Agent": ua})
        resp["headers"] = {"user-agent": ua}
        return resp

    def download_url_video_open(
        self,
        pickcode: str,
        *,
        user_agent: Optional[str] = None,
    ) -> P115URL:
        """获取视频官方 OpenAPI 原画直链（local=1, c=0），绝不返回 m3u8 转码流。"""
        pc = str(pickcode or "").strip()
        resp = self.fs_video_open(pc, local=1, user_agent=user_agent)
        _check_resp_ok(resp, "download_url_video_open")
        info = resp.get("data")
        if not isinstance(info, Mapping) or not info:
            raise BatchError(f"download_url_video_open 未返回数据 (pickcode={pc!r}): {resp}")
        url_str = str(info.get("download_url") or info.get("origin_file_url") or "").strip()
        if not url_str or not url_str.startswith(("http://", "https://")):
            raise BatchError(f"download_url_video_open 未返回原画直链 (pickcode={pc!r})")
        if urllib.parse.urlsplit(url_str).path.lower().endswith(".m3u8"):
            raise BatchError(f"download_url_video_open 返回了转码 m3u8 而非原画直链 (pickcode={pc!r})")
        fid_raw = str(info.get("file_id") or "")
        return P115URL(
            url_str,
            id=int(fid_raw) if fid_raw.isdigit() else 0,
            pickcode=str(info.get("pick_code") or pc),
            name=str(info.get("file_name") or ""),
            size=int(info.get("file_size") or 0),
            sha1=str(info.get("file_sha1") or info.get("sha1") or ""),
            is_dir=False,
            headers=resp.get("headers") or {},
        )

    def upload_init_open(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """POST https://proapi.115.com/open/upload/init（官方 OpenAPI 上传初始化 / 秒传）。"""
        return self.request_open("/open/upload/init", method="POST", data=dict(payload))

    def upload_makedirs_open(self, path: str, *, pid: int | str = 0) -> dict[str, Any]:
        """通过官方 OpenAPI upload/init 单次创建多级相对目录并返回叶子 cid（注意：115 遇同名中间目录会自动重命名追加 (1)/(2)，非幂等）。"""
        clean_path = "/".join(p.strip() for p in str(path or "").replace("\\", "/").split("/") if p.strip())
        if not clean_path:
            raise ValueError("upload_makedirs_open 需要非空相对路径")
        pid_s = str(pid or "0").strip() or "0"
        pid_norm = pid_s.rpartition("_")[-1] if pid_s.startswith(("U_", "S_")) else str(to_id(pid_s))
        target = pid_s if pid_s.startswith(("U_", "S_")) else f"U_1_{pid_norm}"
        resp = self.upload_init_open(
            {
                "fileid": "0" * 40,
                "file_size": 0,
                "file_name": ".",
                "target": target,
                "path": clean_path,
            }
        )
        if isinstance(resp, dict) and resp.get("state"):
            data = resp.get("data") if isinstance(resp.get("data"), Mapping) else {}
            resp_target = str(data.get("target") or "").strip()
            if resp_target:
                resp["target"] = resp_target
                leaf_cid = resp_target.rpartition("_")[-1]
                if leaf_cid.isdigit() and leaf_cid != "0" and leaf_cid != pid_norm:
                    resp["cid"] = leaf_cid
        return resp

    def upload_get_token_open(self) -> dict[str, Any]:
        """GET https://proapi.115.com/open/upload/get_token（官方 OpenAPI 获取阿里云 OSS STS 上传凭据）。"""
        return self.request_open("/open/upload/get_token", method="GET")


# ---------------------------------------------------------------- 2. Cookie 端原生客户端

class NativeCookieClient:
    """115 Cookie 原生客户端（纯标准库，零依赖）。"""

    def __init__(
        self,
        cookies: str | Mapping[str, Any] = "",
        *,
        timeout: float = DEFAULT_HTTP_TIMEOUT,
        pacing_hook: Optional[Callable[[], None]] = None,
    ):
        self.timeout = float(timeout)
        self.pacing_hook = pacing_hook
        self.cookies: dict[str, str] = {}
        self.cookies_str: str = ""
        self._user_id: Optional[str] = None
        self._user_key: Optional[str] = None
        self._stable_point: Optional[str] = None
        if cookies:
            self.update_cookies(cookies)

    def update_cookies(self, cookies: str | Mapping[str, Any]) -> None:
        parsed = _parse_cookie_dict(cookies)
        if parsed:
            self.cookies.update(parsed)
        self.cookies_str = _format_cookie_str(self.cookies)
        self._user_id = None
        self._user_key = None

    def _pace(self) -> None:
        if self.pacing_hook is not None:
            self.pacing_hook()

    def _request(
        self,
        url: str,
        *,
        method: str = "GET",
        params: Optional[Mapping[str, Any]] = None,
        data: Optional[Mapping[str, Any] | bytes] = None,
        headers: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
        use_cookie: bool = True,
        return_headers: bool = False,
        reuse: bool = True,
    ) -> Any:
        h: dict[str, str] = {}
        if use_cookie and self.cookies_str:
            h["Cookie"] = self.cookies_str
        if headers:
            h.update({str(k): str(v) for k, v in headers.items() if v is not None})
        return _http_json(
            url,
            method=method,
            params=params,
            data=data,
            headers=h,
            timeout=self.timeout if timeout is None else float(timeout),
            return_headers=return_headers,
            reuse=reuse,
        )

    # ---- 账号元信息与 pickcode 不动点

    @property
    def user_id(self) -> int:
        if self._user_id is None:
            m = _UID_RE.search(self.cookies_str)
            if m:
                self._user_id = m.group(1)
            else:
                self._pace()
                resp = self.upload_info()
                _check_resp_ok(resp, "upload_info")
                uid = str(resp.get("user_id") or "").strip()
                if not uid.isdigit():
                    raise BatchError(f"无法从 Cookie 或 upload_info 获取 user_id: {resp}")
                self._user_id = uid
                uk = str(resp.get("userkey") or "").strip()
                if uk:
                    self._user_key = uk
                    with _CACHE_LOCK:
                        _USER_KEY_CACHE[uid] = uk
        return int(self._user_id)

    @property
    def user_key(self) -> str:
        if self._user_key:
            return self._user_key
        uid_s = str(self.user_id)
        with _CACHE_LOCK:
            cached = _USER_KEY_CACHE.get(uid_s)
        if cached:
            self._user_key = cached
            return cached
        self._pace()
        resp = self.upload_info()
        _check_resp_ok(resp, "upload_info")
        uk = str(resp.get("userkey") or "").strip()
        if not uk:
            raise BatchError(f"upload_info 未返回有效 userkey（Cookie 可能已失效）: {resp}")
        self._user_key = uk
        with _CACHE_LOCK:
            _USER_KEY_CACHE[uid_s] = uk
        return uk

    def upload_info(self) -> dict[str, Any]:
        """GET https://webapi.115.com/files/uploadinfo"""
        return self._request(_build_url(WEB_BASE_URL, "/files/uploadinfo"), method="GET")

    def verify_cookie_live(self) -> tuple[int, str]:
        """强制发一次真实 upload_info 联网验活（绕过旧进程缓存），确认 Cookie 有效后刷新缓存。"""
        resp = self.upload_info()
        _check_resp_ok(resp, "upload_info")
        uid_s = str(resp.get("user_id") or "").strip()
        uk = str(resp.get("userkey") or "").strip()
        if not uid_s.isdigit() or not uk:
            raise BatchError(f"upload_info 未返回有效 user_id/userkey（Cookie 可能已失效）: {resp}")
        self._user_id = uid_s
        self._user_key = uk
        with _CACHE_LOCK:
            _USER_KEY_CACHE[uid_s] = uk
        return int(uid_s), uk

    def seed_stable_point(self, pickcode_or_point: str) -> None:
        """从任一已知属于本账号的 pickcode 缓存不动点，避免 to_pickcode 额外查根目录。"""
        s = str(pickcode_or_point or "").strip()
        if not s:
            return
        try:
            sp = get_stable_point(s)
        except Exception:
            return
        self._stable_point = sp
        try:
            uid_s = str(self.user_id)
            with _CACHE_LOCK:
                _STABLE_POINT_CACHE[uid_s] = sp
        except Exception:
            pass

    @property
    def pickcode_stable_point(self) -> str:
        if self._stable_point:
            return self._stable_point
        uid_s = str(self.user_id)
        with _CACHE_LOCK:
            cached = _STABLE_POINT_CACHE.get(uid_s)
        if cached:
            self._stable_point = cached
            return cached
        self._pace()
        resp = self.fs_files({"cid": 0, "limit": 1, "show_dir": 1})
        _check_resp_ok(resp, "fs_files(pickcode_stable_point)")
        data = resp.get("data") or []
        if data and isinstance(data[0], Mapping):
            pc = str(data[0].get("pc") or data[0].get("pick_code") or "").strip()
            if pc:
                sp = get_stable_point(pc)
                self._stable_point = sp
                with _CACHE_LOCK:
                    _STABLE_POINT_CACHE[uid_s] = sp
                return sp
        return "0000"

    def to_pickcode(self, id_or_pickcode: int | str, prefix: str = "a", stable_point: str = "") -> str:
        if isinstance(id_or_pickcode, str):
            s = id_or_pickcode.strip()
            if s and not s.isdigit():
                return s
        return to_pickcode(id_or_pickcode, stable_point=stable_point or self.pickcode_stable_point, prefix=prefix)

    @staticmethod
    def to_id(pickcode_or_id: int | str) -> int:
        return to_id(pickcode_or_id)

    # ---- 扫码登录（静态方法）

    @staticmethod
    def login_qrcode_token(app: str = "web", *, base_url: str = QRCODE_BASE_URL, timeout: float = DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
        """GET https://qrcodeapi.115.com/api/1.0/{app}/1.0/token/"""
        return _http_json(_build_url(base_url, f"/api/1.0/{app}/1.0/token/"), method="GET", timeout=timeout)

    @staticmethod
    def login_qrcode_scan_status(payload: Mapping[str, Any], *, base_url: str = QRCODE_BASE_URL, timeout: float = DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
        """GET https://qrcodeapi.115.com/get/status/"""
        return _http_json(_build_url(base_url, "/get/status/"), method="GET", params=payload, timeout=timeout)

    @staticmethod
    def login_qrcode_scan_result(uid: str, app: str = "wechatmini", *, base_url: str = QRCODE_BASE_URL, timeout: float = DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
        """POST https://qrcodeapi.115.com/app/1.0/{app}/1.0/login/qrcode/"""
        eff_app = str(app or "wechatmini").strip().lower()
        headers: dict[str, str] = {}
        if eff_app == "desktop":
            eff_app = "web"
        elif eff_app in ("windows", "mac", "linux"):
            eff_app = "os_" + eff_app
        elif eff_app in ("ios", "qios", "ipad", "qipad"):
            ua_map = {
                "ios": "UPhone/1.0.0",
                "qios": "OfficePhone/1.0.0",
                "ipad": "UPad/1.0.0",
                "qipad": "OfficePad/1.0.0",
            }
            headers["User-Agent"] = ua_map[eff_app]
            eff_app = "ios"
        return _http_json(
            _build_url(base_url, f"/app/1.0/{eff_app}/1.0/login/qrcode/"),
            method="POST",
            data={"account": uid},
            headers=headers,
            timeout=timeout,
        )

    # ---- 已登录 Cookie 端模拟扫码：双 Cookie 自动续登 + 免扫码签发官方 OpenAPI

    def login_qrcode_scan(self, uid: str, *, base_url: str = QRCODE_BASE_URL) -> dict[str, Any]:
        """GET https://qrcodeapi.115.com/api/2.0/prompt.php"""
        return self._request(_build_url(base_url, "/api/2.0/prompt.php"), method="GET", params={"uid": uid})

    def login_qrcode_scan_confirm(self, uid: str, *, base_url: str = QRCODE_BASE_URL) -> dict[str, Any]:
        """GET https://qrcodeapi.115.com/api/2.0/slogin.php"""
        return self._request(
            _build_url(base_url, "/api/2.0/slogin.php"),
            method="GET",
            params={"key": uid, "uid": uid, "client": 0},
        )

    def login_another_app(
        self,
        app: str,
        *,
        replace: bool | "NativeCookieClient" = False,
        show_warning: bool = False,
    ) -> "NativeCookieClient":
        """用当前母 Cookie 自动签发目标设备端的新工作 Cookie（严格经由 pacing_hook 控频）。"""
        del show_warning
        target_app = str(app or "").strip().lower()
        if not target_app:
            raise ValueError("login_another_app 必须指定目标设备端 app")

        # 1. 取二维码 uid
        r_tok = _check_resp_ok(self.login_qrcode_token("web", timeout=self.timeout), "login_qrcode_token")
        uid = str((r_tok.get("data") or {}).get("uid") or "").strip()
        if not uid:
            raise BatchError(f"login_qrcode_token 未返回 uid: {r_tok}")

        # 2. 用当前母 Cookie 扫码并确认
        self._pace()
        _check_resp_ok(self.login_qrcode_scan(uid), "login_qrcode_scan")
        self._pace()
        _check_resp_ok(self.login_qrcode_scan_confirm(uid), "login_qrcode_scan_confirm")

        # 3. 绑定目标设备端并取回新 Cookie
        self._pace()
        r_res = _check_resp_ok(self.login_qrcode_scan_result(uid, app=target_app, timeout=self.timeout), "login_qrcode_scan_result")
        cookies = (r_res.get("data") or {}).get("cookie")
        if not isinstance(cookies, Mapping) or not cookies:
            raise BatchError(f"login_qrcode_scan_result(app={target_app}) 未返回 cookie: {r_res}")

        if isinstance(replace, NativeCookieClient):
            replace.update_cookies(cookies)
            return replace
        if replace is True:
            self.update_cookies(cookies)
            return self
        return NativeCookieClient(cookies, timeout=self.timeout, pacing_hook=self.pacing_hook)

    def login_another_open(
        self,
        app_id: int = 100195125,
        *,
        replace: bool | NativeOpenClient = False,
        show_warning: bool = False,
    ) -> NativeOpenClient:
        """用当前账号 Cookie 免扫码签发官方 OpenAPI (NativeOpenClient)。"""
        del show_warning
        eff_app_id = int(app_id or 100195125)

        # 1. 获取 OpenAPI PKCE 设备码 uid
        r_dev = _check_resp_ok(NativeOpenClient.login_qrcode_token_open(eff_app_id, timeout=self.timeout), "authDeviceCode")
        uid = str((r_dev.get("data") or {}).get("uid") or "").strip()
        if not uid:
            raise BatchError(f"authDeviceCode 未返回 uid: {r_dev}")

        # 2. 用当前账号 Cookie 扫码并确认授权
        self._pace()
        _check_resp_ok(self.login_qrcode_scan(uid), "login_qrcode_scan")
        self._pace()
        _check_resp_ok(self.login_qrcode_scan_confirm(uid), "login_qrcode_scan_confirm")

        # 3. 换取 access_token & refresh_token
        self._pace()
        r_tok = _check_resp_ok(NativeOpenClient.login_qrcode_access_token_open(uid, timeout=self.timeout), "deviceCodeToToken")
        data = r_tok.get("data") or {}
        at = str(data.get("access_token") or "").strip()
        rt = str(data.get("refresh_token") or "").strip()
        if not at:
            raise BatchError(f"deviceCodeToToken 未返回 access_token: {r_tok}")

        if isinstance(replace, NativeOpenClient):
            replace.access_token = at
            replace.refresh_token = rt
            replace.app_id = eff_app_id
            return replace
        return NativeOpenClient(at, rt, app_id=eff_app_id, timeout=self.timeout)

    # ---- 网盘列表 / 3 处高倍效批量接口 / 降级兜底接口

    def fs_files(self, payload: int | str | Mapping[str, Any] | None = 0) -> dict[str, Any]:
        """GET https://webapi.115.com/files"""
        if payload is None:
            return self._request(_build_url(WEB_BASE_URL, "/files"), method="GET")
        raw = {"cid": payload} if isinstance(payload, (int, str)) else dict(payload)
        params: dict[str, Any] = {
            "aid": 1,
            "count_folders": 1,
            "limit": 32,
            "offset": 0,
            "record_open_time": 1,
            "show_dir": 1,
            "cid": 0,
            **raw,
        }
        if params.keys() & {"asc", "fc_mix", "o"}:
            params.setdefault("custom_order", 2)
        return self._request(_build_url(WEB_BASE_URL, "/files"), method="GET", params=params)

    def fs_files_app(
        self,
        payload: int | str | Mapping[str, Any] | None = 0,
        *,
        app: str = "android",
        version: str = "2.0",
    ) -> dict[str, Any]:
        """GET https://proapi.115.com/{app}/{version}/ufile/files"""
        eff_app = _normalize_app_path(app)
        url = _build_url(OPEN_BASE_URL, f"/{eff_app}/{version}/ufile/files")
        if payload is None:
            return self._request(url, method="GET")
        raw = {"cid": payload} if isinstance(payload, (int, str)) else dict(payload)
        params: dict[str, Any] = {
            "aid": 1,
            "count_folders": 1,
            "limit": 32,
            "offset": 0,
            "record_open_time": 1,
            "show_dir": 1,
            "cid": 0,
            **raw,
        }
        if params.keys() & {"asc", "fc_mix", "o"}:
            params.setdefault("custom_order", 2)
        return self._request(url, method="GET", params=params)

    def download_folders_app(
        self,
        payload: int | str | Mapping[str, Any],
        *,
        app: str = "chrome",
        version: str = "2.0",
    ) -> dict[str, Any]:
        """高倍效接口 #1：平铺拉子目录树（GET https://proapi.115.com/app/2.0/chrome/downfolders，5,000 目录/页）。"""
        del app  # chrome 路径走纯明文 GET，无需 ECDH 加密
        url = _build_url(OPEN_BASE_URL, f"/app/{version}/chrome/downfolders")
        if isinstance(payload, str):
            p: dict[str, Any] = {"pickcode": payload}
        elif isinstance(payload, int):
            p = {"pickcode": self.to_pickcode(payload)}
        else:
            p = dict(payload)
        params = {"page": 1, "per_page": 5000, **p}
        return self._request(url, method="GET", params=params)

    def download_files_app(
        self,
        payload: int | str | Mapping[str, Any],
        *,
        app: str = "os_windows",
        version: str = "2.0",
    ) -> dict[str, Any]:
        """高速平铺拉文件骨架（5,000 文件/页）：os_windows 通道自带 40 位 sha1/fs/pc/pid（无文件名与 mtime）。"""
        if isinstance(payload, str):
            p: dict[str, Any] = {"pickcode": payload}
        elif isinstance(payload, int):
            p = {"pickcode": self.to_pickcode(payload)}
        else:
            p = dict(payload)
        params: dict[str, Any] = {"page": 1, "per_page": 5000, **p}
        if app in ("", "web", "desktop", "chrome"):
            url = _build_url(OPEN_BASE_URL, f"/app/{version}/chrome/downfiles")
            return self._request(url, method="GET", params=params)

        eff_app = app if app in ("windows", "mac", "linux", "os_windows", "os_mac", "os_linux") else "os_windows"
        base_ep = _build_url(OPEN_BASE_URL, f"/{eff_app}/{version}/ufile/downfiles")
        params["k_ec"] = ecdh_encode_token(int(time.time())).decode("ascii")
        req_url = _build_url(OPEN_BASE_URL, f"/{eff_app}/{version}/ufile/downfiles", params)
        self._pace()
        hdrs = dict(DEFAULT_HEADERS)
        hdrs["Cookie"] = self.cookies_str
        hdrs["Referer"] = OPEN_BASE_URL
        status, reason, resp_hdrs, raw_body = _POOL.send(
            "GET",
            req_url,
            body=None,
            headers=hdrs,
            timeout=self.timeout,
            reuse=True,
        )
        encoding = resp_hdrs.get("Content-Encoding", "") if resp_hdrs is not None else ""
        body_raw = _decompress_body(raw_body, encoding) if raw_body else b""

        def _decode_ecdh(buf: bytes) -> bytes:
            # 严禁仅凭首字节 0x7B/0x5B 判明文（AES 密文首字节亦有 2/256 概率撞上 '{' 或 '['）
            if not buf:
                return buf
            if buf.startswith((b'{"', b'["', b"[{", b"{}", b"[]")) and buf.rstrip().endswith((b"}", b"]")):
                return buf
            return ecdh_aes_decrypt(buf)

        if 200 <= status < 300:
            if not body_raw:
                raise BatchError(f"download_files_app 响应为空 ({base_ep})")
            dec = _decode_ecdh(body_raw)
            return _parse_json_bytes(dec, status_code=status, url=base_ep)

        if status not in (405, 429) and 400 <= status < 500 and body_raw:
            try:
                dec_err = _decode_ecdh(body_raw)
                parsed = _parse_json_bytes(dec_err, status_code=status, url=base_ep)
                if isinstance(parsed, dict) and parsed:
                    if status == 401:
                        parsed["state"] = False
                    else:
                        parsed.setdefault("state", False)
                    if all(parsed.get(k) in (None, "", 0, "0") for k in ("code", "errno", "errNo", "statuscode")):
                        parsed["code"] = status
                    parsed["_http_status"] = status
                    return parsed
            except Exception:
                pass
        snippet = body_raw[:200].decode("utf-8", errors="replace").strip().replace("\n", " ")
        is_non_json = bool(snippet and not snippet.lstrip().startswith(("{", "[")))
        raise HttpApiError(
            f"HTTP {status} (GET {base_ep}): {snippet or reason}",
            status_code=status,
            url=base_ep,
            body_snippet=snippet,
            non_json=is_non_json,
        )

    def fs_file_skim(
        self,
        file_ids: int | str | Sequence[int | str],
        *,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        """POST https://webapi.115.com/files/file：按 file_id 批量查文件名/pick_code/sha1/size（单批 500~1,000）。"""
        if isinstance(file_ids, (int, str)):
            fid_s = str(file_ids).strip()
        else:
            fid_s = ",".join(str(x).strip() for x in file_ids if str(x).strip())
        if not fid_s:
            return {"state": True, "data": []}
        resp = self._request(
            _build_url(WEB_BASE_URL, "/files/file"),
            method="POST",
            data={"file_id": fid_s},
            timeout=timeout if timeout is not None else BATCH_HTTP_TIMEOUT,
        )
        data = resp.get("data")
        if isinstance(data, list):
            for info in data:
                if isinstance(info, dict) and isinstance(info.get("file_name"), str):
                    info["file_name"] = html.unescape(info["file_name"])
        return resp

    def fs_makedirs_app(
        self,
        payload: str | Mapping[str, Any],
        *,
        pid: int | str = 0,
        app: str = "chrome",
    ) -> dict[str, Any]:
        """高倍效接口 #2：多级目录一跳创建（POST https://proapi.115.com/app/chrome/add_path，最多 25 级）。"""
        if app in ("", "chrome"):
            url = _build_url(OPEN_BASE_URL, "/app/chrome/add_path")
        else:
            url = _build_url(OPEN_BASE_URL, f"/{_normalize_app_path(app)}/2.0/ufile/add_path")
        body = {"path": payload} if isinstance(payload, str) else dict(payload)
        body.setdefault("parent_id", pid)
        return self._request(url, method="POST", data=body)

    def fs_rename(self, payload: tuple[int | str, str] | Mapping[str, Any] | Iterable[tuple[int | str, str]]) -> dict[str, Any]:
        """高倍效接口 #3：跨目录全局批量改名（POST https://webapi.115.com/files/batch_rename，1,000/批）。"""
        if isinstance(payload, tuple) and len(payload) == 2 and isinstance(payload[0], (int, str)):
            body: dict[str, Any] = {f"files_new_name[{payload[0]}]": payload[1]}
        elif isinstance(payload, Mapping):
            body = dict(payload)
        else:
            body = {f"files_new_name[{fid}]": name for fid, name in payload}
        return self._request(_build_url(WEB_BASE_URL, "/files/batch_rename"), method="POST", data=body, timeout=BATCH_HTTP_TIMEOUT)

    def fs_move_check_conflict(self, payload: int | str | Mapping[str, Any] | Iterable[int | str], *, pid: int | str = 0) -> dict[str, Any]:
        """POST https://webapi.115.com/files/move_check_conflict"""
        if isinstance(payload, (int, str)):
            body: dict[str, Any] = {"move_fids": payload}
        elif isinstance(payload, Mapping):
            body = dict(payload)
        else:
            body = {f"move_fids[{i}]": fid for i, fid in enumerate(payload)}
        body.setdefault("pid", pid)
        return self._request(_build_url(WEB_BASE_URL, "/files/move_check_conflict"), method="POST", data=body, timeout=BATCH_HTTP_TIMEOUT)

    def fs_move(self, payload: int | str | Mapping[str, Any] | Iterable[int | str], *, pid: int | str = 0) -> dict[str, Any]:
        """POST https://webapi.115.com/files/move"""
        if isinstance(payload, (int, str)):
            body: dict[str, Any] = {"fid": payload}
        elif isinstance(payload, Mapping):
            body = dict(payload)
        else:
            body = {f"fid[{i}]": fid for i, fid in enumerate(payload)}
        body.setdefault("pid", pid)
        return self._request(_build_url(WEB_BASE_URL, "/files/move"), method="POST", data=body, timeout=BATCH_HTTP_TIMEOUT)

    def fs_delete(self, payload: int | str | Mapping[str, Any] | Iterable[int | str]) -> dict[str, Any]:
        """POST https://webapi.115.com/rb/delete"""
        if isinstance(payload, (int, str)):
            body: dict[str, Any] = {"fid": payload}
        elif isinstance(payload, Mapping):
            body = dict(payload)
        else:
            body = {f"fid[{i}]": fid for i, fid in enumerate(payload)}
        return self._request(_build_url(WEB_BASE_URL, "/rb/delete"), method="POST", data=body, timeout=BATCH_HTTP_TIMEOUT)

    def recycle_list_web(self, offset: int = 0, limit: int = 50) -> dict[str, Any]:
        """GET https://webapi.115.com/rb（纯 Cookie 模式只读浏览降级；首版不开放 Cookie 写接口防与官方密码混淆）。"""
        lim = max(1, min(int(limit), RB_MAX_LIMIT))
        off = max(0, int(offset))
        return self._request(
            _build_url(WEB_BASE_URL, "/rb"),
            method="GET",
            params={"aid": 7, "cid": 0, "offset": off, "limit": lim, "format": "json"},
        )

    # ---- 离线下载（云下载）与分享接收；写请求一律 reuse=False

    def offline_add_urls(self, urls: list[str], cid: str) -> dict[str, Any]:
        """POST lixian.115.com/lixianssp/?ac=add_task_urls（M115 加密，批量添加链接任务）。"""
        payload = {"ac": "add_task_urls", "app_ver": LIXIAN_APP_VERSION, "uid": str(self.user_id), "wp_path_id": str(cid)}
        payload.update({f"url[{i}]": u for i, u in enumerate(urls)})
        enc = rsa_encrypt(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii")
        resp = self._request(
            "https://lixian.115.com/lixianssp/",
            method="POST",
            params={"ac": "add_task_urls", "t": int(time.time())},
            data={"data": enc},
            headers={"User-Agent": f"Mozilla/5.0 115Browser/{LIXIAN_APP_VERSION}"},
            reuse=False,
        )
        if isinstance(resp.get("data"), str) and resp["data"]:
            resp["data"] = json.loads(rsa_decrypt(resp["data"]).decode("utf-8"))
        return resp

    def offline_task_list(self, page: int = 1, *, stat: int = 0, page_size: int = 0) -> dict[str, Any]:
        """GET lixian.115.com 任务列表（同时带剩余配额 quota 与总配额 total；stat: 0=全部 1=失败 10=已完成 12=进行中）。"""
        params: dict[str, Any] = {"ct": "lixian", "ac": "task_lists", "page": int(page)}
        if stat:
            params["stat"] = int(stat)
        if page_size:
            params["page_size"] = max(1, min(int(page_size), 200))
        return self._request("https://lixian.115.com/lixian/", method="GET", params=params)

    def offline_task_count(self) -> dict[str, Any]:
        """GET lixian.115.com/?ct=lixian&ac=task_count：获取全量各状态离线任务精确计数。"""
        return self._request(
            "https://lixian.115.com/lixian/", method="GET", params={"ct": "lixian", "ac": "task_count"}
        )

    def offline_task_del(self, info_hash: str | Sequence[str]) -> dict[str, Any]:
        """只删除任务记录：flag 恒为 0，绝不删除已下载的文件；支持单条或多条批量删除。"""
        hashes = [str(info_hash)] if isinstance(info_hash, str) else [str(h) for h in info_hash]
        data: dict[str, Any] = {"flag": "0"}
        for idx, h in enumerate(hashes):
            data[f"hash[{idx}]"] = h
        return self._request(
            "https://lixian.115.com/lixian/",
            method="POST",
            params={"ct": "lixian", "ac": "task_del"},
            data=data,
            reuse=False,
        )

    def share_snap(self, share_code: str, receive_code: str, *, cid: str = "0", offset: int = 0, limit: int = 100) -> dict[str, Any]:
        """GET webapi.115.com/share/snap：分享内某目录的一页条目。"""
        return self._request(
            _build_url(WEB_BASE_URL, "/share/snap"),
            method="GET",
            params={"share_code": share_code, "receive_code": receive_code, "cid": cid, "offset": offset, "limit": limit},
            headers={"Referer": f"https://115cdn.com/s/{share_code}?password={receive_code}&"},
        )

    def share_receive(self, share_code: str, receive_code: str, file_ids: list[str], cid: str) -> dict[str, Any]:
        """POST webapi.115.com/share/receive：把分享内的条目转存到 cid。"""
        return self._request(
            _build_url(WEB_BASE_URL, "/share/receive"),
            method="POST",
            data={
                "user_id": str(self.user_id),
                "share_code": share_code,
                "receive_code": receive_code,
                "file_id": ",".join(file_ids),
                "cid": str(cid),
            },
            headers={"Referer": f"https://115cdn.com/s/{share_code}?password={receive_code}&"},
            reuse=False,
        )

    def share_my_list(self, *, offset: int = 0, limit: int = 50, share_state: int = 0) -> dict[str, Any]:
        """GET webapi.115.com/share/slist：我的分享链接列表（share_state: 0=全部, 1=仅正常）。"""
        params: dict[str, Any] = {"offset": max(0, int(offset)), "limit": max(1, min(int(limit), 200))}
        if share_state:
            params["share_state"] = int(share_state)
        return self._request(
            _build_url(WEB_BASE_URL, "/share/slist"),
            method="GET",
            params=params,
        )

    def share_update(self, share_codes: str | Sequence[str], **fields: Any) -> dict[str, Any]:
        """POST webapi.115.com/share/updateshare：更新/取消分享配置（支持逗号批量 share_code）。"""
        sc = str(share_codes) if isinstance(share_codes, str) else ",".join(str(x) for x in share_codes)
        data: dict[str, Any] = {"share_code": sc}
        for k, v in fields.items():
            if v is not None:
                data[k] = v
        return self._request(
            _build_url(WEB_BASE_URL, "/share/updateshare"),
            method="POST",
            data=data,
            reuse=False,
        )

    def share_cancel(self, share_code: str | Sequence[str]) -> dict[str, Any]:
        """POST webapi.115.com/share/updateshare：取消指定分享链接（仅取消分享，不动原文件）。"""
        return self.share_update(share_code, action="cancel")

    def history_receive_list(self, *, offset: int = 0, limit: int = 30) -> dict[str, Any]:
        """GET webapi.115.com/history/receive_list：最近接收历史记录列表。"""
        return self._request(
            _build_url(WEB_BASE_URL, "/history/receive_list"),
            method="GET",
            params={"offset": max(0, int(offset)), "limit": max(1, min(int(limit), 200))},
        )

    def history_delete(self, ids: str | Sequence[str]) -> dict[str, Any]:
        """POST webapi.115.com/history/delete：删除最近接收等历史记录（with_file 恒为 0，绝不删除云盘文件）。"""
        id_s = str(ids) if isinstance(ids, str) else ",".join(str(x) for x in ids)
        return self._request(
            _build_url(WEB_BASE_URL, "/history/delete"),
            method="POST",
            data={"id": id_s, "with_file": "0"},
            reuse=False,
        )

    def fs_top(self, file_ids: str | Sequence[str], *, top: bool = True) -> dict[str, Any]:
        """POST webapi.115.com/files/top：设置或取消文件/文件夹置顶（支持逗号分隔批量 file_id）。"""
        fid_s = str(file_ids) if isinstance(file_ids, str) else ",".join(str(x) for x in file_ids)
        return self._request(
            _build_url(WEB_BASE_URL, "/files/top"),
            method="POST",
            data={"file_id": fid_s, "top": "1" if top else "0"},
            reuse=False,
        )

    def fs_star(
        self,
        file_ids: str | Sequence[str],
        *,
        star: bool = True,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        """POST webapi.115.com/files/star：设置或取消文件/文件夹星标（支持逗号分隔批量 file_id）。"""
        fid_s = str(file_ids) if isinstance(file_ids, str) else ",".join(str(x) for x in file_ids)
        return self._request(
            _build_url(WEB_BASE_URL, "/files/star"),
            method="POST",
            data={"file_id": fid_s, "star": "1" if star else "0"},
            timeout=timeout if timeout is not None else BATCH_HTTP_TIMEOUT,
            reuse=False,
        )

    def batch_small_file_urls(
        self,
        sha1s: Sequence[str],
        *,
        channel_idx: int = 0,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        """批量获取 <=50MB 小文件直链；失败响应原样返回给上层 _call_cookie 以完整触发风控暂停与续登。"""
        clean: list[str] = []
        seen: set[str] = set()
        for raw in sha1s:
            s = str(raw or "").strip().upper()
            if len(s) == 40 and all(ch in "0123456789ABCDEF" for ch in s) and s not in seen:
                seen.add(s)
                clean.append(s)
        if not clean:
            return {"state": True, "_small_urls": {}}

        channels = (
            ("life_v1", f"{LIFE_BASE_URL}/api/1.0/web/1.0/imgload/get_pic_url"),
            ("life_v2", "https://q.115.com/ajax_request/get_pic_url"),
            ("note_v1", "https://note.115.com/?ct=note&ac=get_pic_url"),
            ("note_v2", "https://note.115.com/api/2.0/api.php?ac=get_pic_url"),
        )
        kind, ep_url = channels[int(channel_idx) % len(channels)]
        form_bytes = urllib.parse.urlencode([("rs[]", s) for s in clean]).encode("utf-8")
        resp = self._request(
            ep_url,
            method="POST",
            data=form_bytes,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=timeout if timeout is not None else 20.0,
            reuse=True,
        )
        if not isinstance(resp, dict):
            return {"state": False, "error": "invalid_response"}
        if not resp.get("state"):
            return resp

        def _force_full_size(u: str) -> str:
            if "&i=0" in u:
                return u.replace("&i=0", "&i=1")
            if "&i=" not in u:
                return u + "&i=1"
            return u

        data = resp.get("data")
        raw_urls: list[str] = []
        if kind == "life_v1" and isinstance(data, list):
            for row in data:
                if isinstance(row, Mapping):
                    u = str(row.get("json") or "").strip()
                    if u:
                        raw_urls.append(_force_full_size(u))
        elif kind == "life_v2" and isinstance(data, Mapping):
            jlist = data.get("json")
            if isinstance(jlist, list):
                for u in jlist:
                    us = str(u or "").strip()
                    if us:
                        raw_urls.append(_force_full_size(us))
        elif kind in ("note_v1", "note_v2") and isinstance(data, list):
            for u in data:
                us = str(u or "").strip()
                amp = us.find("&")
                if us and amp >= 0:
                    raw_urls.append(_force_full_size("https://q.115.com/imgload?" + us[amp + 1 :]))

        out: dict[str, str] = {}
        for u in raw_urls:
            if not u.startswith(("http://", "https://")):
                continue
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(u).query)
            for qk in ("h", "r"):
                vals = qs.get(qk)
                if vals:
                    cand = str(vals[0] or "").strip().upper()
                    if cand in seen and cand not in out:
                        out[cand] = u
                        break
        resp["_small_urls"] = out
        return resp

    def download_url_app(
        self,
        payload: int | str | Mapping[str, Any],
        *,
        user_agent: Optional[str] = None,
    ) -> dict[str, Any]:
        """POST https://proapi.115.com/app/chrome/downurl（纯标准库 RSA+XOR 加密通信）。"""
        if isinstance(payload, str):
            body: dict[str, Any] = {"pickcode": payload}
        elif isinstance(payload, int):
            body = {"pickcode": self.to_pickcode(payload)}
        else:
            body = dict(payload)
            if "pickcode" not in body and "pick_code" in body:
                body["pickcode"] = body["pick_code"]
        body.setdefault("user_id", self.user_id)
        ua = DEFAULT_HEADERS["User-Agent"] if user_agent is None else str(user_agent)
        enc = rsa_encrypt(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).decode("ascii")
        resp = self._request(
            _build_url(OPEN_BASE_URL, "/app/chrome/downurl"),
            method="POST",
            data={"data": enc},
            headers={"User-Agent": ua},
        )
        if resp.get("state") and isinstance(resp.get("data"), str) and resp["data"]:
            resp["data"] = json.loads(rsa_decrypt(resp["data"]).decode("utf-8"))
        resp["headers"] = {"user-agent": ua}
        return resp

    def download_url_desktop(self, pickcode: str) -> P115URL:
        """
        POST https://proapi.115.com/os_windows/ufile/downurl（桌面端取链，ECDH + M115 RSA 双层加密）。
        实测回收站与已彻底删除（aid=120）的文件同样返回直链，且不受 200MB 限制；
        返回的 P115URL 附带 name / size / sha1。
        """
        ua = DEFAULT_HEADERS["User-Agent"]
        inner = rsa_encrypt(json.dumps({"pickcode": str(pickcode), "user_id": self.user_id}, separators=(",", ":")).encode("utf-8"))
        body = ecdh_aes_encrypt(urllib.parse.urlencode({"data": inner.decode("ascii")}).encode("ascii") + b"&")
        url = _build_url(OPEN_BASE_URL, "/os_windows/ufile/downurl")
        headers = {"User-Agent": ua, "Content-Type": "application/x-www-form-urlencoded", "Cookie": self.cookies_str}
        _status, raw, _hdrs = _http_bytes(
            url,
            method="POST",
            params={"k_ec": ecdh_encode_token(int(time.time())).decode("ascii")},
            data=body,
            headers=headers,
            timeout=self.timeout,
        )
        if not raw or raw.lstrip().startswith(b"<"):
            raise HttpApiError(
                f"download_url_desktop 返回空或非 JSON 响应 (HTTP {_status})",
                status_code=_status,
                url=url,
                non_json=True,
            )
        if not raw.startswith(b'{"'):
            try:
                raw = ecdh_aes_decrypt(raw)
            except Exception as exc:
                raise BatchError(f"download_url_desktop ECDH 解密失败: {exc}") from exc
        resp = _parse_json_bytes(raw, status_code=_status, url=url)
        _check_resp_ok(resp, "download_url_desktop")
        data = resp.get("data")
        if isinstance(data, str) and data:
            try:
                data = json.loads(rsa_decrypt(data).decode("utf-8"))
            except Exception as exc:
                raise BatchError(f"download_url_desktop RSA 解密/解析失败: {exc}") from exc
        for fid, info in (data.items() if isinstance(data, Mapping) else ()):
            url_obj = info.get("url") if isinstance(info, Mapping) else None
            url_str = str(url_obj.get("url") or "") if isinstance(url_obj, Mapping) else ""
            if url_str:
                return P115URL(
                    url_str,
                    id=int(fid) if str(fid).isdigit() else 0,
                    pickcode=str(info.get("pick_code") or pickcode),
                    name=str(info.get("file_name") or ""),
                    size=int(info.get("file_size") or 0),
                    sha1=str(info.get("sha1") or ""),
                    headers={"user-agent": ua},
                )
        raise FileNotFoundError(f"未找到 pickcode={pickcode!r} 对应的下载直链")

    def download_url_web(
        self,
        payload: int | str | Mapping[str, Any],
        *,
        user_agent: Optional[str] = None,
        method: str = "POST",
    ) -> dict[str, Any]:
        """POST/GET https://webapi.115.com/files/download"""
        body = {"pickcode": self.to_pickcode(payload)} if not isinstance(payload, Mapping) else dict(payload)
        ua = DEFAULT_HEADERS["User-Agent"] if user_agent is None else str(user_agent)
        out_headers: dict[str, str] = {"user-agent": ua}
        url = _build_url(WEB_BASE_URL, "/files/download")
        if method.upper() == "POST":
            enc = rsa_encrypt(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).decode("ascii")
            resp, r_hdrs = self._request(
                url,
                method="POST",
                data={"data": enc},
                headers={"User-Agent": ua},
                return_headers=True,
            )
            if resp.get("state") and isinstance(resp.get("data"), str) and resp["data"]:
                resp["data"] = json.loads(rsa_decrypt(resp["data"]).decode("utf-8"))
        else:
            resp, r_hdrs = self._request(
                url,
                method="GET",
                params=body,
                headers={"User-Agent": ua},
                return_headers=True,
            )
        ck = _extract_set_cookie_header(r_hdrs)
        if ck:
            out_headers["cookie"] = ck
        resp["headers"] = out_headers
        return resp

    def download_url_web_local(
        self,
        pickcode: int | str,
        *,
        user_agent: Optional[str] = None,
    ) -> P115URL:
        """GET https://webapi.115.com/files/download?local=1（<=200MB 免 Cookie 小文件直链）。"""
        pc = self.to_pickcode(pickcode)
        resp = self.download_url_web({"pickcode": pc, "local": 1}, user_agent=user_agent, method="GET")
        _check_resp_ok(resp, "download_url_web_local")
        data = resp.get("data") if isinstance(resp.get("data"), Mapping) else resp
        url_str = str(resp.get("file_url") or (data.get("file_url") if isinstance(data, Mapping) else "") or "").strip()
        if not url_str or not url_str.startswith(("http://", "https://")):
            raise BatchError(f"download_url_web_local 未返回有效直链 (pickcode={pc!r})")
        fid_raw = str((data.get("file_id") if isinstance(data, Mapping) else "") or resp.get("file_id") or "")
        return P115URL(
            url_str,
            id=int(fid_raw) if fid_raw.isdigit() else 0,
            pickcode=pc,
            name=str((data.get("file_name") if isinstance(data, Mapping) else "") or resp.get("file_name") or ""),
            size=int((data.get("file_size") if isinstance(data, Mapping) else 0) or resp.get("file_size") or 0),
            is_dir=False,
            headers=resp.get("headers") or {},
        )

    def fs_video_app(
        self,
        payload: int | str | Mapping[str, Any],
        *,
        local: int = 1,
        user_agent: Optional[str] = None,
        app: str = "android",
    ) -> dict[str, Any]:
        """POST https://proapi.115.com/{app}/2.0/video/play（Cookie 通道 local=1 原画 c=0 直链）。"""
        if isinstance(payload, str):
            body: dict[str, Any] = {"pickcode": payload}
        elif isinstance(payload, int):
            body = {"pickcode": self.to_pickcode(payload)}
        else:
            body = dict(payload)
            if "pickcode" not in body and "pick_code" in body:
                body["pickcode"] = body["pick_code"]
        body.setdefault("user_id", self.user_id)
        body.setdefault("local", int(local))
        ua = DEFAULT_HEADERS["User-Agent"] if user_agent is None else str(user_agent)
        enc = rsa_encrypt(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).decode("ascii")
        eff_app = _normalize_app_path(app)
        resp = self._request(
            _build_url(OPEN_BASE_URL, f"/{eff_app}/2.0/video/play"),
            method="POST",
            data={"data": enc},
            headers={"User-Agent": ua},
        )
        if resp.get("state") and isinstance(resp.get("data"), str) and resp["data"]:
            resp["data"] = json.loads(rsa_decrypt(resp["data"]).decode("utf-8"))
        resp["headers"] = {"user-agent": ua}
        return resp

    def download_url_video(
        self,
        pickcode: int | str,
        *,
        user_agent: Optional[str] = None,
        app: str = "android",
    ) -> P115URL:
        """Cookie 端获取视频原画直链（local=1, c=0），绝不返回 m3u8 转码流。"""
        pc = self.to_pickcode(pickcode)
        resp = self.fs_video_app(pc, local=1, user_agent=user_agent, app=app)
        _check_resp_ok(resp, "download_url_video")
        info = resp.get("data")
        if not isinstance(info, Mapping) or not info:
            raise BatchError(f"download_url_video 未返回数据 (pickcode={pc!r}): {resp}")
        url_str = str(info.get("download_url") or info.get("origin_file_url") or "").strip()
        if not url_str or not url_str.startswith(("http://", "https://")):
            raise BatchError(f"download_url_video 未返回原画直链 (pickcode={pc!r})")
        if urllib.parse.urlsplit(url_str).path.lower().endswith(".m3u8"):
            raise BatchError(f"download_url_video 返回了转码 m3u8 而非原画直链 (pickcode={pc!r})")
        fid_raw = str(info.get("file_id") or "")
        return P115URL(
            url_str,
            id=int(fid_raw) if fid_raw.isdigit() else 0,
            pickcode=str(info.get("pick_code") or pc),
            name=str(info.get("file_name") or ""),
            size=int(info.get("file_size") or 0),
            sha1=str(info.get("file_sha1") or info.get("sha1") or ""),
            is_dir=False,
            headers=resp.get("headers") or {},
        )

    def fs_music(self, payload: int | str | Mapping[str, Any]) -> dict[str, Any]:
        """GET https://webapi.115.com/files/music（platform=weixin 原音直链，c=4 且不锁 UA/Cookie）。"""
        if isinstance(payload, str):
            params: dict[str, Any] = {"pickcode": payload}
        elif isinstance(payload, int):
            params = {"pickcode": self.to_pickcode(payload)}
        else:
            params = dict(payload)
            if "pickcode" not in params and "pick_code" in params:
                params["pickcode"] = params["pick_code"]
        params.setdefault("platform", "weixin")
        params.setdefault("play_origin", 1)
        return self._request(_build_url(WEB_BASE_URL, "/files/music"), method="GET", params=params)

    def download_url_music(self, pickcode: int | str) -> P115URL:
        """Cookie 端获取音频原音直链（不锁 UA / Cookie）。"""
        pc = self.to_pickcode(pickcode)
        resp = self.fs_music(pc)
        _check_resp_ok(resp, "download_url_music")
        url_str = str(resp.get("audio_url") or resp.get("url") or "").strip()
        if not url_str or not url_str.startswith(("http://", "https://")):
            raise BatchError(f"download_url_music 未返回音频直链 (pickcode={pc!r})")
        name = urllib.parse.unquote(urllib.parse.urlsplit(url_str).path.rsplit("/", 1)[-1])
        return P115URL(url_str, pickcode=pc, name=name, is_dir=False, headers={})

    def download_url(
        self,
        pickcode: int | str,
        *,
        strict: bool = True,
        user_agent: Optional[str] = None,
        app: str = "chrome",
    ) -> P115URL:
        """Cookie 端获取文件下载直链，返回 P115URL（默认走 chrome M115 RSA 通道，无需外部库）。"""
        pc = self.to_pickcode(pickcode)
        if app in ("", "web", "desktop", "aps"):
            resp = self.download_url_web(pc, user_agent=user_agent)
            _check_resp_ok(resp, "download_url_web")
            data = resp.get("data") or resp
            return P115URL(
                str(data.get("file_url") or ""),
                id=int(data.get("file_id") or 0),
                pickcode=pc,
                name=str(data.get("file_name") or ""),
                size=int(data.get("file_size") or 0),
                is_dir=not bool(resp.get("state")),
                headers=resp.get("headers") or {},
            )

        resp = self.download_url_app(pc, user_agent=user_agent)
        _check_resp_ok(resp, "download_url_app")
        data = resp.get("data")
        if not isinstance(data, Mapping) or not data:
            raise BatchError(f"download_url_app 未返回下载链接 (pickcode={pc!r}): {resp}")
        for fid, info in data.items():
            if not isinstance(info, Mapping):
                continue
            url_obj = info.get("url")
            if strict and not url_obj:
                raise IsADirectoryError(f"fid={fid} 是目录，无法获取下载直链")
            url_str = str(url_obj.get("url") or "") if isinstance(url_obj, Mapping) else str(url_obj or "")
            return P115URL(
                url_str,
                id=int(fid) if str(fid).isdigit() else 0,
                pickcode=str(info.get("pick_code") or pc),
                name=str(info.get("file_name") or ""),
                size=int(info.get("file_size") or 0),
                sha1=str(info.get("sha1") or ""),
                is_dir=not bool(url_str),
                headers=resp.get("headers") or {},
            )
        raise FileNotFoundError(f"未找到 pickcode={pc!r} 对应的下载直链")

    def fs_index_info(self, count_space_nums: int = 0) -> dict[str, Any]:
        """GET https://webapi.115.com/files/index_info（获取网盘总空间、已用空间与概览）。"""
        return self._request(
            _build_url(WEB_BASE_URL, "/files/index_info"),
            method="GET",
            params={"count_space_nums": int(count_space_nums)},
        )

    # ---- 115 生活事件（行为记录明细，纯 Cookie 通道）

    def life_behavior_detail_app(
        self,
        payload: Optional[Mapping[str, Any]] = None,
        *,
        app: str = "android",
    ) -> dict[str, Any]:
        """GET https://proapi.115.com/{app}/behavior/detail（主用，无 10,000 条 offset 上限，翻页须冷却 >=5s）。"""
        eff_app = _normalize_app_path(app or "android")
        url = _build_url(OPEN_BASE_URL, f"/{eff_app}/behavior/detail")
        params: dict[str, Any] = {"type": "", "date": "", "limit": 64, "offset": 0}
        if payload:
            params.update(dict(payload))
        return self._request(url, method="GET", params=params)

    def life_behavior_detail(
        self,
        payload: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """GET https://webapi.115.com/behavior/detail（备用/轻风控，最多翻前 10,000 条）。"""
        url = _build_url(WEB_BASE_URL, "/behavior/detail")
        params: dict[str, Any] = {"type": "", "date": "", "limit": 64, "offset": 0}
        if payload:
            params.update(dict(payload))
        return self._request(url, method="GET", params=params)

    def life_calendar_setoption(
        self,
        payload: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """POST https://life.115.com/api/1.0/web/1.0/calendar/recent_operations_setoption（确保生活事件开启）。"""
        url = _build_url(LIFE_BASE_URL, "/api/1.0/web/1.0/calendar/recent_operations_setoption")
        body: dict[str, Any] = {"locus": 1, "open_life": 1}
        if payload:
            body.update(dict(payload))
        return self._request(url, method="POST", data=body)

    def export_dir(self, cid: int | str) -> dict[str, Any]:
        """POST https://webapi.115.com/files/export_dir（原生导出目录树到根目录；账号级单任务、不可中止）。"""
        url = _build_url(WEB_BASE_URL, "/files/export_dir")
        return self._request(url, method="POST", data={"file_ids": str(cid), "target": "U_1_0"})

    def export_dir_status(self, export_id: int | str) -> dict[str, Any]:
        """GET https://webapi.115.com/files/export_dir：未完成时 data 为空。"""
        url = _build_url(WEB_BASE_URL, "/files/export_dir")
        return self._request(url, method="GET", params={"export_id": str(export_id)})

    def fs_category_get(self, cid: int | str) -> dict[str, Any]:
        """GET https://webapi.115.com/category/get（Cookie 端获取单个目录统计信息：总大小/文件数/目录数/时间）。"""
        url = _build_url(WEB_BASE_URL, "/category/get")
        return self._request(url, method="GET", params={"aid": 1, "cid": str(cid or "0")})

    def fs_shasearch(self, sha1: str) -> dict[str, Any]:
        """
        GET https://webapi.115.com/files/shasearch?sha1=<40位大写SHA1>
        全域按 SHA-1 实时探测当前账号任意目录下是否已存在该文件（约 50ms）。
        未命中时返回 {"state": True, "found": False, "data": None}（不触发错误），
        遇鉴权失效/风控错误码时原样保留错误字段供上层识别。
        """
        s = str(sha1 or "").strip().upper()
        if len(s) != 40:
            raise ValueError(f"fs_shasearch 需要 40 位 SHA-1: {sha1!r}")
        resp = self._request(
            _build_url(WEB_BASE_URL, "/files/shasearch"),
            method="GET",
            params={"sha1": s},
        )
        if not isinstance(resp, dict):
            return {"state": True, "found": False, "data": None}
        if resp.get("state") is True and isinstance(resp.get("data"), Mapping):
            d = resp["data"]
            pc = str(d.get("pick_code") or d.get("pickcode") or "").strip()
            fid = str(d.get("file_id") or d.get("fid") or "").strip()
            if pc and fid:
                return {
                    "state": True,
                    "found": True,
                    "data": {
                        "file_id": fid,
                        "pickcode": pc,
                        "name": str(d.get("file_name") or d.get("n") or ""),
                        "size": int(d.get("file_size") or d.get("s") or 0),
                        "cid": str(d.get("category_id") or d.get("cid") or ""),
                        "sha1": s,
                    },
                }
            return {"state": True, "found": False, "data": None}
        # 115 /files/shasearch 在账号无此 SHA-1 时实际返回 {"state": False, "error": "文件错误"}（无 errno）；
        # 明确放行无鉴权/风控错误码的常规未命中返回，其余鉴权/401/403/911/风控错误原样透传给 _call_cookie 触发隔离
        errno = resp.get("errno")
        if errno in (None, "", 0, "0"):
            errno = resp.get("errNo")
        if errno in (None, "", 0, "0"):
            errno = resp.get("code")
        err_s = str(resp.get("error") or resp.get("error_msg") or resp.get("message") or resp.get("msg") or "")
        is_auth_or_risk = (
            errno in (99, 990001, 990002, 401, 403, 405, 429, 911, "99", "990001", "990002", "401", "403", "405", "429", "911")
            or bool(LOGIN_PAT.search(err_s))
            or bool(RISK_PAT.search(err_s))
            or any(k in err_s for k in ("验证", "异常操作"))
        )
        if not is_auth_or_risk and (
            (errno in (None, "", 0, "0") and (not err_s or any(k in err_s for k in ("文件错误", "不存在", "未找到", "没有找到"))))
            or any(k in err_s for k in ("文件不存在", "没有找到", "未找到"))
        ):
            return {"state": True, "found": False, "data": None}
        return resp

    def upload_init(
        self,
        payload: Mapping[str, Any],
        *,
        base_url: str = UPLB_BASE_URL,
        app_version: str = DEFAULT_UPLOAD_APP_VERSION,
    ) -> dict[str, Any]:
        """
        POST https://uplb.115.com/4.0/initupload.php（纯标准库 AES-128-CBC + LZ4 加密通信）。
        该接口偶发返回 HTTP 401，内部自动重试一次。
        """
        body: dict[str, Any] = {
            "appid": 0,
            "target": "U_1_0",
            "sign_key": "",
            "sign_val": "",
            "topupload": "true",
            "appversion": str(app_version or DEFAULT_UPLOAD_APP_VERSION),
            **dict(payload),
        }
        av = str(body["appversion"])
        if "userid" not in body or not body["userid"]:
            body["userid"] = self.user_id
        if "userkey" not in body or not body["userkey"]:
            body["userkey"] = self.user_key

        url = _build_url(base_url, "/4.0/initupload.php")
        ua = f"Mozilla/5.0 115disk/{av} 115Browser/{av} 115wangpan_android/{av}"
        headers: dict[str, str] = {
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": ua,
            "Accept-Encoding": "identity",
        }
        if self.cookies_str:
            headers["Cookie"] = self.cookies_str

        last_exc: Optional[Exception] = None
        for attempt in range(2):
            enc = make_upload_payload(dict(body))
            try:
                _status, raw, _hdrs = _http_bytes(
                    url,
                    method="POST",
                    params=enc["params"],  # type: ignore[arg-type]
                    data=enc["data"],      # type: ignore[arg-type]
                    headers=headers,
                    timeout=self.timeout,
                )
            except HttpApiError as exc:
                if exc.status_code == 401 and attempt == 0:
                    last_exc = exc
                    self._pace()
                    continue
                raise
            if not raw:
                return {"state": False, "status": 0, "message": "空响应"}
            if raw[:1] == b"{":
                return _parse_json_bytes(raw, status_code=200, url=url)
            try:
                plain = ecdh_aes_decrypt(raw)
                return _parse_json_bytes(plain, status_code=200, url=url)
            except Exception as exc:
                raise BatchError(f"upload_init 响应解密失败: {exc}") from exc
        assert last_exc is not None
        raise last_exc

    @staticmethod
    def _format_rapid_result(resp: dict[str, Any]) -> dict[str, Any]:
        status = int(resp.get("status") or 0)
        data = resp.get("data") if isinstance(resp.get("data"), Mapping) else {}
        pc = str(resp.get("pickcode") or resp.get("pick_code") or data.get("pickcode") or data.get("pick_code") or "").strip()
        fid = str(resp.get("file_id") or resp.get("fid") or data.get("file_id") or data.get("fid") or "").strip()
        if not fid and pc:
            try:
                fid = str(to_id(pc))
            except Exception:
                fid = ""
        reuse = (status == 2) and bool(pc)
        # status == 1（未命中需实体上传）、status == 2（秒传成功）、status == 7（需二次校验）均为接口本身正常响应，
        # 将 state 设为 True 以避免 _call_cookie 误把 status=1 当成异常而吞掉 reuse=False 语义
        ok_state = reuse or status in (1, 7)
        cb_raw = resp.get("callback")
        cb_dict = dict(cb_raw) if isinstance(cb_raw, Mapping) else {}
        return {
            "reuse": reuse,
            "state": ok_state,
            "status": status,
            "statuscode": int(resp.get("statuscode") or 0),
            "statusmsg": str(resp.get("statusmsg") or resp.get("message") or resp.get("error") or ""),
            "sign_key": str(resp.get("sign_key") or "").strip(),
            "sign_check": str(resp.get("sign_check") or "").strip(),
            "pickcode": pc,
            "file_id": fid,
            "bucket": str(resp.get("bucket") or "").strip(),
            "object": str(resp.get("object") or "").strip(),
            "callback": {
                "callback": str(cb_dict.get("callback") or ""),
                "callback_var": str(cb_dict.get("callback_var") or ""),
            } if cb_dict else {},
            "raw": resp,
        }

    def upload_get_token(self, *, base_url: str = UPLB_BASE_URL) -> dict[str, Any]:
        """GET https://uplb.115.com/3.0/gettoken.php（Cookie 通道获取阿里云 OSS STS 上传凭据）。"""
        return self._request(_build_url(base_url, "/3.0/gettoken.php"), method="GET")

    def rapid_upload_round(
        self,
        *,
        filename: str,
        sha1: str,
        filesize: int,
        pid: int | str = 0,
        preid: str = "",
        sign_key: str = "",
        sign_val: str = "",
        base_url: str = UPLB_BASE_URL,
    ) -> dict[str, Any]:
        """执行单轮 115 4.0 initupload（供上层分段调用，使 read_range_fn 完全在目标号锁外执行）。"""
        sha1_u = str(sha1 or "").strip().upper()
        if len(sha1_u) != 40:
            raise ValueError(f"rapid_upload 需要 40 位 SHA-1: {sha1!r}")
        pid_s = str(pid or "0").strip()
        target = pid_s if pid_s.startswith(("U_", "S_")) else f"U_1_{to_id(pid_s)}"
        payload: dict[str, Any] = {
            "filename": str(filename),
            "fileid": sha1_u,
            "filesize": int(filesize),
            "target": target,
        }
        if preid:
            payload["preid"] = str(preid).strip().upper()
        if sign_key:
            payload["sign_key"] = str(sign_key).strip()
        if sign_val:
            payload["sign_val"] = str(sign_val).strip().upper()
        resp = self.upload_init(payload, base_url=base_url)
        return self._format_rapid_result(resp)

    def rapid_upload(
        self,
        *,
        filename: str,
        sha1: str,
        filesize: int,
        pid: int | str = 0,
        read_range_fn: Optional[Callable[[str], str | bytes]] = None,
        preid: str = "",
        base_url: str = UPLB_BASE_URL,
    ) -> dict[str, Any]:
        """
        纯标准库 115 秒传（不执行 OSS 分片上传）：
          - 第一轮 POST 4.0/initupload.php；
          - 若返回 status == 7（要求二次区间校验 sign_check），调用 read_range_fn(sign_check) 获取字节或 SHA-1 后发第二轮；
          - 返回 dict 含 reuse(bool), status(int), pickcode(str), file_id(str), raw(dict)。
        """
        res = self.rapid_upload_round(
            filename=filename, sha1=sha1, filesize=filesize, pid=pid, preid=preid, base_url=base_url
        )
        if res["status"] == 7:
            sign_key = res["sign_key"]
            sign_check = res["sign_check"]
            if not sign_key or not sign_check:
                raise BatchError(f"upload_init status=7 但缺少 sign_key/sign_check: {res['raw']}")
            if read_range_fn is None:
                raise ValueError(f"文件 >= 1MB 需要二次区间校验 (sign_check={sign_check})，但未提供 read_range_fn")
            val = read_range_fn(sign_check)
            sign_val = val.strip().upper() if isinstance(val, str) else hashlib.sha1(bytes(val)).hexdigest().upper()
            self._pace()
            res = self.rapid_upload_round(
                filename=filename,
                sha1=sha1,
                filesize=filesize,
                pid=pid,
                preid=preid,
                sign_key=sign_key,
                sign_val=sign_val,
                base_url=base_url,
            )
        return res


__all__ = [
    "OPEN_BASE_URL",
    "WEB_BASE_URL",
    "QRCODE_BASE_URL",
    "UPLB_BASE_URL",
    "LIFE_BASE_URL",
    "DEFAULT_UPLOAD_APP_VERSION",
    "DEFAULT_HTTP_TIMEOUT",
    "BATCH_HTTP_TIMEOUT",
    "DEFAULT_HEADERS",
    "KeepAlivePool",
    "download_range_bytes",
    "download_url_bytes",
    "fetch_qrcode_image",
    "P115URL",
    "NativeOpenClient",
    "NativeCookieClient",
]
