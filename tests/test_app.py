import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import app  # noqa: E402


class TestNormalize(unittest.TestCase):
    def test_cctv_variants_merge(self):
        self.assertEqual(app.normalize_name("CCTV1"), "CCTV-1 综合")
        self.assertEqual(app.normalize_name("CCTV-1综合高清"), "CCTV-1 综合")
        self.assertEqual(app.normalize_name("央视5+"), "CCTV-5+ 体育赛事")
        self.assertEqual(app.normalize_name("CCTV-13新闻 (720p)"), "CCTV-13 新闻")

    def test_classify(self):
        self.assertEqual(app.classify("CCTV-1 综合"), "央视")
        self.assertEqual(app.classify("湖南卫视"), "卫视")
        self.assertEqual(app.classify("凤凰中文"), "港澳台")


class TestParse(unittest.TestCase):
    def test_parse_m3u(self):
        text = """#EXTM3U
#EXTINF:-1 tvg-logo="http://x/logo.png" group-title="央视",CCTV-1
#EXTVLCOPT:http-user-agent=MyUA/1.0
http://example.com/cctv1.m3u8
#EXTINF:-1 group-title="卫视",湖南卫视HD
https://example.com/hunan.m3u8
"""
        channels = app.parse_m3u(text, "test")
        self.assertEqual(len(channels), 2)
        self.assertEqual(channels[0]["name"], "CCTV-1 综合")
        self.assertEqual(channels[0]["ua"], "MyUA/1.0")
        self.assertEqual(channels[1]["name"], "湖南卫视")


class TestRewrite(unittest.TestCase):
    def test_rewrite_playlist(self):
        text = "#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\"key.bin\"\nseg1.ts\nhttp://cdn.example.com/seg2.ts\n"
        out = app.rewrite_playlist(text, "http://example.com/live/index.m3u8")
        self.assertIn("/proxy?u=", out)
        self.assertNotIn("seg1.ts\n", out)
        # 解码回原始地址校验
        import re
        encoded = re.findall(r"/proxy\?u=([\w-]+)", out)
        decoded = [app.b64d(e) for e in encoded]
        self.assertIn("http://example.com/live/seg1.ts", decoded)
        self.assertIn("http://cdn.example.com/seg2.ts", decoded)


class TestMerge(unittest.TestCase):
    def test_dedupe_and_cap(self):
        chans = [{"name": "CCTV-1 综合", "group_title": "央视", "logo": "",
                  "url": f"http://example.com/{i}.m3u8", "ua": "", "referer": "",
                  "source": "t"} for i in range(10)]
        chans.append(dict(chans[0]))  # 重复 URL
        merged = app.merge_candidates(chans)
        self.assertEqual(len(merged), 1)
        self.assertEqual(len(merged[0]["candidates"]), app.MAX_CANDIDATES)


class TestCodecProbe(unittest.TestCase):
    def test_garbage(self):
        self.assertEqual(app.probe_ts_codecs(b"not ts"), (set(), 0))

    def test_browser_friendly(self):
        self.assertTrue(app.browser_friendly(
            {"codecs": ["h264", "aac"], "programs": 1}))
        self.assertFalse(app.browser_friendly(
            {"codecs": ["h265", "aac"], "programs": 1}))
        self.assertFalse(app.browser_friendly(
            {"codecs": ["h264", "aac"], "programs": 3}))


if __name__ == "__main__":
    unittest.main()
