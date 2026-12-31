# -*- coding: utf-8 -*-
"""SHA1+大小全站秒传探测离线单元测试。"""

from __future__ import annotations

import contextlib
import io
import unittest
from unittest import mock

from api115 import BatchError, HttpApiError, P115ApiClient
from api115.__main__ import main


class _Cookie:
    cookies_str = "UID=1_A1_1"

    def __init__(self, status: int):
        self.status = status
        self.rounds: list[dict] = []

    def rapid_upload_round(self, **kwargs):
        self.rounds.append(kwargs)
        return {"state": True, "status": self.status}


def _make_api(cookie: _Cookie) -> P115ApiClient:
    gate = mock.Mock()
    gate.call = lambda name, fn, *a, channel="open", **k: fn(*a, **k)
    with mock.patch("api115.client.load_cookie_client", return_value=cookie):
        return P115ApiClient(gate=gate, cookie_only=True, auth_cookie_path=False)


class TestProbeSha1(unittest.TestCase):
    def test_hit_and_miss_send_one_round_only(self):
        for status, exists in ((7, True), (1, False)):
            cookie = _Cookie(status)
            res = _make_api(cookie).probe_sha1("ab" * 20, 1 << 20)
            self.assertEqual(res, {"sha1": "AB" * 20, "size": 1 << 20, "exists": exists})
            self.assertEqual(len(cookie.rounds), 1)

    def test_small_file_is_never_sent(self):
        cookie = _Cookie(2)
        with self.assertRaises(ValueError):
            _make_api(cookie).probe_sha1("ab" * 20, (1 << 20) - 1)
        self.assertEqual(cookie.rounds, [])

    def test_unexpected_status_raises(self):
        with self.assertRaises(BatchError):
            _make_api(_Cookie(2)).probe_sha1("ab" * 20, 1 << 20)

    def test_cli_skips_small_and_rejects_bad_item(self):
        api = mock.Mock()
        api.probe_sha1.return_value = {"sha1": "A" * 40, "size": 1 << 20, "exists": True}
        out = io.StringIO()
        with mock.patch("api115.__main__.create_client", return_value=(api, mock.Mock())), contextlib.redirect_stdout(out):
            self.assertEqual(main(["probe", "a" * 40 + ":1048576", "b" * 40 + ":10", "--no-lock"]), 0)
        api.probe_sha1.assert_called_once_with("A" * 40, 1 << 20)
        self.assertIn("可秒传", out.getvalue())
        self.assertIn("跳过", out.getvalue())
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["probe", "xyz:1", "--no-lock"]), 2)


class _RiskThenMiss(_Cookie):
    def __init__(self, first):
        super().__init__(1)
        self.first = first

    def rapid_upload_round(self, **kwargs):
        res = super().rapid_upload_round(**kwargs)
        if len(self.rounds) > 1:
            return res
        if isinstance(self.first, Exception):
            raise self.first
        return self.first


def _risk_responses():
    return (
        HttpApiError("HTTP 429 (POST initupload)", status_code=429, non_json=True),
        HttpApiError("HTTP 405 (POST initupload)", status_code=405, non_json=True),
        {"state": False, "status": 0, "statusmsg": "操作过于频繁"},
    )


class TestProbeRiskControl(unittest.TestCase):
    def test_cli_stops_on_first_risk_without_retry(self):
        for first in _risk_responses():
            with self.subTest(first=str(first)):
                cookie = _RiskThenMiss(first)
                api = _make_api(cookie)
                out, err = io.StringIO(), io.StringIO()
                with mock.patch("api115.__main__.create_client", return_value=(api, mock.Mock())), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = main(["probe", "a" * 40 + ":1048576", "b" * 40 + ":1048576", "--no-lock"])
                self.assertEqual((code, len(cookie.rounds), out.getvalue()), (2, 1, ""))
                self.assertIn("风控", err.getvalue())
                api.gate.pause.hit.assert_called_once()

    def test_rapid_upload_still_retries_after_risk(self):
        for first in _risk_responses():
            with self.subTest(first=str(first)):
                cookie = _RiskThenMiss(first)
                res = _make_api(cookie).rapid_upload(filename="f", sha1="a" * 40, filesize=1 << 20)
                self.assertEqual((res["status"], len(cookie.rounds)), (1, 2))


if __name__ == "__main__":
    unittest.main()
