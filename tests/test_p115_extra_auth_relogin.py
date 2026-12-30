# -*- coding: utf-8 -*-
"""附加 115 账号双 Cookie 续登保留、UID 切换清理、同端拦截与导入覆写回归测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hub115.clouds.p115.registry import P115ExtraAccountRegistry, P115ExtraError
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
from hub115.vault import Vault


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


class P115ExtraAuthReloginTests(unittest.TestCase):
    def test_runtime_preserves_renewed_work_cookie_and_import_overwrites(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            reg = P115ExtraAccountRegistry(lambda: cfg, vault=Vault(tmp / "vault.key"))

            ck_v1 = "UID=10001_A1_1700000001; CID=cid_old_1; SEID=seid_old_1"
            ck_renewed = "UID=10001_A1_1700009999; CID=cid_new_2; SEID=seid_new_2"
            ck_imported = "UID=10001_A1_1700012345; CID=cid_imp_3; SEID=seid_imp_3"

            acc = reg.create_account(name="sub1", cookie=ck_v1, profile={"uid": "10001", "user_name": "u1"})
            aid = int(acc["id"])
            ck_path = reg.cred_dir_for(aid) / "cookies-115.txt"
            self.assertEqual(ck_path.read_text(encoding="utf-8").strip(), ck_v1)

            # 模拟 api115 自动续登将新工作 Cookie 写盘后，再次加载运行时绝不被密库旧值回退覆盖
            ck_path.write_text(ck_renewed + "\n", encoding="utf-8")
            rt = reg.get_account_runtime(aid)
            self.assertEqual(rt.cookie, ck_renewed)
            self.assertEqual(ck_path.read_text(encoding="utf-8").strip(), ck_renewed)

            # 显式配置导入必须强制覆写磁盘文件
            reg.sync_imported_cookie(aid, ck_imported, clean_dir=False)
            self.assertEqual(ck_path.read_text(encoding="utf-8").strip(), ck_imported)

    def test_auth_cookie_validation_same_device_guard_and_uid_switch_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            reg = P115ExtraAccountRegistry(lambda: cfg, vault=Vault(tmp / "vault.key"))

            # A1 = web, H1 = qipad (不同设备端)
            ck_work = "UID=20002_A1_1700000001; CID=cid_w1; SEID=seid_w1"
            ck_auth_same_app = "UID=20002_A1_1700000002; CID=cid_a1; SEID=seid_a1"
            ck_auth_ok = "UID=20002_H1_1700000003; CID=cid_a2; SEID=seid_a2"
            ck_auth_incomplete = "UID=20002_H1_1700000004"
            ck_work_same_as_auth = "UID=20002_H1_1700000005; CID=cid_w2; SEID=seid_w2"
            ck_other_uid = "UID=30003_A1_1700000006; CID=cid_w3; SEID=seid_w3"

            acc = reg.create_account(name="sub2", cookie=ck_work, profile={"uid": "20002", "user_name": "u2"})
            aid = int(acc["id"])

            # 1) 残缺母端 Cookie 被拒绝
            with self.assertRaises(P115ExtraError):
                reg.save_auth_cookie(aid, ck_auth_incomplete, verify_live=False)

            # 2) 与工作端同设备端被拒绝
            with self.assertRaises(P115ExtraError):
                reg.save_auth_cookie(aid, ck_auth_same_app, verify_live=False)

            # 3) 合法不同端且联网验活通过 -> 保存成功
            with mock.patch("hub115.clouds.p115.registry.NativeCookieClient") as mock_cc:
                mock_cc.return_value.verify_cookie_live.return_value = (20002, "uk")
                pub = reg.save_auth_cookie(aid, ck_auth_ok, verify_live=True)
            self.assertTrue(pub["auth_configured"])
            mock_cc.return_value.verify_cookie_live.assert_called_once()

            # 4) 更换工作 Cookie 为与母端相同设备端 -> 被拦截
            with self.assertRaises(P115ExtraError):
                reg.update_account(aid, cookie=ck_work_same_as_auth, profile={"uid": "20002"})

            # 5) 更换工作 Cookie 为另一个 UID -> 自动删除旧母端与旧 OpenToken
            d = reg.cred_dir_for(aid)
            (d / "open-token-115.json").write_text('{"access_token":"old"}', encoding="utf-8")
            pub2 = reg.update_account(aid, cookie=ck_other_uid, profile={"uid": "30003"})
            self.assertFalse(pub2["auth_configured"])
            self.assertFalse((d / "cookies-115-auth.txt").exists())
            self.assertFalse((d / "open-token-115.json").exists())

    def test_create_account_cleans_residual_dir_on_reused_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            reg = P115ExtraAccountRegistry(lambda: cfg, vault=Vault(tmp / "vault.key"))

            ck1 = "UID=40004_A1_1700000001; CID=cid_1; SEID=seid_1"
            acc1 = reg.create_account(name="first", cookie=ck1, profile={"uid": "40004"})
            aid = int(acc1["id"])
            reg.delete_account(aid)

            # 模拟删除时目录清理失败，残留旧母端文件；新建账号复用同 ID 时必须先清空目录
            stale_dir = reg.cred_dir_for(aid)
            stale_dir.mkdir(parents=True, exist_ok=True)
            (stale_dir / "cookies-115-auth.txt").write_text("UID=40004_H1_1; CID=c; SEID=s\n", encoding="utf-8")

            ck2 = "UID=50005_A1_1700000002; CID=cid_2; SEID=seid_2"
            acc2 = reg.create_account(name="second", cookie=ck2, profile={"uid": "50005"})
            self.assertEqual(int(acc2["id"]), aid)
            self.assertFalse(acc2["auth_configured"])
            self.assertFalse((stale_dir / "cookies-115-auth.txt").exists())


if __name__ == "__main__":
    unittest.main()
