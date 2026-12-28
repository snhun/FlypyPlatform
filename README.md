# FlypyPlatform

将 macOS 鼠须管（Squirrel）的小鹤音形配置包（`小鹤音形“鼠须管”for macOS.zip`），自动转换并打包为 Windows / Android / Linux 的 Rime 配置包；通过**全手动触发**的 GitHub Actions 发布到 GitHub Release。

适配目标：**既能处理当前官方包，也能处理未来官方只更新版本号/码表、改顶层目录名、增删辅助资源的压缩包。**

| 平台 | 前端 | 产物 | 默认用户数据目录 |
| --- | --- | --- | --- |
| Windows | [Weasel (小狼毫)](https://github.com/rime/weasel) | `flypy-rime-windows-weasel.zip` | `%APPDATA%\Rime` |
| Android | [Trime (同文输入法)](https://github.com/osfans/trime) | `flypy-rime-android-trime.zip` | 引擎目录均为 `/sdcard/Android/data/com.osfans.trime/files/rime`；3.3.13+ 的 `EXTERNAL_SYNC` 模式会在部署前与 SAF 外部目录双向同步 |
| Android | [fcitx5-android](https://github.com/fcitx5-android/fcitx5-android) | `flypy-rime-android-fcitx5.zip` | `/sdcard/Android/data/org.fcitx.fcitx5.android/files/data/rime`（也可从系统「文件」侧边栏「小企鹅输入法5」进入 `data/rime/`） |
| Linux | [fcitx5-rime](https://github.com/fcitx/fcitx5-rime) | `flypy-rime-linux-fcitx5.zip` | `~/.local/share/fcitx5/rime` |

官方参考文档：[Rime 官方文档](https://rime.im/docs/) · [fcitx5-android 官方 FAQ](https://fcitx5-android.github.io/faq/)

## 第一性原理：跨平台转换到底在做什么？

Rime 的组成只有两层：

- **引擎层（各平台共用）**：`flypy.schema.yaml`、预编译码表 `build/*.bin`、辅助词库（`flypydz.dict.yaml`、TSV）、`lua/`、`default.yaml`。
- **外壳与运行时层（因平台/前端而异）**：Squirrel 的 `squirrel*.yaml`、macOS 编译缓存 `build/*.yaml`、运行时状态 `user.yaml` / `*.userdb` / 日志，以及各前端自己的 `*.custom.yaml`。

因此转换器只做四件事：

1. **原样透传引擎层**：`rime/` 下新增的词库、Lua 脚本、配置默认字节级保留；未来官方新增模块不会因白名单漏拷。
2. **剔除平台与运行时残留**：剔除任意层级的 `squirrel.yaml` / `squirrel.custom.yaml`（Weasel 配色在内存中单独读取）、`build/` 下非 `.bin` 的 macOS 编译缓存（防止旧编译配置跳过重编），以及 `user.yaml`、`*.userdb`、日志、`sync/`、`trash/` 等运行时残留。读取端与自检端共用同一过滤规则。
3. **保证干净目录部署后一定能打字**：写入 `default.custom.yaml`（启用主方案的 `schema_list`、源包定制 `punctuator`、桌面端逐键 `ascii_composer`），并附带自包含的 `opencc/` 简繁资源。
4. **确定性打包与先验后写**：固定排序、时间戳、权限与 `create_system`；所有平台包先写入输出目录下的临时暂存目录并通过自检，再统一原子替换到目标目录。

## 关键兼容机制与已做的修复

### 1. 为什么 `default.custom.yaml` 必须有 `schema_list` 和 `punctuator`？

官方用户习惯是「备份后清空用户目录，放入全部文件再重新部署」。但 librime 部署时的 `ConfigFileUpdate("default.yaml", "config_version")` 发现前端共享目录的 `default.yaml`（如 rime-prelude 的 `0.50`、fcitx5-android 的 `0.40`）版本高于源包（`0.38`）时，会把用户目录里的旧 `default.yaml` 移入 `trash/`，改用**共享版 `default.yaml`** 再应用 `default.custom.yaml` 的 `patch:`。

- 若补丁里没有 `schema_list`，启用方案会退回共享默认（`luna_pinyin` 等），导致 `flypy` 不在列表中。
- 若补丁里没有 `punctuator`，源包 `default.yaml` 里的定制标点（如 `/` 直接上屏 `、`、`$` 直接上屏 `$`、`[`/`]` 对应 `【`/`】`）会被共享默认标点替换。转换器会把源包 `default.yaml` 的 `punctuator` 块同步嵌入补丁，避免丢失。
- **删掉了全局 `key_binder/bindings` 补丁**：`[`/`]` 翻页本来就由 `flypy.schema.yaml` 自带，全局只写这两条会**整体替换** `default.yaml` 的默认按键列表，丢掉 `-`/`=` 翻页与默认快捷键。桌面端 `ascii_composer/switch_key/*` 采用逐键路径补丁，不会整块覆盖 `switch_key`。
- 注：`customization.distribution_code_name` 只是元数据，真正生效的是 `patch:` 段。

### 2. 预编译 `.bin` 的跨平台边界（实测核对 librime 源码）

`.bin` 是 mmap 序列化结构而非可执行程序，跨 OS/CPU 架构的障碍是**目标端 librime 的格式版本**，而非 Windows/macOS/Linux 本身：

| 文件 | 当前源包格式 | 目标端行为 |
| --- | --- | --- |
| `flypy.table.bin` | `Rime::Table/4.0` | 各版本 librime 直接复用主码表，无需明文 `flypy.dict.yaml` |
| `flypy.reverse.bin` | `Rime::Reverse/3.1` | 直接复用；必须与 `table.bin` 同源（字典校验和一致） |
| `flypy.prism.bin` | `Rime::Prism/3.0` | librime ≤1.15 直接复用；librime ≥1.16（如新版 Trime）拒绝旧格式并在首次部署时从 `table.bin` 自动重建本机原生 Prism |

**未来包保护（前置防毁码表）**：

- 源包无 `flypy.dict.yaml` 时，librime 若发现 `reverse.bin` 缺失或校验和与 `table.bin` 不一致，会误置 `rebuild_table=true` 并在无源词表下重建空表。转换器会提前解析 `.bin` Metadata 头，强制校验 `Table` 主版本为 4、`Reverse` 为 3.x/4.0 且校验和一致，否则拒绝输出。
- 若未来官方包产出的是高版本 `Prism/4.0`、`Prism/5.0`：旧版 librime（≤1.15）加载 Prism 时**不检查版本上限**，直接喂给旧端有误读风险。转换器对非 `Prism/3.0` 的 `prism.bin` 一律**不随包分发**（保留 `table.bin` + `reverse.bin`），各端首次部署时从 `table.bin` 原生重建，代价仅为首次部署多花几秒编译 Prism。
- 若未来官方提供明文 `flypy.dict.yaml`，会原样透传并由目标端按校验和决定是否重编。

### 3. 自包含 `opencc/s2hk.json`（简繁转换开箱即用）

方案通过 `opencc_config: s2hk.json` 提供简繁转换（含 `Ctrl+j` 快捷键与繁体提示）。librime 查找相对路径 `opencc_config` 时只查 `<用户目录>/opencc/` 和 `<共享目录>/opencc/` 两处，找不到不会回退 `/usr/share/opencc`，而是**静默失效**（日志报 `opencc config not found`）。部分 Linux 发行版的 `fcitx5-rime` 共享目录并未链接 OpenCC 数据。

转换器把仓库内 `assets/opencc/` 中成套的 `s2hk.json`、`STPhrases.ocd2`、`STCharacters.ocd2`、`HKVariants.ocd2` 与 Apache-2.0 `LICENSE.txt` 放进四个平台 ZIP 的根目录 `opencc/` 下。用户目录优先级最高，四端均无需依赖共享目录或手工配置。

### 4. 面向未来官方包的容错设计

- **版本与方案 ID 动态提取**：`version` 只从 `schema:` 块读取（避免被其他块的 `version:` 干扰）；`schema_id`、`translator/dictionary`、全码字 `user_dict` 均从 schema 推导。自动 tag 会对版本号做字符清洗（如 `11.0+fix` → `v11.0-fix-日期`），不会自造非法 tag。
- **必需条件收敛**：有主 `flypy.schema.yaml` 且主词典数据源（明文 `dict.yaml` 或成对 `table.bin`/`reverse.bin`）可用即可。全码字中文名文件、`flypydz` 反查明文、Lua 文件均为「存在则处理，缺失不硬卡」（`--enable-full-code` 下找不到全码字内容才报错）。
- **不覆盖官方自带文件**：熟手模式只在目标 `flypy_full.txt` 不存在时写空白占位，绝不拿占位覆盖官方未来自带的同名文件；初学模式支持从中文名全码字文件归并到目标名。
- **词库清理与编码兼容**：只清理词库 TSV（不动说明文档 `.txt`）的首列为空坏行，保留合法的 `U+3000` 全角空格；仅在文件中尚无 `＇\tofbd` 词条时才补回 `＇\tofbd\t69` 修复，避免未来官方已修或改权重后制造重复词条。文本支持 UTF-8 / UTF-8 BOM / UTF-16 BOM / GB18030 自动识别并统一输出 UTF-8。
- **Lua 补丁幂等且不被注释欺骗**：忽略 `--` 注释行、容忍缩进与空白差异。计算器防崩补丁兼容 Lua 5.1（`loadstring or load`）与 5.2+，并用 `pcall` 双重保护。默认 **best-effort**：若上游改写了目标代码导致未命中，打印 `WARNING`、保留上游原文件继续产出四个平台，并把 `applied / already_applied / skipped` 写入 `build-manifest.json` 与 Release Notes；传 `--strict-patches` 可恢复未命中即报错。
- **ZIP 安全与性能**：两遍扫描（先只看中央目录定位 `rime/` 根，再只流式读取该前缀下需保留的条目；前缀外的大文件或坏编码文件绝不读取）；按**实际解压字节数**执行限额（防伪造中央目录 `file_size` 的 zip 炸弹）；拦截 Zip-Slip、NTFS ADS 冒号、Windows 保留名、控制字符、重复条目、符号链接、FIFO 等非普通文件及加密条目。

## 快速开始

```bash
python3 -m unittest discover -s tests -v     # 零第三方依赖（Python 3.11+ 标准库 unittest）
python3 scripts/convert.py --platforms all    # 生成 4 个平台包到 dist/
python3 scripts/convert.py --list-platforms   # 查看平台与产物名
```

常用参数：

- `--source`（默认仓库根目录源 ZIP；测试也可用环境变量 `SOURCE_ZIP` 指定）
- `--output`（默认 `dist`）、`--platforms`（`all` 或 `weasel,trime,fcitx5-android,fcitx5-rime` 子集）
- `--enable-full-code`（初学模式，启用全码字词库）
- `--strict-patches`（Lua 补丁未命中即失败，默认仅告警）
- `--tag`、`--compress-level`（默认 6，比 9 快数倍而体积仅差约 0.1%）、`--release-notes`、`--github-output`

## GitHub Actions（全手动发布）

Actions → **Release FlypyPlatform** → **Run workflow**。只有 `workflow_dispatch` 触发，不监听 push/PR。

- **双 Job 最小权限**：`build` job 只有 `contents: read` 权限，负责跑单元测试（`env.SOURCE_ZIP` 与构建使用同一个 `inputs.source_zip`）和打包，产物经 `upload-artifact@v7` 传递；`release` job 才授予 `contents: write`，用 `download-artifact@v8` 拉取已验证产物发布。
- **防误覆盖**：同名 Release 默认不覆盖资产（`overwrite_files: false`）；确需覆盖时勾选输入 `allow_overwrite`。自动 tag 含日期，建议同日多次发布时显式填写不同 `tag_name`。
- 子集构建会自动清理 `dist/` 中本次未生成的其他旧平台 ZIP，避免混入发布资产。

## 产物与可复现

输出：`flypy-rime-*.zip`（所选平台）、`SHA256SUMS.txt`、`RELEASE_NOTES.md`、`build-manifest.json`。
ZIP 固定排序 / 时间戳（2026-01-01）/ 权限 0644 / `create_system=3`：**同一 Python / zlib 版本下相同输入与参数 → 字节级一致**（不带 `--tag` 时自动 tag 含 UTC 当天日期）。

## 安装速查（干净用户目录部署基线）

> 每个 ZIP 内都附有对应平台的 `README_<platform>.txt` 详细说明。

1. **先备份**：清空目录会删除 `*.userdb` 个人词频、即时加词记录和同步配置，需要保留请先备份。
2. **清空**对应前端的用户数据目录；在本机**先解压 ZIP**，将解压出的**全部文件和文件夹**放进用户目录**根层**（不要多套一层目录），再点击 **重新部署**（Trime 叫 **部署**）。
3. **Trime 3.3.13+ 存储模式**：先在同文设置确认存储模式（3.3.0–3.3.12 无此选项，直接用 `files/rime`）。两种模式下 librime 引擎目录均为 `.../files/rime`；`EXTERNAL_SYNC`（外部同步）会在部署/同步前把 SAF 所选外部目录与 `files/rime` **双向镜像同步**（任一侧的删除也会传播到另一侧）。建议先备份，再**清空 SAF 所选外部目录并放入解压后的全部文件**，然后点击「部署」让 Trime 自动同步；切勿只清空或混拷其中一侧。
4. **fcitx5-android**：分别安装主程序 APK 与 Rime 插件 APK（`org.fcitx.fcitx5.android.plugin.rime`），**二者须来自同一发布渠道以保证签名一致**（Google Play 与 GitHub Release / F-Droid 签名不通用），然后在设置中启用「中州韵 (Rime)」。系统自带「文件」(DocumentsUI)**不能直接解压 ZIP** 到 SAF 目录，请先在电脑解压，再通过系统「文件」侧边栏「小企鹅输入法5」进入 `data/rime/` 复制（Android 11+ 普通文件管理器常无权访问 `Android/data`）。
5. **Lua 插件依赖**：日期（`orq`）、时间（`ouj`）、计算器与即时加删词依赖 `librime-lua`。Trime、fcitx5-android 插件及现代 Weasel 官方构建通常已内置；Linux `fcitx5-rime` 若未装系统 `librime-lua` 插件包，**主码表打字不受影响**，但上述 Lua 功能不会生效。

## 仓库结构

- `scripts/convert.py` — 核心转换器（纯标准库）
- `tests/test_convert.py` — 单元测试 + 未来包变体测试 + 真实源包端到端可复现测试
- `assets/opencc/` — 自包含 `s2hk.json` 及配套 `.ocd2` 词典（来自 OpenCC，Apache-2.0）
- `.github/workflows/build-and-release.yml` — 全手动 Release 工作流
- `小鹤音形“鼠须管”for macOS.zip` — 源配置包
- `LICENSE` — MIT

## 许可

本项目代码与文档使用 [MIT License](<LICENSE>)。
`assets/opencc/` 下的 OpenCC 配置与词典文件来自 [OpenCC](https://github.com/BYVoid/OpenCC)，遵循 Apache License 2.0（完整许可见 `assets/opencc/LICENSE.txt`，该文件也会随包分发）。
