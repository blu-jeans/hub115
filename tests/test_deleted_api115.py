# -*- coding: utf-8 -*-
"""115 已彻底删除记录（aid=120）查询、桌面端取链与秒传找回离线单元测试。"""

from __future__ import annotations

import contextlib
import io
import json
import unittest
import urllib.parse
from unittest import mock

from api115 import BatchError, NativeCookieClient, P115ApiClient, P115URL
from api115.__main__ import main
from api115.cipher import aes_cbc_decrypt


def _make_api() -> P115ApiClient:
    gate = mock.Mock()
    gate.call = lambda name, fn, *a, channel="open", **k: fn(*a, **k)
    with mock.patch("api115.client.load_cookie_client", return_value=mock.Mock(cookies_str="UID=1_A1_1")):
        return P115ApiClient(gate=gate, cookie_only=True, auth_cookie_path=False)


class _Cookie:
    def __init__(self, resp=None, url=None, rapid=None):
        self.resp = resp
        self.url = url
        self.rapid = list(rapid or [])
        self.queries: list[dict] = []
        self.rounds: list[dict] = []

    def fs_files(self, payload):
        self.queries.append(dict(payload))
        return self.resp

    def download_url_desktop(self, pickcode):
        return self.url

    def rapid_upload_round(self, **kwargs):
        self.rounds.append(kwargs)
        return self.rapid.pop(0)


def _url() -> P115URL:
    return P115URL("https://cdn.example/f", pickcode="abc", name="a.mkv", size=2 << 20, sha1="A" * 40, headers={"user-agent": "UA"})


class TestDeletedList(unittest.TestCase):
    def test_queries_aid120_and_normalizes(self):
        api = _make_api()
        api.cookie_client = _Cookie({
            "state": True, "aid": "120", "cid": 0, "count": 9,
            "data": [{"fid": "1", "cid": "7", "n": "a.mkv", "s": 5, "sha": "ab" * 20, "pc": "abc"}],
        })
        res = api.deleted_list(5, 9999, suffix=".mkv")
        self.assertEqual(res["total"], 9)
        self.assertEqual(res["items"], [{"id": "1", "name": "a.mkv", "size": 5, "sha1": "AB" * 20, "pickcode": "abc", "cid": "7"}])
        query = api.cookie_client.queries[0]
        self.assertEqual((query["aid"], query["cid"], query["offset"], query["limit"], query["suffix"]), (120, "0", 5, 1150, "mkv"))

    def test_listing_does_not_record_open_time(self):
        api = _make_api()
        api.cookie_client = NativeCookieClient("UID=1_A1_1; CID=x; SEID=y")
        resp = {"state": True, "aid": "120", "cid": "42", "count": 0, "data": []}
        with mock.patch.object(api.cookie_client, "_request", return_value=resp) as req:
            api.deleted_list(cid="42")
        params = req.call_args.kwargs["params"]
        self.assertEqual((params["aid"], params["cid"], params["record_open_time"]), (120, "42", 0))

    def test_rejects_response_for_other_area_or_dir(self):
        api = _make_api()
        for aid, cid in (("1", "42"), ("120", "0")):
            api.cookie_client = _Cookie({"state": True, "aid": aid, "cid": cid, "count": 1, "data": [{"fid": "1"}]})
            with self.assertRaises(BatchError):
                api.deleted_list(cid="42")


class TestRestoreDeleted(unittest.TestCase):
    def test_second_round_reads_range_from_link(self):
        api = _make_api()
        api.cookie_client = _Cookie(url=_url(), rapid=[
            {"state": True, "status": 7, "sign_key": "k", "sign_check": "3-9"},
            {"state": True, "status": 2, "reuse": True, "file_id": "99", "pickcode": "new"},
        ])
        with mock.patch("api115.client.download_range_bytes", return_value=b"0123456") as rng:
            res = api.restore_deleted("abc", pid="5")
        rng.assert_called_once_with("https://cdn.example/f", "3-9", headers={"user-agent": "UA"})
        self.assertEqual(res, {"file_id": "99", "pickcode": "new", "name": "a.mkv", "size": 2 << 20, "sha1": "A" * 40})
        first = api.cookie_client.rounds[0]
        self.assertEqual((first["sha1"], first["filesize"], first["pid"], first["filename"]), ("A" * 40, 2 << 20, "5", "a.mkv"))

    def test_miss_raises(self):
        api = _make_api()
        api.cookie_client = _Cookie(url=_url(), rapid=[{"state": True, "status": 1}])
        with self.assertRaises(BatchError):
            api.restore_deleted("abc", pid="5")
        self.assertEqual(len(api.cookie_client.rounds), 1)

    def test_cli_rejects_empty_destination(self):
        for dest in ("", "  "):
            err = io.StringIO()
            with mock.patch("api115.__main__.create_client") as factory, contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    main(["deleted", "restore", "abc", "--to", dest, "--no-lock"])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("--to", err.getvalue())
            factory.assert_not_called()


class TestDesktopDownloadUrl(unittest.TestCase):
    def test_encrypted_request_and_parse(self):
        client = NativeCookieClient("UID=1_A1_1; CID=x; SEID=y")
        plain = json.dumps({"55": {"file_name": "a.mkv", "file_size": 3, "sha1": "ab" * 20, "pick_code": "abc", "url": {"url": "https://cdn.example/f"}}})
        sent: dict = {}

        def fake_http(url, **kwargs):
            sent.update(kwargs, url=url)
            return 200, json.dumps({"state": True, "data": "ENC"}).encode(), {}

        with mock.patch("api115.transport._http_bytes", fake_http), mock.patch(
            "api115.transport.rsa_decrypt", return_value=plain.encode()
        ):
            url = client.download_url_desktop("abc")
        self.assertEqual((str(url), url.name, url.size, url.sha1, url.id), ("https://cdn.example/f", "a.mkv", 3, "AB" * 20, 55))
        self.assertIn("/os_windows/ufile/downurl", sent["url"])
        self.assertTrue(sent["params"]["k_ec"])
        form = aes_cbc_decrypt(sent["data"], unpad=False).rstrip(bytes(range(17)))
        self.assertEqual(list(urllib.parse.parse_qs(form.decode("ascii"))), ["data"])


if __name__ == "__main__":
    unittest.main()
