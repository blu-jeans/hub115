# -*- coding: utf-8 -*-
"""单元测试：原生音频/音乐 STRM 支持（独立音频扩展名、免最小视频体积过滤、.lrc 歌词与 Emby 音频路由）。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hub115.core.config import (
    DEFAULT_AUDIO_EXTS,
    DEFAULT_SUBTITLE_EXTS,
    DEFAULT_VIDEO_EXTS,
    AccountCfg,
    EmbyCfg,
    FilterCfg,
    HubConfig,
    LifeCfg,
    MappingCfg,
    ProxyCfg,
    SafetyCfg,
    SubtitleCfg,
    load_config,
)
from hub115.core.contracts import MasterFileRef
from hub115.proxy.emby import EmbyBridge, guess_video_mime
from hub115.sync.remote import classify_file, is_internal_temp_file
from hub115.vault import Vault


def _make_cfg(tmp: Path, *, audio_exts=None, min_video_mb: float = 100.0) -> HubConfig:
    return HubConfig(
        config_path=tmp / "config.json",
        base_url="http://127.0.0.1:8098",
        db_path=tmp / "hub.db",
        log_dir=tmp / "logs",
        account=AccountCfg(),
        filters=FilterCfg(
            video_exts=frozenset(DEFAULT_VIDEO_EXTS),
            audio_exts=frozenset(DEFAULT_AUDIO_EXTS) if audio_exts is None else frozenset(audio_exts),
            min_video_size_mb=min_video_mb,
        ),
        subtitles=SubtitleCfg(enabled=True, exts=frozenset(DEFAULT_SUBTITLE_EXTS)),
        safety=SafetyCfg(),
        emby=EmbyCfg(),
        life=LifeCfg(),
        proxy=ProxyCfg(),
        mappings=(MappingCfg(name="music", cloud="/Music", local_root=tmp / "strm"),),
    )


class AudioStrmSupportTests(unittest.TestCase):
    def test_classify_audio_exempt_from_min_video_size_and_supports_lrc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td), min_video_mb=100.0)
            # 5 MB 无损音频不受 100 MB 最小视频体积限制
            self.assertEqual(classify_file("01.Track.flac", 5 * 1024 * 1024, cfg), "video")
            self.assertEqual(classify_file("02.Song.mp3", 3 * 1024 * 1024, cfg), "video")
            # 5 MB 视频片段仍会被 100 MB 阈值过滤
            self.assertIsNone(classify_file("trailer.mkv", 5 * 1024 * 1024, cfg))
            # .lrc 歌词纳入默认字幕/附属文件同步
            self.assertEqual(classify_file("01.Track.lrc", 2048, cfg), "subtitle")
            # files_type_filter=4（仅视频）时不匹配音频
            self.assertIsNone(classify_file("01.Track.flac", 5 * 1024 * 1024, cfg, files_type_filter=4))

            # 清空 audio_exts 时可彻底停用音频 STRM
            cfg_off = _make_cfg(Path(td), audio_exts=())
            self.assertIsNone(classify_file("01.Track.flac", 5 * 1024 * 1024, cfg_off))

    def test_load_config_audio_exts_default_and_explicit_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_p = root / "config.json"
            base = {
                "base_url": "http://127.0.0.1:8098",
                "db_path": str(root / "hub.db"),
                "mappings": [{"name": "m", "cloud": "/Music", "local_root": str(root / "strm")}],
            }
            # 缺省默认启用常见音频格式
            cfg_p.write_text(json.dumps(base), encoding="utf-8")
            c1 = load_config(cfg_p)
            self.assertIn(".flac", c1.filters.audio_exts)
            self.assertIn(".mp3", c1.filters.audio_exts)
            self.assertIn(".lrc", c1.subtitles.exts)

            # 显式空数组停用音频 STRM
            base["filters"] = {"audio_exts": []}
            cfg_p.write_text(json.dumps(base), encoding="utf-8")
            c2 = load_config(cfg_p)
            self.assertEqual(c2.filters.audio_exts, frozenset())

    def test_emby_playback_info_rewrites_audio_to_audio_stream_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            bridge = EmbyBridge(cfg, Vault(tmp / "vault.key"))
            try:
                self.assertEqual(guess_video_mime("song.flac"), "audio/flac")
                self.assertEqual(guess_video_mime("song.mp3"), "audio/mpeg")
                self.assertEqual(guess_video_mime("movie.mkv"), "video/x-matroska")

                sha_a = "A" * 40
                sha_v = "B" * 40
                payload = json.dumps({
                    "PlaySessionId": "ps1",
                    "MediaSources": [
                        {"Id": "ms_a", "Path": f"http://127.0.0.1:8098/d/aoy2a4xkji8rhhhg/{sha_a}/01.Song.flac", "Container": "flac"},
                        {"Id": "ms_v", "Path": f"http://127.0.0.1:8098/d/amrj1d8w3qnadhhhq/{sha_v}/Movie.mkv", "Container": "mkv"},
                    ],
                }).encode("utf-8")

                def _fake_resolve(parsed, _sz):
                    return MasterFileRef(fid="1", pickcode=parsed.pickcode, sha1=parsed.sha1, size=1000, name=parsed.decoded_filename)

                with mock.patch.object(bridge, "_resolve_parsed_to_master", side_effect=_fake_resolve):
                    out_raw, cnt = bridge.rewrite_playback_info(
                        payload,
                        item_id="item99",
                        token="tok1",
                        path_prefix="",
                        allow_transcode=False,
                    )
                self.assertEqual(cnt, 2)
                obj = json.loads(out_raw.decode("utf-8"))
                self.assertTrue(obj["MediaSources"][0]["DirectStreamUrl"].startswith("/Audio/item99/stream.flac?"))
                self.assertTrue(obj["MediaSources"][1]["DirectStreamUrl"].startswith("/Videos/item99/stream.mkv?"))
            finally:
                bridge.close()

    def test_internal_temp_upload_files_ignored_by_classify(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td), min_video_mb=0.0)
            self.assertTrue(is_internal_temp_file("movie.hub115tmp_42.mkv"))
            self.assertTrue(is_internal_temp_file("song.hub115tmp_99.flac"))
            self.assertTrue(is_internal_temp_file("old.mkv.hub115tmp_12"))
            self.assertFalse(is_internal_temp_file("movie.2024.1080p.mkv"))
            self.assertIsNone(classify_file("movie.hub115tmp_42.mkv", 2_000_000_000, cfg))
            self.assertIsNone(classify_file("song.hub115tmp_99.flac", 30_000_000, cfg))


if __name__ == "__main__":
    unittest.main()
