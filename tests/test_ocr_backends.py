import _stubs  # noqa: F401

_stubs.install()

import unittest
from unittest.mock import patch

from kestrel.geometry import DEFAULT_GEOMETRY
from kestrel import ocr
from kestrel.ocr import paddle, tesseract, vision
from kestrel.ocr.base import OCRUnavailable, map_languages, PADDLE_LANGS, TESSERACT_LANGS

HEADER = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
TSV = "\n".join([
    HEADER,
    "1\t1\t0\t0\t0\t0\t0\t0\t1170\t2532\t-1\t",
    "4\t1\t1\t1\t1\t0\t100\t200\t400\t60\t-1\t",
    "5\t1\t1\t1\t1\t1\t100\t200\t150\t60\t90.0\tHello",
    "5\t1\t1\t1\t1\t2\t300\t210\t200\t50\t70.0\tworld",
    "5\t1\t1\t1\t2\t1\t117\t600\t234\t40\t96.5\tSettings",
    "5\t1\t1\t1\t3\t1\t10\t10\t10\t10\t-1\tnoise",
    "5\t1\t1\t1\t4\t1\t10\t10\t10\t10\t80\t   ",
    "garbage line",
])


class Selection(unittest.TestCase):
    def test_env_forces_backend(self):
        for name, module in (("vision", vision), ("paddle", paddle), ("tesseract", tesseract)):
            self.assertIs(ocr.select({"KESTREL_OCR": name}, platform="linux"), module)

    def test_unknown_env_value_is_an_error(self):
        with self.assertRaises(OCRUnavailable):
            ocr.select({"KESTREL_OCR": "bogus"})

    def test_darwin_auto_is_vision(self):
        self.assertIs(ocr.select({}, platform="darwin"), vision)

    def test_auto_prefers_paddle_then_tesseract(self):
        with patch.object(paddle, "available", return_value=True), patch.object(tesseract, "available", return_value=True):
            self.assertIs(ocr.select({}, platform="linux"), paddle)
        with patch.object(paddle, "available", return_value=False), patch.object(tesseract, "available", return_value=True):
            self.assertIs(ocr.select({}, platform="win32"), tesseract)

    def test_auto_with_nothing_installed(self):
        with patch.object(paddle, "available", return_value=False), patch.object(tesseract, "available", return_value=False):
            with self.assertRaises(OCRUnavailable):
                ocr.select({}, platform="linux")
            with patch.dict("os.environ", {"KESTREL_OCR": ""}):
                self.assertEqual(ocr.describe()["selected"], None)

    def test_vision_unavailable_off_macos(self):
        with patch("kestrel.ocr.vision.sys.platform", "linux"):
            self.assertFalse(vision.available())


class Tsv(unittest.TestCase):
    def test_lines_are_grouped_and_scaled_to_points(self):
        lines = tesseract.parse_tsv(TSV, (1170, 2532), DEFAULT_GEOMETRY)
        self.assertEqual([l.text for l in lines], ["Hello world", "Settings"])
        w, h = DEFAULT_GEOMETRY.size
        sx, sy = w / 1170, h / 2532
        x0, y0, x1, y1 = lines[0].box
        self.assertAlmostEqual(x0, 100 * sx)
        self.assertAlmostEqual(y0, 200 * sy)
        self.assertAlmostEqual(x1, 500 * sx)
        self.assertAlmostEqual(y1, 260 * sy)
        self.assertAlmostEqual(lines[0].confidence, 0.8)
        self.assertAlmostEqual(lines[1].confidence, 0.965)

    def test_empty_and_header_only(self):
        self.assertEqual(tesseract.parse_tsv("", (10, 10), DEFAULT_GEOMETRY), ())
        self.assertEqual(tesseract.parse_tsv(HEADER, (10, 10), DEFAULT_GEOMETRY), ())

    def test_recognize_requires_binary(self):
        with patch("kestrel.ocr.tesseract.shutil.which", return_value=None):
            with self.assertRaises(OCRUnavailable):
                tesseract.recognize(b"x", DEFAULT_GEOMETRY, None)


class Languages(unittest.TestCase):
    def test_cjk_mapping(self):
        langs = ["zh-Hans", "zh-Hant", "en-US"]
        self.assertEqual(map_languages(langs, TESSERACT_LANGS, "eng"), ["chi_sim", "chi_tra", "eng"])
        self.assertEqual(map_languages(langs, PADDLE_LANGS, "en"), ["ch", "chinese_cht", "en"])
        self.assertEqual(map_languages(None, TESSERACT_LANGS, "eng"), ["eng"])

    def test_screen_passes_cjk_languages_to_backend(self):
        from kestrel import screen

        saved = screen._languages
        try:
            screen.use_cjk()
            with patch("kestrel.ocr.recognize", return_value=()) as rec:
                screen.recognize(b"jpeg")
            self.assertEqual(rec.call_args.args[2], ["zh-Hans", "zh-Hant", "en-US"])
        finally:
            screen._languages = saved

    def test_tesseract_command_uses_mapped_languages(self):
        with patch("kestrel.ocr.tesseract.shutil.which", return_value="/usr/bin/tesseract"), \
             patch("kestrel.ocr.tesseract._image_size", return_value=(1170, 2532)), \
             patch("kestrel.ocr.tesseract.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = TSV.encode()
            lines = tesseract.recognize(b"jpeg", DEFAULT_GEOMETRY, ["zh-Hans", "en-US"])
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("-l") + 1], "chi_sim+eng")
        self.assertEqual(len(lines), 2)


class PaddleParse(unittest.TestCase):
    def test_result_is_scaled(self):
        result = [[[[[10, 20], [110, 20], [110, 60], [10, 60]], ("你好", 0.93)],
                   [[[0, 0], [1, 0], [1, 1], [0, 1]], ("  ", 0.9)]]]
        lines = paddle.parse_result(result, (DEFAULT_GEOMETRY.width * 3, DEFAULT_GEOMETRY.height * 3), DEFAULT_GEOMETRY)
        self.assertEqual([l.text for l in lines], ["你好"])
        self.assertAlmostEqual(lines[0].box[0], 10 / 3)
        self.assertAlmostEqual(lines[0].confidence, 0.93)


if __name__ == "__main__":
    unittest.main()
