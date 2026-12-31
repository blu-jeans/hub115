# -*- coding: utf-8 -*-
"""小文件批量预取直链加速与 OpenAPI 单次多级目录创建离线单元测试。"""

from __future__ import annotations

import hashlib
import io
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from api115 import BatchError, P115ApiClient, RetryableApiError
from api115.transport import NativeCookieClient, NativeOpenClient
from hub115.core.config import MappingCfg, load_config
from hub115.core.db import connect, ensure_mapping_row
from hub115.sync.executor import ExecResult, execute_metadata, execute_subtitles
from hub115.sync.planner import Op, OpKind
from hub115.sync.remote import RemoteFile
from hub115.sync.subtitles import download_verified, fetch_subtitle


def _make_rf(fid: str, name: str, raw: bytes, *, dir_parts: tuple[str, ...] = ("Movie",), kind: str = "subtitle") -> RemoteFile:
    return RemoteFile(
        fid=fid,
        pid="10",
        pickcode=f"pc{fid}",
        sha1=hashlib.sha1(raw).hexdigest().upper(),
        size=len(raw),
        name=name,
        ext=Path(name).suffix.lower(),
        dir_parts=dir_parts,
        mtime=1700000000,
        kind=kind,
    )


class OpenUploadMakedirsTests(unittest.TestCase):
    def test_upload_makedirs_open_payload_and_cid_guards(self) -> None:
        oc = NativeOpenClient(access_token="tok")
        with mock.patch.object(
            oc,
            "upload_init_open",
            return_value={"state": True, "data": {"target": "U_1_99887766"}},
        ) as m_init:
            resp = oc.upload_makedirs_open("/Show/Season 01/Extras/", pid="12345")
        self.assertEqual(resp["cid"], "99887766")
        self.assertEqual(resp["target"], "U_1_99887766")
        payload = m_init.call_args[0][0]
        self.assertEqual(payload["fileid"], "0" * 40)
        self.assertEqual(payload["file_size"], 0)
        self.assertEqual(payload["file_name"], ".")
        self.assertEqual(payload["target"], "U_1_12345")
        self.assertEqual(payload["path"], "Show/Season 01/Extras")

        # 服务端忽略 path 回显父目录 pid=12345 时，绝不产出 cid
        with mock.patch.object(
            oc,
            "upload_init_open",
            return_value={"state": True, "data": {"target": "U_1_12345"}},
        ):
            resp_same = oc.upload_makedirs_open("Show/Season 01", pid="12345")
        self.assertNotIn("cid", resp_same)

    def test_client_ensure_dir_open_cid_guard_and_fallbacks(self) -> None:
        api = object.__new__(P115ApiClient)
        api.open_client = mock.MagicMock()
        api.cookie_client = NativeCookieClient("UID=1_A1_1; CID=c; SEID=s; KID=k")
        api.dir_cache = {}
        api.gate = mock.MagicMock()
        api.batch_ops = mock.MagicMock()
        api._call_open = mock.MagicMock(return_value={"state": True, "cid": "777888"})

        # 1) 深度 >= 2 且有 Cookie 通道 -> 走严格幂等的 batch_ops.ensure_dir (fs_makedirs_app)，绝不走非幂等的 upload_makedirs_open
        api.batch_ops.ensure_dir.return_value = 666555
        cid = api.ensure_dir("A/B/C", pid="10")
        self.assertEqual(cid, "666555")
        self.assertEqual(api.dir_cache[("10", "A/B/C")], "666555")
        api.batch_ops.ensure_dir.assert_called_once_with("A/B/C", pid=10)
        api._call_open.assert_not_called()
        # 缓存命中 0 次请求
        self.assertEqual(api.ensure_dir("A/B/C", pid="10"), "666555")
        self.assertEqual(api.batch_ops.ensure_dir.call_count, 1)

        # 2) upload_makedirs 仍严格拒绝 cid == pid
        api._call_open.return_value = {"state": True, "data": {"target": "U_1_10"}}
        with self.assertRaises(BatchError):
            api.upload_makedirs("Bad/Child", pid="10")
        self.assertNotIn(("10", "Bad/Child"), api.dir_cache)

        # 3) Cookie 多级失败且 OpenAPI 可用 -> 自动回退逐级幂等 _mkdir_single_open 并缓存每一层前缀
        api.batch_ops.ensure_dir.side_effect = BatchError("cookie makedirs error")
        api._mkdir_single_open = mock.MagicMock(side_effect=[("201", True), ("202", True)])
        cid2 = api.ensure_dir("X/Y", pid="10")
        self.assertEqual(cid2, "202")
        self.assertEqual(api.dir_cache[("10", "X")], "201")
        self.assertEqual(api.dir_cache[("10", "X/Y")], "202")

        # 4) 仅 OpenAPI（cookie_client 存在但 cookies_str 为空）-> 逐级 _mkdir_single_open 且复用已缓存中间目录
        api.cookie_client = NativeCookieClient("")
        api._mkdir_single_open = mock.MagicMock(side_effect=[("101", True), ("102", True), ("103", True)])
        cid3 = api.ensure_dir("M/N", pid="10")
        cid4 = api.ensure_dir("M/P", pid="10")
        self.assertEqual((cid3, cid4), ("102", "103"))
        self.assertEqual(api.dir_cache[("10", "M")], "101")
        self.assertEqual(api.dir_cache[("10", "M/N")], "102")
        self.assertEqual(api.dir_cache[("10", "M/P")], "103")
        self.assertEqual(api._mkdir_single_open.call_count, 3)


class BatchSmallFileUrlsTests(unittest.TestCase):
    def test_cookie_client_maps_urls_by_exact_sha1_and_preserves_error_resp(self) -> None:
        cc = NativeCookieClient("UID=1_A1_1; CID=c; SEID=s; KID=k")
        s1 = "A" * 40
        s2 = "B" * 40
        s3 = "C" * 40

        # life_v1：即使服务端漏掉 s2，依然按 h= 精确映射 s1 与 s3 绝不错位
        with mock.patch.object(
            cc,
            "_request",
            return_value={
                "state": True,
                "data": [
                    {"json": f"https://life.115.com/imgload?h={s1}&i=0&t=0"},
                    {"json": f"https://life.115.com/imgload?h={s3}&i=0&t=0"},
                ],
            },
        ):
            r0 = cc.batch_small_file_urls([s1, s2, s3], channel_idx=0)
        self.assertEqual(set(r0["_small_urls"].keys()), {s1, s3})
        self.assertIn("&i=1", r0["_small_urls"][s1])

        # life_v2：已有 &i=0 统一改写为 &i=1，缺 h/r 的异常链接直接忽略（绝不按位置错配）
        with mock.patch.object(
            cc,
            "_request",
            return_value={
                "state": True,
                "data": {
                    "json": [
                        f"https://q.115.com/imgload?r={s2}&i=0&u=x&e=5",
                        "https://q.115.com/imgload?u=missing_hash",
                    ]
                },
            },
        ):
            r1 = cc.batch_small_file_urls([s1, s2], channel_idx=1)
        self.assertEqual(r1["_small_urls"], {s2: f"https://q.115.com/imgload?r={s2}&i=1&u=x&e=5"})

        # note_v1 & note_v2
        for ch_idx in (2, 3):
            with mock.patch.object(
                cc,
                "_request",
                return_value={"state": True, "data": [f"https://note.115.com/?ct=imgload&r={s1}&u=x&e=6"]},
            ):
                rn = cc.batch_small_file_urls([s1], channel_idx=ch_idx)
            self.assertEqual(rn["_small_urls"][s1], f"https://q.115.com/imgload?r={s1}&u=x&e=6&i=1")

        # P0-1 回归：state=False 风控 / 登录失效响应原样透传，绝不吞成空成功
        risk_resp = {"state": False, "errno": 911, "error": "操作过于频繁"}
        with mock.patch.object(cc, "_request", return_value=risk_resp):
            got = cc.batch_small_file_urls([s1], channel_idx=0)
        self.assertIs(got, risk_resp)
        self.assertFalse(got["state"])
        self.assertEqual(got["errno"], 911)

    def test_client_batch_small_file_urls_risk_stops_and_disables_channel(self) -> None:
        api = object.__new__(P115ApiClient)
        api.cookie_client = NativeCookieClient("UID=1_A1_1; CID=c; SEID=s; KID=k")
        api._small_url_rr = 0
        api._small_url_disabled_until = 0.0
        api._call_cookie = mock.MagicMock(side_effect=RetryableApiError("操作过于频繁 (911)"))

        # 超过 1 批（3 个 SHA-1，batch_size=2）：第 1 批命中风控立刻停止，绝不打第 2 批，并进入冷却停用
        shas = [f"{i:040X}" for i in range(1, 4)]
        got = api.batch_small_file_urls(shas, batch_size=2)
        self.assertEqual(got, {})
        self.assertEqual(api._call_cookie.call_count, 1)
        self.assertGreater(api._small_url_disabled_until, time.monotonic())
        # 冷却期内不再发任何请求
        self.assertEqual(api.batch_small_file_urls(shas, batch_size=2), {})
        self.assertEqual(api._call_cookie.call_count, 1)

        # OpenAPI-only（空 Cookie）直接返回空映射
        api2 = object.__new__(P115ApiClient)
        api2.cookie_client = NativeCookieClient("")
        self.assertEqual(api2.batch_small_file_urls(shas), {})

    def test_read_url_bytes_guards_and_overlength_detection(self) -> None:
        api = object.__new__(P115ApiClient)
        api.gate = mock.MagicMock()
        api.gate.pause = mock.MagicMock(until=0.0)

        # 超出 50MB 上限直接拒绝
        with self.assertRaises(ValueError):
            api.read_url_bytes("https://q.115.com/x", max_bytes=api.SMALL_FILE_BATCH_MAX_BYTES + 1)

        # 读到 max_bytes + 1 字节可被上层识别超长（走 CDN Keep-Alive 连接池）
        with mock.patch("api115.client.download_url_bytes", return_value=b"0123456789E") as dl_mock:
            blob = api.read_url_bytes("https://q.115.com/x", max_bytes=10)
        self.assertEqual(len(blob), 11)
        self.assertEqual(dl_mock.call_args.kwargs["max_bytes"], 11)

        # 处于风控暂停窗口时拒绝拉取
        api.gate.pause.until = time.time() + 60.0
        with self.assertRaises(RetryableApiError):
            api.read_url_bytes("https://q.115.com/x", max_bytes=10)

    def test_download_verified_prefetch_fallback_and_executor_circuit_breaker(self) -> None:
        raw1 = b"1\n00:00:01,000 --> 00:00:02,000\nhello\n"
        raw2 = b"2\n00:00:03,000 --> 00:00:04,000\nworld\n"
        rf1 = _make_rf("901", "a.chs.srt", raw1)
        rf2 = _make_rf("902", "b.chs.srt", raw2)

        # 1) 预取直链长度与 SHA-1 完全匹配 -> 0 次 read_small_file
        api = mock.MagicMock()
        api.read_url_bytes.return_value = raw1
        hits: list[bool] = []
        data, detail = download_verified(
            api,
            rf1,
            prefetched_url=f"https://q.115.com/imgload?r={rf1.sha1}&i=1",
            on_fast_result=hits.append,
        )
        self.assertEqual((data, detail, hits), (raw1, "ok", [True]))
        api.read_small_file.assert_not_called()

        # 2) SHA-1 不匹配（如被重编码）-> 自动无缝回退 read_small_file 且报告 fast miss
        api2 = mock.MagicMock()
        api2.read_url_bytes.return_value = b"X" * len(raw1)
        api2.read_small_file.return_value = raw1
        misses: list[bool] = []
        data2, detail2 = download_verified(
            api2,
            rf1,
            prefetched_url=f"https://q.115.com/imgload?r={rf1.sha1}&i=1",
            on_fast_result=misses.append,
        )
        self.assertEqual((data2, detail2, misses), (raw1, "ok", [False]))
        api2.read_small_file.assert_called_once_with("pc901", max_bytes=len(raw1))

        # 3) fetch_subtitle 原子落盘成功
        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / "a.chs.srt"
            ok, st, det = fetch_subtitle(api, rf1, dst, prefetched_url=f"https://q.115.com/imgload?r={rf1.sha1}&i=1")
            self.assertTrue(ok)
            self.assertIsNotNone(st)
            self.assertEqual(det, "ok")
            self.assertEqual(dst.read_bytes(), raw1)

        # 4) execute_subtitles 滚动窗口批量预取 + 连续 3 次未命中熔断回退
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_p = root / "config.json"
            ck_p = root / "cookies.txt"
            ck_p.write_text("UID=1_A1_1; CID=c; SEID=s; KID=k\n", encoding="utf-8")
            m_root = root / "strm"
            m_root.mkdir()
            cfg_p.write_text(
                '{"db_path":"' + str(root / "hub.db").replace("\\", "\\\\") + '","log_dir":"' + str(root / "logs").replace("\\", "\\\\") + '","base_url":"http://127.0.0.1:8098","account":{"cookie_path":"' + str(ck_p).replace("\\", "\\\\") + '"},"mappings":[]}',
                encoding="utf-8",
            )
            cfg = load_config(cfg_p)
            conn = connect(cfg.db_path, readonly=False)
            try:
                mcfg = MappingCfg(name="m1", cloud="10", local_root=m_root)
                mid = ensure_mapping_row(
                    conn,
                    name="m1",
                    cloud_cid="10",
                    cloud_path="/m1",
                    local_root=str(m_root),
                    emby_root=str(m_root),
                ).id

                class _FakeClient:
                    def __init__(self) -> None:
                        self.batch_calls = 0
                        self.small_calls = 0
                        self.url_calls = 0

                    def batch_small_file_urls(self, shas, *, batch_size=50):
                        self.batch_calls += 1
                        return {s: f"https://q.115.com/imgload?r={s}&i=1" for s in shas}

                    def read_url_bytes(self, url, *, max_bytes):
                        self.url_calls += 1
                        # 前 3 个故意返回坏内容触发熔断
                        return b"BAD"

                    def read_small_file(self, pickcode, max_bytes=65536):
                        self.small_calls += 1
                        return by_pc[pickcode]

                items_raw = [(f"91{i}", f"s{i}.srt", f"sub-{i}-content".encode()) for i in range(4)]
                by_pc = {f"pc{fid}": raw for fid, _, raw in items_raw}
                ops = []
                for fid, nm, raw in items_raw:
                    rf_i = _make_rf(fid, nm, raw, dir_parts=())
                    ops.append(Op(kind=OpKind.SUB_FETCH, fid=fid, dst_rel=nm, remote_file=rf_i, file_type="subtitle"))

                fake_cli = _FakeClient()
                res = ExecResult(mapping_name="m1", dry_run=False)
                logs: list[str] = []
                execute_subtitles(ops, mapping_cfg=mcfg, mapping_id=mid, run_id=1, conn=conn, api=fake_cli, cfg=cfg, res=res, logger=logs.append)
                self.assertEqual(res.stats["sub_ok"], 4)
                self.assertEqual(fake_cli.batch_calls, 1)
                # 第 4 个文件在连续 3 次未命中熔断后不再调用 read_url_bytes
                self.assertEqual(fake_cli.url_calls, 3)
                self.assertEqual(fake_cli.small_calls, 4)
                self.assertTrue(any("熔断" in x or "自动回退" in x for x in logs))
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
