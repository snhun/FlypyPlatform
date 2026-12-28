#!/usr/bin/env python3
"""
FlypyPlatform 零依赖测试套件（只用 Python 标准库 unittest）。

运行方式（在仓库根目录）：
    python3 -m unittest discover -s tests -v

契约导向（不把当前官方包快照当不变量）：
  1. 路径与编码安全、流式防炸弹、非普通文件拦截、原子发布不留半成品；
  2. 引擎资产字节级保留，平台补丁正确且无 Squirrel / 运行时残留；
  3. 未来官方包更新版本号、码表字节、目录名、新增资源或微调 Lua 排版时仍能构建发布。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import struct
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import convert  # noqa: E402

SOURCE_ZIP = Path(
    os.environ.get("SOURCE_ZIP") or (REPO_ROOT / convert.DEFAULT_SOURCE_ZIP)
)
if not SOURCE_ZIP.is_absolute():
    SOURCE_ZIP = REPO_ROOT / SOURCE_ZIP


def run_main(args: list[str]) -> tuple[int, str, str]:
    """跑 convert.main 并把 stdout/stderr 收集成字符串。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = convert.main(args)
    return rc, out.getvalue(), err.getvalue()


def make_bin(prefix: str, checksum: int = 0x0D40E05A, fill: bytes = b"\x00" * 256) -> bytes:
    fmt = prefix.encode("ascii").ljust(32, b"\0")
    return fmt + struct.pack("<I", checksum) + fill


def make_synthetic_source(
    path: Path,
    *,
    top_dir: str = "Official 2027/rime",
    version: str = "11.0.0",
    prism_fmt: str = "Rime::Prism/3.0",
    extra_files: dict[str, bytes] | None = None,
) -> Path:
    """构造一个最小但完整的未来官方源包 fixture。"""
    schema = (
        "other:\n  version: '9.9.9'\n"
        "schema:\n"
        "  schema_id: flypy\n"
        f"  version: \"{version}\"\n"
        "  dependencies:\n    - flypydz\n"
        "translator:\n  dictionary: flypy\n"
        "simplification:\n  opencc_config: s2hk.json\n"
        "custom_phraseQMZ:\n  user_dict: flypy_full\n"
        "key_binder:\n  bindings:\n    - {accept: bracketleft, send: Page_Up, when: paging}\n"
    ).encode("utf-8")
    default_yaml = (
        "config_version: '0.38'\n"
        "punctuator:\n"
        "  full_shape:\n"
        "    '/': { commit: '、' }\n"
        "    '$': '$'\n"
    ).encode("utf-8")
    squirrel_custom = (
        'patch:\n  "preset_color_schemes/metro":\n'
        "    back_color: 0xfefdfd\n"
        "    hilited_candidate_back_color: 0x123456\n"
    ).encode("utf-8")
    default_custom = (
        "patch:\n  schema_list:\n    - schema: flypy\n"
        "  ascii_composer/switch_key:\n    Shift_L: commit_code\n"
    ).encode("utf-8")
    calc_lua = (
        b'  local result = load("return "..expe)()\r\n'
        b"  if result == nil then return end\r\n"
    )
    filter_lua = (
        b'if dir:sub(-1) ~= "/" then dir = dir .. "/" end\n'
    )

    base = f"{top_dir}/" if top_dir else ""
    entries: dict[str, bytes] = {
        base + "flypy.schema.yaml": schema,
        base + "default.yaml": default_yaml,
        base + "default.custom.yaml": default_custom,
        base + "squirrel.yaml": b"style:\n  color_scheme: native\n",
        base + "squirrel.custom.yaml": squirrel_custom,
        base + "build/flypy.table.bin": make_bin("Rime::Table/4.0"),
        base + "build/flypy.reverse.bin": make_bin("Rime::Reverse/3.1"),
        base + "build/flypy.prism.bin": make_bin(prism_fmt),
        base + "build/flypy.schema.yaml": b"cached: macOS\n",  # 必须剔除
        base + "user.yaml": b"state: dirty\n",  # 必须剔除
        base + "flypy_sys.txt": "　\t;b\n＇\tofbd\t70\n\tofbd\t69\n".encode("utf-8"),
        base + "flypy_top.txt": "一\ta\n".encode("utf-8"),
        base + "flypy_user.txt": b"# user\n",
        base + "flypy_full全码字.txt": "全\tqmz\n".encode("utf-8"),
        base + "flypydz.dict.yaml": b"name: flypydz\n---\n",
        base + "lua/calculator_translator.lua": calc_lua,
        base + "lua/OJC/add_word_filter.lua": filter_lua,
        base + "nested/squirrel.yaml": b"should: not_ship\n",
    }
    if extra_files:
        for k, v in extra_files.items():
            entries[f"{base}{k}" if not k.startswith("ABS:") else k[4:]] = v

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


class TestPathAndZipSafety(unittest.TestCase):
    def test_normalize_archive_parts_blocks_unsafe_paths(self) -> None:
        self.assertEqual(convert.normalize_archive_parts("a/b/c.txt"), ("a", "b", "c.txt"))
        for bad in (
            "../evil.txt",
            "/etc/passwd",
            "C:\\Windows\\system.ini",
            "rime/sub:a.txt",
            "rime/CON.txt",
            "rime/NUL",
            "rime/a\x01b.txt",
        ):
            with self.assertRaises(ValueError, msg=bad):
                convert.normalize_archive_parts(bad)

    def test_decode_zip_filename_variants(self) -> None:
        info = zipfile.ZipInfo("小鹤音形.txt")
        info.flag_bits = 0x800
        self.assertEqual(convert.decode_zip_filename(info), "小鹤音形.txt")

        mojibake = "小鹤音形.txt".encode("utf-8").decode("cp437")
        self.assertEqual(convert.decode_zip_filename(zipfile.ZipInfo(mojibake)), "小鹤音形.txt")

        # 0x7075 已把 filename 修正，orig_filename 保留原始名
        fixed = zipfile.ZipInfo("小鹤音形.txt")
        fixed.flag_bits = 0
        fixed.orig_filename = "mojibake"
        self.assertEqual(convert.decode_zip_filename(fixed), "小鹤音形.txt")

        # Windows 反斜杠分隔符被 sanitize 的场景
        raw_bs = "rime\\小鹤.txt".encode("utf-8").decode("cp437")
        self.assertIn("小鹤.txt", convert.decode_zip_filename(zipfile.ZipInfo(raw_bs.replace("\\", "/"))))

    def test_ignored_entries(self) -> None:
        self.assertTrue(convert._is_ignored_entry(("__MACOSX", "a")))
        self.assertTrue(convert._is_ignored_entry(("rime", ".DS_Store")))
        self.assertTrue(convert._is_ignored_entry(("rime", "._flypy.schema.yaml")))
        self.assertFalse(convert._is_ignored_entry(("rime", "flypy.schema.yaml")))

    def test_fifo_symlink_and_duplicate_entries_rejected(self) -> None:
        def write_base(zf: zipfile.ZipFile) -> None:
            zf.writestr("rime/flypy.schema.yaml", "schema:\n  version: '1'\n")

        with tempfile.TemporaryDirectory() as tmp:
            # FIFO（create_system=3, S_IFIFO）必须拒绝
            p = Path(tmp) / "fifo.zip"
            with zipfile.ZipFile(p, "w") as zf:
                write_base(zf)
                zi = zipfile.ZipInfo("rime/pipe")
                zi.create_system = 3
                zi.external_attr = 0o10644 << 16
                zf.writestr(zi, b"")
            with self.assertRaises(ValueError):
                convert.load_source_bundle(p)

            # 符号链接
            p2 = Path(tmp) / "link.zip"
            with zipfile.ZipFile(p2, "w") as zf:
                write_base(zf)
                zi = zipfile.ZipInfo("rime/link")
                zi.create_system = 3
                zi.external_attr = 0o120777 << 16
                zf.writestr(zi, b"x")
            with self.assertRaises(ValueError):
                convert.load_source_bundle(p2)

            # 重复条目
            p3 = Path(tmp) / "dup.zip"
            with zipfile.ZipFile(p3, "w") as zf:
                write_base(zf)
                with self.assertWarns(UserWarning):
                    zf.writestr("rime/flypy.schema.yaml", "dup")
            with self.assertRaises(ValueError):
                convert.load_source_bundle(p3)

    def test_streaming_limit_enforced_on_actual_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            zpath = Path(tmp) / "bomb.zip"
            with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("rime/flypy.schema.yaml", "schema:\n  version: '1'\n")
                zf.writestr("rime/big.txt", b"A" * (4 * 1024 * 1024))
            with mock.patch.object(convert, "MAX_SINGLE_ENTRY_BYTES", 1024 * 1024):
                with self.assertRaises(ValueError) as ctx:
                    convert.load_source_bundle(zpath)
                self.assertIn("实际解压体积", str(ctx.exception))

        # 声明的 file_size 小于真实解压字节时也必须被拦截（不信任中央目录声明值）
        fake_info = zipfile.ZipInfo("fake.txt")
        fake_info.file_size = 10
        real_bytes = b"x" * 4096
        class _FakeZip:
            def open(self, info: object, mode: str) -> io.BytesIO:
                return io.BytesIO(real_bytes)

        with self.assertRaises(ValueError) as ctx:
            convert._stream_read_entry(_FakeZip(), fake_info, [0])  # type: ignore[arg-type]
        self.assertIn("实际解压大小", str(ctx.exception))

    def test_outside_rime_prefix_files_never_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            zpath = Path(tmp) / "s.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("docs/说明.txt", b"utf-16\xff\xfe broken\xff" * 10)
                zf.writestr("rime/flypy.schema.yaml", "schema:\n  version: '1'\ntranslator:\n  dictionary: flypy\n")
                zf.writestr("rime/build/flypy.table.bin", make_bin("Rime::Table/4.0"))
                zf.writestr("rime/build/flypy.reverse.bin", make_bin("Rime::Reverse/3.1"))
            bundle = convert.load_source_bundle(zpath)
            self.assertEqual(set(bundle.core_files), {"flypy.schema.yaml", "build/flypy.table.bin", "build/flypy.reverse.bin"})


class TestBinFormatAndFuturePackage(unittest.TestCase):
    def test_version_scoped_to_schema_block_and_tag_sanitized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = make_synthetic_source(Path(tmp) / "src.zip", version="11.2.3+fix")
            bundle = convert.load_source_bundle(src)
            self.assertEqual(bundle.schema_version, "11.2.3+fix")  # 不是 other 块的 9.9.9
            tag = convert.resolve_tag_name("", bundle.schema_version)
            self.assertTrue(tag.startswith("v11.2.3-fix-"), tag)
            convert.resolve_tag_name(tag, bundle.schema_version)

    def test_future_version_dir_rename_and_new_assets_succeed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = make_synthetic_source(
                Path(tmp) / "new-official.zip",
                top_dir="小鹤2027全新目录/Rime配置",
                version="12.34.56",
                extra_files={"lua/my_new_module.lua": b"-- new upstream feature\n"},
            )
            out = Path(tmp) / "out"
            rc, _, err = run_main(["--source", str(src), "--output", str(out), "--tag", "v12-test"])
            self.assertEqual(rc, 0, err)
            manifest = json.loads((out / "build-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema_version"], "12.34.56")
            for spec in convert.PLATFORM_SPECS.values():
                with zipfile.ZipFile(out / spec.output_filename) as zf:
                    self.assertIn("lua/my_new_module.lua", zf.namelist())
                    # 运行时残留与 squirrel 配置绝不进入产物
                    for banned in ("user.yaml", "squirrel.yaml", "squirrel.custom.yaml",
                                   "nested/squirrel.yaml", "build/flypy.schema.yaml"):
                        self.assertNotIn(banned, zf.namelist())
                    self.assertIn("'/': { commit: '、' }".encode("utf-8"), zf.read("default.custom.yaml"))
                    # 源包自带 ＇\tofbd 词条时，不把权重不同的坏行修成重复词条
                    sys_txt = zf.read("flypy_sys.txt").decode("utf-8")
                    self.assertIn("＇\tofbd\t70\n", sys_txt)
                    self.assertNotIn("\n\tofbd", sys_txt)

    def test_high_version_prism_omitted_for_safe_rebuild(self) -> None:
        for pver in ("Rime::Prism/4.0", "Rime::Prism/5.0"):
            with self.subTest(pver=pver), tempfile.TemporaryDirectory() as tmp:
                src = make_synthetic_source(Path(tmp) / "src.zip", prism_fmt=pver)
                bundle = convert.load_source_bundle(src)
                self.assertNotIn("build/flypy.prism.bin", bundle.core_files)
                self.assertIn("build/flypy.table.bin", bundle.core_files)
                self.assertIn("build/flypy.reverse.bin", bundle.core_files)
                self.assertTrue(bundle.prism_omitted_in_source)

    def test_table_format_and_checksum_mismatch_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "bad-table.zip"
            with zipfile.ZipFile(src, "w") as zf:
                zf.writestr("rime/flypy.schema.yaml", "schema:\n  version: '1'\n")
                zf.writestr("rime/build/flypy.table.bin", make_bin("Rime::Table/5.0"))
                zf.writestr("rime/build/flypy.reverse.bin", make_bin("Rime::Reverse/3.1"))
            with self.assertRaises(ValueError):
                convert.load_source_bundle(src)

            src2 = Path(tmp) / "bad-crc.zip"
            with zipfile.ZipFile(src2, "w") as zf:
                zf.writestr("rime/flypy.schema.yaml", "schema:\n  version: '1'\n")
                zf.writestr("rime/build/flypy.table.bin", make_bin("Rime::Table/4.0", checksum=111))
                zf.writestr("rime/build/flypy.reverse.bin", make_bin("Rime::Reverse/3.1", checksum=222))
            with self.assertRaises(ValueError):
                convert.load_source_bundle(src2)

    def test_official_builtin_full_txt_not_overwritten_by_placeholder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = make_synthetic_source(
                Path(tmp) / "src.zip",
                extra_files={"flypy_full.txt": "官\tguan\n".encode("utf-8")},
            )
            bundle = convert.load_source_bundle(src)
            files = convert.build_platform_files(
                bundle, convert.PLATFORM_SPECS["trime"], convert.DEFAULT_METRO_COLORS
            )
            self.assertIn("官\tguan", files["flypy_full.txt"].decode("utf-8"))


class TestParsersAndLuaPatches(unittest.TestCase):
    def test_metro_color_formats_and_weasel_key_mapping(self) -> None:
        sample = """
# comment
patch:
  preset_color_schemes:
    other:
      metro:
        back_color: 0x111111
    metro:
      back_color: "0x123456" # inline comment
      hilited_candidate_label_color: '0xeeeeee'
"""
        colors = convert.parse_squirrel_metro_colors(sample)
        self.assertEqual(colors["back_color"], "0x123456")
        self.assertEqual(colors["hilited_candidate_label_color"], "0xeeeeee")

        flow = '"preset_color_schemes/metro": {back_color: 0xABCDEF, label_color: "0x112233"}'
        fc = convert.parse_squirrel_metro_colors(flow)
        self.assertEqual(fc["back_color"], "0xabcdef")
        self.assertEqual(fc["label_color"], "0x112233")

        y = convert.render_weasel_custom_yaml(fc, "1.0")
        self.assertIn("hilited_label_color: 0xeeeeee", y)
        self.assertNotIn("hilited_candidate_label_color:", y)
        # 注释中的 metro 不生效
        self.assertEqual(convert.parse_squirrel_metro_colors("# metro:\n#   back_color: 0x000000"), convert.DEFAULT_METRO_COLORS)

    def test_default_custom_preserves_hotkeys_and_schema_list(self) -> None:
        for spec in convert.PLATFORM_SPECS.values():
            text = convert.render_default_custom_yaml(spec, schema_id="flypy")
            self.assertIn("schema_list:", text)
            self.assertIn("- schema: flypy", text)
            self.assertNotIn("key_binder/bindings:", text)  # 不截断默认翻页快捷键
            self.assertIn(f"distribution_code_name: {spec.distribution_code_name}", text)
            if spec.is_mobile:
                self.assertNotIn("ascii_composer/switch_key", text)
            else:
                self.assertIn("ascii_composer/switch_key/Shift_L: commit_code", text)

    def test_lua_patches_tolerate_layout_and_ignore_comments(self) -> None:
        # 计算器：CRLF、不同缩进、引号内空格、load ( 空格
        raw = (
            b'-- local result = load("return "..expe)()\r\n'
            b'    local result=load ( "return " .. expe ) ()\r\n'
            b'    if result==nil then return end\r\n'
        )
        patched = convert.patch_calculator_lua(raw)
        self.assertNotIn(b"\r", patched)
        self.assertIn(b"loadstring or load", patched)
        self.assertIn(b"pcall(chunk)", patched)
        self.assertEqual(convert.patch_calculator_lua(patched), patched)

        # 幂等片段只出现在注释里时绝不能误判为已补丁
        commented_only = (
            b'-- dir:sub(-1) ~= "\\\\"\n'
            b'    if dir:sub( -1 ) ~= "/" then dir = dir.."/" end  \n'
        )
        fpatched = convert.patch_windows_lua_filter(commented_only)
        self.assertIn(b'dir:sub(-1) ~= "\\\\"', fpatched)
        self.assertEqual(convert.patch_windows_lua_filter(fpatched), fpatched)

        with self.assertRaises(ValueError):
            convert.patch_calculator_lua(b"unrelated")
        with self.assertRaises(ValueError):
            convert.patch_windows_lua_filter(b"no snippet")

    def test_lua_mismatch_best_effort_vs_strict_and_no_atomic_pollution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = make_synthetic_source(
                Path(tmp) / "src.zip",
                extra_files={"lua/calculator_translator.lua": b"-- upstream rewrote everything\n"},
            )
            out = Path(tmp) / "out"
            out.mkdir()
            # 预放一个旧产物与哨兵文件
            sentinel = out / "keep-me.txt"
            sentinel.write_text("old", encoding="utf-8")

            rc, _, err = run_main(["--source", str(src), "--output", str(out), "--platforms", "weasel"])
            self.assertEqual(rc, 0)
            self.assertIn("WARNING", err)
            manifest = json.loads((out / "build-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["platform_details"]["weasel"]["patches"]["calculator_lua"], "skipped")

            # 严格模式失败：旧 ZIP 不被替换、不残留临时目录/坏 ZIP
            old_zip_bytes = (out / "flypy-rime-windows-weasel.zip").read_bytes()
            rc2, _, err2 = run_main([
                "--source", str(src), "--output", str(out),
                "--platforms", "weasel", "--strict-patches",
            ])
            self.assertEqual(rc2, 1)
            self.assertIn("ERROR", err2)
            self.assertNotIn("Traceback", err2)
            self.assertEqual((out / "flypy-rime-windows-weasel.zip").read_bytes(), old_zip_bytes)
            self.assertTrue(sentinel.exists())
            self.assertEqual(list(out.glob(".flypy-stage-*")), [])
            self.assertEqual(list(out.glob("*.tmp")), [])

    def test_clean_user_dict_and_encoding_fallback(self) -> None:
        raw = "# c\n　\t;b\n\tofbd\t69\n".encode("utf-8")
        out = convert.clean_user_dict_txt("flypy_sys.txt", raw).decode("utf-8")
        self.assertIn("＇\tofbd\t69\n", out)
        self.assertIn("　\t;b\n", out)
        # UTF-16 BOM 输入也能清理并统一输出 UTF-8
        u16 = "word\tcode\n\tbad\n".encode("utf-16")
        self.assertEqual(convert.clean_user_dict_txt("flypy_user.txt", u16), b"word\tcode\n")


class TestErrorHandlingAndDeterminism(unittest.TestCase):
    def test_corrupt_zip_and_zlib_error_return_1_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.zip"
            bad.write_bytes(b"PK\x03\x04not-a-real-zip")
            rc, _, err = run_main(["--source", str(bad), "--output", str(Path(tmp) / "o")])
            self.assertEqual(rc, 1)
            self.assertIn("ERROR", err)
            self.assertNotIn("Traceback", err)

            with mock.patch.object(convert, "load_source_bundle", side_effect=zlib.error("bad deflate")):
                rc2, _, err2 = run_main(["--source", str(bad), "--output", str(Path(tmp) / "o")])
            self.assertEqual(rc2, 1)
            self.assertIn("ERROR", err2)
            self.assertNotIn("Traceback", err2)

    def test_subset_build_removes_stale_platform_zips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = make_synthetic_source(Path(tmp) / "src.zip")
            out = Path(tmp) / "out"
            rc1, _, _ = run_main(["--source", str(src), "--output", str(out)])
            self.assertEqual(rc1, 0)
            self.assertEqual(len(list(out.glob("*.zip"))), 4)
            rc2, _, _ = run_main(["--source", str(src), "--output", str(out), "--platforms", "weasel", "--tag", "v-sub"])
            self.assertEqual(rc2, 0)
            self.assertEqual([p.name for p in out.glob("*.zip")], ["flypy-rime-windows-weasel.zip"])
            sums = (out / "SHA256SUMS.txt").read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(sums), 1)

    def test_compress_level_and_failed_write_cleanup(self) -> None:
        data = {"a.txt": b"flypy " * 50000}
        with tempfile.TemporaryDirectory() as tmp:
            p1, p9 = Path(tmp) / "1.zip", Path(tmp) / "9.zip"
            convert.write_deterministic_zip(data, p1, compresslevel=1)
            convert.write_deterministic_zip(data, p9, compresslevel=9)
            self.assertGreater(p1.stat().st_size, p9.stat().st_size)

            target = Path(tmp) / "target.zip"
            with mock.patch("zipfile.ZipFile.writestr", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    convert.write_deterministic_zip({"a.txt": b"data"}, target)
            self.assertFalse(target.exists())
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])

    def test_resolve_tag_and_platforms_validation(self) -> None:
        self.assertEqual(convert.resolve_tag_name("v1.0.0-rc1", "10.0"), "v1.0.0-rc1")
        for bad in ("v1.0; rm -rf /", "v1..2", ".hidden", "v1.", "v1.lock"):
            with self.assertRaises(ValueError, msg=bad):
                convert.resolve_tag_name(bad, "10.0")
        self.assertEqual([s.key for s in convert.parse_platforms("weasel,trime,weasel")], ["weasel", "trime"])
        with self.assertRaises(ValueError):
            convert.parse_platforms("nope")


class TestWave1RegressionBoundaries(unittest.TestCase):
    def test_lua_block_and_inline_comment_trolls_not_idempotent(self) -> None:
        filt = (
            b'if x then -- dir:sub(-1) ~= "\\\\"\n'
            b'--[[ if dir:sub(-1) ~= "/" then dir = dir .. "/" end ]]\n'
            b'  if dir:sub(-1) ~= "/" then dir = dir .. "/" end -- tail\n'
        )
        out = convert.patch_windows_lua_filter(filt)
        code = "\n".join(convert._non_comment_code_lines(out.decode("utf-8")))
        self.assertIn('dir:sub(-1) ~= "\\\\"', code)
        self.assertIn(b"-- tail", out)
        self.assertEqual(convert.patch_windows_lua_filter(out), out)

        calc = (
            b"--[[\nlocal loader = loadstring or load\npcall(loader, 'x')\npcall(chunk)\n]]\n"
            b'  local result = load("return "..expe)() -- eval\n'
            b"  if result == nil then return end -- guard\n"
        )
        cout = convert.patch_calculator_lua(calc)
        self.assertIn(b"if not ok_l", cout)
        self.assertIn(b"-- eval", cout)
        self.assertEqual(convert.patch_calculator_lua(cout), cout)

    def test_anchor_priority_backup_decoy_and_build_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 浅层 backup + 根目录无码表诱饵 + 真实深层目录
            src = Path(tmp) / "anchors.zip"
            base_real = "Official 2027/rime/"
            with zipfile.ZipFile(src, "w") as zf:
                zf.writestr("flypy.schema.yaml", "schema:\n  version: '0.0-decoy'\n")
                zf.writestr("backup/flypy.schema.yaml", "schema:\n  version: '0.1-old'\n")
                zf.writestr("backup/default.yaml", "config_version: '0.38'\n")
                zf.writestr("backup/build/flypy.table.bin", make_bin("Rime::Table/4.0"))
                zf.writestr("backup/build/flypy.reverse.bin", make_bin("Rime::Reverse/3.1"))
                zf.writestr(base_real + "flypy.schema.yaml", "schema:\n  version: '11.2.0'\ntranslator:\n  dictionary: flypy\n")
                zf.writestr(base_real + "default.yaml", "config_version: '0.38'\n")
                zf.writestr(base_real + "build/flypy.schema.yaml", "cached: yes\n")
                zf.writestr(base_real + "build/flypy.table.bin", make_bin("Rime::Table/4.0"))
                zf.writestr(base_real + "build/flypy.reverse.bin", make_bin("Rime::Reverse/3.1"))
            b = convert.load_source_bundle(src)
            self.assertEqual(b.schema_version, "11.2.0")
            self.assertNotIn("build/flypy.schema.yaml", b.core_files)

            # 外层目录本身叫 build 也能找到主方案
            src2 = make_synthetic_source(Path(tmp) / "build-parent.zip", top_dir="build")
            self.assertEqual(convert.load_source_bundle(src2).schema_version, "11.0.0")

    def test_yaml_non_utf8_normalized_and_case_insensitive_squirrel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw_path = make_synthetic_source(Path(tmp) / "base.zip")
            out_path = Path(tmp) / "enc.zip"
            with zipfile.ZipFile(raw_path) as zin, zipfile.ZipFile(out_path, "w") as zout:
                for item in zin.infolist():
                    data = zin.read(item.filename)
                    name = item.filename
                    if name.endswith("/flypy.schema.yaml") and "/build/" not in name:
                        text = data.decode("utf-8") + "\n# 中文方案注释\n"
                        data = text.encode("gb18030")
                    elif name.endswith("/default.yaml"):
                        data = data.decode("utf-8").encode("utf-16")
                    elif name.endswith("/squirrel.custom.yaml"):
                        name = name.replace("squirrel.custom.yaml", "Squirrel.custom.yaml")
                    zout.writestr(name, data)
                # 附加 GB18030 编码的其它 yaml
                zout.writestr("Official 2027/rime/custom_extra.yaml", "# 额外配置\nkey: 值\n".encode("gb18030"))

            b = convert.load_source_bundle(out_path)
            self.assertEqual(b.schema_version, "11.0.0")
            for k, v in b.core_files.items():
                if k.endswith(".yaml"):
                    v.decode("utf-8")  # 必须为合法 UTF-8
                    self.assertFalse(v.startswith(b"\xef\xbb\xbf"), k)
            self.assertIn("custom_extra.yaml", b.core_files)
            self.assertNotIn("Squirrel.custom.yaml", b.core_files)
            self.assertIn("0x123456", convert.parse_squirrel_metro_colors(b.squirrel_custom_text)["hilited_candidate_back_color"])

    def test_schema_list_scoped_to_patch_and_flow_syntax(self) -> None:
        custom = (
            "customization:\n  schema_list:\n    - schema: wrong_place\n"
            "patch:\n  schema_list:\n    - {schema: extra_flow}\n    - schema: flypy\n  other: 1\n"
        )
        self.assertEqual(convert._extract_schema_list_from_custom(custom), ["extra_flow", "flypy"])
        inline = "patch:\n  schema_list: [{schema: a1}, {schema: a2}]\n"
        self.assertEqual(convert._extract_schema_list_from_custom(inline), ["a1", "a2"])

    def test_punctuator_inline_flow_preserved(self) -> None:
        text = "config_version: '0.38'\npunctuator: &p { full_shape: { '/': { commit: '、' } } }\n"
        block = convert._extract_top_level_block_lines(text, "punctuator")
        rendered = convert.render_default_custom_yaml(convert.PLATFORM_SPECS["trime"], punctuator_block=block)
        self.assertIn("  punctuator: { full_shape: { '/': { commit: '、' } } }", rendered)

    def test_github_output_failure_and_replace_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = make_synthetic_source(Path(tmp) / "src.zip")
            out = Path(tmp) / "out"
            rc, _, _ = run_main(["--source", str(src), "--output", str(out), "--tag", "v-good"])
            self.assertEqual(rc, 0)
            before = {p.name: p.read_bytes() for p in out.iterdir() if p.is_file()}

            # github-output 不可写：目标目录完全不变
            rc_bad, _, err = run_main([
                "--source", str(src), "--output", str(out),
                "--tag", "v-bad", "--github-output", str(Path(tmp) / "no-such-dir" / "gh.out"),
            ])
            self.assertEqual(rc_bad, 1)
            self.assertIn("ERROR", err)
            self.assertEqual({p.name: p.read_bytes() for p in out.iterdir() if p.is_file()}, before)

            # 发布中途 os.replace 失败：全部旧文件回滚
            real_replace = os.replace
            moved = [0]

            def flaky_replace(s: object, d: object) -> None:
                ds, dd = Path(s), Path(d)
                if ds.parent.name.startswith(".flypy-stage-") and dd.name.startswith("flypy-rime-") and dd.suffix == ".zip":
                    moved[0] += 1
                    if moved[0] == 2:
                        raise OSError("simulated rename failure")
                real_replace(s, d)

            with mock.patch.object(convert.os, "replace", side_effect=flaky_replace):
                rc_rb, _, _ = run_main(["--source", str(src), "--output", str(out), "--tag", "v-rb"])
            self.assertEqual(rc_rb, 1)
            self.assertEqual({p.name: p.read_bytes() for p in out.iterdir() if p.is_file()}, before)
            self.assertEqual(list(out.glob(".flypy-stage-*")), [])

    def test_dict_yaml_present_drops_unsupported_bins_instead_of_failing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = make_synthetic_source(
                Path(tmp) / "src.zip",
                extra_files={
                    "flypy.dict.yaml": b"name: flypy\n---\n",
                    "build/flypy.table.bin": make_bin("Rime::Table/5.0"),
                },
            )
            b = convert.load_source_bundle(src)
            self.assertIn("flypy.dict.yaml", b.core_files)
            self.assertNotIn("build/flypy.table.bin", b.core_files)
            self.assertIn("build/flypy.reverse.bin", b.core_files)


@unittest.skipUnless(SOURCE_ZIP.is_file(), "source ZIP not present")
class TestRealSourceSmoke(unittest.TestCase):
    def test_real_source_build_and_reproducibility(self) -> None:
        bundle = convert.load_source_bundle(SOURCE_ZIP)
        self.assertRegex(bundle.schema_version, r"\d+\.\d+")
        self.assertIn("flypy.schema.yaml", bundle.core_files)

        with tempfile.TemporaryDirectory() as t1, tempfile.TemporaryDirectory() as t2:
            for out in (t1, t2):
                rc, _, err = run_main(["--source", str(SOURCE_ZIP), "--output", out, "--tag", "v-repro"])
                self.assertEqual(rc, 0, err)
            for p1 in sorted(Path(t1).iterdir()):
                self.assertEqual(p1.read_bytes(), (Path(t2) / p1.name).read_bytes(), p1.name)

            for spec in convert.PLATFORM_SPECS.values():
                with zipfile.ZipFile(Path(t1) / spec.output_filename) as zf:
                    names = zf.namelist()
                    self.assertEqual(names, sorted(names))
                    self.assertIsNone(zf.testzip())
                    self.assertIn("opencc/s2hk.json", names)
                    self.assertIn("opencc/STPhrases.ocd2", names)
                    self.assertIn(f"README_{spec.key}.txt", names)
                    self.assertNotIn("squirrel.yaml", names)
                    readme = zf.read(f"README_{spec.key}.txt").decode("utf-8")
                    self.assertIn("清空", readme)

            with zipfile.ZipFile(Path(t1) / convert.PLATFORM_SPECS["weasel"].output_filename) as zf:
                w = zf.read("weasel.custom.yaml").decode("utf-8")
                self.assertIn("hilited_label_color:", w)
                self.assertNotIn("hilited_candidate_label_color:", w)
                self.assertIn(b'dir:sub(-1) ~= "\\\\"', zf.read("lua/OJC/add_word_filter.lua"))

    def test_full_code_mode_real_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rc, _, err = run_main([
                "--source", str(SOURCE_ZIP), "--output", tmp,
                "--platforms", "fcitx5-rime", "--enable-full-code", "--tag", "v-full",
            ])
            self.assertEqual(rc, 0, err)
            with zipfile.ZipFile(Path(tmp) / "flypy-rime-linux-fcitx5.zip") as zf:
                self.assertNotIn("flypy_full全码字.txt", zf.namelist())
                self.assertGreater(len(zf.read("flypy_full.txt")), 1024)


if __name__ == "__main__":
    unittest.main()
