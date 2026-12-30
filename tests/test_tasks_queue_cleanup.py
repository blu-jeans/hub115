# -*- coding: utf-8 -*-
"""任务中心待传队列终态隔离、取消收敛与单项移除单元测试。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from hub115.core.db import connect
from hub115.rapid.dao import (
    rapid_item_dismiss,
    rapid_job_create,
    rapid_job_get,
    rapid_job_set_control,
    tasks_center_counts,
    tasks_items_page,
)


class TasksQueueCleanupTests(unittest.TestCase):
    def _seed_job_with_item(self, conn, *, job_state: str, item_state: str, name: str = "movie.mkv") -> tuple[int, int]:
        jid = rapid_job_create(
            conn,
            drive_id=None,
            drive_name="GoogleDrive",
            src_items=[],
            dst_cid="10",
            dst_path="/dst",
            options={},
        )
        now = int(time.time())
        conn.execute("UPDATE rapid_jobs SET state = ? WHERE id = ?", (job_state, jid))
        cur = conn.execute(
            "INSERT INTO rapid_job_items(job_id, gd_id, rel_dir, name, size, state, reason, updated_at) "
            "VALUES (?, ?, '', ?, 1024, ?, '任务取消，已清理 OSS 分片会话', ?)",
            (jid, f"gd_{jid}_{name}", name, item_state, now),
        )
        conn.commit()
        return jid, int(cur.lastrowid)

    def test_terminal_jobs_excluded_from_queue_counts_and_listing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            conn = connect(Path(td) / "hub.db", readonly=False)
            try:
                # 历史已终止/已完成/已失败任务的残留 need_upload/uploading/quota_deferred 绝不计入待传队列
                self._seed_job_with_item(conn, job_state="cancelled", item_state="need_upload", name="stale1.mkv")
                self._seed_job_with_item(conn, job_state="done", item_state="uploading", name="stale2.mkv")
                self._seed_job_with_item(conn, job_state="failed", item_state="quota_deferred", name="stale3.mkv")
                # 活跃/暂停任务的待传项正常展示
                jid_p, _ = self._seed_job_with_item(conn, job_state="paused", item_state="need_upload", name="live1.mkv")

                cnt = tasks_center_counts(conn, jobs=[{"state": "paused"}], transfers=[])
                self.assertEqual(cnt["queue_total"], 1)
                self.assertEqual(cnt["need_upload"], 1)
                self.assertEqual(cnt["uploading"], 0)
                self.assertEqual(cnt["quota_deferred"], 0)

                pg = tasks_items_page(conn, tab="queue")
                self.assertEqual(pg["total"], 1)
                self.assertEqual(pg["items"][0]["job_id"], jid_p)
                self.assertEqual(pg["items"][0]["name"], "live1.mkv")
            finally:
                conn.close()

    def test_cancel_preserves_item_state_and_dismiss_guards_running_and_queued(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            conn = connect(Path(td) / "hub.db", readonly=False)
            try:
                # 1) 暂停任务取消时保留明细原态（不污染 skipped 计数），同时从待传队列页签自动隐藏
                jid1, iid1 = self._seed_job_with_item(conn, job_state="paused", item_state="need_upload", name="a.mkv")
                j1 = rapid_job_set_control(conn, jid1, "cancel")
                self.assertEqual(j1["state"], "cancelled")
                st1 = conn.execute("SELECT state FROM rapid_job_items WHERE id = ?", (iid1,)).fetchone()[0]
                self.assertEqual(st1, "need_upload")
                self.assertEqual(tasks_items_page(conn, tab="queue")["total"], 0)

                # 2) 等待配额任务的最后一项被手动移除 -> 明细变 skipped、冷却清零待引擎正常收尾（不越过引擎直接置 done）
                jid2, iid2 = self._seed_job_with_item(conn, job_state="queued", item_state="quota_deferred", name="b.mkv")
                conn.execute("UPDATE rapid_jobs SET wait_reason='quota', cooldown_until=? WHERE id=?", (int(time.time()) + 3600, jid2))
                conn.commit()
                res2 = rapid_item_dismiss(conn, iid2)
                self.assertTrue(res2["ok"])
                self.assertTrue(res2["job_woken"])
                j2 = rapid_job_get(conn, jid2)
                self.assertEqual(j2["state"], "queued")
                self.assertEqual(j2["cooldown_until"], 0)
                self.assertEqual(tasks_items_page(conn, tab="queue")["total"], 0)

                # 3) 运行中任务（无论明细是 uploading 还是 pending）一律禁止单项移除，避免并发覆写竞态
                _, iid3 = self._seed_job_with_item(conn, job_state="running", item_state="pending", name="c.mkv")
                with self.assertRaises(RuntimeError):
                    rapid_item_dismiss(conn, iid3)
            finally:
                conn.close()

    def test_dismiss_preserves_mirror_prune_guard_marker_when_old_reason_is_very_long(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            conn = connect(Path(td) / "hub.db", readonly=False)
            try:
                jid, iid = self._seed_job_with_item(conn, job_state="paused", item_state="need_upload", name="long.mkv")
                long_reason = "风控冷却暂停：" + ("X" * 380)
                conn.execute("UPDATE rapid_job_items SET reason = ? WHERE id = ?", (long_reason, iid))
                conn.commit()
                res = rapid_item_dismiss(conn, iid)
                self.assertTrue(res["ok"])
                saved_reason = str(conn.execute("SELECT reason FROM rapid_job_items WHERE id = ?", (iid,)).fetchone()[0])
                self.assertLessEqual(len(saved_reason), 300)
                self.assertTrue(saved_reason.startswith("已手动移出待传队列"))
                guard_cnt = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM rapid_job_items WHERE job_id = ? AND state = 'skipped' AND reason LIKE '%手动移出待传队列%'",
                        (jid,),
                    ).fetchone()[0]
                )
                self.assertEqual(guard_cnt, 1)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
