# -*- coding: utf-8 -*-
"""
多 115 账号独立挂载注册表（p115_accounts 表 CRUD + Vault 加密 + 独立 0700/0600 凭据目录）。

安全边界：
  - 与主账号（cfg.account.cookie_path）100% 物理隔离，绝不会覆盖或触碰大号冷库；
  - Cookie 经 Vault.seal_server 加密（AAD="p115:<id>:cred"）保存，绝不回传前端或写入日志；
  - 运行时按账号 ID 在 <data_dir>/p115_accounts/<id>/ 下物化 0600 权限 cookies-115.txt 与
    open-token-115.json，直接复用 api115.create_client 的自动 OpenAPI 签发与续期机制；
  - 该目录位于 db_path.parent 下，自动受 LocalBrowseService 安全屏障屏蔽；
  - 删除账号时立即调用 vault.shred() 并清空对应凭据目录。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from api115 import NativeCookieClient, parse_cookie_meta, write_cookie_atomic
from api115.auth import read_open_token_file

from ...core.config import HubConfig
from ...core.db import connect, transaction
from ...vault import Vault, VaultDecryptError


class P115ExtraError(RuntimeError):
    status: int = 400

    def __init__(self, msg: str, *, status: int = 400):
        super().__init__(msg)
        self.status = int(status)


def _uid_from_cookie(cookie_str: str) -> str:
    meta = parse_cookie_meta(str(cookie_str or "").strip())
    if isinstance(meta, (tuple, list)):
        return str(meta[0] or "").strip() if meta else ""
    if isinstance(meta, Mapping):
        return str(meta.get("uid") or "").strip()
    return ""


def _parse_cookie_kv(cookie_str: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in str(cookie_str or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            ks = k.strip().upper()
            vs = v.strip()
            if ks and vs:
                out[ks] = vs
    return out


def _cookie_is_complete(cookie_str: str) -> bool:
    kv = _parse_cookie_kv(cookie_str)
    return bool(kv.get("UID") and kv.get("CID") and kv.get("SEID"))


def _same_device_endpoint(ssoent_a: str, app_a: str, ssoent_b: str, app_b: str) -> bool:
    sa = str(ssoent_a or "").strip().upper()
    sb = str(ssoent_b or "").strip().upper()
    if sa and sb and sa == sb:
        return True
    aa = str(app_a or "").strip().lower()
    ab = str(app_b or "").strip().lower()
    if aa and ab and aa == ab:
        return True
    return False


def _mask_uid(uid: str) -> str:
    s = str(uid or "").strip()
    if len(s) <= 4:
        return "****" if s else ""
    return "****" + s[-4:]


def _validate_name(raw: Any) -> str:
    nm = str(raw or "").strip()
    if not nm:
        raise P115ExtraError("账号显示名称不能为空")
    if len(nm) > 64:
        raise P115ExtraError("账号显示名称不能超过 64 字符")
    if any(c in nm for c in ("\r", "\n", "\x00")):
        raise P115ExtraError("账号名称包含非法控制字符")
    return nm


def _clamp_rate(raw: Any) -> float:
    try:
        r = float(raw if raw not in (None, "") else 2.0)
    except (TypeError, ValueError):
        r = 2.0
    return max(0.5, min(3.0, r))


@dataclass(frozen=True, slots=True)
class P115AccountRuntime:
    """进程内运行时配置（cookie_str 绝不序列化给前端或日志）。"""

    id: int
    name: str
    uid: str
    user_name: str
    vip_label: str
    cookie: str = field(repr=False)
    cred_dir: Path
    cookie_path: Path
    auth_cookie_path: Path
    open_token_path: Path
    rate: float
    space_total: int
    space_remain: int
    status: str
    last_error: str
    enabled: bool


class P115ExtraAccountRegistry:
    """SQLite p115_accounts 表 CRUD + Vault 加密 + 独立凭据目录管理。"""

    def __init__(self, cfg_getter: Callable[[], HubConfig], vault: Optional[Vault] = None):
        self._cfg_getter = cfg_getter
        self._vault = vault

    def _get_vault(self) -> Vault:
        if self._vault is not None:
            return self._vault
        cfg = self._cfg_getter()
        self._vault = Vault(cfg.proxy.vault_key_path)
        return self._vault

    def _conn(self, *, readonly: bool = False) -> sqlite3.Connection:
        return connect(self._cfg_getter().db_path, readonly=readonly)

    def cred_dir_for(self, account_id: int) -> Path:
        return self._cfg_getter().db_path.parent / "p115_accounts" / str(int(account_id))

    def _materialize_cred_files(
        self,
        account_id: int,
        cookie_str: str,
        *,
        force_overwrite: bool = False,
        clean_dir: bool = False,
    ) -> tuple[Path, Path, Path, Path, str]:
        d = self.cred_dir_for(account_id)
        if clean_dir and d.exists():
            try:
                shutil.rmtree(d)
            except OSError:
                pass
        d.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
        ck_p = d / "cookies-115.txt"
        auth_p = d / "cookies-115-auth.txt"
        tok_p = d / "open-token-115.json"
        ck_in = str(cookie_str or "").strip()
        eff_ck = ck_in
        if ck_in:
            old_uid = ""
            old_ck = ""
            if ck_p.is_file():
                try:
                    old_ck = ck_p.read_text(encoding="utf-8", errors="ignore").strip()
                    old_uid = _uid_from_cookie(old_ck)
                except Exception:
                    pass
            new_uid = _uid_from_cookie(ck_in)
            # 运行时加载时保留自动续登写回磁盘的同 UID 最新 Cookie，仅新建/显式更换凭据/配置导入时强制覆写
            if (
                not force_overwrite
                and old_ck
                and _cookie_is_complete(old_ck)
                and old_uid
                and new_uid
                and old_uid == new_uid
            ):
                eff_ck = old_ck
            else:
                if old_ck != ck_in:
                    write_cookie_atomic(ck_p, ck_in)
                    try:
                        os.chmod(ck_p, 0o600)
                    except OSError:
                        pass
                eff_ck = ck_in
            if old_uid and new_uid and old_uid != new_uid:
                for stale_p in (tok_p, auth_p):
                    if stale_p.is_file():
                        try:
                            stale_p.unlink()
                        except OSError:
                            pass
            elif new_uid and auth_p.is_file():
                try:
                    a_uid = _uid_from_cookie(auth_p.read_text(encoding="utf-8", errors="ignore").strip())
                    if a_uid and a_uid != new_uid:
                        auth_p.unlink()
                except OSError:
                    pass
        return d, ck_p, auth_p, tok_p, eff_ck

    def sync_imported_cookie(self, account_id: int, cookie_str: str, *, clean_dir: bool = False) -> None:
        """配置包导入后强制将新 Cookie 同步至磁盘凭据目录，避免被旧续登文件遮蔽。"""
        ck = str(cookie_str or "").strip()
        if ck:
            self._materialize_cred_files(account_id, ck, force_overwrite=True, clean_dir=clean_dir)

    def _unseal_cookie(self, conn: sqlite3.Connection, secret_id: str, account_id: int) -> str:
        sid = str(secret_id or "").strip()
        if not sid:
            return ""
        try:
            raw = self._get_vault().unseal_server(conn, sid, expected_aad=f"p115:{account_id}:cred")
            obj = json.loads(raw)
            if isinstance(obj, Mapping):
                return str(obj.get("cookie") or "").strip()
        except (VaultDecryptError, ValueError, TypeError):
            pass
        return ""

    def _row_to_public(self, row: sqlite3.Row) -> dict[str, Any]:
        aid = int(row["id"])
        uid = str(row["uid"] or "")
        open_ready = False
        app_tag = ""
        auth_configured = False
        auth_app = ""
        auth_uid_masked = ""
        try:
            d = self.cred_dir_for(aid)
            tok = read_open_token_file(d / "open-token-115.json")
            open_ready = bool(tok and (tok.get("access_token") or tok.get("refresh_token")))
            ck_p = d / "cookies-115.txt"
            if ck_p.is_file():
                _u, _s, app_tag = parse_cookie_meta(ck_p.read_text(encoding="utf-8", errors="ignore").strip())
            auth_p = d / "cookies-115-auth.txt"
            if auth_p.is_file():
                a_uid, _as, a_app = parse_cookie_meta(auth_p.read_text(encoding="utf-8", errors="ignore").strip())
                if a_uid:
                    auth_configured = True
                    auth_app = str(a_app or "")
                    auth_uid_masked = _mask_uid(a_uid)
        except Exception:
            pass
        return {
            "id": aid,
            "name": str(row["name"]),
            "uid_masked": _mask_uid(uid),
            "user_name": str(row["user_name"] or ""),
            "vip_label": str(row["vip_label"] or ""),
            "has_cookie": bool(row["cred_secret_id"]),
            "open_ready": open_ready,
            "app": str(app_tag or ""),
            "auth_configured": auth_configured,
            "auth_app": auth_app,
            "auth_uid_masked": auth_uid_masked,
            "space_total": int(row["space_total"] or 0),
            "space_remain": int(row["space_remain"] or 0),
            "rate": float(row["rate"] or 2.0),
            "status": str(row["status"] or "unknown"),
            "last_error": str(row["last_error"] or ""),
            "enabled": bool(row["enabled"]),
            "created_at": int(row["created_at"] or 0),
            "updated_at": int(row["updated_at"] or 0),
        }

    def list_accounts(self) -> list[dict[str, Any]]:
        cfg = self._cfg_getter()
        if not cfg.db_path.is_file():
            return []
        conn = self._conn(readonly=True)
        try:
            try:
                rows = conn.execute("SELECT * FROM p115_accounts ORDER BY id ASC").fetchall()
            except sqlite3.OperationalError:
                return []
            return [self._row_to_public(r) for r in rows]
        finally:
            conn.close()

    def get_account_public(self, account_id: int) -> Optional[dict[str, Any]]:
        conn = self._conn(readonly=True)
        try:
            row = conn.execute("SELECT * FROM p115_accounts WHERE id = ?", (int(account_id),)).fetchone()
            return self._row_to_public(row) if row is not None else None
        finally:
            conn.close()

    def get_account_runtime(self, account_id: int) -> P115AccountRuntime:
        aid = int(account_id)
        conn = self._conn(readonly=True)
        try:
            row = conn.execute("SELECT * FROM p115_accounts WHERE id = ?", (aid,)).fetchone()
            if row is None:
                raise P115ExtraError(f"未找到挂载的 115 账号 (id={aid})", status=404)
            ck = self._unseal_cookie(conn, str(row["cred_secret_id"] or ""), aid)
        finally:
            conn.close()
        if not ck:
            raise P115ExtraError(f"115 账号「{row['name']}」凭据缺失或解密失败，请重新登录", status=400)
        d, ck_p, auth_p, tok_p, eff_ck = self._materialize_cred_files(aid, ck, force_overwrite=False)
        return P115AccountRuntime(
            id=aid,
            name=str(row["name"]),
            uid=str(row["uid"] or ""),
            user_name=str(row["user_name"] or ""),
            vip_label=str(row["vip_label"] or ""),
            cookie=eff_ck,
            cred_dir=d,
            cookie_path=ck_p,
            auth_cookie_path=auth_p,
            open_token_path=tok_p,
            rate=float(row["rate"] or 2.0),
            space_total=int(row["space_total"] or 0),
            space_remain=int(row["space_remain"] or 0),
            status=str(row["status"] or "unknown"),
            last_error=str(row["last_error"] or ""),
            enabled=bool(row["enabled"]),
        )

    def _check_uid_unique(self, conn: sqlite3.Connection, uid: str, *, exclude_id: int = 0, master_uid: str = "") -> None:
        u = str(uid or "").strip()
        if not u:
            return
        if master_uid and u == str(master_uid).strip():
            raise P115ExtraError("禁止将 115 主账号（大号）重复挂载为副账号（会导致缓存失真或挤掉登录态）", status=409)
        row = conn.execute(
            "SELECT id, name FROM p115_accounts WHERE uid = ? AND id != ? LIMIT 1",
            (u, int(exclude_id or 0)),
        ).fetchone()
        if row is not None:
            raise P115ExtraError(f"该 115 账号已挂载为「{row['name']}」(id={row['id']})，请勿重复添加", status=409)

    def create_account(
        self,
        *,
        name: str,
        cookie: str,
        rate: float = 2.0,
        profile: Optional[Mapping[str, Any]] = None,
        master_uid: str = "",
    ) -> dict[str, Any]:
        nm = _validate_name(name)
        ck = str(cookie or "").strip()
        if not ck:
            raise P115ExtraError("请扫码登录或粘贴 115 Cookie")
        uid = str((profile or {}).get("uid") or _uid_from_cookie(ck) or "").strip()
        if not uid:
            raise P115ExtraError("Cookie 中缺少有效的 UID，请检查格式")
        user_name = str((profile or {}).get("user_name") or "").strip()
        vip_label = str((profile or {}).get("vip_label") or "").strip()
        sp_total = int((profile or {}).get("space_total") or 0)
        sp_remain = int((profile or {}).get("space_remain") or 0)
        eff_rate = _clamp_rate(rate)
        now = int(time.time())
        vault = self._get_vault()

        conn = self._conn(readonly=False)
        try:
            self._check_uid_unique(conn, uid, exclude_id=0, master_uid=master_uid)
            try:
                with transaction(conn):
                    cur = conn.execute(
                        "INSERT INTO p115_accounts("
                        "name, uid, user_name, vip_label, cred_secret_id, space_total, space_remain, "
                        "rate, status, last_error, enabled, created_at, updated_at"
                        ") VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, '', 1, ?, ?)",
                        (nm, uid, user_name, vip_label, sp_total, sp_remain, eff_rate, "ok" if profile else "unknown", now, now),
                    )
                    aid = int(cur.lastrowid)
            except sqlite3.IntegrityError as exc:
                raise P115ExtraError(f"账号名称 {nm!r} 已存在，请更换名称", status=409) from exc
            try:
                sid = vault.seal_server(
                    conn,
                    json.dumps({"cookie": ck}, ensure_ascii=False),
                    aad=f"p115:{aid}:cred",
                )
                with transaction(conn):
                    conn.execute("UPDATE p115_accounts SET cred_secret_id = ? WHERE id = ?", (sid, aid))
                    row = conn.execute("SELECT * FROM p115_accounts WHERE id = ?", (aid,)).fetchone()
            except Exception:
                try:
                    with transaction(conn):
                        conn.execute("DELETE FROM p115_accounts WHERE id = ?", (aid,))
                except Exception:
                    pass
                raise
        finally:
            conn.close()
        self._materialize_cred_files(aid, ck, force_overwrite=True, clean_dir=True)
        return self._row_to_public(row)

    def update_account(
        self,
        account_id: int,
        *,
        name: Optional[str] = None,
        cookie: Optional[str] = None,
        rate: Optional[float] = None,
        enabled: Optional[bool] = None,
        profile: Optional[Mapping[str, Any]] = None,
        master_uid: str = "",
    ) -> dict[str, Any]:
        aid = int(account_id)
        new_ck = str(cookie or "").strip() if cookie is not None else ""
        now = int(time.time())
        vault = self._get_vault()
        conn = self._conn(readonly=False)
        try:
            # P2-2: 仅读取行元数据，允许在旧 Cookie 解密失败时通过 PATCH 重新登录修复
            row_old = conn.execute("SELECT * FROM p115_accounts WHERE id = ?", (aid,)).fetchone()
            if row_old is None:
                raise P115ExtraError(f"未找到挂载的 115 账号 (id={aid})", status=404)
            nm = _validate_name(name if name is not None else str(row_old["name"]))
            eff_rate = _clamp_rate(rate if rate is not None else float(row_old["rate"] or 2.0))
            eff_enabled = 1 if (bool(row_old["enabled"]) if enabled is None else bool(enabled)) else 0
            uid = str(row_old["uid"] or "")
            user_name = str(row_old["user_name"] or "")
            vip_label = str(row_old["vip_label"] or "")
            sp_total = int(row_old["space_total"] or 0)
            sp_remain = int(row_old["space_remain"] or 0)
            if new_ck:
                if not _cookie_is_complete(new_ck):
                    raise P115ExtraError("新 Cookie 格式不完整，必须包含 UID / CID / SEID")
                uid = str((profile or {}).get("uid") or _uid_from_cookie(new_ck) or uid).strip()
                if not uid:
                    raise P115ExtraError("新 Cookie 缺少有效的 UID")
                self._check_uid_unique(conn, uid, exclude_id=aid, master_uid=master_uid)
                auth_p_chk = self.cred_dir_for(aid) / "cookies-115-auth.txt"
                if auth_p_chk.is_file():
                    try:
                        a_uid, a_sso, a_app = parse_cookie_meta(auth_p_chk.read_text(encoding="utf-8", errors="ignore").strip())
                    except Exception:
                        a_uid, a_sso, a_app = "", "", ""
                    _, w_sso, w_app = parse_cookie_meta(new_ck)
                    if a_uid and uid and a_uid == uid and _same_device_endpoint(w_sso, w_app, a_sso, a_app):
                        raise P115ExtraError(
                            f"新工作 Cookie 设备端（{w_app or w_sso}）与已配置的续登母端（{a_app or a_sso}）相同，"
                            "会互踢掉线，请换一个闲置设备端扫码"
                        )
            if profile:
                user_name = str(profile.get("user_name") or user_name).strip()
                vip_label = str(profile.get("vip_label") or vip_label).strip()
                if profile.get("space_total") is not None:
                    sp_total = int(profile.get("space_total") or 0)
                if profile.get("space_remain") is not None:
                    sp_remain = int(profile.get("space_remain") or 0)
            old_sid = str(row_old["cred_secret_id"] or "")
            new_sid = old_sid
            if new_ck:
                # vault.seal_server 自带独立事务，必须在 with transaction(conn) 之外调用
                new_sid = vault.seal_server(
                    conn,
                    json.dumps({"cookie": new_ck}, ensure_ascii=False),
                    aad=f"p115:{aid}:cred",
                )
            try:
                with transaction(conn):
                    conn.execute(
                        "UPDATE p115_accounts SET name=?, uid=?, user_name=?, vip_label=?, cred_secret_id=?, "
                        "space_total=?, space_remain=?, rate=?, enabled=?, status=CASE WHEN ?<>'' THEN 'ok' ELSE status END, "
                        "last_error=CASE WHEN ?<>'' THEN '' ELSE last_error END, updated_at=? WHERE id=?",
                        (nm, uid, user_name, vip_label, new_sid, sp_total, sp_remain, eff_rate, eff_enabled, new_ck, new_ck, now, aid),
                    )
                    new_row = conn.execute("SELECT * FROM p115_accounts WHERE id = ?", (aid,)).fetchone()
            except sqlite3.IntegrityError as exc:
                if new_ck and new_sid and new_sid != old_sid:
                    try:
                        vault.shred(conn, new_sid)
                    except Exception:
                        pass
                raise P115ExtraError(f"账号名称 {nm!r} 已存在，请更换名称", status=409) from exc
            except Exception:
                if new_ck and new_sid and new_sid != old_sid:
                    try:
                        vault.shred(conn, new_sid)
                    except Exception:
                        pass
                raise
            if new_ck and old_sid and old_sid != new_sid:
                try:
                    vault.shred(conn, old_sid)
                except Exception:
                    pass
        finally:
            conn.close()
        if new_ck:
            self._materialize_cred_files(aid, new_ck, force_overwrite=True)
        return self._row_to_public(new_row)

    def save_auth_cookie(self, account_id: int, auth_cookie: str, *, verify_live: bool = True) -> dict[str, Any]:
        """为独立挂载的 115 账号保存双 Cookie 续登母端（cookies-115-auth.txt，0600 权限）。"""
        aid = int(account_id)
        ck = str(auth_cookie or "").strip()
        if not ck:
            raise P115ExtraError("续登母端 Cookie 不能为空")
        if not _cookie_is_complete(ck):
            raise P115ExtraError("续登母端 Cookie 格式不完整，必须包含 UID / CID / SEID")
        a_uid, a_sso, a_app = parse_cookie_meta(ck)
        if not a_uid:
            raise P115ExtraError("续登母端 Cookie 缺少有效的 UID")
        conn = self._conn(readonly=True)
        try:
            row = conn.execute("SELECT * FROM p115_accounts WHERE id = ?", (aid,)).fetchone()
            if row is None:
                raise P115ExtraError(f"未找到挂载的 115 账号 (id={aid})", status=404)
            work_uid = str(row["uid"] or "").strip()
            if work_uid and work_uid != a_uid:
                raise P115ExtraError(
                    f"续登母端必须是同一个 115 账号（当前账号 UID {_mask_uid(work_uid)}，母端为 {_mask_uid(a_uid)}）"
                )
            d = self.cred_dir_for(aid)
            d.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(d, 0o700)
            except OSError:
                pass
            work_ck = ""
            ck_p = d / "cookies-115.txt"
            if ck_p.is_file():
                work_ck = ck_p.read_text(encoding="utf-8", errors="ignore").strip()
            if not work_ck:
                work_ck = self._unseal_cookie(conn, str(row["cred_secret_id"] or ""), aid)
            if work_ck:
                _, w_sso, w_app = parse_cookie_meta(work_ck)
                if _same_device_endpoint(w_sso, w_app, a_sso, a_app):
                    raise P115ExtraError(
                        f"续登母端设备端（{a_app or a_sso}）不能与当前工作端（{w_app or w_sso}）相同，否则会互踢掉线，请换一个闲置设备端"
                    )
            if verify_live:
                try:
                    cc = NativeCookieClient(ck, timeout=15.0)
                    live_uid_int, _uk = cc.verify_cookie_live()
                    live_uid = str(live_uid_int or "").strip()
                except Exception as exc:
                    raise P115ExtraError(f"续登母端 Cookie 联网验活失败：{exc}") from exc
                if work_uid and live_uid and live_uid != work_uid:
                    raise P115ExtraError(
                        f"续登母端联网验活 UID（{_mask_uid(live_uid)}）与当前账号（{_mask_uid(work_uid)}）不一致"
                    )
            auth_p = d / "cookies-115-auth.txt"
            write_cookie_atomic(auth_p, ck)
            try:
                os.chmod(auth_p, 0o600)
            except OSError:
                pass
            return self._row_to_public(row)
        finally:
            conn.close()

    def delete_account(self, account_id: int) -> bool:
        aid = int(account_id)
        vault = self._get_vault()
        conn = self._conn(readonly=False)
        try:
            row = conn.execute("SELECT cred_secret_id FROM p115_accounts WHERE id = ?", (aid,)).fetchone()
            if row is None:
                return False
            sid = str(row["cred_secret_id"] or "")
            with transaction(conn):
                conn.execute("DELETE FROM p115_accounts WHERE id = ?", (aid,))
            # vault.shred 自带独立事务，必须在 with transaction(conn) 之外调用
            if sid:
                vault.shred(conn, sid)
        finally:
            conn.close()
        d = self.cred_dir_for(aid)
        if d.exists():
            try:
                shutil.rmtree(d)
            except OSError:
                pass
        return True

    def update_status(
        self,
        account_id: int,
        *,
        status: str,
        last_error: str = "",
        profile: Optional[Mapping[str, Any]] = None,
    ) -> None:
        aid = int(account_id)
        if aid <= 0:
            return
        now = int(time.time())
        sets = ["status = ?", "last_error = ?", "updated_at = ?"]
        vals: list[Any] = [str(status), str(last_error or "")[:500], now]
        if profile:
            if profile.get("uid"):
                sets.append("uid = ?"); vals.append(str(profile["uid"]))
            if profile.get("user_name") is not None:
                sets.append("user_name = ?"); vals.append(str(profile["user_name"]))
            if profile.get("vip_label") is not None:
                sets.append("vip_label = ?"); vals.append(str(profile["vip_label"]))
            if profile.get("space_total") is not None:
                sets.append("space_total = ?"); vals.append(int(profile["space_total"] or 0))
            if profile.get("space_remain") is not None:
                sets.append("space_remain = ?"); vals.append(int(profile["space_remain"] or 0))
        vals.append(aid)
        conn = self._conn(readonly=False)
        try:
            with transaction(conn):
                conn.execute(f"UPDATE p115_accounts SET {', '.join(sets)} WHERE id = ?", vals)
        except Exception:
            pass
        finally:
            conn.close()


__all__ = ["P115ExtraError", "P115AccountRuntime", "P115ExtraAccountRegistry"]
