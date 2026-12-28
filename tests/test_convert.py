#!/usr/bin/env python3
"""
FlypyPlatform 零依赖测试套件（只用 Python 标准库 unittest）。

运行方式（在仓库根目录）：
    python3 -m unittest discover -s tests -v

第一性原理：转换器的唯一职责是「字节不变 + 补丁正确」。
所以这里检查的也是这三件事：
  1. 源包能被正确读出（尤其 ZIP 中文文件名的两种编码路径）；
  2. 每个平台的补丁文件内容正确、且没有 macOS 残留；
  3. 相同输入 → 相同输出（确定性），改坏输入 → 早报错。
"""

from __future__ import annotations

import contextlib
import io
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import convert  # noqa: E402

SOURCE_ZIP = REPO_ROOT / convert.DEFAULT_SOURCE_ZIP


def run_main(args: list[str]) -> tuple[int, str, str]:
    """跑 convert.main 并把 stdout/stderr 收集成字符串（测试输出别刷屏）。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = convert.main(args)
    return rc, out.getvalue(), err.getvalue()


class TestConvertUnits(unittest.TestCase):
    def test_normalize_archive_parts_blocks_zip_slip(self) -> None:
        self.assertEqual(convert.normalize_archive_parts("a/b/c.txt"), ("a", "b", "c.txt"))
        with self.assertRaises(ValueError):
            convert.normalize_archive_parts("../evil.txt")
        with self.assertRaises(ValueError):
            convert.normalize_archive_parts("/etc/passwd")
        with self.assertRaises(ValueError):
            convert.normalize_archive_parts("C:\\Windows\\system.ini")

    def test_decode_zip_filename_utf8_flag(self) -> None:
        info = zipfile.ZipInfo("小鹤音形.txt")
        info.flag_bits = 0x800
        self.assertEqual(convert.decode_zip_filename(info), "小鹤音形.txt")

    def test_decode_zip_filename_recovers_cp437_mojibake(self) -> None:
        # 经典情况：0x800 未置位，zipfile 按 cp437 把 UTF-8 字节解成乱码
        mojibake = "小鹤音形.txt".encode("utf-8").decode("cp437")
        info = zipfile.ZipInfo(mojibake)
        self.assertEqual(convert.decode_zip_filename(info), "小鹤音形.txt")

    def test_decode_zip_filename_respects_unicode_path_extra_field(self) -> None:
        # 回归：Python 3.14 的 zipfile 会用 0x7075 额外字段把 filename 改成中文
        # （orig_filename 仍是 cp437 乱码）；旧实现无条件 encode('cp437') 会抛 UnicodeEncodeError。
        # 3.11/3.12/3.13 的 zipfile 没有 0x7075 支持，所以这里手工构造该形态，不依赖解释器版本。
        info = zipfile.ZipInfo("小鹤音形.txt")
        info.flag_bits = 0
        info.orig_filename = "mojibake"
        self.assertEqual(convert.decode_zip_filename(info), "小鹤音形.txt")

    @unittest.skipUnless(SOURCE_ZIP.is_file(), "source ZIP not present")
    def test_decode_zip_filename_on_real_zip(self) -> None:
        # 真实源包在所有支持的 Python 版本上都必须能解出中文名（3.11 走 cp437→utf-8 兜底，
        # 3.14 走 0x7075 修复后的 filename）。
        with zipfile.ZipFile(SOURCE_ZIP) as zf:
            names = [convert.decode_zip_filename(i) for i in zf.infolist()]
        self.assertIn("小鹤音形Rime平台鼠须管for macOS/rime/flypy.schema.yaml", names)

    def test_ignored_entries(self) -> None:
        self.assertTrue(convert._is_ignored_entry(("__MACOSX", "a", "b")))
        self.assertTrue(convert._is_ignored_entry(("rime", ".DS_Store")))
        self.assertTrue(convert._is_ignored_entry(("rime", "._flypy.schema.yaml")))
        self.assertFalse(convert._is_ignored_entry(("rime", "flypy.schema.yaml")))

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

    def test_metro_color_parser_empty_returns_defaults(self) -> None:
        self.assertEqual(convert.parse_squirrel_metro_colors(""), convert.DEFAULT_METRO_COLORS)

    def test_resolve_tag_name_validation(self) -> None:
        self.assertEqual(convert.resolve_tag_name("v1.0.0-rc1", "10.26.12"), "v1.0.0-rc1")
        auto_tag = convert.resolve_tag_name("", "10.26.12")
        self.assertTrue(auto_tag.startswith("v10.26.12-"))
        for bad in ("v1.0; rm -rf /", "v1..2", ".hidden", "v1.", "v1.lock"):
            with self.assertRaises(ValueError, msg=bad):
                convert.resolve_tag_name(bad, "10.26.12")

    def test_windows_lua_filter_patch(self) -> None:
        raw = b'if dir:sub(-1) ~= "/" then dir = dir .. "/" end\n'
        patched = convert.patch_windows_lua_filter(raw).decode("utf-8")
        self.assertIn('dir:sub(-1) ~= "\\\\"', patched)
        with self.assertRaises(ValueError):
            convert.patch_windows_lua_filter(b"no such snippet")

    def test_parse_platforms(self) -> None:
        self.assertEqual([s.key for s in convert.parse_platforms("all")], list(convert.ALL_PLATFORMS))
        self.assertEqual([s.key for s in convert.parse_platforms(" Weasel , trime ")],
                         ["weasel", "trime"])
        self.assertEqual([s.key for s in convert.parse_platforms("weasel,weasel")], ["weasel"])
        with self.assertRaises(ValueError):
            convert.parse_platforms("nope")
        with self.assertRaises(ValueError):
            convert.parse_platforms("  ")

    def test_compress_level_is_honoured(self) -> None:
        # 回归：writestr(ZipInfo) 的压缩级别取自 zinfo.compress_level；
        # 之前只传 ZipFile(compresslevel=...) 时 --compress-level 完全无效。
        data = {"a.txt": (b"flypy " * 50000)}
        with tempfile.TemporaryDirectory() as tmp:
            p1, p9 = Path(tmp) / "1.zip", Path(tmp) / "9.zip"
            convert.write_deterministic_zip(data, p1, compresslevel=1)
            convert.write_deterministic_zip(data, p9, compresslevel=9)
            self.assertGreater(p1.stat().st_size, p9.stat().st_size)

    def test_decode_zip_filename_with_backslash_separator_mojibake(self) -> None:
        # Windows 上 zipfile._sanitize_filename 会把 \ 换成 /，使 filename != orig_filename，
        # 但内容仍是 cp437 乱码，不能被误判为 0x7075 已修复而跳过恢复。
        raw = "rime\\小鹤.txt".encode("utf-8").decode("cp437")
        info = zipfile.ZipInfo(raw.replace("\\", "/"))
        decoded = convert.decode_zip_filename(info)
        self.assertIn("小鹤.txt", decoded)

    def test_default_custom_yaml_enables_flypy_for_overlay_installs(self) -> None:
        # 回归（曾导致覆盖安装后完全无法输入）：Rime 部署时若共享目录 default.yaml
        # 的 config_version 高于用户目录里的版本，会用共享 default.yaml 替换后再打补丁。
        # 因此 default.custom.yaml 必须包含 schema_list 补丁来启用 flypy。
        for spec in convert.PLATFORM_SPECS.values():
            text = convert.render_default_custom_yaml(spec)
            self.assertIn("schema_list:", text)
            self.assertIn("- schema: flypy", text)
            self.assertIn("menu/page_size: 5", text)
            self.assertIn(f"distribution_code_name: {spec.distribution_code_name}", text)
            if not spec.is_mobile:
                self.assertIn("key_binder/bindings:", text)
                self.assertIn("ascii_composer/switch_key/Shift_L: commit_code", text)
            else:
                self.assertNotIn("key_binder/bindings:", text)
        self.assertEqual(convert.PLATFORM_SPECS["fcitx5-rime"].distribution_code_name, "fcitx-rime")
        self.assertEqual(convert.PLATFORM_SPECS["fcitx5-android"].distribution_code_name, "fcitx-rime")

    def test_metro_color_parser_nested_yaml_and_inline_comments(self) -> None:
        sample = """
# top comment
patch:
  preset_color_schemes:
    other:
      back_color: 0x111111
    metro:
      back_color: 0x123456  # inline comment
      border_color: 0x12345
      text_color: 0xabcdef # trailing
  style/color_scheme: metro
"""
        colors = convert.parse_squirrel_metro_colors(sample)
        self.assertEqual(colors["back_color"], "0x123456")
        self.assertEqual(colors["text_color"], "0xabcdef")
        # 非 6/8 位十六进制数不识别，回退默认色值
        self.assertEqual(colors["border_color"], convert.DEFAULT_METRO_COLORS["border_color"])

    def test_clean_user_dict_txt_preserves_ideographic_space(self) -> None:
        clean = b"# comment\nword\tcode\n"
        self.assertIs(convert.clean_user_dict_txt("flypy_sys.txt", clean), clean)

        raw = "# c\n\u3000\t;b\n\tofbd\t69\n\tbadcode\n".encode("utf-8")
        cleaned_sys = convert.clean_user_dict_txt("flypy_sys.txt", raw).decode("utf-8")
        self.assertIn("\u3000\t;b\n", cleaned_sys)
        self.assertIn("＇\tofbd\t69\n", cleaned_sys)
        self.assertNotIn("\n\tofbd", cleaned_sys)

        raw_other = b"\nempty\tcode\n\tothercode\n"
        cleaned_other = convert.clean_user_dict_txt("flypy_user.txt", raw_other).decode("utf-8")
        self.assertEqual(cleaned_other, "\nempty\tcode\n")

    def test_patch_calculator_lua(self) -> None:
        raw = (
            "-- comment\r\n"
            '  local result = load("return "..expe)()\r\n'
            "  if result == nil then return end\r\n"
        ).encode("utf-8")
        patched = convert.patch_calculator_lua(raw)
        self.assertNotIn(b"\r\n", patched)
        text = patched.decode("utf-8")
        self.assertIn('local chunk = load("return " .. expe)', text)
        self.assertIn("if not chunk then return end", text)
        self.assertIn("pcall(chunk)", text)
        # 幂等
        self.assertEqual(convert.patch_calculator_lua(patched), patched)
        with self.assertRaises(ValueError):
            convert.patch_calculator_lua(b"unrelated")

    def test_load_source_bundle_rejects_unsafe_zip_entries(self) -> None:
        def write_base(zf: zipfile.ZipFile) -> None:
            zf.writestr("rime/flypy.schema.yaml", "schema:\n  version: '1'\n")

        # 1) 重复条目
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "dup.zip"
            with zipfile.ZipFile(p, "w") as zf:
                write_base(zf)
                with self.assertWarns(UserWarning):
                    zf.writestr("rime/flypy.schema.yaml", "dup")
            with self.assertRaises(ValueError):
                convert.load_source_bundle(p)

        # 2) 符号链接条目
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "link.zip"
            with zipfile.ZipFile(p, "w") as zf:
                write_base(zf)
                zi = zipfile.ZipInfo("rime/link.txt")
                zi.create_system = 3
                zi.external_attr = 0o120777 << 16
                zf.writestr(zi, b"flypy.schema.yaml")
            with self.assertRaises(ValueError):
                convert.load_source_bundle(p)

        # 3) 加密标志位（bit 0）在真正 zf.read 解密前就拦截
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "enc.zip"
            with zipfile.ZipFile(p, "w") as zf:
                write_base(zf)
            data = bytearray(p.read_bytes())
            for sig, off in ((b"PK\x01\x02", 8), (b"PK\x03\x04", 6)):
                pos = data.find(sig)
                self.assertGreaterEqual(pos, 0)
                struct.pack_into("<H", data, pos + off, struct.unpack_from("<H", data, pos + off)[0] | 1)
            p.write_bytes(data)
            with self.assertRaises(ValueError):
                convert.load_source_bundle(p)


@unittest.skipUnless(SOURCE_ZIP.is_file(), "source ZIP not present")
class TestSourceBundle(unittest.TestCase):
    def test_load_source_bundle(self) -> None:
        bundle = convert.load_source_bundle(SOURCE_ZIP)
        self.assertEqual(bundle.schema_version, "10.26.12")
        self.assertEqual(len(bundle.core_files), 17)
        for required in convert.REQUIRED_CORE_FILES:
            self.assertIn(required, bundle.core_files)
        # macOS 专属配置绝不能进核心层
        self.assertNotIn("squirrel.yaml", bundle.core_files)
        self.assertNotIn("squirrel.custom.yaml", bundle.core_files)
        self.assertIn("preset_color_schemes/metro", bundle.squirrel_custom_text)

    def test_core_files_are_immutable(self) -> None:
        bundle = convert.load_source_bundle(SOURCE_ZIP)
        with self.assertRaises(TypeError):
            bundle.core_files["x"] = b"y"  # type: ignore[index]

    def test_metro_colors_from_real_squirrel(self) -> None:
        bundle = convert.load_source_bundle(SOURCE_ZIP)
        colors = convert.parse_squirrel_metro_colors(bundle.squirrel_custom_text)
        self.assertEqual(colors["back_color"], "0xffffff")
        self.assertEqual(colors["hilited_candidate_back_color"], "0xe89f00")
        # 源文件里 border_color 被注释 → 必须回退到默认值，而不是 0x0
        self.assertEqual(colors["border_color"], "0xe89f00")


@unittest.skipUnless(SOURCE_ZIP.is_file(), "source ZIP not present")
class TestConvertEndToEnd(unittest.TestCase):
    def test_full_build_and_reproducibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            rc1, _, _ = run_main([
                "--source", str(SOURCE_ZIP), "--output", tmp1,
                "--platforms", "all", "--tag", "v10.26.12-test",
            ])
            rc2, _, _ = run_main([
                "--source", str(SOURCE_ZIP), "--output", tmp2,
                "--platforms", "all", "--tag", "v10.26.12-test",
            ])
            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)

            names1 = sorted(p.name for p in Path(tmp1).iterdir())
            names2 = sorted(p.name for p in Path(tmp2).iterdir())
            self.assertEqual(names1, names2)
            self.assertIn("SHA256SUMS.txt", names1)
            self.assertIn("RELEASE_NOTES.md", names1)
            self.assertIn("build-manifest.json", names1)

            # 不只是 checksum 文件相等：每个产物都要字节级一致（确定性可复现）
            for name in names1:
                self.assertEqual((Path(tmp1) / name).read_bytes(),
                                 (Path(tmp2) / name).read_bytes(), name)

            sums = (Path(tmp1) / "SHA256SUMS.txt").read_text(encoding="utf-8")
            self.assertEqual(len(sums.strip().splitlines()), 4)

            notes = (Path(tmp1) / "RELEASE_NOTES.md").read_text(encoding="utf-8")
            for needle in ("flypy-rime-windows-weasel.zip", "flypy-rime-android-trime.zip",
                           "flypy-rime-android-fcitx5.zip", "flypy-rime-linux-fcitx5.zip",
                           "DocumentsUI"):
                self.assertIn(needle, notes)

            manifest = (Path(tmp1) / "build-manifest.json").read_text(encoding="utf-8")
            self.assertIn('"schema_version": "10.26.12"', manifest)
            self.assertIn('"checksums"', manifest)

    def test_output_zip_structure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rc, _, _ = run_main([
                "--source", str(SOURCE_ZIP), "--output", tmp,
                "--platforms", "all", "--tag", "v-struct-test",
            ])
            self.assertEqual(rc, 0)
            for name in ("flypy-rime-windows-weasel.zip", "flypy-rime-android-trime.zip",
                         "flypy-rime-android-fcitx5.zip", "flypy-rime-linux-fcitx5.zip"):
                with zipfile.ZipFile(Path(tmp) / name) as zf:
                    names = zf.namelist()
                    self.assertEqual(names, sorted(names))
                    self.assertIsNone(zf.testzip())
                    self.assertNotIn("squirrel.yaml", names)
                    self.assertNotIn("squirrel.custom.yaml", names)
                    self.assertIn("default.custom.yaml", names)
                    for info in zf.infolist():
                        self.assertEqual(info.date_time, convert.DETERMINISTIC_ZIP_TIME)
                        self.assertEqual(info.external_attr >> 16, 0o100644)

            with zipfile.ZipFile(Path(tmp) / "flypy-rime-windows-weasel.zip") as zf:
                self.assertIn("weasel.custom.yaml", zf.namelist())
                self.assertIn(b"0xe89f00", zf.read("weasel.custom.yaml"))
                self.assertIn(b"preset_color_schemes/metro", zf.read("weasel.custom.yaml"))
                self.assertIn(b'dir:sub(-1) ~= "\\\\"', zf.read("lua/OJC/add_word_filter.lua"))

            with zipfile.ZipFile(Path(tmp) / "flypy-rime-linux-fcitx5.zip") as zf:
                self.assertNotIn("weasel.custom.yaml", zf.namelist())

    def test_core_assets_preserved_byte_for_byte(self) -> None:
        # 转换的底线不变量：除了明确要改的补丁文件，核心资产必须逐字节 == 源包
        bundle = convert.load_source_bundle(SOURCE_ZIP)
        with tempfile.TemporaryDirectory() as tmp:
            rc, _, _ = run_main([
                "--source", str(SOURCE_ZIP), "--output", tmp,
                "--platforms", "all", "--tag", "v-payload-test",
            ])
            self.assertEqual(rc, 0)
            for spec in convert.PLATFORM_SPECS.values():
                with zipfile.ZipFile(Path(tmp) / spec.output_filename) as zf:
                    intentional_changes = {
                        "default.custom.yaml",
                        "flypy_sys.txt",
                        "lua/calculator_translator.lua",
                    }
                    for rel, data in bundle.core_files.items():
                        if rel in intentional_changes:
                            continue  # 补丁覆盖、坏行修复、计算器防崩（预期之内）
                        if spec.key == "weasel" and rel == "lua/OJC/add_word_filter.lua":
                            continue  # 只有 Windows 包会打 Lua 路径补丁
                        self.assertEqual(zf.read(rel), data, f"{spec.output_filename}:{rel}")

                    # 有意修改的文件必须确实包含对应修复
                    sys_txt = zf.read("flypy_sys.txt").decode("utf-8")
                    self.assertIn("＇\tofbd\t69\n", sys_txt)
                    self.assertIn("\u3000\t;b\n", sys_txt)
                    self.assertNotIn("\n\tofbd", sys_txt)

                    calc = zf.read("lua/calculator_translator.lua").decode("utf-8")
                    self.assertIn("pcall(chunk)", calc)
                    self.assertNotIn("\r", calc)

                    # default.custom.yaml 必须通过 schema_list 补丁启用 flypy（覆盖安装时系统 default.yaml 会替换包内版本）
                    self.assertIn(b"- schema: flypy", zf.read("default.custom.yaml"))
                    self.assertIn(b"- schema: flypy", zf.read("default.yaml"))
                    self.assertIn("flypy_full.txt", zf.namelist())

    def test_verify_catches_nested_macos_leak(self) -> None:
        bundle = convert.load_source_bundle(SOURCE_ZIP)
        spec = convert.PLATFORM_SPECS["fcitx5-rime"]
        files = convert.build_platform_files(
            bundle, spec, convert.parse_squirrel_metro_colors(bundle.squirrel_custom_text)
        )
        files["nested/squirrel.yaml"] = b"leak"
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "leak.zip"
            convert.write_deterministic_zip(files, out)
            with self.assertRaises(RuntimeError):
                convert.verify_output_zip(out, spec)

    def test_enable_full_code_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rc, _, _ = run_main([
                "--source", str(SOURCE_ZIP), "--output", tmp,
                "--platforms", "fcitx5-rime", "--enable-full-code",
                "--tag", "v-fullcode-test",
            ])
            self.assertEqual(rc, 0)
            out_zip = Path(tmp) / "flypy-rime-linux-fcitx5.zip"
            with zipfile.ZipFile(out_zip, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("flypy_full.txt", names)
                self.assertNotIn("flypy_full全码字.txt", names)

    def test_subset_platforms_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rc, _, _ = run_main([
                "--source", str(SOURCE_ZIP), "--output", tmp,
                "--platforms", "weasel", "--tag", "v-subset",
            ])
            self.assertEqual(rc, 0)
            zips = sorted(p.name for p in Path(tmp).glob("*.zip"))
            self.assertEqual(zips, ["flypy-rime-windows-weasel.zip"])

    def test_verify_output_zip_rejects_broken_package(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "broken.zip"
            convert.write_deterministic_zip({}, out)
            with self.assertRaises(RuntimeError):
                convert.verify_output_zip(out, convert.PLATFORM_SPECS["weasel"])

    def test_list_platforms(self) -> None:
        rc, out, _ = run_main(["--list-platforms"])
        self.assertEqual(rc, 0)
        for key in convert.ALL_PLATFORMS:
            self.assertIn(key, out)

    def test_missing_source_and_bad_platform_return_1(self) -> None:
        rc, _, err = run_main(["--source", "/no/such.zip", "--platforms", "all"])
        self.assertEqual(rc, 1)
        self.assertIn("ERROR", err)

        rc, _, err = run_main(["--source", str(SOURCE_ZIP), "--platforms", "nope"])
        self.assertEqual(rc, 1)
        self.assertIn("ERROR", err)

    def test_github_output_is_written(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gh_out = Path(tmp) / "gh_output.txt"
            rc, _, _ = run_main([
                "--source", str(SOURCE_ZIP), "--output", tmp,
                "--platforms", "fcitx5-rime", "--tag", "v-gh-test",
                "--github-output", str(gh_out),
            ])
            self.assertEqual(rc, 0)
            text = gh_out.read_text(encoding="utf-8")
            self.assertIn("tag=v-gh-test\n", text)
            self.assertIn("release_name=", text)
            # 原子写入成功后不得残留任何 .tmp 临时文件
            leftovers = [p for p in Path(tmp).rglob("*.tmp")]
            self.assertEqual(leftovers, [])

    def test_output_io_errors_return_1_cleanly(self) -> None:
        # 输出路径已存在且是普通文件：mkdir 抛 FileExistsError，必须捕获并返回 1
        with tempfile.TemporaryDirectory() as tmp:
            blocking_file = Path(tmp) / "not_a_dir"
            blocking_file.write_text("x")
            rc, _, err = run_main([
                "--source", str(SOURCE_ZIP), "--output", str(blocking_file),
                "--platforms", "weasel", "--tag", "v-io-test",
            ])
            self.assertEqual(rc, 1)
            self.assertIn("ERROR", err)
            self.assertNotIn("Traceback", err)

        # --github-output 指向不存在的目录：写最后一步失败也要优雅返回 1
        with tempfile.TemporaryDirectory() as tmp:
            rc, _, err = run_main([
                "--source", str(SOURCE_ZIP), "--output", tmp,
                "--platforms", "weasel", "--tag", "v-io-test2",
                "--github-output", str(Path(tmp) / "missing_dir" / "out.txt"),
            ])
            self.assertEqual(rc, 1)
            self.assertIn("ERROR", err)
            self.assertNotIn("Traceback", err)

    def test_failed_zip_write_cleans_up_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "target.zip"
            with mock.patch("zipfile.ZipFile.writestr", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    convert.write_deterministic_zip({"a.txt": b"data"}, out)
            self.assertEqual(list(Path(tmp).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
