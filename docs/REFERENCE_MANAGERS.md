# 用 EndNote、Mendeley、JabRef、NoteExpress 或 Zotero 管理文献

## 文献库助手

从源码安装依赖后，Windows 可双击 [Library-Assistant.cmd](../Library-Assistant.cmd)。已安装 Python 包时，也可以运行 `literature-library`。窗口需要桌面环境和带 Tk 的 Python。没有 Tk 时，下面的命令行功能仍然可用。

**第一次使用**

打开“导入练习”，选结果保存位置，点击“生成练习文件”。点“查看指南”了解在软件里怎么导入，点“结果文件夹”找到示例。练习不读取其他标签页已选的书目。请使用空白测试库，示例不可引用。

**想在自己的文献库里找论文**

1. 从文献管理软件导出 RIS、ENW、EndNote XML 或 BibTeX 文件。RIS 和 EndNote 标签文本即使保存成 `.txt` 也能直接选择。请保留原库，不要选择 `.enl`。读取 BibTeX 需要安装 `.[bibtex]` 扩展。
2. 在“本地初筛”里点“添加文件”。可以多选，也可以分几次添加。填入关键词或短语，每行一个。比如第一行填 `optical sensor`，第二行填 `光学传感器`，题名或摘要命中任一短语即可入选。
3. 选择保存结果的文件夹，点“开始初筛”。先看未读入的条数，再点“查看报告”了解去重与筛选结果。这一步不联网、不读取 PDF 或既有核验缓存，候选仍需核验和人工审核。

**用已知文献检查一次检索**

1. 点“检索查漏”。在“已知文献”选择你事先整理的 EndNote XML、ENW、RIS、BibTeX、PubMed NBIB 或单列 DOI 清单。选原始导出文件有助于保留版本线索。请勿直接选择 `.enl`。
2. 在“第一次结果”选择本地初筛或公开检索的结果文件夹。做过另一轮检索时可选第二份结果。点“检查遗漏”，然后点“查看报告”。
3. 打开报告里的完整查漏清单，按“输入未见”“未进入筛选”“筛选后未保留”逐步检查。书目序号从 1 开始，按导出文件中的顺序排列。没有 DOI 或未读入的条目单列。重复 DOI 按一个计数，会保留各行的序号。

“版本线索来自”列指出哪些文件带有通知、预印本等标记。举例说，原始 NBIB 标有撤稿，另存的 XML 可能只保留普通期刊论文类型。如果把两次初筛结果一起查漏，第一次的标记仍会提示你回查，即使第二次保留了这篇论文。只提供已经丢失标记的记录，工具无法还原全部通知。查漏不联网，也不改动原文件和审核结果。

**看初筛有没有漏掉值得读的文章**

1. 在“抽样评测”点“添加结果目录”，选一次初筛或公开检索的结果。可继续添加其他课题。首次将“已填表格”留空，点“生成盲评表”。默认每个课题最多抽 20 条。
2. 在结果文件夹打开 `blind.xlsx`，若生成了 `blind.csv` 请按下方说明填写。独立看研究问题、题名和摘要。只在第一列填写“纳入”“排除”或“待定”。保存表格，保留全部行和其他列。
3. 保持原结果目录、抽样数和组号不变。在“已填表格”选择保存好的文件，点“计算评测结果”，再点“查看报告”。有差异时可在 `screening_errors.csv` 按填表行号或样本 ID 找到漏收和误收。

这一步只评估已取回文章的默认初筛，不改变审阅结果。换组号能再抽一批，样本可能重叠。若表格超过 Excel 上限，程序会改用 `blind.csv`。原文含回车符或 `_x0041_` 等字符序列时，建议先按报告里可展开的命令生成同批 CSV。用能保留原始换行和完整长文本的工具填写，保存为 UTF-8，避免用 Excel 打开后另存。

**直接用 PubMed 下载的书目**

在 [PubMed](https://pubmed.ncbi.nlm.nih.gov/help/) 勾选文献，依次选 `Send to → Citation Manager → Create file`，把得到的 `.nbib` 添加到“本地初筛”。也可以用 `Save` 里的 `PubMed` 格式保存标签文本。普通摘要、编号列表和网页另存文件无法直接导入。

例如，搜 `β-arbutin` 时，部分文件只写了 `beta-arbutin`。初筛后若出现“查看建议词”，点开可核对未入选记录里的其他写法。确认后可自行删改，再点“开始初筛”。取消会保留原词和报告，重新筛选也不会覆盖上一份报告。

报告中的 PMID 用于找到原文。更正、撤稿、更新等通知会单列在版本提示里。通知编号缺失或有歧义时，仍会提示待查。原文件没有通知也不能证明论文未撤稿。勾选关键词补查时，会检查 PubMed 的 `OT` 词条。地址、利益声明等字段不参与筛选。

**把原文和通知放在同一批检查。** 例如原文在 EndNote XML，更正通知在 PubMed 的 `.nbib`，可同时添加这两份文件。程序会根据通知明确指向的 PMID 或 DOI 查找原文，即使通知本身没有命中检索词。若导回时丢了 PMID，部分 PubMed 通知中紧邻 PMID 的明确 DOI 仍可用作核对线索。通知里的编号不会填入原文的书目字段。

在 `review_queue.csv` 的“版本提示”列查找“同批”。这些原文暂不能用于综述。请先核对编号、通知类型和影响范围，编号冲突时尤其要查原记录。仅凭同批提示无法认定撤稿。若通知或关联编号在导出时丢失，仍需要单独核验。

若先通过 JabRef 中转，请把原 `.nbib` 和另存的 `.bib` 或 EndNote XML 放进“导回核对”。注意检查 PMID、PMCID 和关联通知是否保留。JabRef 保存的 `issue`、`Electronic-ISSN`、`Print-ISSN` 和 `Linking-ISSN` 也会参与核对。PMCID 可提示全文编号冲突，只有 DOI 或 PMID 双向唯一对应才会比较两个条目的摘要和关键词。

如果结果提示先核对通知或版本标记，打开 `library_check.csv`，筛选“版本核对”列中的非空行。原文件带有更正、撤稿或预印本标记，导回文件却没有时，先查原记录和发布方。每条书目只计一次，但同一条的文献类型与关联通知可能都有变化。

```shell
python -m litsearch --from-library pubmed.nbib --keyword "β-arbutin" --keyword "beta-arbutin" --out-dir runs/pubmed
```

**题名和摘要里找不到专业词时**

先看报告里的**哪些词找到了候选**。例如 3 条命中 `optical sensor`，其中 2 条也命中 `fiber`，那么只有 1 条是 `optical sensor` 独有。调换词序不会改变这个数。精确率、召回率还需要人工标注才能判断。

- `keyword_counts.csv` 按输入顺序列出所有检索词，包括零命中词。题名和摘要可以同时命中，不能直接相加。
- 用了多个词且有独有候选时，打开 `keyword_unique.csv`，按“只命中此词”筛选，查看题名和编号。
- `keyword_title_only.csv` 列出题名未命中、缺少可用摘要、仍待复核的范围外条目。撤稿或更新线索请在复核清单中优先处理。这份表与其他补查线索可能重叠。

统计使用当前的题名和摘要。已核验记录采用核验后的摘要，缺失时保留缺口。核验后不再命中、或经人工补入的候选如无匹配词，会另列数量。以上结果不会改变筛选或审核决定。

在“本地初筛”勾选“补查书目关键词，仅列线索”。例如题名只写了“现场测量”，书目的关键词栏却有“光学传感器”，这个选项能帮你找到它。默认不勾选。

运行后先看报告里的“书目关键词补查”。如有额外线索，点链接打开 `library_keyword_hints.csv`。按“文件序号”和“文件内序号”回到原库核查。多条记录属于同一个“合并组”时只计一组。命中的检索词来自你刚才填的词表，程序不会把文献库里的整组标签写进报告，也不会把标签补进摘要。标签可能由个人添加，线索不计入初筛保留数或获批文献。

命令行需同时提供导出文件和检索词。

```powershell
python -m litsearch --from-library library.xml --keyword "光学传感器" --keyword "optical sensor" --library-keyword-hints --out-dir runs/library-keywords
```

可补查 RIS 的 `KW`、EndNote 标签文本的 `%K`、EndNote XML 的 `keywords/keyword` 和 BibTeX 的 `keywords`。短语需要在同一关键词里出现，RIS 和标签文本不跨行拼词。有些导出格式会省略关键词。字段无法读取时请看 `library_field_checks.csv`，例如 BibTeX 使用了未展开的字符串变量。要复跑补查，请使用原始导出文件。`raw_records.json` 没有保存这些标签。

BibTeX 导入能识别常见的希腊字母命令，例如 `\textalpha`、`\textbeta`、`\upbeta` 和 `\Updelta`。简单数字下标如 `B$_{12}$` 可用 `B12` 检索。普通下划线会保留。含 α、β 等限定词的题名请核对字母是否保留。复杂公式和自定义 LaTeX 命令可能无法还原，遇到缺字时可从原库改导出 RIS 或 EndNote XML 再核对。

**去重怎么选**

日常初筛可保留默认设置。缺少编号时，程序会根据题名、作者、年份等书目信息尝试归组。请在报告里核对这些组。同名论文、不同版本或同名标准容易混淆。

同题同年、共有一位合作者的两条题录，第一作者不同会分开保留。若两份署名名单相同但顺序变了、第一作者也跟着改变，合并后会标为待核对，暂不能用于综述。建议先按论文首页核实署名顺序，修正原书目再导入。

如果更担心两篇论文被合成一篇，在开始前勾选“仅按 DOI 或 PMID 合并，缺号逐条保留”。程序只合并有共同编号且书目信息相容的条目。缺少可用编号或编号格式异常的记录各自保留，即使内容完全相同。此时去重后的条目数可能高于实际篇数。两种模式都不会自动批准论文。

选择“仅按 DOI 或 PMID 合并”后，如果缺编号的条目还有同题记录，报告里会出现“同题名线索”链接。点开 `library_title_checks.csv`，在同一个“同题对照组”内查看各份文件的原始题录。标题按去重时的规则比较，大小写和部分标点不同的写法可能列在一起。

先看作者和年份相同的条目，再查有差异的字段。遇到多个 DOI 或 PMID，请逐篇核对版本。实际合并结果看“合并组”。例如三行里有两行属于同一个合并组，程序就保留两条记录。表中的提示不会改动原库，也不会自动批准文献。

**想确认导入文献软件后有没有丢记录**

1. 在文献软件里只选刚导入的这一批，重新导出为另一份文件。切换到“导回核对”，依次选择导入前的原文件和重新导出的文件。
2. 只查书目时，保持临时引文选项关闭。需要在 Word 中引用时，原文件应选审核运行目录中的 `review_references.xml`，第二份应选当前 EndNote 库重新导出的 XML。勾选临时引文选项后再核对。
3. 选择保存位置，点“核对书目”。打开报告查看差异。有书目或记录号问题时不会生成临时引文。作者或年份有疑问的条目需要从 EndNote 手动插入。

**想确认换库后还能按摘要和关键词查找**

在“导回核对”中勾选“同时核对摘要和书目关键词”。默认只比较常用书目字段。打开 `library_check.html`，先看“仅原文件有”。有些软件导出时会省掉这两项，请先检查导出选项。“两份都未见”表示没有内容可比。

看到“内容有变”，在 `library_check.csv` 里按“核对项”筛选“摘要”或“书目关键词”，再按两边的序号查原文件。即使字数和关键词个数没变，换了数字或专业词也会提示。报告只列数量和变化，不列这两个字段的原文。

命令行也可以用同一选项。

```bash
literature-library-check --original before.ris --returned after.xml --check-search-fields --out-dir runs/check-move
```

只核对能按 DOI 或 PMID 唯一配对的记录。比较时合并多余空白，保留大小写。关键词忽略顺序和重复，文本格式按字段和中英文分号分开，XML 按 `keyword` 元素分开，保留词中的逗号。分隔方式、排版符号或书写不同也可能触发提示。若一条记录的关键词超过 4096 个不同值，会提示手动核对。

**关键词分隔待查**表示一边列出多个词，另一边把它们连在一个字段里，按逗号或分号拆开才能对上。逗号也可能属于一个完整的术语，请核对原来的分组。只有这项差异的条目放在核对顺序 3，有缺字或其他变化的条目优先。

本机用 JabRef 6.0 导出 EndNote XML 时，曾发现含 `>` 的关键词只保留了前半段。保存的 BibTeX 中仍能看到完整写法。建议保留换库前的文件，遇到“内容有变”先对照这两份文件。

生成临时引文时通常只需核对书目。审核导出的 `review_references.xml` 不含摘要和书目关键词。若同时勾选两项，软件后来补入的摘要或关键词也会记作变化，临时引文会暂停生成。

**想核对论文中的表格**

切换到“表格复核”，单独选择有权使用的 PDF 或图片。填入文件页码，选择保存位置。先用“按需识别”，点击“生成复核报告”。遇到漏表，选“框选表格”，点击“预览并框选”，圈住表题、表头和全部数据后点“识别选区”。这个功能需要安装 `.[parsing]` 扩展，识别扫描件还需要本机 Tesseract 和语言包。[查看框选、整页和半页复查步骤](REVIEW_QUICKSTART.md#4-表格单独逐格看)

每次运行都会新建结果子文件夹。点“结果文件夹”可直接找到对应文件。结果可能包含文献题名、摘要、本地路径和原文截图，请保存在可信位置。窗口不会改动文献库、原书目或 Word 文档。

## 选择导入格式

打开本次运行的 `review_overview.html`，先看“人工审核通过”的数量。只选下表中的**一份**文件导入，三种格式包含同一批书目。零条通过时，文件中也没有可引用的条目。想把自己文献库里的记录拿来筛选，直接看[导入已有文献](#导入已有文献)。

Crossref 的期刊名、出版者名称中，`&amp;` 等转义字符会在复核前转换成实际文字。原始响应保留在本地。导入后请在文献软件中查看显示的刊名。例如 XML 文件里写作 `A &amp; B`，文献软件中应显示为 `A & B`。

| 使用的软件 | 选哪个文件 | 怎么打开 |
| --- | --- | --- |
| [EndNote 桌面版](https://docs.endnote.com/docs/endnote/2025/windows/v1/content/08import/import_text_files-win.htm) | `review_references.xml` | File → Import → File，Import Option 选 **EndNote Generated XML** |
| [Mendeley Reference Manager](https://static.mendeley.com/md-stitch/releases/live/02-adding-references.e005845c.html) | `review_references.ris` | + Add new → Import library，选择 RIS |
| [NoteExpress](https://www.inoteexpress.com/wiki/index.php?title=%E6%A0%BC%E5%BC%8F%E5%8C%96%E6%96%87%E4%BB%B6%E5%AF%BC%E5%85%A5%E6%95%99%E7%A8%8B) | `review_references.ris` | 文件 → 导入题录，选 RIS 过滤器 |
| [Zotero](https://www.zotero.org/support/moving_to_zotero) | `review_references.ris` | 文件 → 导入，选择文件 |
| [JabRef](https://docs.jabref.org/advanced/fields) 或 LaTeX | `review_references.bib` | 直接打开 BibTeX，用其中的引用键引用 |

EndNote 也能通过 [Reference Manager (RIS) 选项](https://docs.endnote.com/docs/endnote/2025/v1/windows/en/content/08import/import_options.htm)导入 RIS。文字编码如可选，选 UTF-8。用 Word 写作时，在文献库核对书目，再用 [EndNote 的 Cite While You Write](https://docs.endnote.com/docs/endnote/2025/windows/v1/content/09word/the_cwyw_cmmnds_word-win.htm) 插入引用。已经带 Zotero 域的 Word 文件不会自动转换。

## 先用三条虚构文献练习

也可以用下面的命令生成和窗口相同的练习。安装 Python 包后即可运行。打开输出目录的 `index.html`，只选一份示例文件导入空白测试库。

```shell
python -m litsearch.reference_demo --out-dir runs/practice
```

看导入数量是否为 3，再核对作者顺序、重音字母和 DOI 中的加号。示例页下方有一份**故意改动了两个字段**的核对报告，用于练习找问题。

也可以不打开任何文献库，直接在指南顶部查看**同一组文件的两份报告**。想自己试，在“导回核对”里依次选择练习目录下的 `search-fields/before.ris` 和 `search-fields/after.ris`。只核对基本书目时 3 条一致。勾选“同时核对摘要和书目关键词”后，第 1 条提示缺摘要，第 2 条提示关键词从 2 项变成 1 项。第 3 条只调换了关键词顺序，仍然一致。

## 核对导入有没有丢信息

1. 在软件中选中刚导入的同一批记录。[EndNote 导出 XML](https://docs.endnote.com/docs/endnote/2025/windows/v1/content/15independentbibs_export/exporting_to_endnote_xml.htm) 时用 File → Export，保存类型选 XML，勾选 Export Selected References，另存为 `returned.xml`。使用别的软件也可以另存为 RIS 或 BibTeX。
2. 在终端中运行以下命令，将路径换成你的文件位置。正式核对时，原文件换成实际使用的 `review_references.*`。两份文件必须不同，输出目录要新建或留空。

```shell
python -m litsearch.library_check --original runs/practice/sample.xml --returned returned.xml --out-dir runs/check
```

3. 打开 `runs/check/library_check.html`。先看读取异常、未配对和编号变化，再看题名、作者及顺序、年份、刊名或来源、卷、期、页码、文章编号、出版方、ISBN 或 ISSN 和文献类型。“优先核对”每类举一例，最多展示 8 类。完整明细在 `library_check.csv`，统计和文件校验值在 `library_check.json`。

页首按原文件中的可读条目计数。“差异分布”按明细行计数，和 JSON 中的 `difference_counts` 对应。明细表可按“核对顺序”筛选，先看 1（读取或编号），再看 2（其他书目字段），最后看 3（仅题名外层花括号）。同一条记录的所有差异使用同一顺序。题名多了花括号且年份也变了，两行都列在 2。只有整条记录仅增减一层外部花括号才会计入 JSON 的 `brace_only_records`，仍需核对。

若导回文件有一条同题名记录因编号冲突等问题未能读入，报告将对应的原记录列为“需核对编号”。两边题名都唯一时，提示会附上导回序号。这个位置只用于查找，不能据此认定导入成功或生成引文。先处理“读取异常”，再排查“未找到”。

工具先用 DOI 或 PMID 双向唯一配对。仅题名相同、编号冲突或重复都要回查。空白、Unicode 等价字符、常见页码连接号会做统一处理。ISBN 和 ISSN 只检查可识别的号码，不区分连字符和顺序，不用来配对单篇论文。

看到“RIS 页码”提示时，按文件内序号回查起始页 SP 和结束页 EP。只给出结束页时，页码留空。若 SP 已经写了完整范围，EP 却与范围不符，保留 SP 的原文并提示核对。导回核对时，即使两边显示的页码相同，这类异常也会单独列出。

如果 DOI 或 PMID 从专用字段移到网址里，报告会标出“存放位置”。请回文献库核对编号，修正后再导出。程序从 DOI 解析链接和 PubMed 单篇文章链接中读取相应编号，忽略查询参数、搜索网址和附件路径。专用字段与链接中的编号冲突时，会跳过该条并提示核对。上述两种情况都会暂停生成整批 EndNote 临时引文。

同一个登录号可能在不同数据库代表不同论文。只有来源明确指向 PubMed 或 MEDLINE 时，才把未注明类型的纯数字登录号作为 PMID。数据库来源混杂或编号格式可疑时，请查看“PMID 来源”提醒。已经明确标注的 PMID 和单篇论文链接仍会单独核对。若 XML 没有提供文献类型名称，也无法从编号辨认类型，程序会提醒回查。两种提醒都暂停生成临时引文。

同一条书目中，若同一个年份、卷期、页码或文章编号字段给出了不同的值，报告会列出出错的条目序号。即使已有优先使用的字段，程序也会检查备用字段里有无互相矛盾的值。请回到文献管理软件核对后再导出，核对通过前不会生成临时引文。

EndNote XML 的 `year` 字段若写成 `2024–25`、`2024?`、完整日期或其他非四位年份，初筛仍保留这条文献。核对报告会标出“XML 年份写法”，暂停生成整批临时引文。请查原文确认年份，年份不确定时可在 EndNote 中手动处理。

期刊论文的 XML 中，`full-title` 和 `secondary-title` 写法不同会提示“XML 刊名”。这可能只是全称和缩写的区别，题录会保留供筛选。对于明确来自 EndNote 的 XML，或者带有记录号但未标明来源的 XML，工具还会检查已知文献类型的名称和编号是否一致。其他软件的类型编号可能不同，普通核对按名称比较。如果 XML 标注由其他软件导出，又缺少类型名称，程序会标记为未知，提醒你回查。

在线发表日期和印刷年份分列时，优先使用出版年份。选用的日期里如有两个不同年份，程序会保留两者，例如 `2024/2025`，需手动确认引用年份。XML 中 `number` 和 `issue` 都用来读取期号。印刷版和电子版的 ISSN 可以同时保留，程序会合并核对 `isbn` 和 `issn` 中可识别的号码。

有些导出文件会把多种刊号写在一起，例如 `1532-1827 (Electronic) 0007-0920 (Linking)`。工具分别读取带有 Electronic、Linking、Print 或 Online 标注的 ISSN。核对按号码比较，忽略排列顺序、连字符和这些标注。若导回时少了一个号码，请在差异表的“ISBN 或 ISSN”行核对两边的号码。

不同软件可能给姓名缩写加点、保留 BibTeX 保护大小写的花括号，或改写带特殊符号的 DOI。文章编号单独保存，可能被其他软件忽略。尤其使用 JabRef 时，优先选 BibTeX。其 [RIS 读取器](https://github.com/JabRef/jabref/blob/main/jablib/src/main/java/org/jabref/logic/importer/fileformat/RisImporter.java)可能将 C7 文章编号写入期号。核对范围不含 PDF、笔记、分组、富文本样式或 Word 引用域。摘要和书目关键词需另行勾选。

**学位论文建议单独核对学位层次。** 题录仅说明是学位论文时，EndNote XML 写入 [Thesis 类型](https://github.com/zotero/translators/blob/master/Endnote%20XML.js)，RIS 写入 [THES](https://github.com/zotero/translators/blob/master/RIS.js)，传统 BibTeX 使用 `@misc` 加 `type = {Thesis}`。只有明确提供硕士或 PhD 标记时，才使用对应的 `@mastersthesis` 或 `@phdthesis`。导入时，学位层次冲突的记录会列入读取异常。学校和机构字段不一致时也请核对原记录。如出版者和学校都有值，书目使用出版者。

用 JabRef 6.0 的导入器测试时，同一条未标学位层次的记录经过 XML 或 RIS 可能被填入具体学位，会议论文和论文集也可能混淆。优先使用 `.bib`，保存后用导回核对检查“文献类型”和“读取异常”。

命令行也可以使用 `literature-library-check`。返回码 0 表示这些字段未发现差异，1 表示有项目要回查，2 表示文件或参数有误，核对未完成。核对结果不会改变证据的审批状态。

## 在 Word 里使用 EndNote 临时引文

少量文献可直接从 EndNote 插入。如果要逐条把已核对的临时引文复制到 Word，请保留原运行目录和当前库导出的 XML，再执行下面的命令。仅这一步读取本库记录号。

```shell
python -m litsearch.library_check --original runs/reviewed/review_references.xml --returned returned.xml --endnote-citations --out-dir runs/word-check
```

生成临时引文前，程序核对运行清单、文件校验值和实际通过条数，再逐条检查课题、书目、结论和所引证据卡的对应关系。原 XML 中每条书目必须与审核通过清单的同一位置一致。导回的 XML 可以换序，但须全部配对、书目一致且记录号齐全、唯一。姓名或年份不清楚时，临时引文一栏留空。任何一项需要手动处理都会返回非零退出码。

如果程序指出原书目或审核通过清单的某一条，请按原始顺序从 1 开始核对。请保留同一次运行的完整文件，别把另一轮的结果复制进来。较早的导出格式或缺失证据关联的文件可能无法生成临时引文，仍可关闭该选项做普通书目核对，或在 EndNote 中手动插入。审核通过清单的读取上限是 200 MiB。这些检查能发现误配，不能认证审核人身份，也不会重新核读论文。

[EndNote 的记录号只在当前库中有效](https://docs.endnote.com/docs/endnote/2025/v1/windows/en/content/03editref/important_points_abt_refs.htm)。即使书目字段一致，如果 XML 明示来源为其他软件、同批记录的库标识不一致，或者记录号与 XML 中的 EndNote 键不符，工具也会停下。请从正在使用的同一个 EndNote 桌面库重新导出。文件缺少来源或库标识时，工具无法靠这些信息确认你打开了哪个库。

如果看到“未生成 Word 临时引文”，先看页面列出的第一处问题，再打开 `endnote_citation_issues.csv` 查看有问题的条目。导回序号按 XML 的条目顺序从 1 开始，包括未读成功的条目。重复号涉及的条目会一起列出。文献库标记不一致时，报告指出与前文不同的位置，请核对整批来源。问题清单只列序号和原因，不含库路径或内部编号。只有书目差异时，请看 `library_check.csv`。

打开 `endnote_citations.csv`，把一条“临时引文”复制到 Word 测试文档。在同一文献库和默认[临时引文设置](https://docs.endnote.com/docs/endnote/2025/windows/v1/content/21prefs/temporary_citations.htm)下，用 EndNote 插件的 Update Citations and Bibliography 格式化，再核对题名和 DOI。表中是[未格式化的文字](https://docs.endnote.com/docs/endnote/2025/windows/v1/content/09word/components_ofatempcite.htm)，不会修改 Word、启动插件或自动生成动态域。换库、同步或移动条目后请重新导出 XML 并核对，旧记录号可能已经改变。

## 导入已有文献

如果文件后缀是 `.txt`，第一条记录要以 `%0`（EndNote 标签文本）、`TY  -`（RIS）或 `PMID-`（PubMed）开始。程序仍会按对应格式核对记录。普通笔记、排好版的参考文献列表不能直接导入。不同格式请分开保存，再一起选择。把它们粘进同一份文本可能导致记录边界不清，程序发现混用的标签会中止并指出行号。

如果导出文件中有错位的笔记、关键词或附件标签，程序可能提示核对行号。请从原库重新导出，避免让这些内容进入摘要。EndNote XML 支持常见的文字样式、上下标、换行和段落。若题名、作者等书目字段里混入无法识别的嵌套内容，会在 `library_import_issues.csv` 中标出跳过的条目。若只有摘要或补查用的关键词异常，可用书目会保留，异常字段见 `library_field_checks.csv`。如果文件中没有可导入的条目，程序会直接报错。

如果报告提示“题录内部的字段冲突”，打开 `library_field_checks.csv`，按文件序号和文件内序号找到原条目。例如 RIS 的 `AU` 和 `A1` 两组作者不一致，初筛保留 `AU` 供核对，导回核对会标出差异。该清单也列出 EndNote XML 的刊名和文献类型编号冲突。它与 `library_import_issues.csv` 中跳过的条目分开统计。

期刊的 `custom7`、`C7`、`%]` 和 `eid` 可用于文章编号。程序保留短编号和“ISSN/短编号”形式，忽略一般目录路径和形似 `scan42.pdf` 的文件名。若你用这些字段保存内部编号或笔记，请先从交换文件移除，程序无法区分所有自定义编号和真实文章编号。

从文献管理软件导出题录，将文件保存在本机。传入 `.xml`（EndNote 格式）、[EndNote 标签格式](https://docs.endnote.com/docs/endnote/2025/v1/windows/en/content/08import/creating_a_taggedenimprtfl.htm) `.enw`、`.ris`、`.bib` 或 PubMed `.nbib`。不直接打开或修改 `.enl`、`.Data` 或其他个人数据库。文件限 UTF-8 或带 BOM 的 UTF-16，一次导入的所有文件合计最多 64 MiB、10 万条，过大时分批导出。BibTeX 的**读取与核对**需要安装可选扩展，在源码目录执行 `python -m pip install ".[bibtex]"`。生成 BibTeX 无需这个扩展。

```shell
python -m litsearch --from-library library.xml --keyword "optical sensor" --out-dir runs/check-library
```

把关键词替换为研究对象。可重复使用 `--keyword` 指定不同写法，或使用 [已有课题](PIPELINE_GUIDE.md)。程序先导入候选，再去重、筛选。导入条数和最终保留数可能不同。部分条目缺题名或 DOI、PMID 信息有冲突时，查看 `library_import_issues.csv` 对应的文件内序号。若整份文件无法读取，请重新导出。

默认在本地处理。只有明确加 `--verify-online` 才会联网核验导入的题录，下载 PDF 还需要单独选择 `--download-pdfs`。从文件读取的条目没有审批权限，仍要通过原文定位、更新通知检查和人工复核。导出书目只来自同轮 `review_ready.json`，不会附带原文、个人笔记或审核意见。请妥善保管原始导出和本机核对报告，它们会包含题录信息。

### 同时筛选几份文献库

每份文件前都写一次 `--from-library`。下面的命令合并两份题录，去重后只筛选一次。

```shell
python -m litsearch --from-library library.xml --from-library papers.ris --keyword "optical sensor" --out-dir runs/combined
```

只按 DOI 或 PMID 合并时，加上 `--merge-by-id-only` 并更换输出目录。用 `--from-json` 复跑也要再次加这个选项，并选择原始的 `raw_records.json`。已经合并的 JSON 无法还原原来每条题录。

打开 `runs/combined/review_overview.html`。第 1 份是 `library.xml`，第 2 份是 `papers.ris`。先看总共保留了几篇，再看每份文件独有几篇。

- `library_sources.csv` 统计各文件独有、与其他文件重叠、筛选后保留的篇数。在两份书目里都出现的同一篇会在两行各计一次，不能把各行保留数相加。内容完全相同的文件会单独提示。
- 想找“只有第 2 份文件里有、且通过初筛的论文”，打开 `library_records.csv`，筛选“文件序号”为 2、“来源范围”为“独有”、“保留为候选”为“是”。每条导入记录占一行，同一篇在文件内重复出现时，按“合并组”只算一次。
- 首页出现“优先核对”时，打开 `library_merge_checks.csv`，按“合并组”对照每条原始题录。先检查缺少 DOI 和 PMID 的组中有没有重复或作者列表差异，再看相同编号的题录是否有首位作者、卷期、页码、刊名、ISSN 或文章编号不一致的情况。
- 对于同一编号对应不同题名等身份冲突，或合并时发现的书目定位冲突，程序保留候选并暂停引用。即使联网核验只找到了其中一份，或导出的候选 JSON 再次导入，冲突提示也会保留。请在原始题录中核实、修正后重新导入。只改候选的审核状态不能解决冲突。
- 想查哪些合并需要确认，在 `review_queue.csv` 的“核验待查项”中筛选“核对合并”。例如“原始题录数”为 3、“缺号题录数”为 1，表示三条中有一条同时缺少 DOI 和 PMID。用同一轮的“合并组”到 `library_records.csv` 筛出这三条，对照作者及顺序、卷期、页码和原始编号。清单的“顺序”会随复核优先级变化，不能用它匹配原始题录。
- 若同一篇的期号、作者顺序等有不同写法，`library_field_changes.csv` 把原值按合并组列出。按文件序号和文件内序号回到原书目核对。空白字段由另一份补齐时不会列为差异。
- 看“合并依据”时先查“信息不足”。这组里有题录缺少 DOI 和 PMID，且作者或年份也不全。“书目信息”表示有题录靠题名、年份和作者等匹配。“编号”表示原始题录都有可用于匹配的标识符。“单条”表示没有合并。表中的 DOI 和 PMID 均取自原始题录，空白表示该条原本没有这个编号。
- 导入一份书目也能打开 `library_records.csv`。用“文件内序号”找到原条目，按“分开保留原因”筛选。多份书目另有 `library_sources.csv` 对比来源。
- 题名相同却没有共同标识符时，如果文献类型（例如图书和期刊论文）、刊名、卷、期、起始页或文章编号有冲突，程序会分开保留。同刊缩写可用共同 ISSN 加相同起始页或文章编号辅助判断。有共同编号但类型不同的记录，请查看 `library_field_changes.csv` 中的“文献类型”。
- 一份只写页码，另一份只写不同的文章编号，例如第 12–15 页和 e41，没有其他记录能对应这两个值时，先分开保留。若两份用不同字段记录相同的 e41，仍可按其余书目信息匹配。
- 同一文件里有多条同题名、同年、作者重合的记录，且无法区分缺号条目对应哪一条时，程序会把缺号记录与有编号的记录分开。若不同文件里各只有一条，且剩余信息相同，仍有可能合并到一起。请核对原始 DOI 或 PMID，尤其是“信息不足”和“书目信息”两类。
- `library_import_issues.csv` 只列出跳过的条目和原因。文件内序号从 1 开始，按条目数，和文本行号无关。任何一份文件完全无法导入时，整批停止。
