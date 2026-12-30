# -*- coding: utf-8 -*-
"""单元测试：115 → 115 镜像同步高速列目录（完整性校验、修改时间沿用与启用条件）。"""

from __future__ import annotations

import unittest
from unittest import mock

from api115.client import P115ApiClient
from api115.errors import BatchError
from hub115.backup.filters import BackupFileFilter
from hub115.backup.transfer_engine import UniversalTransferEngine


def _bare_api() -> P115ApiClient:
    api = object.__new__(P115ApiClient)
    api.cookie_client = mock.MagicMock(cookies_str="UID=1_A1_1; CID=c; SEID=s")
    return api


class ListFilesFlatFastTests(unittest.TestCase):
    def test_complete_listing_keeps_known_mtime_by_pickcode(self) -> None:
        api = _bare_api()
        api.list_files_fast = mock.MagicMock(return_value=(
            [
                {"id": "11", "parent_id": "500", "pickcode": "pcA", "size": 10, "sha1": "A" * 40},
                {"id": "12", "parent_id": "501", "pickcode": "pcB", "size": 20, "sha1": "B" * 40},
            ],
            2,
        ))
        api.skim_file_names = mock.MagicMock(return_value={
            "11": {"id": "11", "name": "a.mkv", "pickcode": "pcA", "sha1": "A" * 40, "size": 10},
            "12": {"id": "12", "name": "b.mkv", "pickcode": "pcB", "sha1": "B" * 40, "size": 20},
        })
        files, rep = api.list_files_flat_fast(
            "500",
            expect_min=2,
            known_mtime={"pcA": (10, "A" * 40, 1700000000), "pcB": (999, "B" * 40, 1700000001)},
        )
        self.assertEqual(rep, 2)
        by_id = {f["id"]: f for f in files}
        self.assertEqual(by_id["11"]["name"], "a.mkv")
        self.assertEqual(by_id["11"]["mtime"], 1700000000)  # 内容一致沿用
        self.assertEqual(by_id["12"]["mtime"], 0)  # 大小变化不沿用

    def test_incomplete_count_or_missing_name_raises(self) -> None:
        api = _bare_api()
        api.list_files_fast = mock.MagicMock(return_value=(
            [{"id": "11", "parent_id": "500", "pickcode": "pcA", "size": 10, "sha1": "A" * 40}],
            1,
        ))
        api.skim_file_names = mock.MagicMock(return_value={"11": {"id": "11", "name": "a.mkv"}})
        with self.assertRaises(BatchError):
            api.list_files_flat_fast("500", expect_min=5)  # 实得少于目录统计

        api.skim_file_names = mock.MagicMock(return_value={})
        with self.assertRaises(BatchError):
            api.list_files_flat_fast("500", expect_min=1)  # 补名缺失

    def test_skim_large_batch_refetches_missing_in_small_batches(self) -> None:
        api = _bare_api()
        ids = [str(i) for i in range(1, 1501)]
        calls: list[int] = []

        def _fake_call_cookie(_name, _getter, part, **_kw):
            calls.append(len(part))
            # 大批次只返回前 1,000 条，模拟服务端截断
            ret = part[:1000] if len(part) > 1000 else part
            return {"state": True, "data": [{"file_id": x, "file_name": f"f{x}.mkv"} for x in ret]}

        api._call_cookie = _fake_call_cookie  # type: ignore[assignment]
        out = api.skim_file_names(ids)
        self.assertEqual(len(out), 1500)
        self.assertEqual(calls, [1500, 500])


class MirrorFastListingGateTests(unittest.TestCase):
    def _engine(self, *, src: str = "115", dst: str = "115", move: bool = False, min_age: int = 0) -> UniversalTransferEngine:
        eng = object.__new__(UniversalTransferEngine)
        eng._src_ep = {"kind": src}
        eng._dst_ep = {"kind": dst}
        eng._move_delete_source = move
        eng._filter = BackupFileFilter({"min_age_sec": min_age})
        return eng

    def test_gate_only_for_115_to_115_without_mtime_dependency(self) -> None:
        api = _bare_api()
        self.assertTrue(self._engine()._fast_115_listing_allowed(api))
        self.assertFalse(self._engine(src="local")._fast_115_listing_allowed(api))
        self.assertFalse(self._engine(dst="gdrive")._fast_115_listing_allowed(api))
        self.assertFalse(self._engine(move=True)._fast_115_listing_allowed(api))
        self.assertFalse(self._engine(min_age=600)._fast_115_listing_allowed(api))
        no_cookie = object.__new__(P115ApiClient)
        no_cookie.cookie_client = mock.MagicMock(cookies_str="")
        self.assertFalse(self._engine()._fast_115_listing_allowed(no_cookie))

    def test_small_dir_and_failure_fall_back_to_regular_listing(self) -> None:
        eng = self._engine()
        eng._set_current = lambda *_a, **_k: None  # type: ignore[assignment]
        eng._log = lambda *_a, **_k: None  # type: ignore[assignment]
        eng._stop_requested = lambda: False  # type: ignore[assignment]
        api = _bare_api()
        api.list_files_flat_fast = mock.MagicMock(side_effect=BatchError("补名缺失"))
        # 小目录不走高速通道
        self.assertIsNone(eng._list_115_files_fast_or_none(api, "500", role="源端", file_count=100))
        api.list_files_flat_fast.assert_not_called()
        # 大目录校验失败返回 None 交由常规列举
        self.assertIsNone(eng._list_115_files_fast_or_none(api, "500", role="源端", file_count=50000))
        api.list_files_flat_fast.assert_called_once()
        # 根目录一律不走
        self.assertIsNone(eng._list_115_files_fast_or_none(api, "0", role="源端", file_count=50000))

    def test_rename_reuse_blocks_ext_mismatch_like_hub115tmp(self) -> None:
        from hub115.backup.transfer_engine import _same_115_file_ext

        self.assertFalse(_same_115_file_ext("Movie.hub115tmp_14822", "Movie.mkv"))
        self.assertTrue(_same_115_file_ext("Movie.hub115tmp_14822.mkv", "Movie.mkv"))
        self.assertTrue(_same_115_file_ext("Movie.MKV", "Movie.mkv"))


if __name__ == "__main__":
    unittest.main()
