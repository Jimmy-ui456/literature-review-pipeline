# 综述文献检索与证据整理

> 早期实验工具，适合试用、审查和贡献。已有[六个公开课题的离线初筛实测](docs/SCREENING_VALIDATION.md)，不同课题的漏收率差异很大。写进综述前仍需逐篇复核。本项目采用 MIT License，见 [LICENSE](LICENSE)。

这是一个面向综述准备的文献检索与证据整理工具，当前提供可配置的微生物代谢工程课题与独立工程主题预检。它把检索、去重、身份核验、PDF 身份比对、证据定位和人工审阅分开保存；候选记录、自动分类或同句数字都不是科学结论。

## 唯一源码与发布入口

本 Git 仓库就是唯一源码入口：在原研究工作区中路径为 `github_release/literature-search/`；独立克隆后直接使用克隆根目录。功能代码、配置、测试、文档和打包配置只在这里维护。外层工作区的历史脚本只作转发，不再同步另一套实现。

发行文件由脚本生成，不能当作另一份源码编辑：

```powershell
python -m pip install -e ".[parsing,test,release]"
python -m unittest discover -s tests -v
python scripts/build_release.py --out-dir dist/local-release
```

脚本生成白名单源码 ZIP、wheel、sdist 和 SHA-256 清单；输出目录必须是新的 `dist/` 子目录。CI 使用同一发布脚本。日常上传 GitHub 只需在本仓库检查改动、提交和推送；无需复制源码或同步工作区。详细流程见 [RELEASING.md](docs/RELEASING.md)，详细管线用法见 [PIPELINE_GUIDE.md](docs/PIPELINE_GUIDE.md)。

## 安装

需要 Python 3.10 或更高版本。在本仓库根目录创建独立环境后安装：

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install .
```

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
```

查看命令和运行测试：

```powershell
python -m litsearch --help
python -m unittest discover -v
```

```sh
python -m litsearch --help
python -m unittest discover -v
```

内置课题为 `pantothenate`、`lysine` 和 `glutathione`。它们是词表和筛选协议，不代表覆盖所有文献。

### 用窗口检索自己的课题

Windows 安装依赖后，双击 [Public-Search.cmd](Public-Search.cmd)。已安装 Python 包且支持 Tk 的桌面环境也可运行 `literature-public-search`。

1. 每行写一个公开名称或同义词，最多 6 行。默认用 Europe PMC 和 Crossref。还可选 OpenAlex、OpenAIRE、DOAJ，或让 Europe PMC 另查开放题录。计算机科学主题可加选 dblp，补充期刊与会议论文题名。勾选“Crossref 补查出版平台”，每个词每页多查一次，寻找有公开全文入口的期刊和会议。
2. 每个词在每个来源默认取前 20 条，想多看一些可选前 50 条。点击“核对并检索”，检查哪些词会发给哪个来源。点击“确认联网”才会发送。
3. 点击“查看初筛结果”，检查哪些词额外找到了候选。还想多看一些时，点“再查一页”，选择上次的结果文件夹，每个词在每个来源最多查 3 页。网络中断后可选“补查失败项”，断网复算选“离线重放”。
4. 想核对其中几篇，点击“选篇核验”，选原检索文件夹。按题名、年份或编号查找，双击选 1 至 5 条。初筛只见题名且没入选的记录可切换到“补查缺摘要”查找。确认编号和接收方后再联网，结果单独保存。
5. 想找更多论文，点“加查来源”或“补筛写法”。有两份独立的公开检索结果时，点“合并初筛”，在本机去重并检查新旧记录的冲突。
6. 想读原文，点“获取全文”，选择初筛结果文件夹。先选必读文章，再设目标篇数，按需勾选“同时获取公开 PDF”和“分散平台”。若其他清单里已有部分 PDF，先点“跨批去重”，再补齐。核对发送的编号和平台后点“确认获取全文”。在“查看阅读清单”里打开 PDF 或正文，查看未取得的原因。多批结果可用“跳过已查”载入，再点“生成总清单”离线汇总。
7. 查计算机科学论文时，可在补齐前勾选“同时获取公开 PDF”，以便考虑 JOSS 和 ACL Anthology 的论文。另查作者稿时点“查 arXiv”。可用题名关键词，或从初筛的 `arxiv_leads.csv` 复制编号和题名两列。按编号查询时只发送公开编号，题名在本机核对。再用“核对作者稿”检查版本和许可。查看[各平台的适用范围](docs/OPEN_READING.md)。

请保留完整的结果文件夹。检索阶段只取题录，获取全文需单独确认。开放版、作者稿、存档和只有链接的记录分别显示。题录命中和文件匹配都需要人工复核。只处理本机书目时，请用 [Library-Assistant.cmd](Library-Assistant.cmd)。

[多平台检索与获取全文](docs/OPEN_READING.md) · [初筛与复核步骤](docs/REVIEW_QUICKSTART.md)

### 用命令行设置检索范围

只想检索某个专业词时，用 `--keyword` 单独建题。下面的命令只生成检索计划，不访问网络。换一个课题时替换引号中的短语，已有结果请换一个新目录。

```powershell
python -m litsearch.discovery --keyword "photonic crystal fiber" --keyword "photonic crystal fibre" --source europepmc --source crossref --crossref-journal-only --page-size 5 --max-pages 4 --out-dir runs/plan
```

如何真正检索、补查失败请求、看撤稿通知和逐格校对 PDF，见[从专业词到人工复核](docs/REVIEW_QUICKSTART.md)。

筛选后打开 `review_overview.html`。独立关键词模式会把值得抽查的范围外记录另列在 `keyword_gaps.csv`。先看“写法不同”，例如 `fiber` 的复数或英式拼写。再看“缺少限定词”，例如只写了熊果苷却没有写 β 的题名。程序不会因此扩大检索、纳入论文或批准证据。

## 默认离线演示

以下命令只处理仓库内的手写合成输入，并主动阻断程序运行范围内的 socket 联网；不检索网络、不读取或写入 Zotero，也不使用真实论文、PDF 或标识符。

```powershell
python scripts/run_synthetic_demo.py --out-dir .validation/demo-output
```

```sh
python scripts/run_synthetic_demo.py --out-dir .validation/demo-output
```

输入在 `examples/synthetic/records.json`。其中的数量文字仅用于测试候选提取，不能作为生物学、发酵或产量事实。演示输出会保留未核验身份、待人工审核的记录；`review_ready.json` 必须为空。

## 联网检索

联网检索不是默认测试。请先查看参数，并准备有效联系邮箱、网络条件和对数据源限流的理解：

```powershell
python -m litsearch --help
python -m litsearch --topic pantothenate --source europepmc --out-dir outputs/pantothenate
```

```sh
python -m litsearch --help
python -m litsearch --topic pantothenate --source europepmc --out-dir outputs/pantothenate
```

若使用 PubMed 或 OpenAlex，必须提供有效 `--email`；OpenAlex 还需要 API key。对已有 JSON 的离线复审使用 `--from-json`，只有显式加入 `--verify-online` 才重新联网核实身份。

## 输出与人审

已有综述稿和完整审核目录时，可用 `python -m litsearch.claim_links` [逐句核对引文与证据](docs/CLAIM_LINKS.md)。核对报告另存，保留原稿。

先打开输出目录中的 `review_overview.html`。这张离线总览页会列出需要暂停引用、补做核验和回查原文的数量，点击链接就能打开对应清单。请保留整个输出目录。通过 `--from-discovery` 导入独立关键词检索时，`query_coverage.csv` 还会告诉你每个词和来源带来了多少候选。有导入异常时，另看 `import_issues.csv`。

打开 `review_queue.csv`，按“建议操作”处理。先核查撤稿和更正，再读可复核的原文，最后抽查未保留记录。更改清单不会批准引用。操作示例见[从专业词到人工复核](docs/REVIEW_QUICKSTART.md)。

每次运行要求新的空输出目录。`run_manifest.json` 和 `events.jsonl` 记录运行参数、计数与异常。用 `all_screened_records.json`、CSV/XLSX 和 `review_decisions.template.json` 检查候选。`review_ready.json`、书目导出文件和审核材料只包含通过身份、证据与人工审核的条目。输出中的“产量核对状态”不会自动归属产量或建立结论。

人工审核者应阅读证据卡和原文，填写与该课题指纹和记录指纹匹配的审阅 JSON，再以 `--review-decisions` 重新运行。没有人工决定，或身份/PDF/证据条件不满足时，条目不会进入可用于综述的集合。

核对数字时，从 `review_claim_checks.csv` 按结论编号查找证据卡、原句和读数。多个对象出现相同单位的读数时，可指定唯一的原文片段。参见[数值与归属](docs/PIPELINE_GUIDE.md#核对数值和归属)。

## 按综述问题安排阅读和写作

在文献库助手中选“综述编排”。只填题目即可开始。已有筛选结果时，添加一个或多个结果目录，打开新生成的 `index.html`。按问题编辑大纲，先看哪些文献可以回查原文，再决定哪些问题需要补检索。

```text
python -m litsearch.synthesis --title "图神经网络的跨域评估" --keyword "graph neural network" --out-dir runs/outline-01
```

已审论点需要明确关联到问题。工作稿的每句都能回查依据，改写和跨文献综合需人工复核。需要 Word 核对稿时可安装 `python -m pip install ".[writing]"`。详见[大纲、证据、补检索和逐句核对](docs/SYNTHESIS.md)。

## EndNote、Mendeley、JabRef、NoteExpress 和 Zotero

换库后担心搜不到原来的文献，可在“导回核对”勾选“同时核对摘要和书目关键词”。报告会标出哪些条目缺了内容或发生变化，便于回查原文件。想先看效果，可打开“导入练习”生成的指南，对照勾选前后的两份报告，无需打开个人文献库。

Windows 用户装好依赖后，可在源码目录双击 [Library-Assistant.cmd](Library-Assistant.cmd) 打开**文献库助手**。第一次使用可点“导入练习”，用 3 条虚构书目试导。要查自己的文献，在“本地初筛”里添加导出的书目，每行填一个关键词。要检查导入是否丢了记录，改用“导回核对”，选择导入前和重新导出的两份文件。窗口只处理本机文件，不修改文献库。其他平台安装后可运行 `literature-library`。[图形窗口使用步骤](docs/REFERENCE_MANAGERS.md#文献库助手)

想知道初筛有没有漏掉值得读的文章，可在“抽样评测”里添加一个或多个课题的结果目录。生成表格，独立填好第一列，再选回表格评分。报告会按课题列出漏收、误收及对应的表格行号。若关心的是哪些必读论文从未搜到，请用“检索查漏”对照已知书目。

候选太多时，在“按词分组”中选择关键词检索或初筛结果，再输入关心的方法或用途。先看同时命中两组词的文章，再检查其他候选和未保留线索。原清单不会被删减。[分组示例](docs/REVIEW_QUICKSTART.md#按重点词安排阅读顺序)

**从 PubMed 开始**时，在 [PubMed](https://pubmed.ncbi.nlm.nih.gov/help/) 选 `Send to → Citation Manager → Create file`。把下载的 `.nbib` 添加到“本地初筛”。导出的文字可能把 `β` 写成 `beta`。如果有“查看建议词”，请核对后再加入，点“开始初筛”会另存一份结果。

想知道哪些词找到了新候选，打开报告里的“哪些词找到了候选”。“只命中此词”列按去重后的候选统计，题名和摘要里同时出现也只计一次。未入选记录中缺可用摘要的条目另有清单，便于回查。

如果同时检索 `β-arbutin` 和 `arbutin`，报告会单列只命中宽泛词的候选。先核对原文写的是哪一种熊果苷，再决定是否纳入。

想确认几篇必读论文有没有漏，点**检索查漏**。选择一份独立整理的书目或只有 DOI 一列的 CSV，再选一到两次检索的结果文件夹。点击“检查遗漏”后，可看到每篇在哪一步没被选中，以及哪些论文要回查版本。[查漏示例](docs/REVIEW_QUICKSTART.md#6-已经知道几篇必读论文怎样检查漏在哪一步)

有些专业词只出现在文献库的关键词栏。在“本地初筛”勾选**补查书目关键词，仅列线索**，或给导入书目的关键词检索命令加 `--library-keyword-hints`，就能在报告里单独核对这些记录。初筛保留数不变。

担心同名论文被误合并，可以在“本地初筛”勾选**仅按 DOI 或 PMID 合并**，或在导入命令后加 `--merge-by-id-only`。缺少可用编号的条目会逐条保留，统计篇数前可打开报告中的“同题名线索”，并排检查原始条目。默认模式下，复核首页会提示优先核对哪些合并组。

要核对某一页的数字，在**表格复核**里选择 PDF 或图片，填入文件页码，先用“按需识别”。漏表或混入旁栏文字时，可选“框选表格”，在预览上拖框圈住整张表。点“查看报告”逐格对照原图，点“结果文件夹”找到 Excel。需要可选的 `parsing` 扩展，扫描件还需要 Tesseract。[怎样复查漏掉的表格](docs/REVIEW_QUICKSTART.md#4-表格单独逐格看)

手头有期刊提供的 **JATS 全文 XML** 时，也可在“表格复核”直接打开 `.xml` 或 `.nxml`。点选格子查看列名、上标和表注。无需填写页码或安装 OCR。EndNote 导出的书目 XML 请用“本地初筛”。

**两份都有时**，先选 PDF 和文件页码，保持“按需识别”，再点“对照全文 XML（可选）”。报告会把同一位置的两份读数并列显示。先看“XML 差异”，再核对空格、上下标和单位。只在首页题名、DOI、表号和表格结构满足条件时配对，原值照常保留。详见[表格复核](docs/REVIEW_QUICKSTART.md)。

打开 `review_overview.html`，按软件选**一份**审核通过的书目。EndNote 选 `review_references.xml`，Mendeley、NoteExpress 和 Zotero 选 `review_references.ris`，JabRef 选 `review_references.bib`。三个文件都不含 PDF 或审核笔记。

已有文献库时，先导出 EndNote XML、ENW、RIS 或 BibTeX，再用 `python -m litsearch --from-library library.xml --keyword "optical sensor" --out-dir runs/check-library` 离线导入候选。每份导出文件前各写一次 `--from-library`，可合并去重并查看各文件独有篇数。读取 .bib 需安装 `.[bibtex]`。支持导回文件逐条核对。EndNote 还可以按本库的实际记录号生成 Word 临时引文表。详见[文献管理软件导入与核对](docs/REFERENCE_MANAGERS.md)。

## DeepSeek Harness

在 DSH 的 **插件 → 安装第三方插件** 中输入 `dsh-literature-search-版本号.tgz` 的完整路径，点 **安装 → 立即启用**。在会话里输入 `/literature` 即可查看检索、表格提取和 Word/Zotero 引文技能。可随时停用或卸载。

插件启用时自动检查 GitHub 正式版本，运行期间每 12 小时再检查一次。收到通知后点 **查看更新 → 立即更新**。本地源码维护者可双击 [Sync-DeepSeek.cmd](Sync-DeepSeek.cmd) 同步当前工作树。详见 [DSH 插件安装、更新和迁移](docs/DEEPSEEK_HARNESS.md)。

## 可选 Zotero 工具

项目提供三个可调用 skill：Word/Zotero 动态引文、文献检索与补漏、论文表格与数据提取。安装与自然语言调用示例见 [SKILLS.md](docs/SKILLS.md)；技能可跨项目复用已安装的底层模块。

支持 Word 动态数字引文：`pip install ".[citations]"` 后，使用 `literature-cite` 扫描、绑定 DOI、生成和校验动态引文域；使用 `literature-cite-word add-citation --document review.docx` 在 Word 光标处打开 Zotero 插入窗口，或用 `refresh` 更新编号与文末列表。需要本机 Zotero 和已安装的 Word 插件；插件命令发送不等于刷新完成。完整调用流程见 [Zotero 动态引文](docs/ZOTERO_DYNAMIC_CITATIONS.md)。

`litsearch_zotero` 是本机辅助扩展，核心包不依赖它。先只查看帮助：

```powershell
python -m litsearch_zotero.attach_pdfs --help
python -m litsearch_zotero.audit_missing_pdfs --help
```

附件工具默认是 dry-run，但仍可能读取本机 API；只有显式 `--apply` 才会写入。对真实 Zotero 库操作前，应先审阅 dry-run 输出并备份数据。

限制、架构和参与方式分别见 [docs/limitations.md](docs/limitations.md)、[docs/architecture.md](docs/architecture.md) 与 [CONTRIBUTING.md](CONTRIBUTING.md)。本项目采用 [MIT License](LICENSE)，版权署名为 Jimmy-ui456；历史候选文本与第三方资料边界见 [许可证状态](LICENSE-STATUS.md)。

## 工程主题与Word报告预检

新增独立 `engineering-review` / `python -m litsearch.engineering` 入口，支持湿法刻蚀分面计划、Crossref候选检索及引用/条件预检。它使用独立工程配置，不改变旧微生物筛选和审批规则。运行流程、输入格式和边界见 [工程检索与预检说明](docs/ENGINEERING_REVIEW.md)。

## 联网验证、补漏检、表格与 OCR

第一次使用可跟着[从专业词到人工复核](docs/REVIEW_QUICKSTART.md)操作。

- **想知道哪个词找到了论文**，用 `--keyword` 查专业词并导入结果，在 `review_overview.html` 中查看各个词和来源的贡献、未导入的记录和待核查通知。
- **想找出误收、漏收**，运行 `python -m litsearch.screening_benchmark --run runs/screen --per-topic 10 --seed 42 --template runs/blind.xlsx`。请只填第一列。用同一组参数读回表格，才能核对当时抽到的样本。
- **想看加一个词有没有用**，在独立关键词筛选后运行 `python -m litsearch.screening_benchmark --run runs/screen --try-keyword "photonic crystal fibres" --output runs/word-check.json`。可重复指定 `--try-keyword`。只对现有书目试筛，结果不会进入审核清单。
- **想比较两轮结果**，运行 `python -m litsearch.screening_benchmark --run runs/screen --run runs/second-screen --compare-candidates runs/changes.csv`。打开对照表查看单轮独有的编号和变动字段。编号冲突时分开列出，不按相似题名合并。
- **想在原图上找数字**，加 `--review-html`，打开 `table_review.html`，点原表里的数字或用左右键逐格核对。页面包含原文局部图，仅在本地使用。要记录人工备注可同时加 `--review-xlsx`。
- **想核对扫描件上的数字**，关键页可选 `--ocr always --dpi 200 --ocr-check-dpi 300`，比较两次读数。两次都可能把同一个数字读错，引用前请对照原图。
- **正文能选中，表格选不中**，可用 `--ocr auto --review-html`。当一页里只有一个表题，紧贴其下的图片又没有文字层时，程序会尝试单独识别图片。复核表中可用“回查版面”筛出没有提取出数值的区域。
- **双栏扫描件漏了表**，可在上述两次识别的命令上加 `--ocr-check-region`。如果首次只能定位表格区域，程序会尝试单独复查那一栏。请看复核表里的“复查未对齐”工作表，第二次识别的数字不会自动填入首读结果。

`literature-service-probe` 和 `literature-discover` 默认只生成离线计划。`literature-parse` 解析指定的本地 PDF、HTML、JATS 全文 XML 或图片。`literature-parse-remote` 从有权访问的直链读取指定 PDF 页或 JATS 正文，原文在内存中处理。OCR 需外部 Tesseract。不同来源分别保留位置与待复核状态。[工程工具说明](docs/ENGINEERING_TOOLS.md)

## 发布状态与反馈

通用科学表述准则和可选的证据记录校验详见 [综述证据校验与写作](docs/EVIDENCE_AUDIT.md)。

公开准备的核查范围和未完成能力见 [发布准备说明](docs/RELEASE_READINESS.md)。遇到问题请通过仓库 Issues 提交运行环境、命令、错误和脱敏后的最小示例；不要提交论文全文、私有研究数据或 API 密钥。
