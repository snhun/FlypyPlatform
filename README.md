# FlypyPlatform

将 macOS 鼠须管（Squirrel）的小鹤音形配置包，自动转换并打包为 Windows / Android / Linux 的 Rime 配置包；通过**全手动触发**的 GitHub Actions 发布到 GitHub Release。

| 平台 | 前端 | 产物 | 默认用户数据目录 |
| --- | --- | --- | --- |
| Windows | [Weasel (小狼毫)](https://github.com/rime/weasel) | `flypy-rime-windows-weasel.zip` | `%APPDATA%\Rime` |
| Android | [Trime (同文输入法)](https://github.com/osfans/trime) | `flypy-rime-android-trime.zip` | `/sdcard/Android/data/com.osfans.trime/files/rime`（3.3.12+；旧版 `/sdcard/rime`） |
| Android | [fcitx5-android](https://github.com/fcitx5-android/fcitx5-android) | `flypy-rime-android-fcitx5.zip` | `/sdcard/Android/data/org.fcitx.fcitx5.android/files/data/rime` |
| Linux | [fcitx5-rime](https://github.com/fcitx/fcitx5-rime) | `flypy-rime-linux-fcitx5.zip` | `~/.local/share/fcitx5/rime` |

## 第一性原理：为什么换个平台不用重写输入法？

Rime 只有两层：

- **引擎层（各平台完全一致）**：`*.schema.yaml`、`build/*.bin`、词库、`lua/`、`default.yaml`。
  其中 `build/flypy.{prism,reverse,table}.bin` 就是小鹤音形唯一的字典（不提供明文 `flypy.dict.yaml`），**必须原样保留**。
- **外壳层（平台私有）**：Squirrel 的 `squirrel*.yaml`；Weasel 的 `weasel.custom.yaml`；其余平台一份 `default.custom.yaml`。

因此转换只做三件事：① 原样保留引擎层；② 剔除 `squirrel*.yaml` 与 `__MACOSX`/`.DS_Store` 残留；
③ 给目标前端写最小 `*.custom.yaml` 补丁（Weasel 另移植 `metro` 配色 + 修 Lua 反斜杠路径）。

> 费曼自检：删掉 `build/*.bin` 为什么打不出字？因为小鹤没有明文词表——这三个 .bin 就是字典。
> `*.custom.yaml` 是贴在原书上的「便签纸」(patch)。`schema_list: - schema: flypy` 补丁必须保留：
> 覆盖安装到已有 Rime 环境时，系统共享目录里版本号更高的 `default.yaml`（如 `0.40`）会替换包内的
> `0.38` 版本再应用补丁，缺少 `schema_list` 会导致 `flypy` 不在方案列表里而完全无法输入。
> 「初学模式」会把全码字写入 `flypy_full.txt`（`user_dict: flypy_full` 随之生效）；「熟手模式」则写入
> 带注释头的空白占位 `flypy_full.txt`，既消除 `stabledb 'flypy_full' does not exist` 告警，也避免
> 先装初学包再覆盖熟手包时旧全码字残留。

## 已做的运行时修复与兼容处理

- 保留预编译 `build/flypy.{prism,reverse,table}.bin`，真实 `librime 1.16.1` 可直接加载复用，无需重编主码表。
- 修复源包 `flypy_sys.txt` 第 7185 行丢失的全角单引号词条（`＇\tofbd\t69`），保留合法的 `U+3000` 全角空格词条。
- 修复 `calculator_translator.lua` 在输入未完成的算式（如 `=1+`）时 `load(...)()` 调用 nil 报错的问题，并统一 LF 换行。
- 修正 Linux / fcitx5-android 的 `distribution_code_name` 为前端实际使用的 `fcitx-rime`。
- ZIP 文件名兼容 UTF-8 标志、`0x7075` Unicode Path 额外字段和 cp437 乱码；拒绝加密条目、符号链接与 Zip-Slip 路径。
- 输出 ZIP 使用同目录唯一临时文件原子替换，所有阶段 I/O 失败均以一行 `ERROR` 退出，不泄露半截临时文件或 traceback。

## 快速开始

```bash
python3 -m unittest discover -s tests -v    # 零第三方依赖（Python 3.11+）
python3 scripts/convert.py --platforms all    # 生成 4 个平台包到 dist/
python3 scripts/convert.py --list-platforms   # 查看平台与产物名
```

常用参数：`--source`（默认根目录 ZIP）、`--output`（默认 `dist`）、`--platforms`（`all` 或逗号分隔）、
`--enable-full-code`（初学模式）、`--tag`、`--compress-level`（默认 6）。其余见 `python3 scripts/convert.py --help`。

**GitHub Actions（全手动）**：Actions → **Release FlypyPlatform** → **Run workflow**。主要输入：`tag_name`
（留空自动生成）、`platforms`、`enable_full_code`、`prerelease`、`release_notes`。完成后到 **Releases**
下载 ZIP 与 `SHA256SUMS.txt`。只有 `workflow_dispatch` 会触发；发布前自动跑测试。

## 产物与可复现

输出：`flypy-rime-*.zip`（四平台）、`SHA256SUMS.txt`、`RELEASE_NOTES.md`、`build-manifest.json`。
ZIP 固定排序 / 时间戳（2026-01-01）/ 权限 0644 / `create_system=3`：**同一 Python / zlib 版本下相同输入 → 字节级一致**
（默认 `--compress-level 6`，比 9 快约 3–4 倍、体积只大 ~0.1%）。不带 `--tag` 时自动标签含当天日期，
要全目录可复现请显式传 `--tag`。

## 安装速查

1. 下载对应 ZIP，解压覆盖到上表的用户数据目录，再在输入法菜单或设置里点击 **重新部署**（Trime 叫 **部署**）。
2. `fcitx5-android`：需先装主程序与 Rime 插件并添加「中州韵 (Rime)」；用系统「文件管理器」(DocumentsUI)
   侧边栏的 **小企鹅输入法5** 进入 `data/rime/`（不用 Root/ADB；工作资料下绝对路径可能失效）。
3. `fcitx5-rime`：建议同时安装 `librime-lua` 以启用 Lua 扩展。
4. 更多原理：[Rime 官方文档](https://rime.im/docs/) · [fcitx5-android 官方 FAQ](https://fcitx5-android.github.io/faq/)。

## 仓库结构

- `scripts/convert.py` — 核心转换器（第一性原理注释）
- `tests/test_convert.py` — 单元测试 + 端到端可复现性回归
- `.github/workflows/build-and-release.yml` — 全手动 Release 工作流
- `小鹤音形“鼠须管”for macOS.zip` — 源配置包
- `LICENSE` — MIT

## 许可

[MIT License](<LICENSE>) © 2026 snhun@qq.com
