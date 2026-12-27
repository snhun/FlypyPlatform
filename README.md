# FlypyPlatform

把一份 **macOS 鼠须管（Squirrel）** 的小鹤音形配置包，自动转换、校验并打包成四个平台的 **Rime 配置包**，再用**全手动触发的 GitHub Actions** 一键发布到 GitHub Release。

| 平台 | 适用前端 | 产物文件 | 默认用户数据目录 |
| --- | --- | --- | --- |
| Windows | [Weasel (小狼毫)](https://github.com/rime/weasel) | `flypy-rime-windows-weasel.zip` | `%APPDATA%\Rime` |
| Android | [Trime (同文输入法)](https://github.com/osfans/trime) | `flypy-rime-android-trime.zip` | `/sdcard/Android/data/com.osfans.trime/files/rime`（3.3.12+） |
| Android | [fcitx5-android](https://github.com/fcitx5-android/fcitx5-android) | `flypy-rime-android-fcitx5.zip` | `/sdcard/Android/data/org.fcitx.fcitx5.android/files/data/rime` |
| Linux | [fcitx5-rime](https://github.com/fcitx/fcitx5-rime) | `flypy-rime-linux-fcitx5.zip` | `~/.local/share/fcitx5/rime` |

---

## 第一性原理：这套转换为什么能成立？（费曼版解释）

把 Rime 输入法想象成一辆汽车，它其实只有两部分：

1. **发动机（`librime` 核心引擎）**：读码表、算候选词、跑 Lua 脚本（日期 `orq`、时间 `ouj`、计算器、即时加删词）。
   它**完全不知道自己在什么操作系统上**——macOS、Windows、Linux、Android 装的是同一套发动机，图纸一模一样。
2. **车身与仪表盘（各系统前端外壳）**：macOS 叫鼠须管（Squirrel），Windows 叫小狼毫（Weasel），Android 有同文（Trime）与
   小企鹅（fcitx5-android），Linux 有小企鹅（fcitx5-rime）。它们只负责窗口长什么样、按键怎么交给发动机。

**因此，跨平台转换不需要“重写输入法”，只需要精准做三件事：**

1. **完整保留发动机资产** —— 特别是 `build/flypy.{prism,reverse,table}.bin`。
   小鹤音形不提供明文 `flypy.dict.yaml`，这三个 `.bin` 文件就是**预编译好的整套字典**；丢了它们，任何平台都打不出字。
2. **剥离 macOS 专属外壳** —— 剔除 `squirrel.yaml`、`squirrel.custom.yaml` 以及 `__MACOSX` / `.DS_Store` 等残留，
   避免污染其他平台的目录。
3. **换上目标平台外壳补丁** —— 利用 Rime 的 `*.custom.yaml` 补丁机制（像贴在原书上的便签纸：只覆盖差异项，
   不改系统默认配置），为各平台生成 `default.custom.yaml`；给 Windows 小狼毫移植 `metro` 配色
   （`weasel.custom.yaml`），并修一处 Lua 在 Windows 下的反斜杠路径判断。

### 费曼式自检：用六个问题确认自己真的懂了

1. **为什么删掉 `build/*.bin` 就打不出字？**
   因为小鹤音形没有公开的 `flypy.dict.yaml` 明文，`librime` 实际读的字典就是这三个预编译二进制文件。
2. **为什么 `*.custom.yaml` 不用写全量配置？**
   Rime 的 `patch` 机制是 “合并” 而不是 “替换”：只写要改的那几行，其余沿用原配置，所以更小、更稳。
3. **为什么必须删掉 `squirrel.yaml`？**
   它是鼠须管专属的外壳配置；别的平台不读它，留着只会多一份不认识的文件（还可能误导）。
4. **为什么 Windows 包要多一个 `weasel.custom.yaml`？**
   小狼毫的外观只在 `weasel.custom.yaml` 里读。macOS 的 metro 配色要被 “翻译” 成 Weasel 的 `style/...` 字段。
5. **为什么要修 Lua 的 `dir:sub(-1) ~= "/"`？**
   Windows 的 `get_user_data_dir()` 可能以 `\` 结尾；原判断只认 `/`，会拼出 `...\\/lua...` 这类无效路径。
6. **为什么「初学模式」只是改一个文件名？**
   `flypy.schema.yaml` 里 `custom_phraseQMZ.user_dict` 写死了 `flypy_full`，Rime 会去找 `flypy_full.txt`；
   原始文件叫 `flypy_full全码字.txt`（故意不生效）。把它改名成 `flypy_full.txt` 就等于“启用全码字”。

## 转换流水线（读代码时对照）

1. 把源 ZIP **只读一次**进内存（文件名按 `0x800` UTF-8 标志 / `0x7075` Unicode Path 额外字段 / UTF-8 → GB18030 兜底解码）；
2. 找到 `flypy.schema.yaml` 所在的 `rime/` 根目录，拆出**引擎核心层**，过滤 `squirrel*.yaml` 与系统垃圾文件；
3. 校验必需资产（`REQUIRED_CORE_FILES`），缺任何一个立即失败；
4. 逐个平台生成文件表 → 确定性 ZIP → 立刻 `testzip` + 「必含/禁含」复核 → SHA256；
5. 写 `SHA256SUMS.txt`、`RELEASE_NOTES.md`、`build-manifest.json`，并可把 `tag` / `release_name` 写进 `$GITHUB_OUTPUT`。

## 快速上手

### 方式一：GitHub Actions 一键发布（推荐）

本仓库的 `origin` 已配置为 `git@github.com:snhun/FlypyPlatform.git`，推送 `main` 后：

1. 进入仓库 **Actions** 页面，选择 **Release FlypyPlatform**。
2. 点击 **Run workflow**，按需设置参数：

| 输入 | 默认 | 含义 |
| --- | --- | --- |
| `tag_name` | 空（自动生成，如 `v10.26.12-20261227`） | Release 标签 |
| `source_zip` | `小鹤音形“鼠须管”for macOS.zip` | 根目录源压缩包文件名 |
| `platforms` | `all` | `all` 或逗号分隔子集（`weasel,trime,fcitx5-android,fcitx5-rime`） |
| `enable_full_code` | `false` | 勾选后把 `flypy_full全码字.txt` 启用为 `flypy_full.txt`（初学模式） |
| `prerelease` | `false` | 是否设为预发布 |
| `release_notes` | 空 | 附加发布说明 |

3. 运行完成后，到 **Releases** 页面下载各平台 ZIP 包与 `SHA256SUMS.txt`。

> 工作流只配置了 `workflow_dispatch`（全手动），推送代码不会自动消耗 Actions 额度；并在发布前自动运行
> 全部单元测试 → 转换 → 完整性自检。权限只有 `contents: write`（最小权限）。

### 方式二：本地运行

```bash
# 运行全部单元测试与端到端可复现性测试（Python 3.11+，零第三方依赖）
python3 -m unittest discover -s tests -v

# 本地生成全部 4 个平台适配包到 dist/
python3 scripts/convert.py --source '小鹤音形“鼠须管”for macOS.zip' --output dist --platforms all

# 查看支持的平台与产物名
python3 scripts/convert.py --list-platforms

# 只生成某一个平台并开启初学模式
python3 scripts/convert.py --platforms weasel --enable-full-code
```

### 命令行参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--source PATH` | `小鹤音形“鼠须管”for macOS.zip` | 源 ZIP（可相对当前目录，也可相对仓库根目录） |
| `--output DIR` | `dist` | 输出目录 |
| `--platforms LIST` | `all` | `all` 或逗号分隔子集 |
| `--enable-full-code` | 关 | 初学模式：启用 `flypy_full.txt` |
| `--compress-level N` | `6` | ZIP 压缩等级 1–9（速度与体积折中） |
| `--tag TEXT` | 自动 | Release 标签名（只允许字母数字 `._-`） |
| `--release-notes TEXT` | 空 | 追加到 `RELEASE_NOTES.md` 的说明 |
| `--github-output FILE` | 空 | 写 `tag=` / `release_name=`（GitHub Actions 用） |
| `--list-platforms` | — | 列出平台后退出 |
| `--version` | — | 打印版本 |

## 产物说明

每次构建都会在输出目录生成：

- `flypy-rime-*.zip` —— 四个平台各一份（见上表）；每个包内含引擎核心层 + 平台补丁 + `README_<平台>.txt`；
- `SHA256SUMS.txt` —— 各 ZIP 的 SHA256 校验值；
- `RELEASE_NOTES.md` —— 可直接作为 Release 正文的 Markdown（含平台表、安装步骤、校验值）；
- `build-manifest.json` —— 机器可读的构建清单（版本、标签、平台、校验值）。

> 确定性可复现：所有 ZIP 固定条目排序、时间戳（2026-01-01）、权限（0644）与 `create_system`，
> 同一 Python / zlib 版本下相同输入 → **字节级一致**的产物与 SHA256（测试已同机两次验证）。
> 默认 `--compress-level 6`：本机实测比 level=9 快约 3–4 倍，体积只大 ~0.1%。
> 注意：不带 `--tag` 时自动标签含当天日期，跨日构建的元数据文件（manifest / notes）会不同；
> 要全目录可复现，请显式传 `--tag`。

## 各平台安装速查

| 平台 | 适用前端 | Release 压缩包 | 默认用户数据目录 |
| --- | --- | --- | --- |
| Windows | [Weasel (小狼毫)](https://github.com/rime/weasel) | `flypy-rime-windows-weasel.zip` | `%APPDATA%\Rime` |
| Android | [Trime (同文输入法)](https://github.com/osfans/trime) | `flypy-rime-android-trime.zip` | `/sdcard/Android/data/com.osfans.trime/files/rime`（3.3.12+，旧版 `/sdcard/rime`） |
| Android | [fcitx5-android](https://github.com/fcitx5-android/fcitx5-android) | `flypy-rime-android-fcitx5.zip` | DocumentsUI → 小企鹅输入法5 → `data/rime/` |
| Linux | [fcitx5-rime](https://github.com/fcitx/fcitx5-rime) | `flypy-rime-linux-fcitx5.zip` | `~/.local/share/fcitx5/rime` |

> **Android `fcitx5-android` 特别提示**（参考 [官方 FAQ](https://fcitx5-android.github.io/faq/)）：
> 无需 Root 或 ADB。打开系统内置「文件管理器」（DocumentsUI），左侧边栏选择 **小企鹅输入法5**，
> 即可直接访问 `/sdcard/Android/data/org.fcitx.fcitx5.android/files/` 下的文件，进入 `data/rime/`（不存在就新建）。
> 若配置了「工作资料」，绝对路径可能失效，用 DocumentsUI 进入可避开这个问题。
> fcitx5-android 需先安装主程序与 Rime 插件（fcitx5-android-plugin-rime），并在输入法列表中添加「中州韵 (Rime)」。

前置条件：fcitx5-rime 建议同时安装 librime-lua 以启用 Lua 扩展。
所有平台解压覆盖完成后，在输入法菜单或设置中点击 **重新部署**（Trime 叫 **部署**）即可生效。
更多 Rime 定制原理请参阅 [Rime 官方文档](https://rime.im/docs/)。

## 仓库目录结构

```text
.
├── .github/
│   └── workflows/
│       └── build-and-release.yml   # 全手动 workflow_dispatch：测试 → 转换校验 → 发布 Release
├── scripts/
│   └── convert.py                  # 核心转换器（含第一性原理注释，支持本地与 CI 调用）
├── tests/
│   └── test_convert.py             # 单元测试 + 端到端可复现性回归测试
├── 小鹤音形“鼠须管”for macOS.zip    # 原始 macOS 鼠须管配置包
├── LICENSE                         # MIT
├── .gitignore
└── README.md
```

## 常见问题

- **为什么不直接用原来的 macOS 配置？** 因为 `squirrel*.yaml` 是鼠须管的外壳配置，别的平台不认识；且 `default.custom.yaml`
  里的按键/切换策略在手机上也不合适，需要按平台精简。
- **`build/*.bin` 能删吗？** 不能。它们就是字典；删了就没有候选词。
- **为什么 Windows 包多一个 `weasel.custom.yaml`？** 只有小狼毫读它（`metro` 配色与字体布局）。
- **「初学模式」和「熟手模式」差在哪里？** 见上文费曼自检第 6 问：改名 `flypy_full.txt` 即可。
- **构建结果换了台机器还一样吗？** 同一 Python / zlib 版本下，时间、顺序、权限、`create_system` 全部固定为常量，结果字节级一致；Python / zlib 版本不同，deflate 压缩流可能有差异。
- **为什么 ZIP 文件名要特殊处理？** 中文 ZIP 常缺 `0x800` 标志；脚本会按 UTF-8 → GB18030 兜底并尊重 `0x7075` Unicode Path。

## 许可证

[MIT License](<LICENSE>) © 2026 snhun@qq.com。
