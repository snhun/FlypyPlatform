#!/usr/bin/env python3
"""
零依赖单元测试与端到端回归测试套件（Python 标准库 unittest）。
运行方式：python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import convert  # noqa: E402


class TestConvertUnits(unittest.TestCase):
    def test_normalize_archive_parts_blocks_zip_slip(self) -> None:
        self.assertEqual(convert.normalize_archive_parts("a/b/c.txt"), ("a", "b", "c.txt"))
        with self.assertRaises(ValueError):
            convert.normalize_archive_parts("../evil.txt")
        with self.assertRaises(ValueError):
            convert.normalize_archive_parts("/etc/passwd")
        with self.assertRaises(ValueError):
            convert.normalize_archive_parts("C:\\Windows\\system.ini")

    def test_metro_color_parser_is_scoped_to_metro_block(self) -> None:
        sample = """
patch:
  "preset_color_schemes/other_theme":
    back_color: 0x111111
    hilited_candidate_back_color: 0x222222
  "preset_color_schemes/metro":
    back_color: 0xfafafa
    #border_color: 0x999999
    hilited_candidate_back_color: 0xabcdef
  "preset_color_schemes/another_theme":
    back_color: 0x333333
"""
        colors = convert.parse_squirrel_metro_colors(sample)
        self.assertEqual(colors["back_color"], "0xfafafa")
        self.assertEqual(colors["hilited_candidate_back_color"], "0xabcdef")
        # 注释掉的 border_color 不应覆盖默认值
        self.assertEqual(colors["border_color"], convert.DEFAULT_METRO_COLORS["border_color"])

    def test_resolve_tag_name_validation(self) -> None:
        self.assertEqual(convert.resolve_tag_name("v1.0.0-rc1", "10.26.12"), "v1.0.0-rc1")
        auto_tag = convert.resolve_tag_name("", "10.26.12")
        self.assertTrue(auto_tag.startswith("v10.26.12-"))
        with self.assertRaises(ValueError):
            convert.resolve_tag_name("v1.0; rm -rf /", "10.26.12")

    def test_windows_lua_filter_patch(self) -> None:
        raw = b'if dir:sub(-1) ~= "/" then dir = dir .. "/" end\n'
        patched = convert.patch_windows_lua_filter(raw).decode("utf-8")
        self.assertIn('dir:sub(-1) ~= "\\\\"', patched)


class TestConvertEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.source_zip = REPO_ROOT / convert.DEFAULT_SOURCE_ZIP

    def test_full_build_and_reproducibility(self) -> None:
        if not self.source_zip.is_file():
            self.skipTest(f"Source ZIP not present at {self.source_zip}")

        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            rc1 = convert.main([
                "--source", str(self.source_zip),
                "--output", tmp1,
                "--platforms", "all",
                "--tag", "v10.26.12-test",
            ])
            rc2 = convert.main([
                "--source", str(self.source_zip),
                "--output", tmp2,
                "--platforms", "all",
                "--tag", "v10.26.12-test",
            ])
            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)

            # 校验两次构建的 SHA256SUMS.txt 字节级完全一致（确定性可复现构建）
            sums1 = (Path(tmp1) / "SHA256SUMS.txt").read_text(encoding="utf-8")
            sums2 = (Path(tmp2) / "SHA256SUMS.txt").read_text(encoding="utf-8")
            self.assertEqual(sums1, sums2)
            self.assertEqual(len(sums1.strip().splitlines()), 4)

            # 校验 RELEASE_NOTES.md 包含所有目标平台与 DocumentsUI 提示
            notes = (Path(tmp1) / "RELEASE_NOTES.md").read_text(encoding="utf-8")
            self.assertIn("flypy-rime-windows-weasel.zip", notes)
            self.assertIn("flypy-rime-android-trime.zip", notes)
            self.assertIn("flypy-rime-android-fcitx5.zip", notes)
            self.assertIn("flypy-rime-linux-fcitx5.zip", notes)
            self.assertIn("DocumentsUI", notes)

    def test_enable_full_code_mode(self) -> None:
        if not self.source_zip.is_file():
            self.skipTest(f"Source ZIP not present at {self.source_zip}")

        with tempfile.TemporaryDirectory() as tmp:
            rc = convert.main([
                "--source", str(self.source_zip),
                "--output", tmp,
                "--platforms", "fcitx5-rime",
                "--enable-full-code",
                "--tag", "v-fullcode-test",
            ])
            self.assertEqual(rc, 0)
            out_zip = Path(tmp) / "flypy-rime-linux-fcitx5.zip"
            with zipfile.ZipFile(out_zip, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("flypy_full.txt", names)
                self.assertNotIn("flypy_full全码字.txt", names)


if __name__ == "__main__":
    unittest.main()
