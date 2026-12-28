#!/usr/bin/env python3
"""小鹤音形 Rime 跨平台配置转换器（第一性原理 / 费曼版）。

把这个脚本想成一台「翻译机」：读进来 macOS 鼠须管（Squirrel）的配置包，
吐出来 Windows 小狼毫（Weasel）、Android 同文（Trime）、Android 小企鹅
（fcitx5-android）、Linux 小企鹅（fcitx5-rime）能直接用的四份配置包。

【第一性原理：为什么换平台不等于重写输入法？】
Rime 的架构有一条很硬的分界线——

    引擎层（librime，跨平台完全相同）
      *.schema.yaml         方案定义
      build/*.bin           预编译码表（小鹤音形不提供明文 dict，这就是字典本体）
      *.txt / *.dict.yaml   词库
      lua/、rime.lua        Lua 扩展
      default.yaml          基础默认配置
    外壳层（操作系统 / 前端的私有部分）
      Squirrel: squirrel.yaml / squirrel.custom.yaml
      Weasel:   weasel.custom.yaml
      其余:     只需要一份 default.custom.yaml 的通用补丁

引擎不认识「操作系统」，它只认识码表和规则。所以一份 macOS 的 Rime 配置，
在 Windows / Android / Linux 上仍然能跑，缺的只是那层「外壳配置」。
于是转换只剩三件事：

  ① 原封不动保留引擎层（尤其 build/flypy.{prism,reverse,table}.bin）；
  ② 删掉 macOS 专有的 squirrel*.yaml 和 __MACOSX / .DS_Store 之类的垃圾；
  ③ 按目标前端写一份最小的 *.custom.yaml 补丁（Weasel 再移植 metro 配色，
     并修一处 Lua 在 Windows 下的路径判断）。

【费曼检查】
  · 删掉 build/*.bin → 没有可读的字典，打不出字。所以它必须原样保留。
  · 留下 squirrel.yaml → 别的平台多一份不认识的外壳配置。所以必须剔除。
  · 改别的东西 → 改得越少，越不容易出错；只写「差异」。

【不变量（读代码时请拿它对照）】
  · 内存一次性读取：源 ZIP 只读一次，四个平台共用同一份 bytes（拷贝的只是引用）。
  · 确定性可复现：固定排序 / 时间戳 / 权限 / create_system => 相同输入同一 SHA256（同 Python / zlib 版本）。
  · 先验后写：源包先做必需文件校验，写出的包立刻 testzip + 必含/禁含复核。
  · 失败要早、要清楚：可预期错误 → ``ERROR: ...`` + 退出码 1，不打印整段 traceback。

本地用法：
    python3 scripts/convert.py --source "小鹤音形“鼠须管”for macOS.zip" --output dist
    python3 scripts/convert.py --list-platforms
    python3 scripts/convert.py --help
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

PROGRAM_VERSION = "2.1.1"

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SOURCE_ZIP = "小鹤音形“鼠须管”for macOS.zip"

# 固定 ZIP 时间戳（2026-01-01 00:00:00），确保相同输入总是生成完全一致的 SHA256
DETERMINISTIC_ZIP_TIME: Tuple[int, int, int, int, int, int] = (2026, 1, 1, 0, 0, 0)

# 仅 macOS 鼠须管使用的前端配置文件，非 macOS 平台必须剔除
SQUIRREL_ONLY_FILES = frozenset({
    "squirrel.yaml",
    "squirrel.custom.yaml",
})

# 压缩包中常见的操作系统垃圾文件/目录，打包时一律过滤
IGNORED_BASENAMES = frozenset({
    ".DS_Store",
    "Thumbs.db",
    "desktop.ini",
})

# 必需的核心资产清单。
# 小鹤音形不分发明文 flypy.dict.yaml —— build/*.bin 就是预编译好的字典，丢了就打不了字。
# 下面这些文件被 flypy.schema.yaml / flypydz.schema.yaml 引用；缺一个都会让某项功能静默失效。
REQUIRED_CORE_FILES: Tuple[str, ...] = (
    "build/flypy.prism.bin",
    "build/flypy.reverse.bin",
    "build/flypy.table.bin",
    "default.yaml",
    "flypy.schema.yaml",
    "flypydz.schema.yaml",
    "flypydz.dict.yaml",
    "rime.lua",
    "lua/calculator_translator.lua",
    "lua/OJC/add_word.lua",
    "lua/OJC/add_word_filter.lua",
    "flypy_top.txt",
    "flypy_sys.txt",
    "flypy_user.txt",
    "flypy_full全码字.txt",
)

# 防 zip 炸弹的硬上限：正常源包只有 25 条目录项 / ~6.1 MiB 未压缩，余量非常充足
MAX_ZIP_ENTRIES = 10_000
MAX_UNCOMPRESSED_BYTES = 256 * 1024 * 1024

# flypy.schema.yaml 的 stabledb 词表引用了 flypy_full；熟手模式用仅含注释头的占位文件，
# 既消除 librime "stabledb 'flypy_full' does not exist" 告警，又能在覆盖安装时干净关闭初学模式。
FULL_CODE_PLACEHOLDER = (
    "# coding: utf-8\n"
    "# 熟手模式：全码字未启用（本文件为占位词库，避免覆盖安装后残留初学模式词条）。\n"
    "# 如需启用全码字，请使用 --enable-full-code 生成的配置包，或把 flypy_full全码字.txt 内容复制到本文件后重新部署。\n"
)
USER_DICT_TXT_FILES = (
    "flypy_top.txt",
    "flypy_sys.txt",
    "flypy_user.txt",
    "flypy_full全码字.txt",
)

# 小鹤默认 metro 配色兜底值（Rime 使用 24 位 BGR 十六进制，而非 RGB）
DEFAULT_METRO_COLORS: Dict[str, str] = {
    "name": "metro",
    "author": "flypy.cc",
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

# 写进 weasel.custom.yaml 的 metro 配色字段顺序（保持稳定输出）
_METRO_COLOR_FIELDS: Tuple[str, ...] = (
    "back_color",
    "border_color",
    "text_color",
    "hilited_text_color",
    "hilited_back_color",
    "hilited_candidate_text_color",
    "hilited_candidate_back_color",
    "hilited_candidate_label_color",
    "hilited_comment_text_color",
    "candidate_text_color",
    "candidate_back_color",
    "label_color",
    "comment_text_color",
)


@dataclass(frozen=True)
class PlatformSpec:
    """描述一个目标前端平台的元信息（数据驱动，消除分支重复）。"""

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
        # Trime 3.3.12+ 把用户数据挪到 app 专属存储；旧版才可能是 /sdcard/rime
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
    """单次解析源 ZIP 后在内存中持有的不可变核心资产。"""

    core_files: Mapping[str, bytes]
    squirrel_custom_text: str
    schema_version: str


class ConversionError(ValueError):
    """可预期的输入/归档错误：main() 会捕获它，给出一行中文提示并返回 1。"""


# ---------------------------------------------------------------------------
# ZIP 文件名与路径
# ---------------------------------------------------------------------------

def decode_zip_filename(info: zipfile.ZipInfo) -> str:
    """安全解码 ZIP 条目文件名。

    背景：Windows / macOS 混合打包的中文 ZIP 常出现「没置 UTF-8 标志位 0x800」的条目。
    这时 zipfile 会按 cp437 把原始字节解成乱码；我们要把它还原回来。

    但还有另一种情况（Python 3.14 会走到）：压缩包带了 Info-ZIP 的
    「Unicode Path Extra Field (0x7075)」，zipfile 已经把中文名修好，此时无法再编码回 cp437。
    注意不能仅凭 filename != orig_filename 判断 0x7075：Windows 上 zipfile 会把反斜杠
    替换成正斜杠导致两者不等，但文件名仍是 cp437 乱码，仍需恢复 UTF-8。
    """
    if info.flag_bits & 0x800:
        # 规范写法：文件名本身就是 UTF-8
        return info.filename

    try:
        raw = info.filename.encode("cp437")
    except UnicodeEncodeError:
        # 含非 cp437 字符：zipfile 已按 0x7075 或自身规则解码出正常 Unicode 文件名
        return info.filename

    # 依次尝试 UTF-8（现在最常见）与 GB18030（GBK 的超集，兼容老 Windows 打包）
    for encoding in ("utf-8", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return info.filename


def normalize_archive_parts(raw_name: str) -> Tuple[str, ...]:
    """规范化 ZIP 路径并防御 Zip-Slip（禁止绝对路径与 `..` 路径穿越）。"""
    normalized = raw_name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise ConversionError(f"Unsafe absolute path in ZIP archive: {raw_name}")
    parts = tuple(p for p in normalized.split("/") if p not in ("", "."))
    if any(p == ".." for p in parts):
        raise ConversionError(f"Unsafe path traversal in ZIP archive: {raw_name}")
    return parts


def _is_ignored_entry(parts: Tuple[str, ...]) -> bool:
    """判断是不是 macOS 打包残留（__MACOSX、._ 资源叉、.DS_Store 等）。"""
    if "__MACOSX" in parts:
        return True
    if parts[-1] in IGNORED_BASENAMES:
        return True
    # 任意以 . 开头的路径段：.DS_Store、AppleDouble 的 ._xxx 资源叉等
    return any(p.startswith(".") for p in parts)


# ---------------------------------------------------------------------------
# 源 ZIP 解析
# ---------------------------------------------------------------------------

_VERSION_RE = re.compile(r"^[ \t]+version:[ \t]*[\"']?([^\"'\s#]+)", re.MULTILINE)


def _extract_schema_version(schema_text: str) -> str:
    """从 flypy.schema.yaml 的 `schema:` 块里取 version；取不到回退 unknown。"""
    m = _VERSION_RE.search(schema_text)
    return m.group(1).strip() if m else "unknown"


def load_source_bundle(zip_path: Path) -> SourceBundle:
    """单次读取源 ZIP 到内存，定位 rime 根目录，分离跨平台核心资产与 squirrel 原文。

    第一性原理：「转换」的输入是什么？是 rime 目录下的每一份文件。
    我们只读一次（源包 ~6.1 MiB），之后所有平台都共享这份 bytes 字典。
    """
    entries: Dict[Tuple[str, ...], bytes] = {}

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ConversionError(
                f"源压缩包条目过多（{len(infos)} > {MAX_ZIP_ENTRIES}），拒绝读取。"
            )
        total_uncompressed = sum(info.file_size for info in infos)
        if total_uncompressed > MAX_UNCOMPRESSED_BYTES:
            raise ConversionError(
                f"源压缩包未压缩体积过大（{total_uncompressed} > {MAX_UNCOMPRESSED_BYTES}），拒绝读取。"
            )
        for info in infos:
            if info.is_dir():
                continue
            decoded = decode_zip_filename(info)
            if decoded.endswith("/"):
                continue
            parts = normalize_archive_parts(decoded)
            if not parts or _is_ignored_entry(parts):
                continue
            if info.flag_bits & 0x1:
                raise ConversionError(f"源压缩包包含加密条目，拒绝处理：{'/'.join(parts)}")
            mode = info.external_attr >> 16
            if info.create_system == 3 and mode and stat.S_ISLNK(mode):
                raise ConversionError(f"源压缩包包含符号链接，拒绝处理：{'/'.join(parts)}")
            if parts in entries:
                raise ConversionError(f"源压缩包存在重复条目：{'/'.join(parts)}")
            # 传 ZipInfo 对象读取，避免再按名字查一次 NameToInfo（也避开重名歧义）
            entries[parts] = zf.read(info)

    # 找 rime 根目录：flypy.schema.yaml 所在目录的上一级路径前缀
    candidates = sorted({p[:-1] for p in entries if p[-1] == "flypy.schema.yaml"})
    if not candidates:
        raise FileNotFoundError(
            f"在源压缩包中未找到 'flypy.schema.yaml'：{zip_path}。请确认压缩包为小鹤音形 Rime 配置包。"
        )
    if len(candidates) > 1:
        raise ConversionError(
            "源压缩包中存在多个 flypy.schema.yaml，无法确定唯一的 Rime 根目录："
            + " ; ".join("/".join(c) for c in candidates)
        )

    rime_prefix = candidates[0]
    prefix_len = len(rime_prefix)
    core_files: Dict[str, bytes] = {}
    squirrel_custom_text = ""

    for parts, data in entries.items():
        if parts[:prefix_len] != rime_prefix:
            continue
        rel_parts = parts[prefix_len:]
        if not rel_parts:
            continue
        rel_path = "/".join(rel_parts)

        if rel_path == "squirrel.custom.yaml":
            squirrel_custom_text = data.decode("utf-8", errors="replace")
            continue
        if rel_path in SQUIRREL_ONLY_FILES:
            continue

        core_files[rel_path] = data

    # 核心完整性前置校验：缺少任一关键文件立即快速失败（Fail-Fast）
    missing = [req for req in REQUIRED_CORE_FILES if req not in core_files]
    if missing:
        raise FileNotFoundError(
            f"源压缩包缺少必要的 Rime 核心文件：{', '.join(missing)}"
        )

    schema_text = core_files["flypy.schema.yaml"].decode("utf-8", errors="replace")

    return SourceBundle(
        core_files=MappingProxyType(core_files),
        squirrel_custom_text=squirrel_custom_text,
        schema_version=_extract_schema_version(schema_text),
    )


# ---------------------------------------------------------------------------
# 配色解析与各平台补丁生成
# ---------------------------------------------------------------------------

def _strip_yaml_comment(line: str) -> str:
    """去掉行尾未加引号的 # 注释（色值本身不含 #）。"""
    idx = line.find("#")
    return line[:idx] if idx >= 0 else line


def parse_squirrel_metro_colors(squirrel_custom_text: str) -> Dict[str, str]:
    """只在 metro 配色作用域内提取色值，支持扁平键与嵌套 YAML 两种写法。

    支持源包实际的扁平补丁键 `"preset_color_schemes/metro":`，也兼容标准嵌套写法
    `preset_color_schemes:` 下的 `metro:` 子块。缺失字段回退到默认 metro 色板。
    """
    colors = dict(DEFAULT_METRO_COLORS)
    if not squirrel_custom_text:
        return colors

    metro_indent: Optional[int] = None
    schemes_indent: Optional[int] = None

    for raw_line in squirrel_custom_text.splitlines():
        line = _strip_yaml_comment(raw_line).rstrip()
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        indent = len(line) - len(line.lstrip(" "))

        if schemes_indent is not None:
            if indent <= schemes_indent:
                schemes_indent = None
            elif re.match(r'^["\']?metro["\']?\s*:\s*$', stripped):
                metro_indent = indent
                schemes_indent = None
                continue

        if metro_indent is not None:
            if indent <= metro_indent:
                metro_indent = None
            else:
                m = re.match(r"^([a-z0-9_]+)\s*:\s*(0x[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?)\b", stripped)
                if m and m.group(1) in colors:
                    colors[m.group(1)] = m.group(2).lower()
                continue

        if re.match(r'^["\']?preset_color_schemes/metro["\']?\s*:', stripped):
            metro_indent = indent
        elif re.match(r'^["\']?preset_color_schemes["\']?\s*:\s*$', stripped):
            schemes_indent = indent

    return colors


def render_default_custom_yaml(spec: PlatformSpec) -> str:
    """生成目标平台专属的 default.custom.yaml。

    关键约束：`schema_list` 补丁绝对不能省。覆盖安装时 librime 的部署任务会把
    共享数据目录里的 default.yaml（通常是前端自带的 0.40 版，版本号高于源包 0.38）
    复制进用户目录，再应用 default.custom.yaml；若没有 schema_list 补丁，方案列表
    会保持前端默认的 luna_pinyin 等，flypy 根本不会被部署，导致完全无法输入。
    桌面端保留经用户验证可用的 [ / ] 翻页绑定与逐键中西文切换补丁。
    """
    lines = [
        f"# Rime 全局自定义补丁（{spec.os_name} - {spec.frontend_name}）",
        "customization:",
        f"  distribution_code_name: {spec.distribution_code_name}",
        "patch:",
        "  schema_list:",
        "    - schema: flypy  # 默认启用小鹤音形（覆盖安装时防止被系统 default.yaml 覆盖掉）",
        "  menu/page_size: 5  # 候选词个数（与 flypy.schema.yaml 的 menu.page_size 一致）",
    ]

    if not spec.is_mobile:
        lines.extend([
            "",
            "  # 中西文切换策略（逐键补丁，保留 Eisu_toggle 等其他按键设置）",
            "  ascii_composer/good_old_caps_lock: true",
            "  ascii_composer/switch_key/Caps_Lock: noop",
            "  ascii_composer/switch_key/Shift_L: commit_code",
            "  ascii_composer/switch_key/Shift_R: noop",
            "  ascii_composer/switch_key/Control_L: noop",
            "  ascii_composer/switch_key/Control_R: noop",
            "",
            "  # 使用 [ / ] 进行候选翻页（与小鹤音形方案保持一致）",
            "  key_binder/bindings:",
            "    - when: paging",
            "      accept: bracketleft",
            "      send: Page_Up",
            "    - when: has_menu",
            "      accept: bracketright",
            "      send: Page_Down",
        ])

    return "\n".join(lines) + "\n"


def _render_metro_color_scheme(colors: Mapping[str, str]) -> str:
    """把 metro 色板拼成 weasel.custom.yaml 里的 preset_color_schemes 段。"""
    lines = [
        "  \"preset_color_schemes/metro\":",
        f"    name: \"{colors.get('name', 'metro')}\"",
        f"    author: \"{colors.get('author', 'flypy.cc')}\"",
    ]
    lines.extend(f"    {field}: {colors[field]}" for field in _METRO_COLOR_FIELDS)
    return "\n".join(lines)


def render_weasel_custom_yaml(colors: Mapping[str, str], schema_version: str) -> str:
    """将 macOS 鼠须管的 metro 外观方案转换为 Windows 小狼毫（Weasel）格式。"""
    return (
        "# Windows 小狼毫（Weasel）外观与配色补丁\n"
        f"# 自动移植自 macOS 鼠须管 squirrel.custom.yaml（方案版本：{schema_version}）\n"
        "# 注意：Rime 配色使用 24 位 BGR 顺序（0xBBGGRR），而非网页常见的 RGB\n"
        "customization:\n"
        "  distribution_code_name: Weasel\n"
        "  generator: \"flypy-rime-cross-platform\"\n"
        "patch:\n"
        "  \"style/color_scheme\": metro\n"
        "  \"style/horizontal\": true\n"
        "  \"style/inline_preedit\": true\n"
        "  \"style/font_face\": \"Microsoft YaHei, Segoe UI Emoji\"\n"
        "  \"style/font_point\": 14\n"
        "  \"style/label_font_point\": 12\n"
        "  \"style/layout/border_width\": 1\n"
        "  \"style/layout/corner_radius\": 6\n"
        "  \"style/layout/margin_x\": 8\n"
        "  \"style/layout/margin_y\": 8\n"
        "  \"style/layout/candidate_spacing\": 12\n"
        "  \"style/layout/hilite_padding\": 4\n"
        "  \"style/layout/hilite_spacing\": 4\n"
        f"{_render_metro_color_scheme(colors)}\n"
    )


def patch_windows_lua_filter(raw_lua: bytes) -> bytes:
    """修补 lua/OJC/add_word_filter.lua 的路径分隔符判断。

    原因：Windows 下 rime_api.get_user_data_dir() 可能返回反斜杠 `\\` 结尾路径，
    同时检查 `/` 和 `\\` 可避免拼接出无效路径。
    """
    text = raw_lua.decode("utf-8")
    old_snippet = 'if dir:sub(-1) ~= "/" then dir = dir .. "/" end'
    new_snippet = 'if dir:sub(-1) ~= "/" and dir:sub(-1) ~= "\\\\" then dir = dir .. "/" end'
    if new_snippet in text:  # 幂等：已打过补丁
        return raw_lua
    count = text.count(old_snippet)
    if count != 1:
        # 找不到（或匹配多处）说明源包版本变了——宁可失败，也不要静默跳过
        raise ConversionError(
            f"add_word_filter.lua 的路径判断片段应恰好出现 1 次，实际 {count} 次"
        )
    text = text.replace(old_snippet, new_snippet)
    return text.encode("utf-8")


def patch_calculator_lua(raw_lua: bytes) -> bytes:
    """修补计算器 Lua 对未输完/非法算式直接调用 nil 导致抛异常的问题。

    原实现 `load("return "..expe)()`：输入 `=1+` 等中间状态时 load 返回 nil，
    每次按键都会在 librime-lua 中报 `attempt to call a nil value`；算式运行时错误
    同样未被捕获。改为先判空再 pcall 执行，并统一换行为 LF。
    """
    text = raw_lua.decode("utf-8").replace("\r\n", "\n")
    old_snippet = '  local result = load("return "..expe)()\n  if result == nil then return end'
    new_snippet = (
        '  local chunk = load("return " .. expe)\n'
        '  if not chunk then return end\n'
        '  local ok, result = pcall(chunk)\n'
        '  if not ok or result == nil then return end'
    )
    if new_snippet in text:
        return text.encode("utf-8")
    count = text.count(old_snippet)
    if count != 1:
        raise ConversionError(
            f"calculator_translator.lua 的求值片段应恰好出现 1 次，实际 {count} 次"
        )
    return text.replace(old_snippet, new_snippet).encode("utf-8")


def clean_user_dict_txt(filename: str, raw: bytes) -> bytes:
    """清理 TSV 词库中的空词条坏行，并修复源包 flypy_sys.txt 丢失的 `＇` 词条。

    源包 flypy_sys.txt 第 7185 行为 `\\tofbd\\t69`（词条为空，librime tsv.cc 每次启动告警）；
    其前后按全角 ASCII 码位排列（U+FF02 `＂` 权重 70、U+FF40 `｀` 权重 68），缺失项是 `＇`。
    只剔除 Tab 前完全为空的坏行：U+3000 全角空格本身是合法标点词条，不能按空白删掉。
    未改动的干净文件原样返回 bytes，保持字节级不变。
    """
    text = raw.decode("utf-8")
    out: List[str] = []
    changed = False
    for line in text.split("\n"):
        bare = line.rstrip("\r")
        if bare and not bare.startswith("#"):
            if filename == "flypy_sys.txt" and bare == "\tofbd\t69":
                line = "＇\tofbd\t69"
                bare = line
                changed = True
            if bare.split("\t", 1)[0] == "":
                changed = True
                continue
        out.append(line)
    return "\n".join(out).encode("utf-8") if changed else raw


# ---------------------------------------------------------------------------
# 各平台安装说明（随包 README_<平台>.txt）
# ---------------------------------------------------------------------------

def render_platform_readme(spec: PlatformSpec, schema_version: str, full_code_enabled: bool) -> str:
    """用通俗易懂的步骤编写各平台安装说明（参考 rime.im/docs 与 fcitx5-android FAQ）。"""
    mode_note = (
        "已开启「全码字（初学模式）」（flypy_full.txt 已写入全码字词库）。"
        if full_code_enabled
        else "默认为「熟手模式」（flypy_full.txt 为空白占位词库；如需全码字，可把 flypy_full全码字.txt 内容复制进 flypy_full.txt 后重新部署，或使用 --enable-full-code 包）。"
    )

    guides: Dict[str, str] = {
        "weasel": (
            f"小鹤音形 Rime 配置包 - Windows 小狼毫 (Weasel)\n"
            f"方案版本：{schema_version}\n"
            f"适用项目：{spec.repo_url}\n"
            f"Rime 文档：https://rime.im/docs/\n\n"
            f"【三步安装】\n"
            f"1. 安装新版 Windows 小狼毫（Weasel）。\n"
            f"2. 右键任务栏小狼毫图标 -> 点击「用户文件夹」（默认位置：{spec.default_user_dir}）。\n"
            f"3. 将本压缩包内的全部文件与文件夹解压覆盖进去，再右键小狼毫图标点击「重新部署」。\n\n"
            f"【本包已做的适配】\n"
            f"- 保留 build/ 预编译码表与 lua/ 脚本（日期 orq、时间 ouj、计算器、即时加删词）。\n"
            f"- 移除 macOS 鼠须管专属配置，并将 metro 配色移植为 weasel.custom.yaml。\n"
            f"- 修复 Lua 过滤器对 Windows 反斜杠路径的兼容性。\n"
            f"- {mode_note}\n"
        ),
        "trime": (
            f"小鹤音形 Rime 配置包 - Android 同文输入法 (Trime)\n"
            f"方案版本：{schema_version}\n"
            f"适用项目：{spec.repo_url}\n"
            f"Rime 文档：https://rime.im/docs/\n\n"
            f"【三步安装】\n"
            f"1. 安装新版 Android 同文输入法（Trime）。\n"
            f"2. 打开同文设置，确认「用户数据文件夹」路径（3.3.12+ 默认：{spec.default_user_dir}；旧版可能为 /sdcard/rime）。\n"
            f"3. 将本压缩包内的全部文件与文件夹解压覆盖进去，回到同文设置点击「部署」等待完成。\n\n"
            f"【本包已做的适配】\n"
            f"- 保留 build/ 预编译码表与 lua/ 脚本，移除 macOS 专属配置。\n"
            f"- 适配 default.custom.yaml 启用 flypy 方案（兼容已有 Rime 环境的覆盖安装与重新部署）。\n"
            f"- {mode_note}\n"
        ),
        "fcitx5-android": (
            f"小鹤音形 Rime 配置包 - Android 小企鹅输入法 (fcitx5-android)\n"
            f"方案版本：{schema_version}\n"
            f"适用项目：{spec.repo_url}\n"
            f"官方 FAQ：https://fcitx5-android.github.io/faq/\n\n"
            f"【推荐安装步骤（无需 Root / ADB）】\n"
            f"1. 安装 fcitx5-android 主程序及 Rime 插件（fcitx5-android-plugin-rime）。\n"
            f"2. 在 fcitx5-android 中添加「中州韵 (Rime)」输入法。\n"
            f"3. 打开 Android 系统内置「文件管理器」（DocumentsUI），在左侧边栏选择「小企鹅输入法5」，\n"
            f"   进入 data/rime/ 目录（若不存在请新建；避免直接依赖绝对路径以兼容工作资料）。\n"
            f"   （参考路径：{spec.default_user_dir}）\n"
            f"4. 将本压缩包内的全部文件与文件夹解压复制到 data/rime/ 中，覆盖同名文件。\n"
            f"5. 回到 fcitx5-android -> 附加组件/输入法 -> 中州韵设置 -> 点击「重新部署」即可生效。\n\n"
            f"【本包已做的适配】\n"
            f"- 保留 build/ 预编译码表与 lua/ 脚本，移除 macOS 专属配置。\n"
            f"- 适配 default.custom.yaml 启用 flypy 方案（兼容已有 Rime 环境的覆盖安装与重新部署）。\n"
            f"- {mode_note}\n"
        ),
        "fcitx5-rime": (
            f"小鹤音形 Rime 配置包 - Linux Fcitx5-Rime\n"
            f"方案版本：{schema_version}\n"
            f"适用项目：{spec.repo_url}\n"
            f"Rime 文档：https://rime.im/docs/\n\n"
            f"【三步安装】\n"
            f"1. 安装 fcitx5 与 fcitx5-rime（建议同时安装 librime-lua 以启用 Lua 扩展）。\n"
            f"2. 解压到用户数据目录：\n"
            f"   - 常规安装：unzip -o {spec.output_filename} -d ~/.local/share/fcitx5/rime/\n"
            f"   - Flatpak： unzip -o {spec.output_filename} -d ~/.var/app/org.fcitx.Fcitx5/data/fcitx5/rime/\n"
            f"3. 在 Fcitx5 配置中添加「Rime」，右键状态栏图标点击「重新部署」（或执行 fcitx5-remote -r）。\n\n"
            f"【本包已做的适配】\n"
            f"- 保留 build/ 预编译码表与 lua/ 脚本，移除 macOS 专属配置。\n"
            f"- 适配 default.custom.yaml 启用 flypy 方案（兼容已有 Rime 环境的覆盖安装与重新部署）。\n"
            f"- {mode_note}\n"
        ),
    }
    return guides[spec.key]


# ---------------------------------------------------------------------------
# 组装一个平台的完整文件表
# ---------------------------------------------------------------------------

def build_platform_files(
    bundle: SourceBundle,
    spec: PlatformSpec,
    metro_colors: Mapping[str, str],
    enable_full_code: bool = False,
) -> Dict[str, bytes]:
    """在内存中构造单个目标平台的完整文件字典（路径 -> UTF-8/二进制字节）。"""
    files: Dict[str, bytes] = dict(bundle.core_files)

    for txt_name in USER_DICT_TXT_FILES:
        if txt_name in files:
            files[txt_name] = clean_user_dict_txt(txt_name, files[txt_name])

    # 初学/熟手模式都显式提供 flypy_full.txt，避免：
    # 1) 熟手模式启动时 librime 报 stabledb 'flypy_full' does not exist；
    # 2) 先覆盖安装初学包再覆盖安装熟手包时，旧 flypy_full.txt 残留导致模式切不回来。
    if enable_full_code:
        files["flypy_full.txt"] = files.pop("flypy_full全码字.txt")
    else:
        files["flypy_full.txt"] = FULL_CODE_PLACEHOLDER.encode("utf-8")

    # 覆盖平台专属 default.custom.yaml
    files["default.custom.yaml"] = render_default_custom_yaml(spec).encode("utf-8")

    # 全平台修复计算器 Lua 不完整算式崩溃；Windows 额外移植 metro 配色 + 修路径判断
    calc_key = "lua/calculator_translator.lua"
    files[calc_key] = patch_calculator_lua(files[calc_key])

    if spec.key == "weasel":
        files["weasel.custom.yaml"] = render_weasel_custom_yaml(
            metro_colors, bundle.schema_version
        ).encode("utf-8")
        filter_key = "lua/OJC/add_word_filter.lua"
        files[filter_key] = patch_windows_lua_filter(files[filter_key])

    # 写入平台专属安装指南
    files[f"README_{spec.key}.txt"] = render_platform_readme(
        spec, bundle.schema_version, enable_full_code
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
    """写出确定性 UTF-8 ZIP。

    - 按路径字典序稳定写入；
    - 固定时间戳与标准权限（0644）与 create_system=3，确保跨机器可复现；
    - 使用 UTF-8 文件名（Python zipfile 对非 ASCII 自动设置 0x800 标志）。

    「先写临时文件再原子替换」：中途失败不会留下半截 ZIP 欺骗后续步骤。
    """
    output_zip = Path(output_zip)
    output_zip.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{output_zip.name}.", suffix=".tmp", dir=output_zip.parent
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with zipfile.ZipFile(
            tmp_path,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
        ) as zf:
            for rel_path in sorted(files.keys()):
                zinfo = zipfile.ZipInfo(filename=rel_path, date_time=DETERMINISTIC_ZIP_TIME)
                zinfo.compress_type = zipfile.ZIP_DEFLATED
                zinfo.create_system = 3  # 固定 version-made-by 的「系统」字段（Unix）
                zinfo.external_attr = 0o100644 << 16  # 普通文件 rw-r--r--
                # 关键：writestr(ZipInfo, ...) 的压缩级别要经 compresslevel= 传。
                # 只给 ZipFile(compresslevel=...) 传参对传入的 ZipInfo 无效；
                # 且 3.11 的字段叫 _compresslevel、3.14 才改叫 compress_level ——
                # 用 writestr 的形参两边都能走到正确字段。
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
) -> None:
    """内置自检：验证输出 ZIP 结构完整、无 macOS 残留、ZIP CRC 校验全部通过。"""
    with zipfile.ZipFile(zip_path, "r") as zf:
        bad_entry = zf.testzip()
        if bad_entry is not None:
            raise RuntimeError(f"ZIP CRC 校验失败：{zip_path.name} -> {bad_entry}")

        names = zf.namelist()
        name_set = set(names)

        if len(names) != len(name_set):
            raise RuntimeError(f"输出包存在重复条目：{zip_path.name}")

        leaked = sorted(n for n in names if n.rsplit("/", 1)[-1] in SQUIRREL_ONLY_FILES)
        if leaked:
            raise RuntimeError(f"检测到残留的 macOS 配置：{zip_path.name} -> {leaked}")

        garbage = [
            n for n in names
            if "__MACOSX" in n or n.rsplit("/", 1)[-1] in IGNORED_BASENAMES
        ]
        if garbage:
            raise RuntimeError(f"检测到系统垃圾文件残留：{zip_path.name} -> {garbage[:3]}")

        for n in names:
            normalize_archive_parts(n)  # 目录穿越/绝对路径守卫

        required = list(REQUIRED_CORE_FILES) + [
            "default.custom.yaml", f"README_{spec.key}.txt", "flypy_full.txt",
        ]
        missing = [
            r for r in required
            if r not in name_set and not (enable_full_code and r == "flypy_full全码字.txt")
        ]
        if missing:
            raise RuntimeError(f"输出包缺少必需文件：{zip_path.name} -> {missing}")

        if enable_full_code:
            if "flypy_full全码字.txt" in name_set or zf.read("flypy_full.txt") == FULL_CODE_PLACEHOLDER.encode("utf-8"):
                raise RuntimeError(f"初学模式输出包的全码字内容不对：{zip_path.name}")
        else:
            if "flypy_full全码字.txt" not in name_set:
                raise RuntimeError(f"输出包缺少全码字词库：{zip_path.name}")
            if zf.read("flypy_full.txt") != FULL_CODE_PLACEHOLDER.encode("utf-8"):
                raise RuntimeError(f"熟手模式的全码字占位词库不对：{zip_path.name}")

        if spec.key == "weasel" and "weasel.custom.yaml" not in name_set:
            raise RuntimeError(f"Windows 包缺少 weasel.custom.yaml：{zip_path.name}")

        # 内容级断言：必须包含 schema_list 启用 flypy，否则覆盖安装时会被系统 default.yaml 顶掉
        default_custom = zf.read("default.custom.yaml")
        if b"schema_list:" not in default_custom or b"schema: flypy" not in default_custom:
            raise RuntimeError(f"default.custom.yaml 没有通过 schema_list 启用 flypy：{zip_path.name}")
        if spec.key == "weasel":
            if b"preset_color_schemes/metro" not in zf.read("weasel.custom.yaml"):
                raise RuntimeError(f"weasel.custom.yaml 缺少 metro 配色：{zip_path.name}")
            if b'dir:sub(-1) ~= "\\\\"' not in zf.read("lua/OJC/add_word_filter.lua"):
                raise RuntimeError(f"Windows 包的 Lua 路径补丁未生效：{zip_path.name}")


def sha256_file(path: Path) -> str:
    """流式计算文件 SHA256（64 KiB 一块，内存占用恒定）。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# CLI 辅助
# ---------------------------------------------------------------------------

def parse_platforms(raw: str) -> List[PlatformSpec]:
    """把 --platforms 参数解析为 PlatformSpec 列表（保持顺序、去重）。"""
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
    deduped = list(dict.fromkeys(keys))
    return [PLATFORM_SPECS[k] for k in deduped]


def resolve_tag_name(requested_tag: str, schema_version: str) -> str:
    """给 Release 选一个合法标签名：用户给的优先；否则 `v<方案版本>-<日期>`。"""
    tag = requested_tag.strip()
    if not tag:
        # 用 UTC 日期，避免 runner 时区不同导致自动标签漂移
        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")
        ver = schema_version if schema_version != "unknown" else "build"
        tag = f"v{ver}-{today}"
    # 防御无效 Git 标签名：只允许安全字符，并排除 git check-ref-format 会拒绝的形态
    # （以点开头/结尾、含 ".."、以 .lock 结尾）。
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
            f"不得以点开头/结尾、不得含 '..'、不得以 .lock 结尾）。"
        )
    return tag


def render_release_notes(
    source_name: str,
    schema_version: str,
    built_specs: Sequence[PlatformSpec],
    checksums_text: str,
    enable_full_code: bool,
    extra_notes: str = "",
) -> str:
    """生成 GitHub Release 的正文 Markdown（含平台表、安装步骤与 SHA256）。"""
    mode_label = "初学模式（已启用全码字 `flypy_full.txt`）" if enable_full_code else "默认熟手模式"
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
        "### 快速安装",
        "1. 下载对应平台 ZIP 包并解压覆盖至上表所示的用户数据目录（Android `fcitx5-android` 推荐使用系统自带文件管理器 DocumentsUI 侧边栏进入「小企鹅输入法5」-> `data/rime/`）。",
        "2. 在输入法菜单或设置中点击 **重新部署** 即可生效。",
        "",
        "### SHA256 校验",
        "```text",
        checksums_text.strip(),
        "```",
    ]
    if extra_notes.strip():
        lines.extend(["", "### 附加说明", extra_notes.strip()])
    return "\n".join(lines) + "\n"


def format_platform_table() -> str:
    """`--list-platforms` 的 `可读` 输出。"""
    lines = ["平台Key\t系统\t适用前端\t输出文件\t用户数据目录"]
    for spec in PLATFORM_SPECS.values():
        lines.append(
            f"{spec.key}\t{spec.os_name}\t{spec.frontend_name}\t{spec.output_filename}\t{spec.default_user_dir}"
        )
    return "\n".join(lines)


def _configure_stdio() -> None:
    """在 Windows 等非 UTF-8 控制台上避免 `print` 中文报 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="backslashreplace")
            except Exception:
                pass


def _resolve_source_path(value: str) -> Path:
    """源路径支持相对当前目录，也支持「相对仓库根目录」的默认值。"""
    p = Path(value).expanduser()
    if p.is_file() or p.is_absolute():
        return p
    alt = REPO_ROOT / p
    return alt if alt.is_file() else p


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="将小鹤音形 macOS 鼠须管 ZIP 无损转换为 Weasel / Trime / fcitx5-android / fcitx5-rime 配置包。"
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
        help="开启初学模式（自动将 flypy_full全码字.txt 启用为 flypy_full.txt）",
    )
    parser.add_argument(
        "--compress-level",
        type=int,
        default=6,
        choices=range(1, 10),
        metavar="1-9",
        help="ZIP 压缩等级（默认：6，兼顾构建速度与体积）",
    )
    parser.add_argument(
        "--tag",
        default="",
        help="可选：指定 Release 标签名（留空则自动生成并写入 build-manifest.json）",
    )
    parser.add_argument(
        "--release-notes",
        default="",
        help="可选：附加到 RELEASE_NOTES.md 的自定义发布说明",
    )
    parser.add_argument(
        "--github-output",
        default="",
        help="可选：将 tag / release_name 写入 GitHub Actions 的 GITHUB_OUTPUT 文件",
    )
    parser.add_argument(
        "--list-platforms",
        action="store_true",
        help="列出支持的目标平台与输出文件名后退出",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {PROGRAM_VERSION}",
    )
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

    try:
        target_specs = parse_platforms(args.platforms)
        bundle = load_source_bundle(source_zip)
        tag_name = resolve_tag_name(args.tag, bundle.schema_version)
    except (OSError, ValueError, RuntimeError, NotImplementedError, zipfile.BadZipFile) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    metro_colors = parse_squirrel_metro_colors(bundle.squirrel_custom_text)
    output_dir = Path(args.output)

    print(f"Source archive : {source_zip.name}")
    print(f"Schema version : {bundle.schema_version}")
    print(f"Core entries   : {len(bundle.core_files)} files (loaded once in memory)")
    print(f"Full-code mode : {'ON' if args.enable_full_code else 'OFF'}")
    print(f"Release tag    : {tag_name}")

    checksum_lines: List[str] = []
    artifacts: List[str] = []

    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        for spec in target_specs:
            platform_files = build_platform_files(
                bundle=bundle,
                spec=spec,
                metro_colors=metro_colors,
                enable_full_code=args.enable_full_code,
            )
            out_zip = output_dir / spec.output_filename
            write_deterministic_zip(platform_files, out_zip, compresslevel=args.compress_level)
            verify_output_zip(out_zip, spec, enable_full_code=args.enable_full_code)

            digest = sha256_file(out_zip)
            size_mib = out_zip.stat().st_size / (1024 * 1024)
            checksum_lines.append(f"{digest}  {out_zip.name}")
            artifacts.append(out_zip.name)
            print(f"  [OK] {spec.key:14s} -> {out_zip.name} ({size_mib:.2f} MiB, sha256={digest[:12]}...)")

        checksums_text = "\n".join(checksum_lines) + "\n"
        (output_dir / "SHA256SUMS.txt").write_text(checksums_text, encoding="utf-8", newline="\n")

        release_name = f"小鹤音形 Rime 跨平台适配包 ({tag_name})"
        release_notes_md = render_release_notes(
            source_name=source_zip.name,
            schema_version=bundle.schema_version,
            built_specs=target_specs,
            checksums_text=checksums_text,
            enable_full_code=args.enable_full_code,
            extra_notes=args.release_notes,
        )
        (output_dir / "RELEASE_NOTES.md").write_text(release_notes_md, encoding="utf-8", newline="\n")

        manifest = {
            "source_zip": source_zip.name,
            "schema_version": bundle.schema_version,
            "tag_name": tag_name,
            "release_name": release_name,
            "enable_full_code": args.enable_full_code,
            "platforms": [spec.key for spec in target_specs],
            "artifacts": artifacts,
            "checksums": {
                line.split()[1]: line.split()[0] for line in checksum_lines
            },
        }
        (output_dir / "build-manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )

        if args.github_output:
            with open(args.github_output, "a", encoding="utf-8") as fh:
                fh.write(f"tag={tag_name}\n")
                fh.write(f"release_name={release_name}\n")
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"\nDone: {len(artifacts)} package(s) verified in {output_dir.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
