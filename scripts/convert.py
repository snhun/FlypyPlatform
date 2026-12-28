#!/usr/bin/env python3
"""小鹤音形 Rime 跨平台配置转换器。

输入：macOS 鼠须管（Squirrel）官方配置 ZIP（支持未来版本只更新码表/版本号，或微调目录与脚本）。
输出：Weasel（Windows）、Trime（Android）、fcitx5-android、fcitx5-rime（Linux）四份可直接部署的 ZIP。

设计基线与不变量：
  1. 安装基线：用户先备份个人数据、清空用户目录，把 ZIP 解压出的全部内容放到根层再「重新部署」。
  2. 引擎资产优先透传：rime/ 下的新增脚本、词库、配置默认原样保留；只剔除 Squirrel 专属文件、
     macOS 编译缓存（build/*.yaml 等）和用户运行时状态（user.yaml、*.userdb、日志等）。
  3. 码表安全：没有明文 dict.yaml 时，table.bin 与 reverse.bin 必须成对且校验和一致、格式受支持；
     prism.bin 仅在 Prism/3.0 时随包分发，其余版本省略交由目标端 librime 首次部署从 table 原生重建。
  4. default.yaml 版本陷阱：部署时若前端共享 default.yaml（如 0.40/0.50）高于源包（如 0.38），
     librime 会 trash 本地副本并以共享 default.yaml + default.custom.yaml 的 patch 重新编译。
     因此 default.custom.yaml 必须包含 schema_list（启用主方案），并带上源包定制标点。
  5. 先验后写：所有产物先写入输出目录下的临时暂存目录并逐一自检，全部通过后再原子替换到目标目录；
     失败时不污染目标目录、不留半截 ZIP。
  6. 零第三方依赖（Python 3.11+ 标准库）。
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import sys
import tempfile
import zipfile
import zlib
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

PROGRAM_VERSION = "2.2.0"

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SOURCE_ZIP = "小鹤音形“鼠须管”for macOS.zip"
OPENCC_ASSETS_DIR = REPO_ROOT / "assets" / "opencc"

# 固定 ZIP 时间戳，保证相同输入 + 参数 => 字节级一致
DETERMINISTIC_ZIP_TIME: Tuple[int, int, int, int, int, int] = (2026, 1, 1, 0, 0, 0)

SQUIRREL_ONLY_FILES = frozenset({"squirrel.yaml", "squirrel.custom.yaml"})
IGNORED_BASENAMES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})
WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

# 防 zip 炸弹上限（按实际流式解压字节数执行，不信任中央目录声明值）
MAX_ZIP_ENTRIES = 10_000
MAX_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
MAX_SINGLE_ENTRY_BYTES = 128 * 1024 * 1024
STREAM_CHUNK_BYTES = 1024 * 1024

# main() 统一捕获的可预期异常，保证一行 ERROR 退出而不泄露 traceback
EXPECTED_ERRORS = (
    OSError,
    ValueError,
    RuntimeError,
    LookupError,
    EOFError,
    NotImplementedError,
    zipfile.BadZipFile,
    zipfile.LargeZipFile,
    zlib.error,
)

FULL_CODE_PLACEHOLDER = (
    "# coding: utf-8\n"
    "# 熟手模式：全码字未启用（占位词库，避免 stabledb 缺失告警）。\n"
    "# 如需全码字，请使用 --enable-full-code 构建的包，或在输入法设置中启用。\n"
)

# Squirrel 源包中的配色键 -> 默认值（Rime 使用 24 位 BGR，非 RGB）
DEFAULT_METRO_COLORS: Dict[str, str] = {
    "back_color": "0xffffff",
    "border_color": "0xe89f00",
    "text_color": "0x333333",
    "hilited_text_color": "0x000000",
    "hilited_back_color": "0xffffff",
    "hilited_candidate_text_color": "0xffffff",
    "hilited_candidate_back_color": "0xe89f00",
    "hilited_candidate_label_color": "0xeeeeee",
    "hilited_comment_text_color": "0xcccccc",
    "candidate_text_color": "0x000000",
    "candidate_back_color": "0xffffff",
    "label_color": "0x555555",
    "comment_text_color": "0x555555",
}

# Weasel 配色键名映射：Squirrel 的 hilited_candidate_label_color 在 Weasel 叫 hilited_label_color
SQUIRREL_TO_WEASEL_COLOR_KEY: Dict[str, str] = {
    "hilited_candidate_label_color": "hilited_label_color",
}

_METRO_COLOR_FIELDS: Tuple[str, ...] = tuple(DEFAULT_METRO_COLORS)


@dataclass(frozen=True)
class PlatformSpec:
    """目标前端平台元信息。"""

    key: str
    os_name: str
    frontend_name: str
    repo_url: str
    output_filename: str
    distribution_code_name: str
    is_mobile: bool
    default_user_dir: str


PLATFORM_SPECS: Dict[str, PlatformSpec] = {
    "weasel": PlatformSpec(
        key="weasel",
        os_name="Windows",
        frontend_name="Weasel (小狼毫)",
        repo_url="https://github.com/rime/weasel",
        output_filename="flypy-rime-windows-weasel.zip",
        distribution_code_name="Weasel",
        is_mobile=False,
        default_user_dir=r"%APPDATA%\Rime",
    ),
    "trime": PlatformSpec(
        key="trime",
        os_name="Android",
        frontend_name="Trime (同文输入法)",
        repo_url="https://github.com/osfans/trime",
        output_filename="flypy-rime-android-trime.zip",
        distribution_code_name="trime",
        is_mobile=True,
        default_user_dir="/sdcard/Android/data/com.osfans.trime/files/rime",
    ),
    "fcitx5-android": PlatformSpec(
        key="fcitx5-android",
        os_name="Android",
        frontend_name="fcitx5-android (小企鹅 Android 版)",
        repo_url="https://github.com/fcitx5-android/fcitx5-android",
        output_filename="flypy-rime-android-fcitx5.zip",
        distribution_code_name="fcitx-rime",
        is_mobile=True,
        default_user_dir="/sdcard/Android/data/org.fcitx.fcitx5.android/files/data/rime",
    ),
    "fcitx5-rime": PlatformSpec(
        key="fcitx5-rime",
        os_name="Linux",
        frontend_name="fcitx5-rime (小企鹅 Linux 版)",
        repo_url="https://github.com/fcitx/fcitx5-rime",
        output_filename="flypy-rime-linux-fcitx5.zip",
        distribution_code_name="fcitx-rime",
        is_mobile=False,
        default_user_dir="~/.local/share/fcitx5/rime",
    ),
}

ALL_PLATFORMS: Tuple[str, ...] = tuple(PLATFORM_SPECS)


@dataclass(frozen=True)
class SourceBundle:
    """源 ZIP 单次解析后在内存中的不可变资产与派生元数据。"""

    core_files: Mapping[str, bytes]
    squirrel_custom_text: str = ""
    schema_version: str = "unknown"
    squirrel_text: str = ""
    schema_id: str = "flypy"
    dictionary_name: str = "flypy"
    opencc_config: str = "s2hk.json"
    full_dict_name: str = "flypy_full"
    extra_schema_ids: Tuple[str, ...] = ()
    punctuator_block: Tuple[str, ...] = ()
    prism_omitted_in_source: bool = False
    bin_notes: Tuple[str, ...] = ()


class ConversionError(ValueError):
    """可预期的输入/归档错误。"""


# ---------------------------------------------------------------------------
# 通用编码与轻量 YAML 文本工具（零第三方依赖）
# ---------------------------------------------------------------------------

def _try_utf16_no_bom(raw: bytes) -> Optional[str]:
    if len(raw) < 4 or len(raw) % 2 != 0:
        return None
    for enc in ("utf-16-le", "utf-16-be"):
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        if "\x00" in text:
            continue
        printable = sum(1 for ch in text if ch.isprintable() or ch in "\r\n\t")
        if printable >= len(text) * 0.95:
            return text
    return None


def _decode_text(raw: bytes, label: str) -> str:
    """识别 BOM / UTF-8 / UTF-16（含无 BOM）/ GB18030 文本，返回 str。"""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError as exc:
            raise ConversionError(f"{label} 的 UTF-16 文本已损坏：{exc}") from exc
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    u16 = _try_utf16_no_bom(raw)
    if u16 is not None:
        return u16
    try:
        return raw.decode("gb18030")
    except UnicodeDecodeError:
        raise ConversionError(f"{label} 的文本编码无法识别（非 UTF-8/UTF-16/GB18030）")


def _normalize_yaml_bytes(raw: bytes, label: str) -> bytes:
    """YAML 统一为无 BOM UTF-8；已是纯 UTF-8 的文件保持原始字节不动。"""
    try:
        raw.decode("utf-8")
        return raw if not raw.startswith(b"\xef\xbb\xbf") else raw[3:]
    except UnicodeDecodeError:
        return _decode_text(raw, label).encode("utf-8")


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _strip_yaml_comment(line: str) -> str:
    """去掉未加引号部分行尾的 # 注释。"""
    single = double = False
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "'" and not double:
            single = not single
        elif ch == '"' and not single and (i == 0 or line[i - 1] != "\\"):
            double = not double
        elif ch == "#" and not single and not double and (i == 0 or line[i - 1] in " \t"):
            return line[:i]
        i += 1
    return line


def _extract_top_level_block_lines(text: str, key: str) -> List[str]:
    """提取顶层 `key:` 块的所有缩进行（不含 `key:` 行本身），保留原 YAML 语法。"""
    lines = text.replace("\r\n", "\n").split("\n")
    for idx, line in enumerate(lines):
        stripped = _strip_yaml_comment(line).strip()
        m_head = re.fullmatch(rf"{re.escape(key)}\s*:\s*(.*)", stripped)
        if _indent_of(line) == 0 and m_head:
            tail = re.sub(r"^&\S+\s*", "", m_head.group(1)).strip()
            if tail.startswith(("{", "[")):
                return [f"@INLINE@ {tail}"]
            block: List[str] = []
            for nxt in lines[idx + 1:]:
                s = nxt.strip()
                if s and not s.startswith("#") and _indent_of(nxt) == 0:
                    break
                block.append(nxt.rstrip())
            while block and not block[-1].strip():
                block.pop()
            return block
    return []


def _top_block_child_scalar(text: str, block_key: str, child_key: str) -> Optional[str]:
    """读取顶层映射 `block_key:` 下直接子键 `child_key` 的标量值（按首行缩进确定层级）。"""
    block = _extract_top_level_block_lines(text, block_key)
    base_indent: Optional[int] = None
    for raw in block:
        s = _strip_yaml_comment(raw).strip()
        if not s or s.startswith("#"):
            continue
        ind = _indent_of(raw)
        if base_indent is None:
            base_indent = ind
        if ind != base_indent:
            continue
        m = re.match(rf"^{re.escape(child_key)}\s*:\s*(.+?)\s*$", s)
        if m:
            val = m.group(1).strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            return val.strip()
    return None


def _extract_schema_version(schema_text: str) -> str:
    """从 `schema:` 块内提取 version（忽略其他块的 version 字段）。"""
    return _top_block_child_scalar(schema_text, "schema", "version") or "unknown"


def _extract_schema_list_from_custom(custom_text: str) -> List[str]:
    """从源 default.custom.yaml 的 schema_list 补丁中提取额外方案 ID（尽力而为）。"""
    patch_block = _extract_top_level_block_lines(custom_text, "patch") if custom_text else []
    found: List[str] = []
    base_indent: Optional[int] = None
    in_list = False
    list_indent = 0
    item_indent: Optional[int] = None
    item_re = re.compile(r"^-\s*(?:\{\s*)?schema\s*:\s*['\"]?([A-Za-z0-9_-]+)")
    for raw in patch_block:
        s = _strip_yaml_comment(raw).strip()
        if not s:
            continue
        ind = _indent_of(raw)
        if base_indent is None:
            base_indent = ind
        if not in_list:
            if ind != base_indent:
                continue
            m = re.match(r"^schema_list\s*:\s*(.*)$", s)
            if m:
                rest = m.group(1).strip()
                for sm in re.finditer(r"schema\s*:\s*['\"]?([A-Za-z0-9_-]+)", rest):
                    if sm.group(1) not in found:
                        found.append(sm.group(1))
                in_list = not rest
                list_indent = ind
                item_indent = None
            continue
        if not s.startswith("-"):
            if ind <= list_indent:
                break
            continue
        if item_indent is None:
            item_indent = ind
        if ind == item_indent:
            sm = item_re.match(s)
            if sm and sm.group(1) not in found:
                found.append(sm.group(1))
    return found


# ---------------------------------------------------------------------------
# ZIP 文件名与路径安全
# ---------------------------------------------------------------------------

def decode_zip_filename(info: zipfile.ZipInfo) -> str:
    """兼容 UTF-8 标志、0x7075 Unicode Path 额外字段以及 cp437/GBK 乱码的文件名解码。"""
    if info.flag_bits & 0x800:
        return info.filename
    try:
        raw = info.filename.encode("cp437")
    except UnicodeEncodeError:
        return info.filename
    for encoding in ("utf-8", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return info.filename


def normalize_archive_parts(raw_name: str) -> Tuple[str, ...]:
    """规范化路径，拦截 Zip-Slip、绝对路径、NTFS ADS 冒号、控制字符与 Windows 保留名。"""
    normalized = raw_name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise ConversionError(f"Unsafe absolute path in ZIP archive: {raw_name}")
    raw_parts = [p for p in normalized.split("/") if p != ""]
    if ".." in raw_parts:
        raise ConversionError(f"Unsafe path traversal in ZIP archive: {raw_name}")
    parts = tuple(p for p in raw_parts if p != ".")
    for p in parts:
        stem = p.split(".", 1)[0].upper()
        if ":" in p or any(ord(c) < 32 for c in p) or stem in WINDOWS_RESERVED_NAMES:
            raise ConversionError(f"ZIP 路径包含不安全或 Windows 不兼容的段名：{raw_name}")
    return parts


def _is_ignored_entry(parts: Tuple[str, ...]) -> bool:
    """判断 macOS 打包残留（__MACOSX、._ 资源叉、.DS_Store 及点开头的隐藏路径段）。"""
    if "__MACOSX" in parts or parts[-1] in IGNORED_BASENAMES:
        return True
    return any(p.startswith(".") for p in parts)


def _is_excluded_runtime_path(rel_path: str) -> bool:
    """rime/ 内不应跨平台分发的文件：Squirrel 配置、macOS 编译缓存、用户运行时状态。

    读取端与输出校验端共用同一谓词，保证规则一致。
    """
    low = rel_path.lower()
    base = low.rsplit("/", 1)[-1]
    if base in SQUIRREL_ONLY_FILES:
        return True
    if low.startswith("build/") and not low.endswith(".bin"):
        return True
    if low in ("user.yaml", "installation.yaml", "installation_info"):
        return True
    if low.startswith(("sync/", "trash/", "userdb/")):
        return True
    if base.endswith((".userdb", ".log", ".lock")):
        return True
    return False


# ---------------------------------------------------------------------------
# 预编译 .bin 头与校验和检查
# ---------------------------------------------------------------------------

def _parse_bin_format(data: bytes, expected_prefix: str, label: str) -> Tuple[int, int, int]:
    """解析 Rime .bin Metadata 前 36 字节（format[32] + uint32 dict_file_checksum）。"""
    if len(data) < 36:
        raise ConversionError(f"{label} 文件过小，不是有效的预编译码表：{len(data)} 字节")
    fmt = data[:32].split(b"\0", 1)[0].decode("ascii", errors="replace")
    if not fmt.startswith(expected_prefix):
        raise ConversionError(f"{label} 魔数不符：期望 {expected_prefix}*，实际 {fmt!r}")
    m = re.search(r"/(\d+)\.(\d+)", fmt)
    if not m:
        raise ConversionError(f"{label} 格式版本号无法解析：{fmt!r}")
    major, minor = int(m.group(1)), int(m.group(2))
    checksum = struct.unpack_from("<I", data, 32)[0]
    return major, minor, checksum


def _validate_and_filter_prebuilt_bins(
    files: Dict[str, bytes], dict_name: str
) -> Tuple[bool, List[str]]:
    """校验码表二进制一致性，返回 (是否省略了非 3.0 prism, 说明列表)。

    librime 关键行为（dict_compiler.cc）：没有明文 dict.yaml 时若 reverse.bin 缺失、损坏或
    checksum 与 table.bin 不一致，会置 rebuild_table=true 并清空重建 table —— 因此必须前置拦截。
    """
    notes: List[str] = []
    dict_yaml_rel = f"{dict_name}.dict.yaml"
    table_rel = f"build/{dict_name}.table.bin"
    reverse_rel = f"build/{dict_name}.reverse.bin"
    prism_rel = f"build/{dict_name}.prism.bin"

    has_dict_yaml = dict_yaml_rel in files
    if not has_dict_yaml and (table_rel not in files or reverse_rel not in files):
        missing = [r for r in (table_rel, reverse_rel) if r not in files]
        raise ConversionError(
            f"源包既没有明文词表 {dict_yaml_rel}，也缺少预编译码表 {', '.join(missing)}，无法保证打字功能。"
        )

    if has_dict_yaml:
        # 有明文词表时，目标端可从源重编；不兼容或损坏的预编译 bin 剔除交由重建，不拖死发布
        for rel, prefix, ok in (
            (table_rel, "Rime::Table/", lambda ma, mi: ma == 4),
            (reverse_rel, "Rime::Reverse/", lambda ma, mi: ma == 3 or (ma == 4 and mi == 0)),
        ):
            if rel in files:
                try:
                    ma, mi, _ = _parse_bin_format(files[rel], prefix, rel)
                    if ok(ma, mi):
                        continue
                    reason = f"格式 {ma}.{mi} 不受支持"
                except ConversionError as exc:
                    reason = str(exc)
                del files[rel]
                notes.append(f"源包 {rel} {reason}，因提供明文 {dict_yaml_rel} 已剔除该缓存，交由目标端重建。")
        if prism_rel in files:
            try:
                p_major, p_minor, _ = _parse_bin_format(files[prism_rel], "Rime::Prism/", prism_rel)
            except ConversionError as exc:
                p_major, p_minor = 0, 0
                notes.append(f"源包 {prism_rel} 头部异常（{exc}），已剔除交由目标端重建。")
                del files[prism_rel]
            if p_major != 0 and (p_major, p_minor) != (3, 0):
                del files[prism_rel]
                notes.append(
                    f"源包 {prism_rel} 为 Prism/{p_major}.{p_minor}，已省略并交由目标端按本机版本重建。"
                )
        return False, notes

    table_checksum: Optional[int] = None
    if table_rel in files:
        t_major, _, table_checksum = _parse_bin_format(files[table_rel], "Rime::Table/", table_rel)
        if t_major != 4:
            raise ConversionError(
                f"{table_rel} 格式为 Table/{t_major}，跨平台复用仅支持 Table/4.x，拒绝冒险输出。"
            )

    if reverse_rel in files:
        r_major, r_minor, r_checksum = _parse_bin_format(
            files[reverse_rel], "Rime::Reverse/", reverse_rel
        )
        if r_major not in (3, 4) or (r_major == 4 and r_minor > 0):
            raise ConversionError(f"{reverse_rel} 格式 Reverse/{r_major}.{r_minor} 不受支持。")
        if table_checksum is not None and r_checksum != table_checksum:
            raise ConversionError(
                f"{table_rel} 与 {reverse_rel} 的字典校验和不一致（可能来自不同批次），"
                "缺明文词表时会导致 Rime 误清空重编主码表。"
            )

    prism_omitted = False
    if prism_rel in files:
        p_major, p_minor, _ = _parse_bin_format(files[prism_rel], "Rime::Prism/", prism_rel)
        # 老版 librime（<=1.15）对 Prism 只查前缀不查版本上限；新版（>=1.16）则拒绝 3.0。
        # 非 3.0 的 prism 一律不随包分发，由各端部署时按自身 Prism 版本从 table.bin 安全重建。
        if (p_major, p_minor) != (3, 0):
            del files[prism_rel]
            prism_omitted = True
            notes.append(
                f"源包 {prism_rel} 为 Prism/{p_major}.{p_minor}，已从输出省略；"
                "首次部署时各端会从 table.bin 自动重建原生 Prism。"
            )
    return prism_omitted, notes


# ---------------------------------------------------------------------------
# 源 ZIP 读取（两遍扫描 + 流式解压限额）
# ---------------------------------------------------------------------------

def _stream_read_entry(zf: zipfile.ZipFile, info: zipfile.ZipInfo, budget: List[int]) -> bytes:
    chunks: List[bytes] = []
    entry_bytes = 0
    with zf.open(info, "r") as fh:
        while True:
            chunk = fh.read(STREAM_CHUNK_BYTES)
            if not chunk:
                break
            entry_bytes += len(chunk)
            budget[0] += len(chunk)
            if entry_bytes > MAX_SINGLE_ENTRY_BYTES or budget[0] > MAX_UNCOMPRESSED_BYTES:
                raise ConversionError("源压缩包实际解压体积超过安全上限，拒绝继续读取。")
            chunks.append(chunk)
    if entry_bytes != info.file_size:
        raise ConversionError(
            f"ZIP 条目 {info.filename} 实际解压大小（{entry_bytes}）与目录声明（{info.file_size}）不符。"
        )
    return b"".join(chunks)


def load_source_bundle(zip_path: Path) -> SourceBundle:
    """两遍读取源 ZIP：先仅看目录元数据定位 rime 根，再只流式读取 rime 下需保留的文件。"""
    budget = [0]
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ConversionError(f"源压缩包条目过多（{len(infos)} > {MAX_ZIP_ENTRIES}）。")

        # 第一遍：元数据校验与定位 rime 根，不读取任何条目内容
        valid_entries: List[Tuple[Tuple[str, ...], zipfile.ZipInfo]] = []
        seen_parts: Set[Tuple[str, ...]] = set()
        for info in infos:
            if info.is_dir() or info.filename.endswith("/") or info.filename.endswith("\\"):
                continue
            decoded = decode_zip_filename(info)
            parts = normalize_archive_parts(decoded)
            if not parts or _is_ignored_entry(parts):
                continue
            # 仅对非忽略的普通文件执行安全属性检查（__MACOSX/._ 资源叉等直接忽略）
            if info.flag_bits & 0x1:
                raise ConversionError(f"源压缩包包含加密条目：{info.filename}")
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise ConversionError(f"源压缩包包含符号链接，拒绝处理：{info.filename}")
            if info.create_system == 3 and stat.S_IFMT(mode) not in (0, stat.S_IFREG):
                raise ConversionError(f"源压缩包包含非普通文件（如 FIFO/设备），拒绝处理：{info.filename}")
            if parts in seen_parts:
                raise ConversionError(f"源压缩包存在重复条目：{'/'.join(parts)}")
            seen_parts.add(parts)
            valid_entries.append((parts, info))

        all_prefixes = {parts[:-1] for parts, _ in valid_entries if parts[-1].lower() == "flypy.schema.yaml"}
        # 仅剔除「另一锚点目录下直接名为 build 的子目录」中的编译缓存，父目录名叫 build 不误伤
        real_prefixes = [
            p for p in all_prefixes
            if not (p and p[-1].lower() == "build" and p[:-1] in all_prefixes)
        ]
        build_tables: Set[Tuple[str, ...]] = set()
        lower_paths: Set[Tuple[str, ...]] = set()
        for parts, _ in valid_entries:
            low = tuple(s.lower() for s in parts)
            lower_paths.add(low)
            if len(low) >= 2 and low[-2] == "build" and low[-1].endswith(".table.bin"):
                build_tables.add(parts[:-2])

        def anchor_rank(p: Tuple[str, ...]) -> Tuple[bool, bool, bool, int, str]:
            is_backup = any(
                seg.lower() in ("backup", "backups", "old", "bak", "backups_old") or "备份" in seg
                for seg in p
            )
            has_default = tuple(s.lower() for s in (*p, "default.yaml")) in lower_paths
            has_table = p in build_tables
            return (is_backup, not (has_default and has_table), not has_default, len(p), "/".join(p))

        anchor_prefixes = sorted(real_prefixes, key=anchor_rank)
        if not anchor_prefixes:
            raise FileNotFoundError(
                f"在源压缩包中未找到 'flypy.schema.yaml'：{zip_path}，请确认是小鹤音形 Rime 配置包。"
            )
        rime_prefix = anchor_prefixes[0]
        if len(anchor_prefixes) > 1:
            print(
                f"WARNING: 源包存在多个 flypy.schema.yaml，已选用 {'/'.join(rime_prefix) or '(根目录)'}",
                file=sys.stderr,
            )

        prefix_len = len(rime_prefix)
        raw_core: Dict[str, bytes] = {}
        squirrel_custom_text = ""
        squirrel_text = ""
        default_custom_text = ""

        # 第二遍：只读取 rime 前缀下的目标条目；前缀之外的文件即使损坏也绝不读取
        for parts, info in valid_entries:
            if parts[:prefix_len] != rime_prefix:
                continue
            rel = "/".join(parts[prefix_len:])
            low_rel = rel.lower()
            if low_rel == "squirrel.custom.yaml":
                data = _stream_read_entry(zf, info, budget)
                squirrel_custom_text = _decode_text(data, rel)
                continue
            if low_rel == "squirrel.yaml":
                data = _stream_read_entry(zf, info, budget)
                squirrel_text = _decode_text(data, rel)
                continue
            if low_rel == "default.custom.yaml":
                data = _stream_read_entry(zf, info, budget)
                default_custom_text = _decode_text(data, rel)
                continue
            if _is_excluded_runtime_path(rel):
                continue
            if low_rel in ("flypy.schema.yaml", "default.yaml") and "/" not in rel:
                rel = low_rel
            data = _stream_read_entry(zf, info, budget)
            raw_core[rel] = _normalize_yaml_bytes(data, rel) if rel.lower().endswith(".yaml") else data

    schema_text = _decode_text(raw_core["flypy.schema.yaml"], "flypy.schema.yaml")
    schema_id = _top_block_child_scalar(schema_text, "schema", "schema_id") or "flypy"
    if not re.fullmatch(r"[A-Za-z0-9_-]+", schema_id):
        schema_id = "flypy"
    dictionary_name = _top_block_child_scalar(schema_text, "translator", "dictionary") or schema_id
    if not re.fullmatch(r"[A-Za-z0-9_-]+", dictionary_name):
        dictionary_name = schema_id

    # opencc_config 可能位于 simplification 直属子键或 switches 列表项中
    opencc_config = _top_block_child_scalar(schema_text, "simplification", "opencc_config") or ""
    if not opencc_config:
        for ln in schema_text.splitlines():
            if ln.lstrip().startswith("#"):
                continue
            om = re.search(r"opencc_config\s*:\s*['\"]?([A-Za-z0-9_.-]+)", _strip_yaml_comment(ln))
            if om:
                opencc_config = om.group(1)
                break
    opencc_config = opencc_config or "s2hk.json"

    full_dict_name = "flypy_full"
    for ln in schema_text.splitlines():
        if ln.lstrip().startswith("#"):
            continue
        fm = re.match(r"^\s*user_dict:\s*['\"]?([A-Za-z0-9_]*full[A-Za-z0-9_]*)", _strip_yaml_comment(ln))
        if fm:
            full_dict_name = fm.group(1)
            break

    default_yaml_text = _decode_text(raw_core["default.yaml"], "default.yaml") if "default.yaml" in raw_core else ""
    punctuator_lines = _extract_top_level_block_lines(default_yaml_text, "punctuator") if default_yaml_text else []
    extra_schemas = tuple(
        sid for sid in _extract_schema_list_from_custom(default_custom_text) if sid != schema_id
    )

    prism_omitted, bin_notes = _validate_and_filter_prebuilt_bins(raw_core, dictionary_name)

    return SourceBundle(
        core_files=MappingProxyType(raw_core),
        squirrel_custom_text=squirrel_custom_text,
        schema_version=_extract_schema_version(schema_text),
        squirrel_text=squirrel_text,
        schema_id=schema_id,
        dictionary_name=dictionary_name,
        opencc_config=opencc_config,
        full_dict_name=full_dict_name,
        extra_schema_ids=extra_schemas,
        punctuator_block=tuple(punctuator_lines),
        prism_omitted_in_source=prism_omitted,
        bin_notes=tuple(bin_notes),
    )


# ---------------------------------------------------------------------------
# Squirrel 配色解析（支持扁平键/嵌套 YAML/行内 flow、引号色值；仅接受 6 位 BGR）
# ---------------------------------------------------------------------------

def _parse_color_map_from_block(lines: Sequence[str], start_idx: int, parent_indent: int) -> Dict[str, str]:
    """从 metro 键所在行之后提取其直属字段（遇到缩进 <= parent_indent 的非注释行结束）。"""
    found: Dict[str, str] = {}
    for raw in lines[start_idx + 1:]:
        s = _strip_yaml_comment(raw).strip()
        if not s:
            continue
        ind = _indent_of(raw)
        if ind <= parent_indent and not raw.lstrip().startswith("#"):
            break
        m = re.match(
            r"^([a-z0-9_]+)\s*:\s*['\"]?(0x[0-9a-fA-F]{6})['\"]?(?:\s|$)",
            s,
        )
        if m and m.group(1) in DEFAULT_METRO_COLORS:
            found[m.group(1)] = m.group(2).lower()
    return found


def _parse_metro_from_text(text: str) -> Dict[str, str]:
    """从一份 squirrel yaml/custom yaml 文本中提取 metro 配色块（忽略注释与非 metro 子块）。"""
    result: Dict[str, str] = {}
    if not text:
        return result
    lines = text.splitlines()
    # 维护缩进栈，确保嵌套 metro 必须是 preset_color_schemes 的直接子键
    stack: List[Tuple[int, str]] = []
    for i, raw in enumerate(lines):
        stripped_raw = raw.strip()
        if not stripped_raw or stripped_raw.startswith("#"):
            continue
        clean = _strip_yaml_comment(raw).rstrip()
        s = clean.strip()
        ind = _indent_of(clean)
        while stack and stack[-1][0] >= ind:
            stack.pop()

        m = re.match(r'^["\']?([^"\':]+)["\']?\s*:\s*(.*)$', s)
        if not m:
            continue
        key, val = m.group(1).strip(), m.group(2).strip()

        # 行内 flow 写法："preset_color_schemes/metro": { back_color: 0x123456 }
        flow_pairs: List[str] = []
        if key in ("preset_color_schemes/metro", "preset_color_schemes") and val.startswith("{") and val.endswith("}"):
            flow_pairs = [p.strip() for p in val[1:-1].split(",") if p.strip()]
            if key == "preset_color_schemes":
                # 处理 preset_color_schemes: { metro: {...} }
                for pair in flow_pairs:
                    km = re.match(r'^["\']?metro["\']?\s*:\s*\{(.*)\}$', pair)
                    if km:
                        for sub in km.group(1).split(","):
                            _merge_flow_color(sub, result)
            else:
                for pair in flow_pairs:
                    _merge_flow_color(pair, result)
            continue

        if key == "preset_color_schemes/metro":
            result.update(_parse_color_map_from_block(lines, i, ind))
            stack.append((ind, "preset_color_schemes/metro"))
        elif key == "preset_color_schemes":
            stack.append((ind, "preset_color_schemes"))
        elif key == "metro" and stack and stack[-1][1] == "preset_color_schemes":
            result.update(_parse_color_map_from_block(lines, i, ind))
            stack.append((ind, "metro"))
        else:
            stack.append((ind, key))
    return result


def _merge_flow_color(pair: str, out: Dict[str, str]) -> None:
    m = re.match(r"^([a-z0-9_]+)\s*:\s*['\"]?(0x[0-9a-fA-F]{6})['\"]?$", pair.strip())
    if m and m.group(1) in DEFAULT_METRO_COLORS:
        out[m.group(1)] = m.group(2).lower()


def parse_squirrel_metro_colors(
    squirrel_custom_text: str, squirrel_yaml_text: str = ""
) -> Dict[str, str]:
    """合并 squirrel.yaml 与 squirrel.custom.yaml 中的 metro 色板（custom 覆盖默认，缺失回退安全色板）。"""
    colors = dict(DEFAULT_METRO_COLORS)
    colors.update(_parse_metro_from_text(squirrel_yaml_text))
    colors.update(_parse_metro_from_text(squirrel_custom_text))
    return colors


# ---------------------------------------------------------------------------
# 各平台补丁生成
# ---------------------------------------------------------------------------

def render_default_custom_yaml(
    spec: PlatformSpec,
    schema_id: str = "flypy",
    extra_schema_ids: Sequence[str] = (),
    punctuator_block: Sequence[str] = (),
) -> str:
    """生成目标平台的 default.custom.yaml。

    - `schema_list`：在共享 default.yaml（0.40/0.50）替换源包 default.yaml（0.38）后，
      通过 auto-patch 确保主方案仍被启用（列表整体替换，符合干净目录基线）。
    - `punctuator`：保留源包 default.yaml 的标点映射，防止被前端共享标点配置顶掉。
    - 桌面端 `ascii_composer` 逐键补丁：不截断默认快捷键表，保留 Eisu_toggle 等设置。
    """
    schemas: List[str] = []
    for sid in (schema_id, *extra_schema_ids):
        if re.fullmatch(r"[A-Za-z0-9_-]+", sid) and sid not in schemas:
            schemas.append(sid)

    lines = [
        f"# Rime 全局自定义补丁（{spec.os_name} - {spec.frontend_name}）",
        "customization:",
        f"  distribution_code_name: {spec.distribution_code_name}",
        "patch:",
        "  schema_list:",
    ]
    lines.extend(f"    - schema: {sid}" for sid in schemas)

    if punctuator_block:
        lines.extend(["", "  # 保留小鹤源包的定制标点映射（避免被高版本共享 default.yaml 替换）"])
        if len(punctuator_block) == 1 and punctuator_block[0].startswith("@INLINE@ "):
            lines.append(f"  punctuator: {punctuator_block[0][len('@INLINE@ '):]}")
        else:
            lines.append("  punctuator:")
            for raw in punctuator_block:
                lines.append(("  " + raw) if raw.strip() else "")

    if not spec.is_mobile:
        lines.extend([
            "",
            "  # 中西文切换策略（逐键补丁，保留默认翻页快捷键与 Eisu_toggle 等设置）",
            "  ascii_composer/good_old_caps_lock: true",
            "  ascii_composer/switch_key/Caps_Lock: noop",
            "  ascii_composer/switch_key/Shift_L: commit_code",
            "  ascii_composer/switch_key/Shift_R: noop",
            "  ascii_composer/switch_key/Control_L: noop",
            "  ascii_composer/switch_key/Control_R: noop",
        ])

    return "\n".join(lines) + "\n"


def _render_metro_color_scheme(colors: Mapping[str, str]) -> str:
    lines = [
        '  "preset_color_schemes/metro":',
        '    name: "metro"',
        '    author: "flypy.cc"',
    ]
    for src_key in _METRO_COLOR_FIELDS:
        out_key = SQUIRREL_TO_WEASEL_COLOR_KEY.get(src_key, src_key)
        lines.append(f"    {out_key}: {colors[src_key]}")
    return "\n".join(lines)


def render_weasel_custom_yaml(colors: Mapping[str, str], schema_version: str) -> str:
    """将 metro 色板移植为 Weasel 配置（字号使用 Windows 预设 14/12，色值来自源包）。"""
    return (
        "# Windows 小狼毫（Weasel）外观与配色补丁\n"
        f"# 自动移植自 macOS 鼠须管 squirrel 配置（方案版本：{schema_version}）\n"
        "# 注意：Rime 配色使用 24 位 BGR 顺序（0xBBGGRR），首选编号色键名为 hilited_label_color\n"
        "customization:\n"
        "  distribution_code_name: Weasel\n"
        '  generator: "flypy-rime-cross-platform"\n'
        "patch:\n"
        '  "style/color_scheme": metro\n'
        '  "style/horizontal": true\n'
        '  "style/inline_preedit": true\n'
        '  "style/font_face": "Microsoft YaHei, Segoe UI Emoji"\n'
        '  "style/font_point": 14\n'
        '  "style/label_font_point": 12\n'
        '  "style/layout/border_width": 1\n'
        '  "style/layout/corner_radius": 6\n'
        '  "style/layout/margin_x": 8\n'
        '  "style/layout/margin_y": 8\n'
        '  "style/layout/candidate_spacing": 12\n'
        '  "style/layout/hilite_padding": 4\n'
        '  "style/layout/hilite_spacing": 4\n'
        f"{_render_metro_color_scheme(colors)}\n"
    )


# ---------------------------------------------------------------------------
# Lua 与词库补丁（容错匹配缩进/CRLF；忽略纯注释行；幂等判断不被注释欺骗）
# ---------------------------------------------------------------------------

def _strip_lua_comments(text: str) -> str:
    """移除 Lua 行注释与 --[[...]]/--[=[...]=] 块注释，严格保留字节索引与换行位置（不碰字符串字面量）。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    out: List[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in ("'", '"'):
            quote = ch
            start = i
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == quote or text[i] == "\n":
                    i += 1
                    break
                i += 1
            out.append(text[start:i])
            continue
        if text.startswith("--", i):
            m = re.match(r"\[(=*)\[", text[i + 2:])
            if m:
                close = "]" + m.group(1) + "]"
                body_start = i + 2 + m.end()
                end_idx = text.find(close, body_start)
                seg_end = n if end_idx == -1 else end_idx + len(close)
                seg = text[i:seg_end]
                out.append("".join(c if c == "\n" else " " for c in seg))
                i = seg_end
            else:
                nl = text.find("\n", i)
                end_idx = n if nl == -1 else nl
                out.append(" " * (end_idx - i))
                i = end_idx
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _non_comment_code_lines(text: str) -> List[str]:
    return [ln for ln in _strip_lua_comments(text).splitlines() if ln.strip()]


def _normalize_lf(raw: bytes) -> bytes:
    text = _decode_text(raw, "lua")
    return text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")


def patch_windows_lua_filter(raw_lua: bytes) -> bytes:
    """修补 add_word_filter.lua 对 Windows 反斜杠路径的判断（幂等、忽略注释行）。"""
    text = _normalize_lf(raw_lua).decode("utf-8")
    new_marker = r'dir:sub(-1) ~= "\\"'
    if any(new_marker in ln for ln in _non_comment_code_lines(text)):
        return text.encode("utf-8")

    line_re = re.compile(
        r'^(?P<indent>[ \t]*)if\s+dir:sub\s*\(\s*-1\s*\)\s*~=\s*(["\'])/\2'
        r'\s+then\s+dir\s*=\s*dir\s*\.\.\s*(["\'])/\3\s+end',
        re.M,
    )
    matches = list(line_re.finditer(_strip_lua_comments(text)))
    if len(matches) != 1:
        raise ConversionError(
            f"add_word_filter.lua 的路径分隔符判断应匹配 1 处代码，实际 {len(matches)} 处。"
        )
    m = matches[0]
    indent = m.group("indent")
    replacement = (
        indent + r'if dir:sub(-1) ~= "/" and dir:sub(-1) ~= "\\" then dir = dir .. "/" end'
    )
    out = text[:m.start()] + replacement + text[m.end():]
    return out.encode("utf-8")


def patch_calculator_lua(raw_lua: bytes) -> bytes:
    """修补 calculator_translator.lua：兼容 Lua 5.1（loadstring）与 5.2+（load），pcall 防崩。"""
    text = _normalize_lf(raw_lua).decode("utf-8")
    code_text = "\n".join(_non_comment_code_lines(text))
    if (
        "pcall(chunk)" in code_text
        and "local loader = loadstring or load" in code_text
        and "pcall(loader," in code_text
    ):
        return text.encode("utf-8")

    clean_text = _strip_lua_comments(text)
    lines = text.split("\n")
    clean_lines = clean_text.split("\n")
    idx_hits: List[Tuple[int, int]] = []
    load_line_re = re.compile(
        r'^[ \t]*local\s+result\s*=\s*load\s*\(\s*["\']return\s*["\']\s*\.\.\s*expe\s*\)\s*\(\s*\)'
    )
    guard_re = re.compile(r"^[ \t]*if\s+result\s*==\s*nil\s+then\s+return\s+end")
    for i, ln in enumerate(clean_lines):
        lm = load_line_re.match(ln)
        if not lm or clean_lines[i][lm.end():].strip():
            continue
        j = i + 1
        while j < len(clean_lines) and not clean_lines[j].strip():
            j += 1
        gm = guard_re.match(clean_lines[j]) if j < len(clean_lines) else None
        if gm and not clean_lines[j][gm.end():].strip():
            idx_hits.append((i, j))

    if len(idx_hits) != 1:
        raise ConversionError(f"calculator_translator.lua 求值片段应匹配 1 处代码，实际 {len(idx_hits)} 处。")

    start, end = idx_hits[0]
    indent_m = re.match(r"^([ \t]*)", lines[start])
    indent = indent_m.group(1) if indent_m else "  "
    replacement = [
        f"{indent}local loader = loadstring or load",
        f'{indent}local ok_l, chunk = pcall(loader, "return " .. expe)',
        f"{indent}if not ok_l or not chunk then return end",
        f"{indent}local ok, result = pcall(chunk)",
        f"{indent}if not ok or result == nil then return end",
    ]
    for src_idx, dst_idx in ((start, 0), (end, len(replacement) - 1)):
        comment_part = lines[src_idx][len(clean_lines[src_idx].rstrip()):].strip()
        if comment_part.startswith("--") and not re.match(r"--\[=*\[", comment_part):
            replacement[dst_idx] += "  " + comment_part
    new_lines = lines[:start] + replacement + lines[end + 1:]
    return "\n".join(new_lines).encode("utf-8")


def clean_user_dict_txt(filename: str, raw: bytes) -> bytes:
    """删除 TSV 首列（词条）为空的坏行；仅在确认安全时补回源包丢失的全角单引号词条。

    保留合法的 U+3000 全角空格词条与未修改文件的原始字节。
    """
    text = _decode_text(raw, filename).replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    has_quote_ofbd = any(ln.startswith("＇\tofbd") for ln in lines)

    out: List[str] = []
    changed = text.encode("utf-8") != raw  # BOM 或换行符归一化也算修改
    for line in lines:
        if line and not line.lstrip().startswith("#"):
            first = line.split("\t", 1)[0]
            if filename == "flypy_sys.txt" and not has_quote_ofbd and line == "\tofbd\t69":
                # 仅当文件中还没有 ＇\tofbd 词条时补回，避免未来官方改权重后制造重复
                line = "＇\tofbd\t69"
                changed = True
            elif first == "":
                changed = True
                continue
        out.append(line)
    return "\n".join(out).encode("utf-8") if changed else raw


# ---------------------------------------------------------------------------
# OpenCC 自包含资源（用户目录 opencc/ 优先级高于共享目录，四端一致生效）
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def load_opencc_assets() -> Dict[str, bytes]:
    """读取仓库内随附的 s2hk.json 成套 OpenCC 数据，并自检引用闭包完整。"""
    if not OPENCC_ASSETS_DIR.is_dir():
        raise ConversionError(f"缺少仓库内 OpenCC 资源目录：{OPENCC_ASSETS_DIR}")
    assets: Dict[str, bytes] = {}
    for p in sorted(OPENCC_ASSETS_DIR.iterdir()):
        if p.is_file() and (p.name == "LICENSE.txt" or p.suffix in (".json", ".ocd2")):
            assets[f"opencc/{p.name}"] = p.read_bytes()
    if "opencc/s2hk.json" not in assets:
        raise ConversionError("仓库 OpenCC 资源缺少 s2hk.json。")
    cfg = json.loads(assets["opencc/s2hk.json"].decode("utf-8"))

    referenced: Set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "file" and isinstance(v, str):
                    referenced.add(v)
                else:
                    walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(cfg)
    missing = sorted(r for r in referenced if f"opencc/{r}" not in assets)
    if missing:
        raise ConversionError(f"仓库 OpenCC s2hk.json 引用的词典缺失：{', '.join(missing)}")
    return assets


def _is_has_meaningful_tsv_entry(raw: bytes, label: str) -> bool:
    text = _decode_text(raw, label)
    return any(
        ln.strip() and not ln.lstrip().startswith("#")
        for ln in text.replace("\r\n", "\n").splitlines()
    )


# ---------------------------------------------------------------------------
# 各平台安装说明与 Release Notes
# ---------------------------------------------------------------------------

def render_platform_readme(
    spec: PlatformSpec,
    schema_version: str,
    full_code_enabled: bool,
    schema_id: str = "flypy",
    full_dict_name: str = "flypy_full",
    expect_opencc: bool = True,
    opencc_config_name: str = "s2hk.json",
) -> str:
    """按「备份 -> 清空用户目录 -> 解压放入根层 -> 重新部署」基线编写安装说明。"""
    mode_note = (
        f"已开启「全码字（初学模式）」（本包已启用全码字词库 {full_dict_name}）。"
        if full_code_enabled
        else f"默认为「熟手模式」（未启用全码字 {full_dict_name}；如需初学全码字，请使用 --enable-full-code 构建的包）。"
    )
    opencc_note = (
        "- 已内置 opencc/s2hk.json 成套数据（用户目录 opencc/ 优先加载，四端简繁转换开箱即用）。"
        if expect_opencc
        else f"- 方案 OpenCC 配置为 {opencc_config_name}，未附带额外 OpenCC 数据（请确保前端共享目录提供对应配置与词典）。"
    )
    common_adapt = (
        "【本包适配说明】\n"
        "- 原样保留引擎码表与词库；部署时 table/reverse 直接复用，Prism 若与目标端 librime 版本不符会自动重建。\n"
        f"- 剔除 Squirrel 专属配置与 macOS 编译缓存；default.custom.yaml 通过 schema_list 启用 {schema_id}"
        "（反查依赖由方案 dependencies 自动编译），并保留源包定制标点。\n"
        f"{opencc_note}\n"
        f"- {mode_note}\n"
    )

    guides: Dict[str, str] = {
        "weasel": (
            "小鹤音形 Rime 配置包 - Windows 小狼毫 (Weasel)\n"
            f"方案版本：{schema_version}\n"
            f"适用项目：{spec.repo_url}\n"
            "参考文档：https://rime.im/docs/\n\n"
            "【安装步骤（干净目录部署）】\n"
            "1. 安装新版 Windows 小狼毫（官方发行版已内置 librime-lua；若日期/加词不生效请检查安装包组件）。\n"
            "2. 右键任务栏小狼毫图标 ->「用户文件夹」（默认位置：%APPDATA%\\Rime）。\n"
            "3. 备份提示：清空目录会删除个人词库（*.userdb）、即时加词数据与同步配置，如需保留请先备份！\n"
            "4. 清空该用户目录内容。\n"
            "5. 先解压本 ZIP，把解压出的全部文件和文件夹放进用户目录根层（不要多套一层文件夹）。\n"
            "6. 右键小狼毫图标 ->「重新部署」，等待完成。\n\n"
            "【本包已做的适配】\n"
            "- 移植 metro 配色为 weasel.custom.yaml（首选编号色映射为 Weasel 的 hilited_label_color）。\n"
            "- 修复 Lua 删词遮罩对 Windows 反斜杠路径的兼容（未匹配新版代码时会保留上游原文件并警告）。\n"
            "- 保留桌面端 Shift 切换习惯（commit_code）及 [ / ] 翻页（方案本身已定义，未截断默认快捷键表）。\n"
            f"{common_adapt}"
        ),
        "trime": (
            "小鹤音形 Rime 配置包 - Android 同文输入法 (Trime)\n"
            f"方案版本：{schema_version}\n"
            f"适用项目：{spec.repo_url}\n"
            "参考文档：https://rime.im/docs/\n\n"
            "【重要：先确认 Trime 的存储模式】\n"
            "Trime 3.3.13+ 提供「应用专属存储 (APP_STORAGE)」与「同步外部目录 (EXTERNAL_SYNC)」两种模式"
            "（3.3.0–3.3.12 无此模式，直接使用内部目录）。\n"
            "- 两种模式下 librime 引擎用户目录均为 /sdcard/Android/data/com.osfans.trime/files/rime。\n"
            "- EXTERNAL_SYNC 会在部署/同步前把 SAF 所选外部目录（如 /sdcard/rime）与 files/rime 双向镜像同步："
            "两边都改按修改时间新者胜，任一侧的删除也会传播到另一侧。\n\n"
            "【安装步骤】\n"
            "1. 安装 Trime，打开「同文设置」确认当前存储模式与目录（Android 11+ 普通文件管理器可能进不去 "
            "Android/data，请用 SAF 文件管理器或电脑 USB 操作）。\n"
            "2. 先备份个人词库/同步数据。APP_STORAGE 模式清空 files/rime；EXTERNAL_SYNC 模式清空 SAF 所选外部目录"
            "（勿只清空或混拷其中一侧，以免删除被同步传播或旧文件回流）。\n"
            "3. 先在本地解压本 ZIP，再将解压出的全部内容放入上述目标目录根层（不要多套一层文件夹）。\n"
            "4. 回到同文设置点击「部署」（EXTERNAL_SYNC 会自动同步到引擎目录），等待完成。\n\n"
            "【本包已做的适配】\n"
            "- 不生成 trime.custom.yaml，不修改你的同文键盘/候选窗主题；不触碰前端托管的 shared/ 目录。\n"
            "- 内置 librime-lua 可直接运行日期(orq)/时间(ouj)/计算器/加删词脚本。\n"
            f"{common_adapt}"
        ),
        "fcitx5-android": (
            "小鹤音形 Rime 配置包 - Android 小企鹅输入法 (fcitx5-android)\n"
            f"方案版本：{schema_version}\n"
            f"适用项目：{spec.repo_url}\n"
            "官方 FAQ：https://fcitx5-android.github.io/faq/\n\n"
            "【安装步骤（无需 Root / ADB）】\n"
            "1. 分别安装 fcitx5-android 主程序 APK 与 Rime 插件 APK（org.fcitx.fcitx5.android.plugin.rime），"
            "二者须来自同一发布渠道以保证签名一致（Google Play 与 GitHub/F-Droid 签名不通用）；"
            "然后在设置中启用「中州韵 (Rime)」（插件已内置 librime-lua）。\n"
            "2. 重要前提：Android 系统自带「文件」(DocumentsUI) 不能直接解压 ZIP 到 SAF 目录！"
            "请先在电脑上解压本 ZIP（或用支持 SAF 的第三方解压工具先解压）。\n"
            "3. 打开系统「文件」，左侧边栏选择「小企鹅输入法5」，进入 data/rime/（参考路径："
            f"{spec.default_user_dir}；工作资料场景请走侧边栏入口）。\n"
            "4. 备份需要保留的个人词库后，清空 data/rime/ 旧内容（进入该目录长按选中旧文件删除，或逐个删除）。\n"
            "5. 把已解压的全部文件和文件夹复制到 data/rime/ 根层（不要多套一层文件夹）。\n"
            "6. 在中州韵 (Rime) 设置或状态栏菜单点击「部署 (Deploy)」。\n\n"
            "【本包已做的适配】\n"
            + ("- 无需在内部 usr/share/rime-data 目录做任何改动：opencc/ 随包放在用户目录即可被优先找到。\n" if expect_opencc else "")
            + "- 不含 macOS 专属配置；distribution_code_name 元数据与前端 fcitx-rime 对齐（实际补丁在 patch 段生效）。\n"
            + f"{common_adapt}"
        ),
        "fcitx5-rime": (
            "小鹤音形 Rime 配置包 - Linux Fcitx5-Rime\n"
            f"方案版本：{schema_version}\n"
            f"适用项目：{spec.repo_url}\n"
            "参考文档：https://rime.im/docs/\n\n"
            "【安装步骤】\n"
            "1. 安装 fcitx5 与 fcitx5-rime。强烈建议同时安装 librime-lua 插件包"
            "（发行版包名常为 librime-plugin-lua 或 librime-lua）：没有它主码表仍能打字，"
            "但日期(orq)、时间(ouj)、计算器与即时加删词等 Lua 功能不会生效。\n"
            "2. 先备份个人词库（*.userdb、sync/ 等），再清空用户数据目录：\n"
            "   - 常规安装：~/.local/share/fcitx5/rime/\n"
            "   - Flatpak： ~/.var/app/org.fcitx.Fcitx5/data/fcitx5/rime/\n"
            "3. 先解压本 ZIP，将全部文件和文件夹复制到上述用户目录根层，例如：\n"
            f"   unzip {spec.output_filename} -d ~/.local/share/fcitx5/rime/\n"
            "4. 在 Fcitx5 中选中 Rime，右键状态栏图标点击「重新部署」（或执行 fcitx5-remote -r）。\n\n"
            "【本包已做的适配】\n"
            f"{common_adapt}"
        ),
    }
    return guides[spec.key]


def render_release_notes(
    source_name: str,
    schema_version: str,
    built_specs: Sequence[PlatformSpec],
    checksums_text: str,
    enable_full_code: bool,
    extra_notes: str = "",
    warnings: Sequence[str] = (),
    schema_id: str = "flypy",
    opencc_config_name: str = "s2hk.json",
) -> str:
    mode_label = "初学模式（已启用全码字）" if enable_full_code else "默认熟手模式"
    rows = [
        f"| {s.os_name} | [{s.frontend_name}]({s.repo_url}) | `{s.output_filename}` | `{s.default_user_dir}` |"
        for s in built_specs
    ]
    lines = [
        f"基于 `{source_name}`（小鹤音形方案版本：`{schema_version}`，模式：{mode_label}）转换构建。",
        "",
        "| 平台 | 适用前端 | 下载文件 | 默认用户数据目录 |",
        "| --- | --- | --- | --- |",
        *rows,
        "",
        "### 安装步骤（干净用户目录部署）",
        "1. **先备份**需要保留的个人词库（`*.userdb`、即时加词数据、`sync/` 等）——清空用户目录会删除这些数据。",
        "2. **清空**对应前端的用户数据目录，然后在本机**先解压 ZIP**，将解压出的全部文件与文件夹放进用户目录**根层**（不要多套一层文件夹）。",
        "   - **Trime 3.3.13+ 注意存储模式**：两种模式引擎目录均为 `.../files/rime`；`EXTERNAL_SYNC` 会在部署前把 SAF 外部目录与 `files/rime` 双向镜像同步（删除也会传播），请先备份并只清空、放入 SAF 所选外部目录后再点「部署」。",
        "   - **fcitx5-android 注意**：主程序 APK 与 Rime 插件 APK 须来自同一发布渠道（签名一致）；系统「文件」(DocumentsUI) 不能直接解压 ZIP 到 SAF 目录，请先解压再复制到侧边栏「小企鹅输入法5」的 `data/rime/`。",
        "3. 在输入法菜单或设置中点击 **重新部署**（Trime 叫 **部署**）即可。",
        "",
        "### 说明",
        f"- `default.custom.yaml` 的 `schema_list` 补丁面向干净目录设计（整体设为 `{schema_id}`；方案声明的依赖通过 dependencies 自动编译）。",
        (
            "- 包内已附 `opencc/s2hk.json` 成套词典，简繁转换（桌面 `Ctrl+j`，移动端在方案菜单切换 `simplification`）不依赖各前端共享目录是否齐全；"
            if opencc_config_name == "s2hk.json"
            else f"- 方案 OpenCC 配置为 `{opencc_config_name}`，未附带额外 OpenCC 数据（请确保前端共享目录提供对应配置与词典）；"
        ) + "Trime 不附带 `trime.custom.yaml`，不改动同文主题。",
        "- Linux `fcitx5-rime` 需系统安装 `librime-lua` 插件才能使用日期、计算器与即时加删词；Weasel 与 fcitx5-android 插件、Trime 通常已内置。",
    ]
    if warnings:
        lines.extend(["", "### 构建警告"])
        lines.extend(f"- {w}" for w in warnings)
    lines.extend(["", "### SHA256 校验", "```text", checksums_text.strip(), "```"])
    if extra_notes.strip():
        lines.extend(["", "### 附加说明", extra_notes.strip()])
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# 组装平台文件表
# ---------------------------------------------------------------------------

def _iter_root_tsv_files(files: Mapping[str, bytes]) -> Iterable[str]:
    for name in sorted(files):
        if "/" not in name and name.endswith(".txt"):
            yield name


def build_platform_files(
    bundle: SourceBundle,
    spec: PlatformSpec,
    metro_colors: Mapping[str, str],
    enable_full_code: bool = False,
    strict_patches: bool = False,
    report: Optional[Dict[str, object]] = None,
) -> Dict[str, bytes]:
    """在内存中构造单个平台的完整文件表（路径 -> bytes）。"""
    files: Dict[str, bytes] = dict(bundle.core_files)
    patch_status: Dict[str, str] = {}
    warnings: List[str] = list(bundle.bin_notes)

    # 1) TSV 词库坏行清理（只处理词库 TSV，绝不动说明文档类 .txt）
    tsv_names = {f"{n}.txt" for n in ("flypy_top", "flypy_sys", "flypy_user", bundle.full_dict_name)}
    for name in list(_iter_root_tsv_files(files)):
        if name in tsv_names or "全码字" in name:
            files[name] = clean_user_dict_txt(name, files[name])

    # 2) 全码字（初学/熟手）模式：优先目标英文名文件（若官方已自带），否则中文名文件
    target_full_txt = f"{bundle.full_dict_name}.txt"
    candidates = [target_full_txt, "flypy_full全码字.txt"]
    candidates.extend(
        n for n in _iter_root_tsv_files(files)
        if n not in candidates and ("全码字" in n or "full" in n.lower())
    )
    full_content: Optional[bytes] = None
    for cand in candidates:
        if cand in files and _is_has_meaningful_tsv_entry(files[cand], cand):
            full_content = files[cand]
            break

    if enable_full_code:
        if full_content is None:
            raise ConversionError(
                "已指定 --enable-full-code，但源包中找不到非空的全码字词库（如 flypy_full全码字.txt）。"
            )
        files[target_full_txt] = clean_user_dict_txt(target_full_txt, full_content)
        files.pop("flypy_full全码字.txt", None)
    elif target_full_txt not in files:
        # 源包没有显式提供目标词库时才写占位，绝不覆盖未来官方自带的 flypy_full.txt
        files[target_full_txt] = FULL_CODE_PLACEHOLDER.encode("utf-8")
    else:
        files[target_full_txt] = clean_user_dict_txt(target_full_txt, files[target_full_txt])

    # 3) default.custom.yaml
    files["default.custom.yaml"] = render_default_custom_yaml(
        spec,
        schema_id=bundle.schema_id,
        extra_schema_ids=bundle.extra_schema_ids,
        punctuator_block=bundle.punctuator_block,
    ).encode("utf-8")

    # 4) 自包含 OpenCC s2hk（schema 未改配置名且源包未自带 opencc/s2hk.json 时附带）
    expect_opencc = bundle.opencc_config == "s2hk.json"
    if expect_opencc and "opencc/s2hk.json" not in files:
        files.update(load_opencc_assets())

    # 5) Lua 修复：默认 best-effort（未来官方改动片段时告警保留原文件，不拖死四个平台发布）
    calc_key = "lua/calculator_translator.lua"
    if calc_key in files:
        try:
            original_norm = _normalize_lf(files[calc_key])
            patched = patch_calculator_lua(files[calc_key])
            files[calc_key] = patched
            patch_status["calculator_lua"] = "already_applied" if patched == original_norm else "applied"
        except ConversionError as exc:
            if strict_patches:
                raise
            patch_status["calculator_lua"] = "skipped"
            warnings.append(f"{calc_key} 未应用防崩补丁（保留原文件）：{exc}")
    else:
        patch_status["calculator_lua"] = "missing"

    if spec.key == "weasel":
        files["weasel.custom.yaml"] = render_weasel_custom_yaml(
            metro_colors, bundle.schema_version
        ).encode("utf-8")
        filter_key = "lua/OJC/add_word_filter.lua"
        if filter_key in files:
            try:
                original_norm = _normalize_lf(files[filter_key])
                patched = patch_windows_lua_filter(files[filter_key])
                files[filter_key] = patched
                patch_status["windows_lua_filter"] = (
                    "already_applied" if patched == original_norm else "applied"
                )
            except ConversionError as exc:
                if strict_patches:
                    raise
                patch_status["windows_lua_filter"] = "skipped"
                warnings.append(f"{filter_key} 未应用 Windows 路径补丁（保留原文件）：{exc}")
        else:
            patch_status["windows_lua_filter"] = "missing"

    for w in warnings:
        print(f"WARNING: [{spec.key}] {w}", file=sys.stderr)

    if report is not None:
        report["patches"] = patch_status
        report["warnings"] = warnings
        report["prism_included"] = f"build/{bundle.dictionary_name}.prism.bin" in files
        report["expect_opencc"] = expect_opencc

    files[f"README_{spec.key}.txt"] = render_platform_readme(
        spec, bundle.schema_version, enable_full_code, bundle.schema_id, bundle.full_dict_name,
        expect_opencc=expect_opencc, opencc_config_name=bundle.opencc_config,
    ).encode("utf-8")

    return files


# ---------------------------------------------------------------------------
# 确定性 ZIP 读写与自检
# ---------------------------------------------------------------------------

def write_deterministic_zip(
    files: Mapping[str, bytes],
    output_zip: Path,
    compresslevel: int = 6,
) -> None:
    """原子写出确定性 UTF-8 ZIP（固定排序/时间戳/权限/create_system）。"""
    output_zip = Path(output_zip)
    output_zip.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{output_zip.name}.", suffix=".tmp", dir=output_zip.parent
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel_path in sorted(files.keys()):
                zinfo = zipfile.ZipInfo(filename=rel_path, date_time=DETERMINISTIC_ZIP_TIME)
                zinfo.compress_type = zipfile.ZIP_DEFLATED
                zinfo.create_system = 3
                zinfo.external_attr = 0o100644 << 16
                # writestr 的压缩级别必须通过 compresslevel 形参传入（3.11~3.14 通用）
                zf.writestr(zinfo, files[rel_path], compresslevel=compresslevel)
        os.chmod(tmp_path, 0o644)
        tmp_path.replace(output_zip)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def verify_output_zip(
    zip_path: Path,
    spec: PlatformSpec,
    enable_full_code: bool = False,
    schema_id: str = "flypy",
    full_target_txt: str = "flypy_full.txt",
    expect_opencc: bool = True,
) -> None:
    """内置自检：CRC、无残留垃圾/运行时状态、必含核心项与平台关键配置。"""
    with zipfile.ZipFile(zip_path, "r") as zf:
        bad_entry = zf.testzip()
        if bad_entry is not None:
            raise RuntimeError(f"ZIP CRC 校验失败：{zip_path.name} -> {bad_entry}")

        names = zf.namelist()
        name_set = set(names)
        if len(names) != len(name_set):
            raise RuntimeError(f"输出包存在重复条目：{zip_path.name}")

        for n in names:
            parts = normalize_archive_parts(n)
            rel = "/".join(parts)
            if _is_ignored_entry(parts) or _is_excluded_runtime_path(rel):
                raise RuntimeError(f"检测到不应打包的残留文件：{zip_path.name} -> {n}")

        has_table = any(n.startswith("build/") and n.endswith(".table.bin") for n in names)
        has_dict_yaml = any("/" not in n and n.endswith(".dict.yaml") for n in names)
        required = ["default.custom.yaml", f"README_{spec.key}.txt", full_target_txt]
        missing = [r for r in required if r not in name_set]
        if missing or not (has_table or has_dict_yaml):
            raise RuntimeError(f"输出包缺少必需文件或码表：{zip_path.name} -> {missing}")

        if enable_full_code and zf.read(full_target_txt) == FULL_CODE_PLACEHOLDER.encode("utf-8"):
            raise RuntimeError(f"初学模式输出包的全码字词库为空占位：{zip_path.name}")

        default_custom = zf.read("default.custom.yaml")
        if b"schema_list:" not in default_custom or f"- schema: {schema_id}".encode() not in default_custom:
            raise RuntimeError(f"default.custom.yaml 未通过 schema_list 启用 {schema_id}：{zip_path.name}")
        if expect_opencc and "opencc/s2hk.json" not in name_set:
            raise RuntimeError(f"输出包缺少自包含 opencc/s2hk.json：{zip_path.name}")

        if spec.key == "weasel":
            w = zf.read("weasel.custom.yaml") if "weasel.custom.yaml" in name_set else b""
            if b"preset_color_schemes/metro" not in w:
                raise RuntimeError(f"weasel.custom.yaml 缺少 metro 配色：{zip_path.name}")
            if b"hilited_label_color:" not in w or b"hilited_candidate_label_color:" in w:
                raise RuntimeError(f"weasel.custom.yaml 首选编号色键名错误：{zip_path.name}")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# CLI 辅助与主流程
# ---------------------------------------------------------------------------

def parse_platforms(raw: str) -> List[PlatformSpec]:
    cleaned = raw.strip().lower()
    if cleaned == "all":
        return [PLATFORM_SPECS[k] for k in ALL_PLATFORMS]
    keys = [item.strip() for item in cleaned.split(",") if item.strip()]
    if not keys:
        raise ConversionError("platforms 参数不能为空，请指定 'all' 或有效平台名称。")
    unknown = [k for k in keys if k not in PLATFORM_SPECS]
    if unknown:
        raise ConversionError(
            f"不支持的平台：{', '.join(unknown)}。可选值：{', '.join(ALL_PLATFORMS)}"
        )
    return [PLATFORM_SPECS[k] for k in dict.fromkeys(keys)]


def _sanitize_tag_version(ver: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", ver).strip(".-")
    while ".." in cleaned:
        cleaned = cleaned.replace("..", ".")
    return cleaned or "build"


def resolve_tag_name(requested_tag: str, schema_version: str) -> str:
    tag = requested_tag.strip()
    if not tag:
        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")
        ver = _sanitize_tag_version(schema_version) if schema_version != "unknown" else "build"
        tag = f"v{ver}-{today}"
    invalid = (
        re.fullmatch(r"[A-Za-z0-9._-]+", tag) is None
        or tag.startswith(".")
        or tag.endswith(".")
        or ".." in tag
        or tag.endswith(".lock")
    )
    if invalid:
        raise ConversionError(
            f"非法的 Release 标签名：'{tag}'（仅允许字母、数字、点、下划线与连字符，"
            "不得以点开头/结尾、不得含 '..'、不得以 .lock 结尾）。"
        )
    return tag


def format_platform_table() -> str:
    lines = ["平台Key\t系统\t适用前端\t输出文件\t用户数据目录"]
    for spec in PLATFORM_SPECS.values():
        lines.append(
            f"{spec.key}\t{spec.os_name}\t{spec.frontend_name}\t{spec.output_filename}\t{spec.default_user_dir}"
        )
    return "\n".join(lines)


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="backslashreplace")
            except Exception:
                pass


def _resolve_source_path(value: str) -> Path:
    p = Path(value).expanduser()
    if p.is_file() or p.is_absolute():
        return p
    alt = REPO_ROOT / p
    return alt if alt.is_file() else p


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="将小鹤音形 macOS 鼠须管 ZIP 转换为 Weasel / Trime / fcitx5-android / fcitx5-rime 配置包。"
    )
    parser.add_argument(
        "--source",
        default=DEFAULT_SOURCE_ZIP,
        help=f"源 macOS 鼠须管 ZIP 路径（默认：{DEFAULT_SOURCE_ZIP}；可相对仓库根目录）",
    )
    parser.add_argument("--output", default="dist", help="输出目录（默认：dist）")
    parser.add_argument(
        "--platforms",
        default="all",
        help="目标平台：all 或逗号分隔子集（weasel,trime,fcitx5-android,fcitx5-rime）",
    )
    parser.add_argument(
        "--enable-full-code",
        action="store_true",
        help="开启初学模式（自动将源包全码字词库启用为 flypy_full.txt）",
    )
    parser.add_argument(
        "--strict-patches",
        action="store_true",
        help="严格模式：任何 Lua 补丁未匹配即报错退出（默认仅告警并保留上游原文件）",
    )
    parser.add_argument(
        "--compress-level",
        type=int,
        default=6,
        choices=range(1, 10),
        metavar="1-9",
        help="ZIP 压缩等级（默认：6，兼顾构建速度与体积）",
    )
    parser.add_argument("--tag", default="", help="可选：指定 Release 标签名")
    parser.add_argument("--release-notes", default="", help="可选：附加到 RELEASE_NOTES.md 的自定义说明")
    parser.add_argument("--github-output", default="", help="可选：写入 GitHub Actions GITHUB_OUTPUT 的路径")
    parser.add_argument("--list-platforms", action="store_true", help="列出目标平台后退出")
    parser.add_argument("--version", action="version", version=f"%(prog)s {PROGRAM_VERSION}")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_stdio()
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if args.list_platforms:
        print(format_platform_table())
        return 0

    source_zip = _resolve_source_path(args.source)
    if not source_zip.is_file():
        print(f"ERROR: 找不到源压缩包：{source_zip}", file=sys.stderr)
        return 1

    staging_dir: Optional[Path] = None
    try:
        target_specs = parse_platforms(args.platforms)
        bundle = load_source_bundle(source_zip)
        tag_name = resolve_tag_name(args.tag, bundle.schema_version)
        metro_colors = parse_squirrel_metro_colors(bundle.squirrel_custom_text, bundle.squirrel_text)
        output_dir = Path(args.output)

        print(f"Source archive : {source_zip.name}")
        print(f"Schema version : {bundle.schema_version} (schema_id={bundle.schema_id})")
        print(f"Core entries   : {len(bundle.core_files)} files (loaded once in memory)")
        print(f"Full-code mode : {'ON' if args.enable_full_code else 'OFF'}")
        print(f"Release tag    : {tag_name}")
        for note in bundle.bin_notes:
            print(f"NOTE: {note}")

        output_dir.mkdir(parents=True, exist_ok=True)
        staging_dir = Path(tempfile.mkdtemp(prefix=".flypy-stage-", dir=output_dir))

        checksum_lines: List[str] = []
        artifacts: List[str] = []
        per_platform_report: Dict[str, object] = {}
        all_warnings: List[str] = list(bundle.bin_notes)
        full_target_txt = f"{bundle.full_dict_name}.txt"

        for spec in target_specs:
            report: Dict[str, object] = {}
            platform_files = build_platform_files(
                bundle=bundle,
                spec=spec,
                metro_colors=metro_colors,
                enable_full_code=args.enable_full_code,
                strict_patches=args.strict_patches,
                report=report,
            )
            out_zip = staging_dir / spec.output_filename
            write_deterministic_zip(platform_files, out_zip, compresslevel=args.compress_level)
            verify_output_zip(
                out_zip,
                spec,
                enable_full_code=args.enable_full_code,
                schema_id=bundle.schema_id,
                full_target_txt=full_target_txt,
                expect_opencc=bool(report.get("expect_opencc", True)),
            )
            per_platform_report[spec.key] = report
            for w in report.get("warnings", []):  # type: ignore[union-attr]
                if w not in all_warnings:
                    all_warnings.append(w)

            digest = sha256_file(out_zip)
            size_mib = out_zip.stat().st_size / (1024 * 1024)
            checksum_lines.append(f"{digest}  {out_zip.name}")
            artifacts.append(out_zip.name)
            print(f"  [OK] {spec.key:14s} -> {out_zip.name} ({size_mib:.2f} MiB, sha256={digest[:12]}...)")

        checksums_text = "\n".join(checksum_lines) + "\n"
        (staging_dir / "SHA256SUMS.txt").write_text(checksums_text, encoding="utf-8", newline="\n")

        release_name = f"小鹤音形 Rime 跨平台适配包 ({tag_name})"
        release_notes_md = render_release_notes(
            source_name=source_zip.name,
            schema_version=bundle.schema_version,
            built_specs=target_specs,
            checksums_text=checksums_text,
            enable_full_code=args.enable_full_code,
            extra_notes=args.release_notes,
            warnings=all_warnings,
            schema_id=bundle.schema_id,
            opencc_config_name=bundle.opencc_config,
        )
        (staging_dir / "RELEASE_NOTES.md").write_text(release_notes_md, encoding="utf-8", newline="\n")

        manifest = {
            "generator_version": PROGRAM_VERSION,
            "source_zip": source_zip.name,
            "schema_version": bundle.schema_version,
            "schema_id": bundle.schema_id,
            "tag_name": tag_name,
            "release_name": release_name,
            "enable_full_code": args.enable_full_code,
            "platforms": [spec.key for spec in target_specs],
            "artifacts": artifacts,
            "platform_details": per_platform_report,
            "checksums": {
                line.split()[1]: line.split()[0] for line in checksum_lines
            },
        }
        (staging_dir / "build-manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )

        # 先成功写出外部 github-output（失败则不触碰目标产物目录）
        if args.github_output:
            with open(args.github_output, "a", encoding="utf-8") as fh:
                fh.write(f"tag={tag_name}\n")
                fh.write(f"release_name={release_name}\n")
                fh.flush()
                os.fsync(fh.fileno())

        # 带备份回滚的发布：任一替换失败恢复全部被覆盖/清理的旧文件，保持目录前后一致
        backup_dir = staging_dir / ".backup"
        backup_dir.mkdir()
        staged_files = sorted(p for p in staging_dir.iterdir() if p.is_file())
        staged_names = {p.name for p in staged_files}
        targets_to_backup = {
            p for p in output_dir.iterdir()
            if p.is_file() and (p.name in staged_names or p.name.startswith("flypy-rime-"))
        }
        backed_up: List[Tuple[Path, Path]] = []
        published: List[Path] = []
        try:
            for old_path in sorted(targets_to_backup, key=lambda p: p.name):
                bpath = backup_dir / old_path.name
                os.replace(old_path, bpath)
                backed_up.append((bpath, old_path))
            for staged in staged_files:
                dest = output_dir / staged.name
                os.replace(staged, dest)
                published.append(dest)
        except BaseException:
            for dest in reversed(published):
                dest.unlink(missing_ok=True)
            for bpath, orig in reversed(backed_up):
                if bpath.exists():
                    os.replace(bpath, orig)
            raise
    except EXPECTED_ERRORS as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        if staging_dir is not None and staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)

    print(f"\nDone: {len(target_specs)} package(s) verified in {output_dir.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
