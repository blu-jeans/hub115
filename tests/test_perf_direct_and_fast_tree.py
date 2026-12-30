# -*- coding: utf-8 -*-
"""单元测试：音视频原画播放直链、小文件两级救活、高速平铺列文件与 Keep-Alive 连接池。"""

from __future__ import annotations

import hashlib
import unittest
from unittest import mock

from api115.client import P115ApiClient
from api115.errors import BatchError, BatchFatalError, BudgetExceededError, HttpApiError
from api115.pickcode import to_pickcode
from api115.transport import KeepAlivePool, NativeCookieClient, NativeOpenClient, P115URL
from api115.tree import FAST_FILES_THRESHOLD, P115TreeLoader
from hub115.sync.remote import RemoteFile
from hub115.sync.subtitles import download_verified


def _make_rf(fid: str, name: str, raw: bytes, *, sha1: str | None = None) -> RemoteFile:
    return RemoteFile(
        fid=fid,
        pid="100",
        name=name,
        size=len(raw),
        sha1=(hashlib.sha1(raw).hexdigest().upper() if sha1 is None else sha1),
        pickcode=f"pc{fid}",
        mtime=1700000000,
        dir_parts=("Movies",),
        ext="." + name.rsplit(".", 1)[-1].lower(),
        kind="subtitle",
    )


class PlayDirectLinkTests(unittest.TestCase):
    def test_download_url_video_open_accepts_origin_and_rejects_m3u8(self) -> None:
        oc = NativeOpenClient("tok", "ref")
        with mock.patch.object(
            oc,
            "request_open",
            return_value={
                "state": True,
                "code": 0,
                "data": {
                    "file_id": "12345",
                    "file_name": "movie.mkv",
                    "file_size": 9999999999,
                    "file_sha1": "A" * 40,
                    "download_url": "https://cdn.example.com/movie.mkv?c=0&f=1&uc=10",
                },
            },
        ) as req_m:
            u = oc.download_url_video_open("pc_vid", user_agent="Infuse/7.8")
        self.assertIsInstance(u, P115URL)
        self.assertIn("c=0", str(u))
        self.assertEqual(u.headers.get("user-agent"), "Infuse/7.8")
        self.assertEqual(req_m.call_args.kwargs["params"]["local"], 1)

        with mock.patch.object(
            oc,
            "request_open",
            return_value={
                "state": True,
                "code": 0,
                "data": {"download_url": "https://cdn.example.com/stream/index.m3u8"},
            },
        ):
            with self.assertRaises(BatchError):
                oc.download_url_video_open("pc_vid", user_agent="Infuse/7.8")

    def test_get_play_download_url_routing_and_fallback(self) -> None:
        api = object.__new__(P115ApiClient)
        api.cookie_client = mock.MagicMock(cookies_str="UID=1_A1_1; CID=x; SEID=y")
        vid_u = P115URL("https://cdn.example.com/v.mkv?c=0&f=1", pickcode="pc1")
        mus_u = P115URL("https://cdn.example.com/a.flac?c=4&f=0", pickcode="pc2")
        std_u = P115URL("https://cdn.example.com/f.bin?c=2&f=1", pickcode="pc3")

        api.get_video_download_url = mock.MagicMock(return_value=vid_u)
        api.get_music_download_url = mock.MagicMock(return_value=mus_u)
        api.get_download_url = mock.MagicMock(return_value=std_u)

        # 视频优先走原画 c=0 通道
        self.assertEqual(api.get_play_download_url("pc1", user_agent="UA", file_name="demo.mkv"), vid_u)
        api.get_video_download_url.assert_called_once()
        api.get_download_url.assert_not_called()

        # 音频优先走音频直链
        self.assertEqual(api.get_play_download_url("pc2", user_agent="UA", file_name="song.flac"), mus_u)
        api.get_music_download_url.assert_called_once()

        # .iso 等非流式视频直走常规下载直链
        self.assertEqual(api.get_play_download_url("pc3", user_agent="UA", file_name="disc.iso"), std_u)
        api.get_download_url.assert_called_once()

        # 视频接口非致命业务异常自动回退常规下载直链
        api.get_download_url.reset_mock()
        api.get_video_download_url.side_effect = BatchError("不支持的视频格式")
        self.assertEqual(api.get_play_download_url("pc1", user_agent="UA", file_name="demo.mkv"), std_u)
        api.get_download_url.assert_called_once()

        # 风控/致命鉴权/预算异常绝不吞掉（先清负缓存确保直接命中视频接口分支）
        api._video_play_skip_until = {}
        api.get_video_download_url.side_effect = BatchFatalError("登录失效")
        with self.assertRaises(BatchFatalError):
            api.get_play_download_url("pc1", user_agent="UA", file_name="demo.mkv")

        api._video_play_skip_until = {}
        api.get_video_download_url.side_effect = BudgetExceededError("预算耗尽")
        with self.assertRaises(BudgetExceededError):
            api.get_play_download_url("pc1", user_agent="UA", file_name="demo.mkv")


class SmallFileTwoTierRescueTests(unittest.TestCase):
    def test_single_file_tier1_sha1_rescue(self) -> None:
        raw = b"1\n00:00:01,000 --> 00:00:02,000\nrescued\n"
        rf = _make_rf("801", "movie.chs.srt", raw)

        class _FakeApi:
            def read_small_file(self, pickcode: str, max_bytes: int = 65536) -> bytes:
                raise BatchError("code=50038 restricted")

            def batch_small_file_urls(self, sha1s, *, batch_size: int = 50):
                return {rf.sha1: "https://cdn.example.com/t1"}

            def read_url_bytes(self, url: str, *, max_bytes: int, headers=None, hard_limit=None) -> bytes:
                return raw if url == "https://cdn.example.com/t1" else b""

        data, detail = download_verified(_FakeApi(), rf)  # type: ignore[arg-type]
        self.assertEqual((data, detail), (raw, "ok"))

    def test_tier2_web_local_rescue_when_no_sha1_or_tier1_miss(self) -> None:
        raw = b"S" * 1024
        rf = _make_rf("802", "movie.sup", raw, sha1="")
        seen_headers: list[object] = []

        class _FakeApi:
            def read_small_file(self, pickcode: str, max_bytes: int = 65536) -> bytes:
                raise BatchError("code=50038 restricted")

            def get_small_file_web_url(self, pickcode: str):
                return P115URL("https://cdn.example.com/t2", pickcode=pickcode, headers={"user-agent": "UA-T2"})

            def read_url_bytes(self, url: str, *, max_bytes: int, headers=None, hard_limit=None) -> bytes:
                seen_headers.append(headers)
                return raw if url == "https://cdn.example.com/t2" else b""

        data, detail = download_verified(_FakeApi(), rf)  # type: ignore[arg-type]
        self.assertEqual((data, detail), (raw, "ok"))
        self.assertEqual(seen_headers, [{"user-agent": "UA-T2"}])


class FastFileTreeAndPoolTests(unittest.TestCase):
    def test_list_files_fast_and_skim_unescape(self) -> None:
        cc = NativeCookieClient("UID=12345_A1_1; CID=c; SEID=s")
        with mock.patch.object(
            cc,
            "_request",
            return_value={
                "state": True,
                "data": [
                    {
                        "file_id": "1001",
                        "file_name": "Tom &amp; Jerry.mkv",
                        "pick_code": "pc1001",
                        "sha1": "b" * 40,
                        "file_size": "2048",
                    }
                ],
            },
        ):
            res = cc.fs_file_skim(["1001"])
        self.assertEqual(res["data"][0]["file_name"], "Tom & Jerry.mkv")

        pc1 = to_pickcode(1001, stable_point="0000")
        api = object.__new__(P115ApiClient)
        api.cookie_client = mock.MagicMock()
        api.cookie_client.to_pickcode.return_value = "dirpc"
        api._call_cookie = mock.MagicMock(
            return_value={
                "state": True,
                "data": {
                    "count": 1,
                    "has_next_page": False,
                    "list": [{"pid": "500", "pc": pc1, "fs": 2048, "sha1": "a" * 40}],
                },
            }
        )
        files, rep = api.list_files_fast("500", include_sha1=True)
        self.assertEqual(rep, 1)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["id"], "1001")
        self.assertEqual(files[0]["sha1"], "A" * 40)

    def test_tree_loader_large_dir_preserves_known_mtime_and_rejects_missing(self) -> None:
        fake_api = mock.MagicMock()
        fake_api.cookie_client = mock.MagicMock(cookies_str="UID=1_A1_1; CID=c; SEID=s")
        # 严格校验 len(fast_raw) >= max(file_count, rep_cnt) 且 missing == 0
        fake_api.get_item_info.return_value = {
            "file_count": FAST_FILES_THRESHOLD + 10,
            "name": "Movies",
            "paths": [{"cid": "100", "name": "Movies"}],
        }
        # 1) 数量不足 file_count -> 必须回退 list_files_flat
        fake_api.list_files_fast.return_value = (
            [{"id": "9001", "parent_id": "100", "pickcode": "pc9001", "size": 5000, "sha1": "C" * 40}],
            1,
        )
        fake_api.list_files_flat.return_value = (
            [{"id": "9001", "parent_id": "100", "name": "Fallback.mkv", "pickcode": "pc9001", "size": 5000, "sha1": "C" * 40, "mtime": 1700000000}],
            [("100", "Movies")],
            1,
        )
        fake_api.list_dirs_flat.return_value = []
        fake_api.user_id = "1"

        loader = P115TreeLoader(fake_api)
        snap_fb = loader.load_snapshot(scan_cid="100", out_cid="100", load_out_index=False, type_filter=0)
        fake_api.list_files_flat.assert_called_once()
        self.assertEqual(snap_fb.files[0]["name"], "Fallback.mkv")

        # 2) 补名齐全且总数满足阈值 -> 走高速通道并延续已知 mtime
        fake_api.list_files_flat.reset_mock()
        with mock.patch("api115.tree.FAST_FILES_THRESHOLD", 0):
            fake_api.get_item_info.return_value = {
                "file_count": 1,
                "name": "Movies",
                "paths": [{"cid": "100", "name": "Movies"}],
            }
            fake_api.skim_file_names.return_value = {
                "9001": {"id": "9001", "name": "NewName.mkv", "pickcode": "pc9001", "sha1": "C" * 40, "size": 5000}
            }
            snap = loader.load_snapshot(
                scan_cid="100",
                out_cid="100",
                load_out_index=False,
                type_filter=0,
                known_mtime_by_fid={"9001": (5000, "C" * 40, 1711111111)},
            )
            fake_api.list_files_flat.assert_not_called()
            self.assertEqual(len(snap.files), 1)
            self.assertEqual(snap.files[0]["name"], "NewName.mkv")
            self.assertEqual(snap.files[0]["mtime"], 1711111111)

            # 3) 补名哪怕缺 1 个 -> 立刻回退 list_files_flat
            fake_api.skim_file_names.return_value = {}
            loader.load_snapshot(scan_cid="100", out_cid="100", load_out_index=False, type_filter=0)
            fake_api.list_files_flat.assert_called_once()

    def test_keepalive_pool_redirect_overflow_and_proxy_auth(self) -> None:
        pool = KeepAlivePool(max_idle=2, idle_ttl=15.0)
        pool._proxies = {"https": "http://alice:s%40cret@proxy.local:8080"}
        resolved = pool._resolve_proxy("https", "example.com")
        self.assertIsNotNone(resolved)
        assert resolved is not None
        self.assertEqual((resolved[0], resolved[1]), ("proxy.local", 8080))
        self.assertTrue(str(resolved[2]).startswith("Basic "))

        # 重定向超限必须抛出 HttpApiError 而非返回 302 响应体
        pool._proxies = {}
        fake_conn = mock.MagicMock()
        resp_302 = mock.MagicMock(status=302, reason="Found", msg={"Location": "https://cdn.example.com/loop"}, will_close=False, length=0)
        resp_302.read.return_value = b""
        resp_302.isclosed.return_value = True
        fake_conn.getresponse.return_value = resp_302
        with mock.patch.object(pool, "_new_conn", return_value=fake_conn):
            with self.assertRaises(HttpApiError):
                pool.send_bounded("GET", "https://cdn.example.com/start", follow_redirects=1)

    def test_lz4_decompress_115_multi_block_ending_with_brace(self) -> None:
        from api115.cipher import lz4_decompress_115

        def _lit_block(raw: bytes) -> bytes:
            assert len(raw) < 15
            blk = bytes([len(raw) << 4]) + raw
            return len(blk).to_bytes(2, "little") + blk

        # 第 1 块恰好以 '}' 结尾，绝不能提前截断后续分块；尾部带 13 字节零填充
        payload = _lit_block(b'{"a":{"x":1}') + _lit_block(b',"b":2}') + (b"\x00" * 13)
        self.assertEqual(lz4_decompress_115(payload), b'{"a":{"x":1},"b":2}')

    def test_ecdh_aes_decrypt_handles_0x7b_block_len_low_byte(self) -> None:
        from api115.cipher import aes_cbc_encrypt, ecdh_aes_decrypt

        # 构造总长 0x007B (123 字节) 的合法 LZ4 块，块头首字节恰好为 0x7B ('{')
        raw_json = b'{"state":true,"data":{"ok":1,"pad":"' + (b"x" * 82) + b'"}}'
        assert len(raw_json) == 121
        # token=0xF0 (15 literals) + extra=106 (15+106=121) -> total block = 2 + 121 = 123 (0x007B)
        blk = bytes([0xF0, len(raw_json) - 15]) + raw_json
        assert len(blk) == 0x7B
        framed = len(blk).to_bytes(2, "little") + blk
        assert framed[0] == ord("{")
        cipher = aes_cbc_encrypt(framed + b"\x00" * 16) + (b"\xaa" * 12)
        self.assertEqual(ecdh_aes_decrypt(cipher), raw_json)

    def test_keepalive_pool_send_bounded_closes_truncated_and_reuses_drained(self) -> None:
        pool = KeepAlivePool(max_idle=2, idle_ttl=15.0)
        fake_conn_ok = mock.MagicMock()
        resp_ok = mock.MagicMock(status=200, reason="OK", msg={}, will_close=False, length=0)
        resp_ok.read.return_value = b"hello"
        resp_ok.isclosed.return_value = True
        fake_conn_ok.getresponse.return_value = resp_ok

        with mock.patch.object(pool, "_new_conn", return_value=fake_conn_ok):
            st, _rsn, _hdr, raw = pool.send_bounded("GET", "https://cdn.example.com/a", max_bytes=10)
        self.assertEqual((st, raw), (200, b"hello"))
        fake_conn_ok.close.assert_not_called()
        self.assertEqual(sum(len(dq) for dq in pool._idle.values()), 1)

        pool.clear()
        fake_conn_trunc = mock.MagicMock()
        resp_trunc = mock.MagicMock(status=200, reason="OK", msg={}, will_close=False, length=999)
        resp_trunc.read.return_value = b"0123456789"
        resp_trunc.isclosed.return_value = False
        fake_conn_trunc.getresponse.return_value = resp_trunc

        with mock.patch.object(pool, "_new_conn", return_value=fake_conn_trunc):
            st2, _rsn2, _hdr2, raw2 = pool.send_bounded("GET", "https://cdn.example.com/b", max_bytes=10)
        self.assertEqual((st2, raw2), (200, b"0123456789"))
        fake_conn_trunc.close.assert_called_once()
        self.assertEqual(sum(len(dq) for dq in pool._idle.values()), 0)

    def test_keepalive_pool_redirect_strips_headers_on_port_change_and_encodes_spaces(self) -> None:
        pool = KeepAlivePool(max_idle=2, idle_ttl=15.0)
        seen_reqs: list[tuple[str, dict[str, str]]] = []

        def _make_conn(scheme, host, port, proxy, timeout):
            c = mock.MagicMock()

            def _req(method, target, body=None, headers=None):
                seen_reqs.append((f"{scheme}://{host}:{port}{target}", dict(headers or {})))

            c.request.side_effect = _req
            if port == 8096:
                r = mock.MagicMock(
                    status=302,
                    reason="Found",
                    msg={"Location": "http://127.0.0.1:9099/media/my video file.mkv?ok=1"},
                    will_close=True,
                    length=0,
                )
                r.read.return_value = b""
                r.isclosed.return_value = True
            else:
                r = mock.MagicMock(status=200, reason="OK", msg={}, will_close=True, length=2)
                r.read.return_value = b"ok"
                r.isclosed.return_value = True
            c.getresponse.return_value = r
            return c

        with mock.patch.object(pool, "_new_conn", side_effect=_make_conn):
            st, _rsn, _hdr, raw = pool.send_bounded(
                "GET",
                "http://127.0.0.1:8096/start",
                headers={
                    "Cookie": "sid=secret",
                    "Authorization": "Bearer secret",
                    "X-Emby-Token": "tok-secret",
                    "User-Agent": "HubTest",
                },
                follow_redirects=2,
            )
        self.assertEqual((st, raw), (200, b"ok"))
        self.assertEqual(len(seen_reqs), 2)
        self.assertIn("/media/my%20video%20file.mkv?ok=1", seen_reqs[1][0])
        h2_lower = {k.lower() for k in seen_reqs[1][1]}
        self.assertNotIn("cookie", h2_lower)
        self.assertNotIn("authorization", h2_lower)
        self.assertNotIn("x-emby-token", h2_lower)
        self.assertIn("user-agent", h2_lower)

    def test_read_small_file_fallback_verifies_sha1_even_when_file_size_zero(self) -> None:
        api = P115ApiClient(gate=P115Gate(rate=0.0, max_calls=0))
        good_raw = b"subtitle-content-ok"
        bad_raw = b"<html>error page</html>"
        good_sha = hashlib.sha1(good_raw).hexdigest().upper()

        api.get_download_url = mock.MagicMock(side_effect=BatchError("restricted"))
        api.batch_small_file_urls = mock.MagicMock(return_value={good_sha: "https://cdn.example.com/t1"})
        api.get_small_file_web_url = mock.MagicMock(return_value=P115URL("https://cdn.example.com/t2"))

        with mock.patch("api115.client.download_url_bytes", side_effect=[bad_raw, good_raw]):
            out = api.read_small_file("pc1", max_bytes=4096, sha1=good_sha, file_size=0)
        self.assertEqual(out, good_raw)


if __name__ == "__main__":
    unittest.main()
