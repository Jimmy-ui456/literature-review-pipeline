# 多平台检索与获取全文

想补全一批研究，先看**多找到了哪些论文**，再看**哪些拿到了可读文件**。同一篇在几个平台出现，按 DOI 去重后只算一次。题录里写着开放获取，仍要验证文件是否属于这篇论文。

## 用窗口走一遍

1. Windows 双击 [Public-Search.cmd](../Public-Search.cmd)。每行一个公开检索词，例如 `graph neural network` 和 `graph neural networks`。先用每页 20 条。点“核对并检索”，检查词、接收平台和请求次数，确认后再发送。
2. 在“查看初筛结果”里按来源展开。看每个词实际多找到了几篇，检查未导入的记录和失败原因。先看题名和摘要，避免宽泛词带来无关结果。
3. 想增加平台，点“加查来源”并选第一页的检索结果。想换拼写，点“补筛写法”。没把握时先选“仅在本机补筛”。需要联网时点“只联网查选中的词”再核对。
4. 想看后面的论文，点“再查一页”。每次选择上一次续查生成的文件夹，每个词在每条途径最多查三页。网络失败时点“补查失败项”，只选要重试的查询。
5. 已经分批查过同一课题，点“合并初筛”。先添加用来对照的第一批，再添加其他批次。每批选最后一次结果，点击“在本机合并”。若有原先入选的文章消失，请在 `batch_changes.csv` 中筛选“合并后未入选”，按“核对原因”和“核对文件”查对应题录。只查一批时可以直接进入下一步。
6. 点击“获取全文”，选原检索或合并结果。可以按平台名（如 `DOAJ`）、题名、年份或编号查找。在下方查看哪些平台找到了题录。先选必读文章，再设“目标篇数”（1 至 10）。需要 PDF 时，先勾选“同时获取公开 PDF”，让推荐包括只提供 PDF 的来源。最后点“补齐至 … 篇”，检查选中的题名。
7. 勾选“同时获取公开 PDF”才会尝试保存 PDF。选“补查作者稿和存档”允许另查版本。核对每条 DOI、可能访问的平台和上限，点“确认获取全文”。完成后打开“查看阅读清单”。

### 怎样多拿几篇不同的原文

- **有一批必读文章**。手动选择，保留暂时拿不到的文章另查。想比较不同工具的获取效果，先固定同一份名单。
- **已有一列编号**。在查找框粘贴 2 至 10 行，每行一个完整 DOI（以 `10.` 开头）或带 `PMID:` 的编号。也可复制复核表 `record_key` 列的 `doi:10.…` 和 `pmid:…`，不含表头。只有当前全文列表中可选的记录才能匹配。超过 1,024 个字符时请分批粘贴。先核对数量和题名，再点“选中这 N 条”。连同原先已选的文章最多 10 篇。清除推荐会保留这样手选的文章。遇到重复、歧义或当前筛选下找不到的编号，整组暂不加入。清空查找框即可回到原选择。
- **想先读到全文**。用“优先全文线索”。程序参考 PMC 编号、开放索引和出版平台等信息，在各关键词之间分配空余名额。此模式下，来信和评论等需手选。
- **想多试几家平台**。勾选“分散平台”，会同时启用“优先全文线索”。例如目标设为 6，先手选 2 篇，再补齐。程序会保留这 2 篇，在各词的剩余名额内优先照顾入选较少的平台。实际提供 PDF 的平台可能与线索不同，最终看阅读清单。
- **想换一批推荐**。点“清除推荐”只移除标有“已选·推荐”的文章，保留手选和已加载的清单。可以换个目标篇数或切换“分散平台”，再点补齐。若要固定某条推荐，先移出已选，再手动选回。
- **相邻课题容易选重**。补齐前点“跨批去重”，选择另一批的原阅读清单文件夹，可重复添加。只跳过题录相符、回执和出版版 PDF 校验通过的文章。只有 XML、作者稿、存档或失效文件时仍可入选。此操作只影响推荐，不会取消手选、复制旧结论或替你确认版本。同一初筛想排除已尝试过的文章，用“跳过已查”。“取消跳过”会清除两种排除条件。如果之前的 PDF 已移动、替换或删除，先取消跳过，再重新加载清单。

每次操作都会另存结果。请保留原检索的 `capture` 和 `screen` 文件夹。完整的文件夹便于回查原始记录，也含有你的检索词。分享前先去除隐私和无权转发的内容。

## 哪些入口值得加

| 搜索入口 | 何时尝试 | 要留意的地方 |
| --- | --- | --- |
| [Europe PMC](https://www.ebi.ac.uk/europepmc/webservices/rest/) | 医学、生命科学，查题名和摘要 | “另查开放全文”保留常规检索，再加一条开放题录查询。两个入口可能重叠。 |
| [Crossref](https://www.crossref.org/documentation/retrieve-metadata/rest-api/) | 跨学科补 DOI 和期刊记录 | “仅查期刊文章”会漏掉会议等材料。后续页会从头取更大的窗口，先核对旧记录。 |
| [OpenAlex](https://help.openalex.org/api/searching/) | 补充带 DOI 的开放文章和综述 | 公开检索窗口不用密钥。共享额度可能用完。独立的主检索命令有自己的凭据条件。 |
| [OpenAIRE Graph](https://graph.openaire.eu/docs/license) | 补期刊文章，查看多个版本之间的差别 | 使用 OpenAIRE Graph 数据（CC BY）。有多个 DOI 或无法确认开放同行评议版本时单列核对。 |
| [DOAJ](https://doaj.org/terms/) | 从开放期刊补题名和摘要 | 文章元数据为 CC0。题录许可不决定全文许可。 |
| [dblp](https://blog.dblp.org/2026/12/16/introducing-our-new-dedicated-home-for-automated-api-access-to-dblp/) | 补查计算机科学期刊和会议论文 | 按词前缀查询，在本机只筛题名。[书目数据为 CC0](https://dblp.org/db/about/copyright.html)，没有摘要或公开全文保证。 |

选择 Crossref 后，勾选“Crossref 补查出版平台”，每个关键词每页多一次查询，保留常规查询。补查按 [Crossref 的前缀筛选规则](https://github.com/CrossRef/rest-api-doc#filter-names) 寻找 PLOS、Frontiers、eLife、SciELO、JOSS 和 ACL 等来源的线索。勾选“仅查期刊文章”时补查会排除 ACL 前缀。期刊可能[转移登记责任](https://www.crossref.org/documentation/register-maintain-records/creating-and-managing-dois/transferring-responsibility-for-dois/)，前缀不能证明现在由谁提供文件。先看新增加的独立 DOI，再查看取得了哪些文件。

查 `graph neural network` 时，可在窗口第二排勾选“dblp 计算机科学”。该来源只接受文字和数字，词间用一个空格。含连字符或特殊符号的词请保留原写法，在其他来源另查。dblp 的请求带有公开应用标识。缺 DOI、出版类型不符、出版链接与 DOI 不符或有更正提示的条目，请看未导入清单。

使用学科缩写、英美拼写和希腊字母时，分别填写你确认过的词。比如 `fiber` 和 `fibre`。化学名称和盐、酸、不同异构体可能指向不同物质，合并后仍需看原文。加入更多词会增加待筛选量。

## 怎样看结果

- **初筛**。打开 `screen/review_overview.html`。来源实际返回条数、字面命中数与去重后候选数各有含义。看 `query_coverage.csv` 和未导入清单定位缺口。先前有效的页面可以继续使用，暂停的平台不会在本次续查中收到新请求。
- **扩大范围**。`page_changes.csv`、`source_changes.csv`、`spelling_changes.csv` 分别对应翻页、加查来源和本机补筛。旧 DOI 因新发现的冲突退出时，先去未导入清单核对。
- **跨批合并**。可组合 2 至 6 份原始公开检索，合计原始记录预算最多 5,000 条。程序在本机重放原始页，按所有检索词重新初筛。各来源涉及的编号、题名、版本和通知会一起核对。先前因冲突暂扣的编号继续暂扣。`batch_changes.csv` 列出候选序号、原批次和 DOI 变化。原检索页才能继续翻页、补查和选篇核验，合并清单可用于获取全文。
- **阅读**。批量结果中打开 `index.html`，展开“查看各平台的核对结果”。“出版版”在每个平台内按篇去重，PDF 和 XML 两列列出实际取得的文件。PLOS 包含 PLOS ONE。只有题录、许可或入口时会标明“仅信息”。同一篇可能从不同平台取得 XML 和 PDF，不能把各行各列直接相加。`access.csv` 的末两列分别记录出版版 PDF 和 XML 的来源。`summary.json` 保留各平台的原序号和逐篇结果。
- **没拿到全文时**。按 DOI 单查 OpenAIRE 时，“索引未标为开放获取”表示这家索引标注为关闭，“未提供开放状态”表示缺少状态信息。两种情况都可以到期刊官网或图书馆查阅。缺少编号时先补查原题录，编号冲突时先核对论文和版本。程序不会据此下载文件。
- **题名看起来相同，为什么还要核对？** 在 `import_issues.csv` 里按“候选编号”筛选。若能比较原始题名，“下一步”会标出第一处差异的位置和本行的字符。例如，普通空格与不换行空格在表里看起来一样。位置从原始题名的第 1 位算起，包含空格和标记。请结合“原始位置”、作者和版本核对全文，后面可能还有其他差异。
- **继续查下一批**。在同一初筛结果里点“跳过已查”，选择之前的整份阅读清单文件夹。可添加多份。程序检查选择的来源和文件，补齐时跳过已取得或确实尝试过的序号。如果加载的任一同批清单有经回执核对的撤稿、移除或出版变动提示，程序会优先提醒，暂停该篇的自动推荐与补选 PDF。已查的编号可以手动重选。换了检索批次后要重新核对编号。
- **补选 PDF**。添加旧清单后，点“补选 PDF”可选中已有出版版正文、此前未勾选 PDF 或下载中断的文章。保留已选项，整批会勾选获取 PDF。可先在本机核对、调整，再确认是否联网。新查询会重新检查正文和许可，保留原文件。已有完整 PDF、文件损坏、身份或许可存疑、平台限流等情况不会自动补选。
- **汇总多批阅读结果**。在“跳过已查”中添加来自同一初筛、位于同一父文件夹下的阅读清单，点“生成总清单”。程序在本机核对文件校验值，按论文去重，生成可点击的总清单。原文件留在各自的文件夹，移动时请保留它们的相对位置。有撤稿、移除、出版变动提示或许可冲突时，总清单暂不显示该篇的文件链接。某次下载通过核对、另一次出现身份或版本冲突时，会保留已通过的文件链接并提示核对原清单。

### 文件、版本和限制

| 拿到什么 | 可以做什么 |
| --- | --- |
| `article.xml`、`article.pdf` | 核对出版正文。表格、单位和图注请看原版。两种文件同时出现只计一篇。 |
| `reading.txt` | 快速浏览段落。部分许可只保留原文件，或另取平台提供的原始文本。 |
| `author-manuscript.pdf`、`archive.xml`、`archive.pdf` | 单独阅读作者稿或存档，核对版本差异。单列计数。 |
| `access.json` | 查看各途径的尝试、失败原因、许可说明和文件校验值。只有这份文件时，尚未取得可读副本。 |

自动查找根据 DOI 和编号选择适用的来源，每篇含跳转最多 12 次请求。可核对 [PMC 开放数据](https://pmc.ncbi.nlm.nih.gov/tools/pmcaws/)、[PMC OAI-PMH](https://pmc.ncbi.nlm.nih.gov/tools/oai/)、Europe PMC、[PLOS](https://api.plos.org/text-and-data-mining.html)、[eLife](https://elifesciences.github.io/developer-resources/) 和部分期刊的公开文件。能找到多少全文取决于版本、许可、服务可用性和文件核对结果。

| 线索 | 何时能多拿到一份原文 |
| --- | --- |
| [OpenAIRE Graph](https://graph.openaire.eu/) | 缺 PMC 编号时，可按公开 DOI 另查作者、期刊、出版年份、PMID、PMC 编号和许可。必须由 PMC 的开放文件清单和原文进一步确认。若 dblp 缺刊号，还需独立的 Crossref 登记佐证。 |
| [SciELO Brasil](https://www.scielo.br/) | 先核对 Crossref 正式版许可。可按登记的正式文件获取 PDF，或在无 PMC 编号时由登记的文章页核对英文研究论文的作者、期刊、两个版本编号和许可，另取 XML 正文。可选 PDF 也必须来自同一页。 |
| [JOSS](https://joss.theoj.org/) | 选择 PDF 后，核对期刊页、正式版许可和文件里的 DOI、署名、标题及页脚。 |
| [ACL Anthology](https://aclanthology.org/) | 选择 PDF 后，支持部分 2020 年及以后的会议论文。遇到原件未印 DOI，要求登记与官方页面的 DOI、出版信息和许可相符，并核实原件的标题、作者、会议名称、年份和页码。回执单列是否印有 DOI 和许可。 |

没有 PMC 编号时，部分 [Frontiers](https://www.frontiersin.org/legal/terms-and-conditions) 文章可直接从期刊获取。程序先核对 Crossref 的正式版 CC BY 4.0 许可，再检查期刊页、原文 XML 与所选书目的 DOI、题名和期刊信息。已从 PMC 取得正文但下载 PDF 时发生临时网络故障，自动模式还可核对 Frontiers 的期刊版本。只有它与 PMC 第一版的标识、许可和文件校验值均相符，才保存为配套 PDF。若 PDF 无法核对，已匹配的 XML 正文仍会保留。网站要求人工验证时，本批暂停访问该站。

部分 [PLOS ONE](https://journals.plos.org/plosone/s/licenses-and-copyright) 早期文章在原文明确给出 CC BY 许可声明，未注明具体版本。通过核对后清单会标明“未列许可版本”，请保留原声明，勿自行补上版本号。若旧文只列出完整的 CC0 公共领域贡献声明，且期刊编号和出版方相符，仅按 XML 正文计。期刊文章中另列的 Figshare 或 Zenodo 资料编号只有与原文数据声明及两种 PDF 解析结果一致，才会与论文 DOI 分开处理。

Europe PMC 有时会把英文单词的断词位置显示为横线。只有书目编号、完整署名、期刊号、年份、卷期和页码都能对应，且开放清单和对应 XML 的题名在每个差异处都有软连字符，程序才识别这类断词。数字、化学符号和原有的连字符仍需相符。原件不变。原文标注的许可网址可在 `access.json` 查看，含 [CC BY 2.0 UK](https://creativecommons.org/licenses/by/2.0/uk/)。

部分 PMC 配套 PDF 使用数学字体印刷希腊字母，或只在末页的完整引用中列出 DOI。此时需另有平台文件清单、匹配的 XML 和两种页面解析结果。清单会提示特殊核对方式。数学符号、作者全名仍需对照原件，单独上传的 PDF 不适用这些规则。缺少可选的 PDFium 解析器时，相关 PDF 会留待人工复核。

可选的 [arXiv](https://info.arxiv.org/help/api/tou.html)、[HAL](https://api.archives-ouvertes.fr/docs/search)、[Zenodo](https://developers.zenodo.org/) 核对可能只得到入口。没有明确许可和可核对的版本就不自动取文件。登录、订阅、访问受限或限流时请停止，按图书馆或出版方提供的合法方式查看。遇到编号、版本或文件校验冲突，先核查来源。保留原文归属和许可信息，勿擅自分发文件。是否适用于综述、撤稿或更正状态仍要另外确认。

## 从原文复核一段话

手头有出版文章的 `article.xml` 时，可以在本机按片段查找正文。把示例 DOI 和路径换成实际值。若有同篇的 `reading.txt`，可一并核对行号。程序只向终端输出 JSON，不联网，也不会改动阅读清单。

```powershell
python -m litsearch.jats_passages article.xml --doi 10.1234/example --find "validation set" --find "30%" --reading reading.txt
```

每次至多给 16 个片段，忽略大小写并合并连续空白，命中任意一个即可。默认显示前 20 段，`matches` 是命中的正文片段总数。若 `more` 为真，可用 `--offset 20 --limit 20` 查看下一页。每页最多 100 段。

若已有 `literature-parse-remote` 的结果，可以把同一报告中某段的 `anchor` 和文件的 `source_sha256` 填入下面的命令。只有 XML 字节完全相同时才能按旧编号回查。

```powershell
python -m litsearch.jats_passages article.xml --doi 10.1234/example --source-anchor "body/sec[1]/p[3]" --source-sha256 "<原报告的完整校验值>"
```

回查本工具输出的 `xml_path` 时用 `--xml-path`。单段模式每次指定一个路径，结果按 `part` 列出该节点的正文片段。两种路径看起来一样，却可能命中不同的真实段落。请按原报告的字段选用，来源不清时先用 `--find` 核对原句。文件校验值只能确认原件相同。

```powershell
python -m litsearch.jats_passages article.xml --doi 10.1234/example --xml-path "body/sec[1]/p[2]" --source-sha256 "<原报告的完整校验值>"
```

在同一份原件上核对多处引文时，一次给出 2 至 16 个不同位置。用 `--batch-xml-paths` 查本工具的 XML 路径，用 `--batch-source-anchors` 查远程报告的段落编号。两种编号不能混用，也不能混用不同文章或不同版本的位置。

```powershell
python -m litsearch.jats_passages article.xml --doi 10.1234/example --source-sha256 "<原报告的完整校验值>" --batch-xml-paths "body/sec[1]/p[2]" "body/sec[3]/p[1]"
```

`results` 保留输入顺序。逐项核对 `requested`，未命中的位置会标为 `no_matching_passages`。每个位置分别应用 `--offset` 和 `--limit`，默认每处最多 20 个片段，超出总上限 100 时按位置数均分并向下取整。请检查各自的 `more`，需要时单查未显示完的位置。命中只用于定位，仍须核对上下文。

- `source_anchor` 沿用远程命令的编号，计入同级所有元素。`xml_path` 只计同名元素，可从原文的 `article` 根节点查找。标题后面的第一段可能分别是 `p[2]` 和 `p[1]`。
- `part` 从 1 开始，区分同一段中被表格、列表等隔开的文字。`reading_line` 也从 1 开始。全文不一致、内容重复或无法对应原始节点时不报行号。列表中的多段可能共用阅读文本的一行。
- `preview` 是定位预览。引用、上下标和公式单独标记，不跨标记拼接检索。只在公式中出现的值、表格、图注、脚注和补充材料请另查原件。`references` 列出整个段落片段的交叉引用，最多 64 个。即使 `references_complete` 为真，也可能有引用落在预览外。为假时请回查全部引用。
- 需要核对引用位置时，在以上单项或批量命令中加 `--preview-columns`，输出紧凑 JSON。`references` 中的 `preview_columns` 给出标记在 `preview` 内的起止列，包含两端。按 Unicode 码点从 1 数，开头若有 `…`，它占第 1 列。`null` 表示标记未完整显示，其中 `clipped: true` 表示只显示了一部分。多个引用可能共用一个 `〔上标〕` 或 `〔下标〕`。请回原文核对每个目标与论断的关系，位置本身不能证明引用支持论断。

已知段落很长、要核对的读数在预览外时，在单段或批量位置命令中加一次 `--near-text`。例如要看原段中首次出现 `0.93` 的上下文，可以运行下面的命令。

```powershell
python -m litsearch.jats_passages article.xml --doi 10.1234/example --xml-path "body/sec[1]/p[2]" --source-sha256 "<原报告的完整校验值>" --near-text "0.93" --preview-columns
```

短语最多 200 个字符，忽略大小写并合并空白。每个返回片段单独查找，找到时 `focus_matched` 为真，未找到时为假并保留原预览。位置、片段数和分页不变，若 `more` 为真请继续查后页。该选项输出紧凑 JSON，不能与 `--find` 或 `--table-mentions` 合用。

这是文字匹配。`0.93` 也会命中 `0.938`，请比对完整读数、单位、条件和对应结论。其他段落中的命中不会移到这里。

一张卡有多个待核对的读数或条件时，用 `--context-terms` 一次给出 2 至 16 个不同的短语，配合一个位置或一组同类位置使用。每项仍限 200 个字符，忽略大小写并合并空白。只给一项时用 `--near-text`，两个选项不能同用。

```powershell
python -m litsearch.jats_passages article.xml --doi 10.1234/example --source-sha256 "<原报告的完整校验值>" --batch-xml-paths "body/sec[1]/p[2]" "body/sec[3]/p[1]" --context-terms "validation set" "0.93" "0.87"
```

紧凑 JSON 的 `context_terms` 保留本次查询的全部短语。每个返回片段中的 `terms` 按输入顺序列出该片段内的命中词。`term_columns` 与 `terms` 逐项对应，给出预览中首个完整可见匹配的起始列，按字符从 1 开始，省略号也占一列。若为 `null`，该词在片段内命中，但预览未完整显示它，可用 `--near-text` 单独复查。请检查 `more`，未显示的后页也可能有命中。

预览围绕最早命中处展开。没有命中时仍保留原位置和预览，`terms` 和 `term_columns` 都为空。短语同处一段也可能描述不同条件。核对原件后再判断能否引用。

从表格回查正文时，用原报告的文件校验值按页列出带表格引用标记的片段，无须先知道表名和段落路径。

```powershell
python -m litsearch.jats_passages article.xml --doi 10.1234/example --source-sha256 "<原报告的完整校验值>" --table-mentions --preview-columns
```

`--table-mentions` 只查正文引用、上下标标记中的 `<xref ref-type="table">`，包括缺少标识或有多个目标的引用。普通文字中的表名仍用 `--find` 查找。结果按正文顺序排列，同一片段的多个引用只计一次命中。默认每页 20 个片段，`more` 为真时请翻页。

每个片段的预览围绕首个表格引用标记展开，前后文及其他引用可能移出预览。若 `references_complete` 为假，命中的标记也可能未列入 `references`，请核对原件。

只需回查某一张表时，先从同一原件的表格复核页确认原文标识 `source_id`，再加 `--match-rid`。整篇核对多张表时，仍用上面的一次查询。

```powershell
python -m litsearch.jats_passages article.xml --doi 10.1234/example --source-sha256 "<原报告的完整校验值>" --table-mentions --match-rid "T2" --preview-columns
```

每次填一个无空白的标识，最多 1024 个字符。程序在正文表格引用的 `rid` 中按 XML 空白分项，区分大小写。查 `T2` 可以找到 `T1 T2`，保留联合引用的原始标识。筛选结果标为 `selection=table_rid`，使用紧凑 JSON，按保留的片段分页。

- `rid_status` 为 `matched` 时，片段里有该标识，跨页合计见 `rid_matches`。若首处标记在原预览外，窗口会移到能看清它的位置，其他引用可能移出预览。
- `rid_status` 为 `unresolved` 时，未能排除该片段，跨页合计见 `rid_unresolved`。表格标识缺失或过长，或前 64 条引用不足以判断时，请查原件。总数 `matches` 是以上两类片段之和。

标识可能重复、指向多个对象或没有对应表格。命中仅帮助回查，不能确认表格身份或支持某个结论。请继续检查未显示的引用和没有交叉引用标记的普通文字。

正文提到表格时，先核对文章 DOI 和文件 SHA-256，再打开[同一份 XML 的表格复核页](ENGINEERING_TOOLS.md#本地-jats-全文-xml)。若 `references` 中的 `type` 是 `table` 且 `target` 只有一个标识，把它粘贴到查找框，点“按标识定位”。程序在已拆格的表中精确匹配原文 `source_id`，区分大小写。命中后会切到“全部位置”并选中该表首格。按回车仍按整格内容查找。

多目标、无匹配或标识有歧义时请查原件。表格标识可能在不同文件中重复。定位后仍须核对引用对象、正文或附录归属、表题、行列、单位和脚注。

仅支持 UTF-8 的单篇 JATS 文章和阅读文本，每个文件最多 12 MB。程序核对文首 DOI，检查题名是否缺失、重复或带出版变动提示。含版本号的 PMC 原件按首版核对。命中后仍需核对文献类型、原句、条件、单位和引用对象。没有命中也不能据此排除文献。

## 在原图表旁找说明文字

如果 PDF 中的读数可能来自图注或表题，先在对应出版 XML 中查找附近有辨识度的短语。可以一次查多个片段。

```powershell
python -m litsearch.jats_passages article.xml --doi 10.1234/example --caption "test set" --caption "shaded area" --preview-columns
```

用 `object_path` 从原件的 `article` 元素找到图或表，用 `xml_path` 回到命中的文字。路径中同名标签从 1 开始计数。`label` 是可直接读取的简短图号或表号。标识缺失时 `object_id` 为空。文中有重复标识时也留空，并标明 `object_id_ambiguous`。请核对 DOI 和 `source_sha256`，重查时可用 `--source-sha256` 指定同一份 XML 的完整校验值。

- 只查正文区域内 `fig` 和 `table-wrap` 直属 `caption` 的直接文字、标题、段落、列表和块引文。每个命中的文字块计一次，多个位置都保留，按 `more` 和 `--offset` 翻页。正文用 `--find` 另查，不能把说明路径当作正文编号或 `reading.txt` 行号。
- 每次 1 至 16 个片段，每个最多 200 个字符。忽略大小写，合并连续空白。不会跨标题、段落、公式、引用和上下标拼词。`--preview-columns` 可查看词在预览中的列号，空值表示未完整显示。
- 不读取图像、表格单元格、脚注或补充材料。请回到原图表核对图例、对象、条件、误差范围、完整读数和单位。没有命中也要留意换行断词和正文之外的图表。结果只用于定位，仍需人工复核。

### 不确定短语在正文还是图表说明里

用 `--both` 在同一份 XML 中查两处。每个短语写一次，可以给出 1 至 16 个不同短语。合并空白并忽略大小写后相同的词只需保留一个。

```powershell
python -m litsearch.jats_passages article.xml --doi 10.1234/example --both "test set" --both "shaded area" --preview-columns
```

先核对 DOI 和 `source_sha256`。再次查询或翻页时可加 `--source-sha256` 和上次的完整校验值，文件不同会停止。合查不使用 `--reading`。

- 在 `body_search.prose.term_counts` 看每个短语匹配的正文片段数，在 `body_search.captions.term_counts` 看说明字段数。两行数字都按 `--both` 的输入顺序排列，包含零次和未显示的页。例如上面的命令若得到 `[2,0]` 和 `[1,3]`，表示 “test set” 命中两处正文、一处说明，“shaded area” 只命中三处说明。
- 同一片段内重复出现只算一次。一个段落可能被图表分成多段，同一幅图的标题和说明段落也可能各命中一次。
- 在 `prose` 按 `xml_path` 和 `part` 回查正文，在 `captions` 按 `object_path` 和 `xml_path` 回查图表说明。每类的 `matches` 按命中任意词的位置计数。同一处出现多个词时，逐词计数之和可能更大。
- 两类各显示前 20 项，`--limit` 可设 1 至 50。任一类的 `more` 为真，就保持查询条件不变，把 `--offset` 增加本次的 `--limit`。已翻完的一类可能显示空列表。

两个位置都命中时要分别核对语境。两边都是零也要查断词、表格单元格、图像和附录。命中次数不能用作独立证据条数。

## 另查 arXiv 作者稿

没有正式版 DOI 时，可以先查作者稿。输入 `federated learning`，点击窗口上方的“查 arXiv”。按题名检索时只向 [arXiv 官方接口](https://info.arxiv.org/help/api/user-manual.html) 发送题名短语。每词查一页，每页 20 或 50 条。查询结果保存在单独的 `arxiv-…` 文件夹中。

若初筛页面提供 `screen/arxiv_leads.csv`，用表格软件复制前两列（编号和题名，跳过表头，每次最多 10 行），粘贴到检索词框，点击“查 arXiv”。也可每行只填一个 `arXiv:` 开头的公开编号。编号和检索词要分开查。一次编号查询只把编号发送给 arXiv，题名留在本机比对。题名不一致会暂缓。作者稿和出版版的关系仍需另行核对。

1. 打开“查看作者稿结果”。点版本号去官网阅读，或用 `authors.csv` 查看题名、作者和日期。同一编号的相同版本按篇合并。版本或题录不一致、出现撤回提示的条目会列在暂缓区。
2. 要核对原稿，点“核对作者稿”，选**原检索文件夹**，选 1 至 5 篇。默认只核对版本页。勾选保存 PDF 后，程序还会核对网页许可，只在明确标注 CC BY 4.0 或 [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/) 时请求文件。文件还需通过版本号、题名、署名和正文检查。若首页重复印有版本页未列出的同一 DOI，可另外勾选向 Crossref 核对。只发送该 DOI，不上传文件。此项默认关闭，命令行的 `--check-printed-doi` 需与 `--arxiv-run`、`--select` 和 `--with-pdf` 一起使用。即使核对成功，文件仍只作为作者稿。
3. 打开新生成的 `arxiv-check-…` 目录。网页核对成功和取得 PDF 分开计数。文件名带版本号，`version-checks.json` 保留文件校验值。如果版本页只列作者名字首字母，清单会提示复核完整姓名。核对失败时先看原因，切勿把作者稿当成已核验的正式版。

[arXiv 使用说明](https://info.arxiv.org/help/api/tou.html)要求控制访问频率。同一进程中的作者稿检索和原稿核对会排队，版本页和文件请求至少间隔 16 秒。不要同时开启多个窗口重复查询。保留原作者与许可信息。

命令行中，检索和核对默认只预览。将 `runs/arxiv-示例` 替换为实际生成的文件夹，`runs` 应已存在。

```powershell
literature-public-search --arxiv "federated learning" --out-dir runs --online
literature-public-search --arxiv arXiv:1706.03762 --out-dir runs
literature-public-search --arxiv-run runs/arxiv-示例
literature-public-search --arxiv-run runs/arxiv-示例 --select 1 2 --with-pdf --out-dir runs --online
```

只有勾选保存或指定 `--with-pdf` 才会请求文件。命令结束时，全部请求的查询、页面或文件都通过返回 0，部分未完成返回 1。已核对的结果会保留。这里的作者稿检索与正式初筛后的 `literature-open-access --check-arxiv` 分开，后者仍须核对所选论文与作者稿的关系。

## 命令行可选步骤

以下示例适用于安装包提供的命令。将示例路径和编号替换成实际值。第一条只生成计划。用命令检索时，`--online` 需要明确添加，输出另选新目录。

```powershell
literature-discover --keyword "graph neural network" --source europepmc --europepmc-open-extra --source crossref --crossref-journal-only --crossref-publisher-extra --source openalex --source openaire --source doaj --source dblp --page-size 20 --max-pages 8 --max-requests 8 --max-records 160 --out-dir runs/plan
```

有两份公开检索窗口生成的结果时，先在本机合并。这里的 `runs` 是已有的保存位置。程序会显示新文件夹的路径。

```powershell
literature-public-search --combine runs/search-a runs/search-b --out-dir runs
```

例如要在新课题中推荐 6 篇，分散平台并避开其他清单中已有的出版版 PDF，先运行以下本地命令。多个旧清单可重复添加 `--skip-pdf-from`。不需要去重时去掉该选项和对应路径。检查推荐序号后，用 `--numbers` 单独预览或获取。

```powershell
literature-open-access --run runs/search-a --list --spread-platforms --suggest-count 6 --with-pdf --skip-pdf-from runs/reading-other
```

把 `runs/search-a` 换成要读的结果目录。下面四个命令均不访问网络。第一行查看考虑 PDF 途径后的推荐编号，第二行排除已查清单，第三行只列出可补选 PDF 的文章。最后一行用示例编号查看发送预览，确认后可在末尾加 `--online`，输出目录必须尚未存在。

```powershell
literature-open-access --run runs/search-a --list --prefer-open --with-pdf
literature-open-access --run runs/search-a --list --prefer-open --previous runs/reading-a
literature-open-access --run runs/search-a --list --previous runs/reading-a --missing-pdf
literature-open-access --run runs/search-a --numbers 1,3 --with-pdf --out-dir runs/reading-b
```

两批阅读结果都保留在 `runs` 下时，下面的命令可以离线生成总清单。无需再下载或复制论文。

```powershell
literature-open-access --run runs/search-a --shelf --previous runs/reading-a --previous runs/reading-b
```

- 只需要一篇时用 `--number 1`。用 `--numbers 1` 时另有阅读清单和平台汇总。单篇也可直接提供 `--doi`、`--title` 和可选的 `--pmcid`。
- 默认使用 `--via auto`。可用 `--check-arxiv` 或 `--check-archives` 补查其他版本。诊断单一来源时可选 `pmc`、`oai`、`europepmc`、`plos`、`elife`、`frontiers`、`openaire` 或 `scielo-xml`，仍可能访问必要的编号、许可与版本服务。`publisher`、`scielo`、`joss` 和 `acl` 只提供 PDF，需加 `--with-pdf`。
- 统计时，`matched` 是取得出版正文的篇数，`pdf` 是其中带出版 PDF 的篇数。`readable` 也计入取得其他可读版本的论文，每篇只算一次。只有链接的记录均不计入。批量命令是否顺利跑完与各篇是否取得文件要分别查看。
