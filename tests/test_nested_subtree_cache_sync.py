# -*- coding: utf-8 -*-
"""回归测试：临时父树与永久子快照嵌套共存时，合并入库 / ops 回放 / 写修补 / 强制刷新绝不遗漏永久子快照。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hub115.core.config import (
    DEFAULT_VIDEO_EXTS,
    AccountCfg,
    EmbyCfg,
    FilterCfg,
    HubConfig,
    LifeCfg,
    ProxyCfg,
    SafetyCfg,
    SubtitleCfg,
)
from hub115.drive.policy import DirCachePolicyStore
from hub115.drive.service import DriveService
from hub115.drive.subtree import P115SubtreeCache, P115SubtreeSnapshot


def _make_cfg(tmp: Path) -> HubConfig:
    return HubConfig(
        config_path=tmp / "config.json",
        base_url="http://127.0.0.1:8098",
        db_path=tmp / "data" / "hub115.db",
        log_dir=tmp / "logs",
        account=AccountCfg(),
        filters=FilterCfg(video_exts=frozenset(DEFAULT_VIDEO_EXTS)),
        subtitles=SubtitleCfg(enabled=False, exts=frozenset()),
        safety=SafetyCfg(),
        emby=EmbyCfg(),
        life=LifeCfg(),
        proxy=ProxyCfg(),
        mappings=(),
    )


class NestedSubtreeCacheSyncTests(unittest.TestCase):
    def test_volatile_parent_does_not_evict_permanent_child_and_find_disk_roots_returns_all(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            policies = DirCachePolicyStore(lambda: cfg)
            cache = P115SubtreeCache(ttl=900.0)

            perm_child = P115SubtreeSnapshot(
                root_cid="200",
                root_path=[{"cid": "100", "name": "最近接收"}, {"cid": "200", "name": "115up"}],
                dirs=[{"id": "201", "parent_id": "200", "name": "OTS", "is_dir": True}],
                files=[{"id": "9001", "parent_id": "201", "name": "ep01.mkv", "is_dir": False, "size": 1000}],
                ttl=0.0,
            )
            cache.put_loaded_snapshot("200", perm_child)
            policies.save_disk_snapshot("115", "200", perm_child.to_disk_dict())

            # 临时父树（ttl=900s）入库时，绝不能淘汰永久子缓存（ttl=0）
            vol_parent = P115SubtreeSnapshot(
                root_cid="100",
                root_path=[{"cid": "100", "name": "最近接收"}],
                dirs=[
                    {"id": "200", "parent_id": "100", "name": "115up", "is_dir": True},
                    {"id": "201", "parent_id": "200", "name": "OTS", "is_dir": True},
                ],
                files=[{"id": "9001", "parent_id": "201", "name": "ep01.mkv", "is_dir": False, "size": 1000}],
                ttl=900.0,
            )
            cache._warming["100"] = 1
            cache._warm_logs["100"] = set()
            self.assertTrue(cache._store_tree("100", vol_parent, token=1, start_gen=cache.current_gen()))
            self.assertIsNotNone(cache.get_tree_by_root("100"))
            self.assertIsNotNone(cache.get_tree_by_root("200"))

            # 若父子均存在磁盘快照，find_disk_roots 必须返回全部命中的根（外层优先）
            policies.save_disk_snapshot("115", "100", vol_parent.to_disk_dict())
            roots = policies.find_disk_roots("115", "201")
            self.assertEqual([r["root_cid"] for r in roots], ["100", "200"])

    def test_merge_ops_replay_updates_permanent_disk_child_even_when_volatile_parent_in_memory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            policies = DirCachePolicyStore(lambda: cfg)
            # 仅给子目录 200（115up）配置永久缓存；父目录 100（最近接收）保持默认临时缓存
            policies.set_policy("115", "200", 0)

            drv = DriveService(lambda: cfg, policy_store=policies)
            try:
                # 1) 模拟合并前：永久子快照 200 已落盘（当前不在内存），临时父树 100 驻留内存覆盖 200
                perm_before = P115SubtreeSnapshot(
                    root_cid="200",
                    root_path=[{"cid": "100", "name": "最近接收"}, {"cid": "200", "name": "115up"}],
                    dirs=[{"id": "201", "parent_id": "200", "name": "OTS", "is_dir": True}],
                    files=[
                        {"id": "9001", "parent_id": "201", "name": "ep01.mkv", "is_dir": False, "size": 5000},
                        {"id": "9002", "parent_id": "201", "name": "dup.mkv", "is_dir": False, "size": 3000},
                    ],
                    ttl=0.0,
                )
                policies.save_disk_snapshot("115", "200", perm_before.to_disk_dict())

                vol_parent = P115SubtreeSnapshot(
                    root_cid="100",
                    root_path=[{"cid": "100", "name": "最近接收"}],
                    dirs=[
                        {"id": "200", "parent_id": "100", "name": "115up", "is_dir": True},
                        {"id": "201", "parent_id": "200", "name": "OTS", "is_dir": True},
                    ],
                    files=[
                        {"id": "9001", "parent_id": "201", "name": "ep01.mkv", "is_dir": False, "size": 5000},
                        {"id": "9002", "parent_id": "201", "name": "dup.mkv", "is_dir": False, "size": 3000},
                    ],
                    ttl=900.0,
                )
                drv.subtree_cache.put_loaded_snapshot("100", vol_parent)
                self.assertIsNone(drv.subtree_cache.get_tree_by_root("200"))

                # 2) 模拟合并入库作业结束：9001 移出到 Emby 库 500，9002 删除，空目录 201 rmdir
                ops_file = tmp / "ops_115_merge.jsonl"
                ops_lines = [
                    {"phase": "meta", "scan_cid": "200", "out_cid": "200"},
                    {"phase": "move", "fid": "9001", "old_pid": "201", "new_pid": "500", "new_name": "ep01.mkv"},
                    {"phase": "delete", "fid": "9002", "old_pid": "201", "name": "dup.mkv"},
                    {"phase": "rmdir", "cid": "201", "parent_cid": "200"},
                ]
                ops_file.write_text("\n".join(json.dumps(x) for x in ops_lines) + "\n", encoding="utf-8")

                drv.notify_cloud_changed(
                    ["200", "201", "500"],
                    source="tidy-apply",
                    ops_log=[str(ops_file)],
                    reconcile=False,
                    job_key="tidy-job-46",
                    final=True,
                )
                drv.flush_pending_persists()

                # 3) 永久子快照 200 必须已被装载、原地回放修补并写回磁盘；即使临时父树 100 过期淘汰，
                #    重新从磁盘读取 200 也必须呈现已清空的最新状态（绝不复活合并前旧数据！）
                t200 = drv.subtree_cache.get_tree_by_root("200")
                self.assertIsNotNone(t200)
                assert t200 is not None
                self.assertEqual(t200.children_by_parent.get("200", []), [])
                self.assertEqual(t200.folder_stats.get("200"), (0, 0, 0))

                drv.subtree_cache.clear()
                reloaded = drv._find_tree_or_disk("200")
                self.assertIsNotNone(reloaded)
                assert reloaded is not None
                self.assertEqual(reloaded.root_cid, "200")
                self.assertEqual(reloaded.children_by_parent.get("200", []), [])
                self.assertEqual(reloaded.folder_stats.get("200"), (0, 0, 0))
            finally:
                drv.close()

    def test_force_refresh_on_child_syncs_both_volatile_parent_and_permanent_disk_child(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            policies = DirCachePolicyStore(lambda: cfg)
            policies.set_policy("115", "200", 0)

            drv = DriveService(lambda: cfg, policy_store=policies)
            try:
                perm_before = P115SubtreeSnapshot(
                    root_cid="200",
                    root_path=[{"cid": "100", "name": "最近接收"}, {"cid": "200", "name": "115up"}],
                    dirs=[{"id": "201", "parent_id": "200", "name": "OTS", "is_dir": True}],
                    files=[],
                    ttl=0.0,
                )
                policies.save_disk_snapshot("115", "200", perm_before.to_disk_dict())
                vol_parent = P115SubtreeSnapshot(
                    root_cid="100",
                    root_path=[{"cid": "100", "name": "最近接收"}],
                    dirs=[
                        {"id": "200", "parent_id": "100", "name": "115up", "is_dir": True},
                        {"id": "201", "parent_id": "200", "name": "OTS", "is_dir": True},
                    ],
                    files=[],
                    ttl=900.0,
                )
                drv.subtree_cache.put_loaded_snapshot("100", vol_parent)

                with mock.patch.object(drv, "_ensure_client", return_value=(object(), object())), \
                     mock.patch.object(drv, "_live_children", return_value=[]) as live_m, \
                     mock.patch.object(drv, "_start_tree_rebuild", return_value=True) as rebuild_m, \
                     mock.patch.object(drv, "_enqueue_reconcile"):
                    rebuilding = drv._force_refresh_in_tree(vol_parent, "200")
                self.assertTrue(rebuilding)
                live_m.assert_called_once()
                rebuild_m.assert_called_once()
                drv.flush_pending_persists()

                # 磁盘上的 200 快照也已被单层对账清空，不再保留已删除的 OTS 目录
                drv.subtree_cache.clear()
                reloaded = drv._find_tree_or_disk("200")
                self.assertIsNotNone(reloaded)
                assert reloaded is not None
                self.assertEqual(reloaded.children_by_parent.get("200", []), [])
            finally:
                drv.close()


if __name__ == "__main__":
    unittest.main()
