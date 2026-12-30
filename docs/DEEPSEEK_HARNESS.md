# DeepSeek Harness 文献检索插件

“文献检索与证据整理”在当前 DSH 配置中注册三项技能、`/literature` 帮助命令和版本更新面板。桌面版同一配置中的各个工作区均可使用。停用插件会撤下这些功能，重新启用即可恢复。

## 首次安装

1. 从可信发布渠道取得 `dsh-literature-search-版本号.tgz`，将它放在固定位置，保持压缩状态。源码 ZIP、wheel 和 Python 的 `.tar.gz` 是其他发行文件。
2. 在 DSH 进入 **插件 → 添加插件旁的下拉菜单 → 安装第三方插件**。将这个 `.tgz` 的完整本机路径粘贴到“包名或地址”，路径外不加引号。
3. 点击 **安装 → 立即启用**。在“已安装插件”中打开“文献检索与证据整理”，确认组件显示“运行中”。如果 DSH 提示重启，保存工作后重启。
4. 在会话输入 `/literature`，或直接描述任务。会话需支持技能和命令执行。插件检测更新和安装均无需模型密钥。

若工作区曾经用脚本生成过 `.dsh/skills`，请先参阅下文的旧版迁移说明。同名工作区技能可能优先于插件加载。

## 如何更新

**插件自动检查，用户决定是否安装。** 启用后打开 DSH 客户端时检查一次，保持运行时每 12 小时检查一次。发现新版后点击 **查看更新 → 立即更新**。也可以随时进入 **插件 → 文献检索与证据整理 → 检查更新**。没有新版时不显示安装按钮。点“稍后提醒”会收起本次通知。

- 检查读取[本项目 GitHub 发布记录](https://github.com/Jimmy-ui456/literature-review-pipeline/releases)，只识别形如 `dsh-v1.2.3` 的正式 Release，忽略草稿、预发布、普通代码提交和 Python 版本。没有符合条件的发布时会显示“GitHub 暂无正式插件版本”。
- 点击更新后再次核对发布状态、提交、插件名称和版本。独立压缩包首次升级会切换到同一项目的固定 Git 提交，之后通过 DSH 原生更新接口升级。通常无需自行下载、解压、卸载或重装。更新需要 Git 和能访问 GitHub 的网络。
- 版本请求只读取公开仓库元数据和包清单，不上传论文、会话、个人设置或本地文件。无法检查时可以继续使用当前版本。安装失败时请核对插件页的版本和运行状态，按提示检查 Git、网络和 DSH 版本。DSH 尝试恢复旧版本时，以实际结果为准。
- 在 DSH 直接添加源码目录会建立链接。为保护原目录，此类安装只提示新版，不执行覆盖升级。请在原项目中维护源码。仅保存分支或标签的 Git 安装也不支持原生升级。
- 停用后不再定时检查。卸载请在插件页使用 **卸载**，无需手改 DSH 配置。研究结果请保存在工作区。卸载不清理原始资料、外部 Python 环境和开发备份。

以上流程在 DSH `0.3.0-rc.3` 验证。其他插件的可更新性取决于各自来源，详见 [DSH 插件管理说明](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/boot/plugin-manager/README.zh.md)。

## 试用

| 调用 | 示例 |
| --- | --- |
| `/literature-research` | 为 photonic crystal fiber 只生成离线检索计划，返回计划文件位置。 |
| `/literature-research` | 用本地筛选结果规划综述，列出各节可回查的原句、尚待核验的文献和要补查的问题。 |
| `/paper-data-extraction` | 提取附件第 3 页表格，保留单位、脚注和页码，生成复核表。 |
| `/word-zotero-citations` | 离线扫描这份 Word 文稿中的 DOI 引用，保留原稿。 |

第一个例子成功时，`discovery.json` 的状态为 `offline_plan`。生成计划不访问文献数据库，Harness 对话本身仍会使用所选模型。

编排用 `litsearch.synthesis`，默认不联网。打开生成的 `index.html`，调整问题并选择已审论点，下载下一版大纲再生成。工作稿改写需作者核对，原审核结果保持不变。生成 Word 核对稿时在所选 Python 环境安装 `python-docx>=1.1,<2`，无需启动 Word 或 Zotero。

## Python 与可选功能

运行文献工具需要 Python 3.10+。插件按顺序查找环境变量 `LITSEARCH_DSH_PYTHON` 指定的绝对路径、本机同步工具保存的解释器、DSH 主目录下的 `literature-search/venv`、开发目录内的 `.venv`、DSH 自带 Python 和系统 Python。插件自身不会在启用时下载依赖。

DSH 自带环境缺少所需库时，可在独立环境安装。下面的 Windows PowerShell 示例适用于默认 DSH 主目录。自定义了 `DSH_HOME` 时，请相应替换目录。

```powershell
$runtime = Join-Path $HOME '.dsh\literature-search\venv'
py -3 -m venv $runtime
& "$runtime\Scripts\python.exe" -m pip install "openpyxl>=3.1,<4" "pypdf>=5,<7" "lxml>=5,<7"
& "$runtime\Scripts\python.exe" -m pip install "pdfplumber>=0.11,<0.12" "pypdfium2>=4.30,<6" "Pillow>=10,<13" "pywin32>=306,<400"
```

第二条安装命令用于 PDF 表格、OCR 和 Windows Word 操作。OCR 还需要 Tesseract 及对应语言包。操作 Word 需要 Windows、Word 和 Zotero 插件。读取 BibTeX 另需 `bibtexparser>=2.1,<3` 和 `pylatexenc>=2.10,<3`。在 macOS 或 Linux 使用虚拟环境的 `bin/python`，跳过 `pywin32`。依赖版本以项目的 `pyproject.toml` 为准。

## 从本地源码一键同步与旧版迁移

本节供维护本地源码的人使用。通过插件页安装的普通用户直接在插件详情更新。

1. 首次使用先启动一次 DSH 桌面版，让它初始化配置。独立克隆可在仓库根目录建立 `.venv` 并用其 Python 运行 `python -m pip install -e ".[parsing,citations,bibtex]"`。也可指定已有解释器。
2. 使用本地同步脚本前，请保存工作并完全退出 DSH 桌面版。Windows 双击仓库的 `Sync-DeepSeek.cmd`。若使用外层研究工作区，双击外层的 `一键同步到DeepSeek.cmd`。这两个入口默认将本地工作树打成独立插件包，通过桌面版内置的 DSH CLI 安装到 `desktop` 配置。未提交的更新也能同步。
3. 脚本从安装目录读回并核对文件。旧脚本管理的三项工作区技能只在验证通过后才移到 `.dsh/literature-skills-backup-*/`。同名外来技能、目录链接或修改过的文件会阻止迁移，其他技能保持原样。不要直接删除整个技能目录。
4. 再次打开 DSH，在插件页核对版本。后续本地同步仍使用同一文件。内容未变化时跳过安装。已停用的插件不会自动启用。切换到 GitHub 版后用插件页更新，本地同步工具不会覆盖 Git 来源或降级。插件页里的“立即更新”可以在 DSH 运行时使用。

同步工具在 DSH 主目录的 `literature-search/packages` 下缓存按内容摘要命名的压缩包，并在 `literature-search/python.json` 保存所选解释器路径。缓存和解释器路径不进入发布包。处理用户文件的环境和研究输出与插件版本分开。

只读核对可执行 `& '.\Sync-DeepSeek.cmd' --check`。退出码 0 表示一致，1 表示待同步，2 表示路径、环境或文件冲突。命令行用 `python scripts/sync_deepseek.py --plugin`，按需指定 `--profile web`、`--workspace`、`--python` 或 `--dsh`。后者接受官方命令的绝对路径。

只需要旧式工作区技能时可显式传 `--skills`。请先停用原生插件，避免重复。旧模式仅写入所选工作区的 `.dsh/skills/`，没有插件更新按钮。工作区发现规则见 [DSH 技能说明](https://deepseek-harness.github.io/deepseek-harness/reference/subsystems/skills)。
