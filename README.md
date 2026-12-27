# FlypyPlatform

将项目根目录的 macOS 鼠须管配置包（`小鹤音形“鼠须管”for macOS.zip`）自动转换、校验并打包为以下四个平台的 Rime 配置包，并通过 **全手动触发的 GitHub Actions** 一键发布到 GitHub Release：

- **Windows**：[rime/weasel](https://github.com/rime/weasel)（小狼毫）
- **Android**：[osfans/trime](https://github.com/osfans/trime)（同文输入法）
- **Android**：[fcitx5-android/fcitx5-android](https://github.com/fcitx5-android/fcitx5-android)（小企鹅输入法 Android 版）
- **Linux**：[fcitx/fcitx5-rime](https://github.com/fcitx/fcitx5-rime)（小企鹅输入法 Linux 版）

---

## 第一性原理：这套转换为什么能成立？（费曼版解释）

如果你把 Rime 输入法想象成一辆汽车，它其实由两部分组成：

1. **发动机（`librime` 核心引擎）**：负责读码表、算候选词、跑 Lua 脚本（日期 `orq`、时间 `ouj`、计算器、即时加删词）。不管装在 macOS、Windows、Linux 还是 Android 上，**发动机图纸完全一样**。
2. **车身与仪表盘（各系统前端外壳）**：macOS 叫鼠须管（Squirrel），Windows 叫小狼毫（Weasel），Android 有同文（Trime）和小企鹅（fcitx5-android），Linux 有 fcitx5-rime。它们只负责窗口长什么样、按键怎么交给发动机。

基于这个本质，跨平台转换不需要“重写输入法”，只需要精准做三件事：

- **完整保留发动机资产**：尤其是 `build/flypy.{prism,reverse,table}.bin`。小鹤音形不提供明文 `flypy.dict.yaml`，这三个 `.bin` 文件就是预编译好的整套字典——丢了它们，任何平台都打不出字。
- **剥离 macOS 专属外壳**：剔除 `squirrel.yaml`、`squirrel.custom.yaml` 以及 `__MACOSX` / `.DS_Store` 等残留文件，避免污染其他平台目录。
- **换上目标平台外壳补丁**：利用 Rime 的 `*.custom.yaml` 补丁机制（就像贴在原书上的便签纸，只覆盖差异项，不破坏系统默认配置），分别生成各平台的 `default.custom.yaml`，并为 Windows 小狼毫移植 `metro` 配色主题（`weasel.custom.yaml`）和修复 Lua 反斜杠路径兼容。

## 工程与性能优化设计

- **零外部依赖**：`scripts/convert.py` 与 `tests/test_convert.py` 仅使用 Python 3 标准库，GitHub Actions 无需下载任何第三方包。
- **单次内存读取，零临时目录 I/O**：源包解压后仅约 6.5 MiB，脚本一次性读入内存为只读映射，直接流式生成 4 个目标包，彻底消除磁盘反复复制与清理开销。
- **确定性可复现构建**：所有输出 ZIP 固定文件排序、标准权限与时间戳，相同源包在不同机器、不同时间构建都会得到**字节级一致的产物和 SHA256 校验值**。
- **发布前自动自检**：每次手动触发工作流，都会先运行 `unittest` 回归测试，再对每个生成的 ZIP 执行 CRC 校验、核心文件完整性校验和 macOS 配置防泄漏检查，全部通过才发布 Release。

## 仓库目录结构

```text
.
├── .github/
│   └── workflows/
│       └── build-and-release.yml   # 全手动 workflow_dispatch：测试 -> 转换校验 -> 发布 Release
├── scripts/
│   └── convert.py                  # 核心转换器（支持本地运行与 CI 调用）
├── tests/
│   └── test_convert.py             # 单元测试 + 端到端可复现性回归测试
├── 小鹤音形“鼠须管”for macOS.zip    # 原始 macOS 鼠须管配置包
├── .gitignore
└── README.md
```

## 快速上手

### 1. 推送到你的 GitHub 仓库

```bash
git init
git add .
git commit -m "init: FlypyPlatform converter and manual release workflow"
git branch -M main
git remote add origin https://github.com/<你的用户名>/<你的仓库名>.git
git push -u origin main
```

### 2. 全手动触发 Workflow 并发布 Release

工作流仅配置了 `workflow_dispatch`，推送代码不会自动消耗 Actions 额度：

1. 进入仓库 **Actions** 页面，选择 **Release FlypyPlatform**。
2. 点击 **Run workflow**，按需设置参数：
   - `tag_name`：Release 标签（留空自动生成，如 `v10.26.12-20261227`）。
   - `source_zip`：根目录源压缩包名称（默认 `小鹤音形“鼠须管”for macOS.zip`）。
   - `platforms`：`all` 或逗号分隔子集（如 `weasel,fcitx5-rime`）。
   - `enable_full_code`：勾选后会把 `flypy_full全码字.txt` 自动启用为 `flypy_full.txt`（初学模式）。
   - `prerelease` / `release_notes`：是否设为预发布、附加说明。
3. 运行完成后，直接前往 **Releases** 页面下载各平台 ZIP 包与 `SHA256SUMS.txt`。

### 3. 本地测试与手动构建

```bash
# 运行全部单元测试与可复现性回归测试
python3 -m unittest discover -s tests -v

# 本地生成全部 4 个平台适配包到 dist/
python3 scripts/convert.py --source '小鹤音形“鼠须管”for macOS.zip' --output dist --platforms all
```

## 各平台安装速查

| 平台 | 适用前端 | Release 压缩包 | 默认用户数据目录 |
| --- | --- | --- | --- |
| Windows | [Weasel (小狼毫)](https://github.com/rime/weasel) | `flypy-rime-windows-weasel.zip` | `%APPDATA%\Rime` |
| Android | [Trime (同文输入法)](https://github.com/osfans/trime) | `flypy-rime-android-trime.zip` | `/sdcard/rime` |
| Android | [fcitx5-android](https://github.com/fcitx5-android/fcitx5-android) | `flypy-rime-android-fcitx5.zip` | DocumentsUI -> 小企鹅输入法5 -> `data/rime/` |
| Linux | [fcitx5-rime](https://github.com/fcitx/fcitx5-rime) | `flypy-rime-linux-fcitx5.zip` | `~/.local/share/fcitx5/rime` |

> **Android `fcitx5-android` 特别提示**（参考 [官方 FAQ](https://fcitx5-android.github.io/faq/)）：
> 无需 Root 或 ADB，直接打开手机系统内置的「文件管理器」（DocumentsUI），在左侧边栏选择 **小企鹅输入法5**，即可直接进入应用数据目录并将压缩包内容解压到 `data/rime/`，也能避免部分设备配置“工作资料”后绝对路径失效的问题。

所有平台解压覆盖完成后，在输入法菜单或设置中点击 **重新部署** 即可生效。更多 Rime 定制原理可参阅 [Rime 官方文档](https://rime.im/docs/)。
