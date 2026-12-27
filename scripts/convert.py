#!/usr/bin/env python3
"""
小鹤音形 Rime 跨平台配置转换器（第一性原理重构版）
================================================================================
【第一性原理：为什么 macOS 的 Rime 配置能无损转换到 Windows / Android / Linux？】
Rime（中州韵输入法引擎）在架构上严格分为两层，就像汽车的「发动机」与「车身外壳」：
  1. 引擎核心层（librime，跨平台通用）：
     方案定义（*.schema.yaml）、预编译码表（build/*.bin）、词库（*.txt / *.dict.yaml）、
     Lua 扩展（rime.lua / lua/**）以及基础默认配置（default.yaml）。
     这一层在 macOS、Windows、Linux、Android 上完全一致，无需重写。
  2. 前端外壳层（OS 专属，不可混用）：
     - macOS 鼠须管（Squirrel）：squirrel.yaml / squirrel.custom.yaml
     - Windows 小狼毫（Weasel）：weasel.custom.yaml
     - Android 同文（Trime）：由 Trime 自身管理皮肤与键盘，只需适配 default.custom.yaml
     - Android / Linux 小企鹅（fcitx5-rime）：由 Fcitx5 托管外观，只需适配 default.custom.yaml

因此，跨平台适配的本质只有三步：
  (1) 单次内存读取源包，提取纯净的「引擎核心层」（剔除 macOS 专属文件与系统垃圾文件）；
  (2) 按目标前端生成对应的「外壳配置层」与少量路径兼容补丁；
  (3) 以确定性时间戳（可复现构建）流式打包输出，并执行内置完整性校验。

【性能与资源设计】
- 零外部依赖：仅使用 Python 3 标准库，CI 无需 pip install。
- 零临时目录磁盘放大：源包解压后仅约 6.5 MiB，单次读入内存为只读字节映射，
  避免将 6 MiB 二进制码表反复复制到磁盘 4 次。
- 确定性可复现打包：固定 ZIP 条目时间戳与排序，相同输入永远产出字节级一致的
  ZIP 与 SHA256 校验值；默认采用 deflate level=6（相比 level=9 提速约 3 倍，体积差异 < 0.5%）。
================================================================================
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import re
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


DEFAULT_SOURCE_ZIP = "小鹤音形“鼠须管”for macOS.zip"
ALL_PLATFORMS: Tuple[str, ...] = ("weasel", "trime", "fcitx5-android", "fcitx5-rime")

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

# 必需的核心资产清单：小鹤音形不分发明文 flypy.dict.yaml，必须保留 build/*.bin 预编译码表
REQUIRED_CORE_FILES: Tuple[str, ...] = (
    "build/flypy.prism.bin",
    "build/flypy.reverse.bin",
    "build/flypy.table.bin",
    "flypy.schema.yaml",
    "flypydz.schema.yaml",
    "flypydz.dict.yaml",
    "rime.lua",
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
        default_user_dir="/sdcard/rime",
    ),
    "fcitx5-android": PlatformSpec(
        key="fcitx5-android",
        os_name="Android",
        frontend_name="fcitx5-android (小企鹅 Android 版)",
        repo_url="https://github.com/fcitx5-android/fcitx5-android",
        output_filename="flypy-rime-android-fcitx5.zip",
        distribution_code_name="fcitx5-rime",
        is_mobile=True,
        default_user_dir="Android/data/org.fcitx.fcitx5.android/files/data/rime",
    ),
    "fcitx5-rime": PlatformSpec(
        key="fcitx5-rime",
        os_name="Linux",
        frontend_name="fcitx5-rime (小企鹅 Linux 版)",
        repo_url="https://github.com/fcitx/fcitx5-rime",
        output_filename="flypy-rime-linux-fcitx5.zip",
        distribution_code_name="fcitx5-rime",
        is_mobile=False,
        default_user_dir="~/.local/share/fcitx5/rime",
    ),
}


@dataclass(frozen=True)
class SourceBundle:
    """单次解析源 ZIP 后在内存中持有的不可变核心资产。"""

    core_files: Mapping[str, bytes]
    squirrel_custom_text: str
    schema_version: str


def decode_zip_filename(info: zipfile.ZipInfo) -> str:
    """
    安全解码 ZIP 条目文件名。
    背景：Windows/macOS 混合打包的中文 ZIP 常出现部分条目未置位 UTF-8 标志（0x800），
    Python zipfile 会默认按 cp437 解码导致乱码。这里优先遵循 0x800，再依次回退 UTF-8 / GB18030。
    """
    if info.flag_bits & 0x800:
        return info.filename
    raw = info.filename.encode("cp437")
    for encoding in ("utf-8", "gb18030", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return info.filename


def normalize_archive_parts(raw_name: str) -> Tuple[str, ...]:
    """规范化 ZIP 路径并防御 Zip-Slip（禁止绝对路径与 `..` 路径穿越）。"""
    normalized = raw_name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise ValueError(f"Unsafe absolute path in ZIP archive: {raw_name}")
    parts = tuple(p for p in normalized.split("/") if p not in ("", "."))
    if any(p == ".." for p in parts):
        raise ValueError(f"Unsafe path traversal in ZIP archive: {raw_name}")
    return parts


def load_source_bundle(zip_path: Path) -> SourceBundle:
    """
    单次读取源 ZIP 到内存，定位包含 flypy.schema.yaml 的 rime 根目录，
    分离出跨平台引擎核心文件与 squirrel.custom.yaml 原文。
    """
    raw_entries: Dict[Tuple[str, ...], bytes] = {}
    rime_prefix: Optional[Tuple[str, ...]] = None

    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            decoded = decode_zip_filename(info)
            if info.is_dir() or decoded.endswith("/"):
                continue
            parts = normalize_archive_parts(decoded)
            if not parts:
                continue
            if "__MACOSX" in parts or parts[-1] in IGNORED_BASENAMES:
                continue
            raw_entries[parts] = zf.read(info.filename)
            if parts[-1] == "flypy.schema.yaml" and rime_prefix is None:
                rime_prefix = parts[:-1]

    if rime_prefix is None:
        raise FileNotFoundError(
            f"在源压缩包中未找到 'flypy.schema.yaml'：{zip_path}。请确认压缩包为小鹤音形 Rime 配置包。"
        )

    prefix_len = len(rime_prefix)
    core_files: Dict[str, bytes] = {}
    squirrel_custom_text = ""

    for parts, data in raw_entries.items():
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
    m = re.search(r'^\s*version:\s*["\']?([^"\'\r\n#]+)["\']?', schema_text, re.MULTILINE)
    schema_version = m.group(1).strip() if m else "unknown"

    return SourceBundle(
        core_files=core_files,
        squirrel_custom_text=squirrel_custom_text,
        schema_version=schema_version,
    )


def parse_squirrel_metro_colors(squirrel_custom_text: str) -> Dict[str, str]:
    """
    仅在 `preset_color_schemes/metro` 代码块作用域内提取 BGR 十六进制色值，
    避免源文件存在多个配色方案时发生串色；缺失字段自动回退到默认 metro 色板。
    """
    colors = dict(DEFAULT_METRO_COLORS)
    if not squirrel_custom_text:
        return colors

    lines = squirrel_custom_text.splitlines()
    in_metro_block = False
    metro_indent: Optional[int] = None

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        indent = len(line) - len(line.lstrip(" "))
        if not in_metro_block:
            if re.match(r'^["\']?preset_color_schemes/metro["\']?\s*:', stripped):
                in_metro_block = True
                metro_indent = indent
            continue

        # 缩进回到或小于 metro 键层级，说明已经离开 metro 块
        if metro_indent is not None and indent <= metro_indent:
            break

        m = re.match(r"^([a-z0-9_]+)\s*:\s*(0x[0-9a-fA-F]+)\b", stripped)
        if m and m.group(1) in colors:
            colors[m.group(1)] = m.group(2).lower()

    return colors


def render_default_custom_yaml(spec: PlatformSpec) -> str:
    """
    生成目标平台专属的 default.custom.yaml。
    费曼小贴士：Rime 的 *.custom.yaml 就像贴在原书上的「便签纸」（patch 机制），
    只覆盖你想改的项，既生效又不破坏系统自带配置。
    """
    if spec.is_mobile:
        return (
            f"# Rime 全局自定义补丁（{spec.os_name} - {spec.frontend_name}）\n"
            f"customization:\n"
            f"  distribution_code_name: {spec.distribution_code_name}\n"
            f"patch:\n"
            f"  schema_list:\n"
            f"    - schema: flypy  # 默认启用小鹤音形\n"
            f"  menu/page_size: 5\n"
        )

    return (
        f"# Rime 全局自定义补丁（{spec.os_name} - {spec.frontend_name}）\n"
        f"customization:\n"
        f"  distribution_code_name: {spec.distribution_code_name}\n"
        f"patch:\n"
        f"  schema_list:\n"
        f"    - schema: flypy  # 默认启用小鹤音形\n"
        f"\n"
        f"  # 中西文切换策略：inline_ascii / commit_text / commit_code / noop\n"
        f"  ascii_composer/good_old_caps_lock: true\n"
        f"  ascii_composer/switch_key:\n"
        f"    Caps_Lock: noop\n"
        f"    Shift_L: commit_code\n"
        f"    Shift_R: noop\n"
        f"    Control_L: noop\n"
        f"    Control_R: noop\n"
        f"\n"
        f"  # 使用 [ / ] 进行候选翻页（与小鹤音形方案保持一致）\n"
        f"  key_binder/bindings:\n"
        f"    - when: paging\n"
        f"      accept: bracketleft\n"
        f"      send: Page_Up\n"
        f"    - when: has_menu\n"
        f"      accept: bracketright\n"
        f"      send: Page_Down\n"
    )


def render_weasel_custom_yaml(colors: Mapping[str, str], schema_version: str) -> str:
    """将 macOS 鼠须管的 metro 外观方案转换为 Windows 小狼毫（Weasel）格式。"""
    return (
        f"# Windows 小狼毫（Weasel）外观与配色补丁\n"
        f"# 自动移植自 macOS 鼠须管 squirrel.custom.yaml（方案版本：{schema_version}）\n"
        f"# 注意：Rime 配色使用 24 位 BGR 顺序（0xBBGGRR），而非网页常见的 RGB\n"
        f"customization:\n"
        f"  distribution_code_name: Weasel\n"
        f"  generator: \"flypy-rime-cross-platform\"\n"
        f"patch:\n"
        f"  \"style/color_scheme\": metro\n"
        f"  \"style/horizontal\": true\n"
        f"  \"style/inline_preedit\": true\n"
        f"  \"style/font_face\": \"Microsoft YaHei, Segoe UI Emoji\"\n"
        f"  \"style/font_point\": 14\n"
        f"  \"style/label_font_point\": 12\n"
        f"  \"style/layout/border_width\": 1\n"
        f"  \"style/layout/corner_radius\": 6\n"
        f"  \"style/layout/margin_x\": 8\n"
        f"  \"style/layout/margin_y\": 8\n"
        f"  \"style/layout/candidate_spacing\": 12\n"
        f"  \"style/layout/hilite_padding\": 4\n"
        f"  \"style/layout/hilite_spacing\": 4\n"
        f"  \"preset_color_schemes/metro\":\n"
        f"    name: \"metro\"\n"
        f"    author: \"flypy.cc\"\n"
        f"    back_color: {colors['back_color']}\n"
        f"    border_color: {colors['border_color']}\n"
        f"    text_color: {colors['text_color']}\n"
        f"    hilited_text_color: {colors['hilited_text_color']}\n"
        f"    hilited_back_color: {colors['hilited_back_color']}\n"
        f"    hilited_candidate_text_color: {colors['hilited_candidate_text_color']}\n"
        f"    hilited_candidate_back_color: {colors['hilited_candidate_back_color']}\n"
        f"    hilited_candidate_label_color: {colors['hilited_candidate_label_color']}\n"
        f"    hilited_comment_text_color: {colors['hilited_comment_text_color']}\n"
        f"    candidate_text_color: {colors['candidate_text_color']}\n"
        f"    candidate_back_color: {colors['candidate_back_color']}\n"
        f"    label_color: {colors['label_color']}\n"
        f"    comment_text_color: {colors['comment_text_color']}\n"
    )


def patch_windows_lua_filter(raw_lua: bytes) -> bytes:
    """
    修补 lua/OJC/add_word_filter.lua 的路径分隔符判断。
    原因：Windows 下 rime_api.get_user_data_dir() 可能返回反斜杠 `\\` 结尾路径，
    同时检查 `/` 和 `\\` 可避免拼接出无效路径。
    """
    text = raw_lua.decode("utf-8")
    old_snippet = 'if dir:sub(-1) ~= "/" then dir = dir .. "/" end'
    new_snippet = 'if dir:sub(-1) ~= "/" and dir:sub(-1) ~= "\\\\" then dir = dir .. "/" end'
    if old_snippet in text:
        text = text.replace(old_snippet, new_snippet)
    return text.encode("utf-8")


def render_platform_readme(spec: PlatformSpec, schema_version: str, full_code_enabled: bool) -> str:
    """用通俗易懂的步骤编写各平台安装说明（参考 rime.im/docs 与 fcitx5-android FAQ）。"""
    mode_note = (
        "已开启「全码字（初学模式）」（已自动将 flypy_full全码字.txt 启用为 flypy_full.txt）。"
        if full_code_enabled
        else "默认为「熟手模式」。如需补全所有单字全码，可将 flypy_full全码字.txt 重命名为 flypy_full.txt 后重新部署。"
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
            f"2. 打开同文设置确认「用户数据目录」（默认通常为 {spec.default_user_dir}）。\n"
            f"3. 将本压缩包内的全部文件与文件夹解压覆盖进去，回到同文设置点击「部署」等待完成。\n\n"
            f"【本包已做的适配】\n"
            f"- 保留 build/ 预编译码表与 lua/ 脚本，移除 macOS 专属配置。\n"
            f"- 将 default.custom.yaml 精简适配为移动端 Trime（默认启用 flypy 方案）。\n"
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
            f"   （传统外置存储参考路径：/sdcard/{spec.default_user_dir}）\n"
            f"4. 将本压缩包内的全部文件与文件夹解压复制到 data/rime/ 中，覆盖同名文件。\n"
            f"5. 回到 fcitx5-android -> 附加组件/输入法 -> 中州韵设置 -> 点击「重新部署」即可生效。\n\n"
            f"【本包已做的适配】\n"
            f"- 保留 build/ 预编译码表与 lua/ 脚本，移除 macOS 专属配置。\n"
            f"- 将 default.custom.yaml 精简适配为移动端 fcitx5-rime（默认启用 flypy 方案）。\n"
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
            f"- 将 default.custom.yaml 适配为桌面端 fcitx5-rime（默认启用 flypy 方案）。\n"
            f"- {mode_note}\n"
        ),
    }
    return guides[spec.key]


def build_platform_files(
    bundle: SourceBundle,
    spec: PlatformSpec,
    metro_colors: Mapping[str, str],
    enable_full_code: bool = False,
) -> Dict[str, bytes]:
    """在内存中构造单个目标平台的完整文件字典（路径 -> UTF-8/二进制字节）。"""
    files: Dict[str, bytes] = dict(bundle.core_files)

    # 可选开启初学模式（全码字）：flypy.schema.yaml 中 custom_phraseQMZ 指向 user_dict: flypy_full
    if enable_full_code and "flypy_full全码字.txt" in files:
        files["flypy_full.txt"] = files.pop("flypy_full全码字.txt")

    # 覆盖平台专属 default.custom.yaml
    files["default.custom.yaml"] = render_default_custom_yaml(spec).encode("utf-8")

    # Windows 小狼毫专属：移植 metro 配色 + 修补 Lua 路径判断
    if spec.key == "weasel":
        files["weasel.custom.yaml"] = render_weasel_custom_yaml(
            metro_colors, bundle.schema_version
        ).encode("utf-8")
        filter_key = "lua/OJC/add_word_filter.lua"
        if filter_key in files:
            files[filter_key] = patch_windows_lua_filter(files[filter_key])

    # 写入平台专属安装指南
    files[f"README_{spec.key}.txt"] = render_platform_readme(
        spec, bundle.schema_version, enable_full_code
    ).encode("utf-8")

    return files


def write_deterministic_zip(
    files: Mapping[str, bytes],
    output_zip: Path,
    compresslevel: int = 6,
) -> None:
    """
    写出确定性 UTF-8 ZIP：
    - 按路径字典序稳定写入；
    - 固定时间戳与标准权限（0644），确保可复现构建；
    - 使用 UTF-8 文件名（Python zipfile 对非 ASCII 自动设置 0x800 标志）。
    """
    output_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(
        output_zip,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=compresslevel,
    ) as zf:
        for rel_path in sorted(files.keys()):
            zinfo = zipfile.ZipInfo(filename=rel_path, date_time=DETERMINISTIC_ZIP_TIME)
            zinfo.compress_type = zipfile.ZIP_DEFLATED
            zinfo.external_attr = 0o644 << 16
            zf.writestr(zinfo, files[rel_path])


def verify_output_zip(zip_path: Path, spec: PlatformSpec) -> None:
    """内置自检：验证输出 ZIP 结构完整、无 macOS 残留、ZIP CRC 校验全部通过。"""
    with zipfile.ZipFile(zip_path, "r") as zf:
        bad_entry = zf.testzip()
        if bad_entry is not None:
            raise RuntimeError(f"ZIP CRC 校验失败：{zip_path.name} -> {bad_entry}")

        names = set(zf.namelist())
        leaked = SQUIRREL_ONLY_FILES.intersection(names)
        if leaked:
            raise RuntimeError(f"检测到残留的 macOS 配置：{zip_path.name} -> {sorted(leaked)}")

        for req in (*REQUIRED_CORE_FILES, "default.custom.yaml", f"README_{spec.key}.txt"):
            if req not in names:
                raise RuntimeError(f"输出包缺少必需文件：{zip_path.name} -> {req}")

        if spec.key == "weasel" and "weasel.custom.yaml" not in names:
            raise RuntimeError(f"Windows 包缺少 weasel.custom.yaml：{zip_path.name}")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_platforms(raw: str) -> List[PlatformSpec]:
    cleaned = raw.strip().lower()
    if cleaned == "all":
        return [PLATFORM_SPECS[k] for k in ALL_PLATFORMS]
    keys = [item.strip() for item in cleaned.split(",") if item.strip()]
    if not keys:
        raise ValueError("platforms 参数不能为空，请指定 'all' 或有效平台名称。")
    unknown = [k for k in keys if k not in PLATFORM_SPECS]
    if unknown:
        raise ValueError(
            f"不支持的平台：{', '.join(unknown)}。可选值：{', '.join(ALL_PLATFORMS)}"
        )
    # 保持顺序并去重
    deduped = list(dict.fromkeys(keys))
    return [PLATFORM_SPECS[k] for k in deduped]


def resolve_tag_name(requested_tag: str, schema_version: str) -> str:
    tag = requested_tag.strip()
    if not tag:
        today = datetime.date.today().strftime("%Y%m%d")
        ver = schema_version if schema_version != "unknown" else "build"
        tag = f"v{ver}-{today}"
    # 防御无效 Git 标签名
    if not re.match(r"^[A-Za-z0-9._-]+$", tag):
        raise ValueError(
            f"非法的 Release 标签名：'{tag}'（仅允许字母、数字、点、下划线与连字符）。"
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


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="将小鹤音形 macOS 鼠须管 ZIP 无损转换为 Weasel / Trime / fcitx5-android / fcitx5-rime 配置包。"
    )
    parser.add_argument(
        "--source",
        default=DEFAULT_SOURCE_ZIP,
        help=f"源 macOS 鼠须管 ZIP 路径（默认：{DEFAULT_SOURCE_ZIP}）",
    )
    parser.add_argument(
        "--output",
        default="dist",
        help="输出目录（默认：dist）",
    )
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
    args = parser.parse_args(argv)

    source_zip = Path(args.source)
    if not source_zip.is_file():
        print(f"ERROR: 找不到源压缩包：{source_zip}", file=sys.stderr)
        return 1

    try:
        target_specs = parse_platforms(args.platforms)
        bundle = load_source_bundle(source_zip)
        tag_name = resolve_tag_name(args.tag, bundle.schema_version)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    metro_colors = parse_squirrel_metro_colors(bundle.squirrel_custom_text)
    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)

    print(f"Source archive : {source_zip.name}")
    print(f"Schema version : {bundle.schema_version}")
    print(f"Core entries   : {len(bundle.core_files)} files (loaded once in memory)")
    print(f"Full-code mode : {'ON' if args.enable_full_code else 'OFF'}")
    print(f"Release tag    : {tag_name}")

    checksum_lines: List[str] = []
    artifacts: List[str] = []

    for spec in target_specs:
        platform_files = build_platform_files(
            bundle=bundle,
            spec=spec,
            metro_colors=metro_colors,
            enable_full_code=args.enable_full_code,
        )
        out_zip = output_dir / spec.output_filename
        write_deterministic_zip(platform_files, out_zip, compresslevel=args.compress_level)
        verify_output_zip(out_zip, spec)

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
        "artifacts": artifacts,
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

    print(f"\nDone: {len(artifacts)} package(s) verified in {output_dir.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
