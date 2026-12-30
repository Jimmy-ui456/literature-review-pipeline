# 工程工具：联网验证、补漏检、表格与 OCR

这些是独立工具入口，适合安装、发布和单独核验。原有综述流程、论文库和审核决定不会被自动重跑或迁移。默认测试只使用手写合成材料；本文的在线命令是将来由使用者明确启用的操作。

## 安装

在发行目录运行：

```sh
python -m pip install .
# PDF 表格：
python -m pip install ".[tables]"
# PDF 表格、扫描 PDF/图片渲染和 OCR 的 Python 依赖：
python -m pip install ".[parsing]"
# 合成 PDF 集成测试使用 reportlab：
python -m pip install ".[parsing,test]"
```

HTML 表格使用标准库，无额外解析依赖。PDF 表格使用 pdfplumber；扫描 PDF 渲染使用 pypdfium2；图片使用 Pillow。OCR 还需要单独安装 Tesseract 可执行程序及所需语言包：Ubuntu 可安装 tesseract-ocr；其他平台按 Tesseract 官方安装说明配置。Python 安装包不会偷偷安装原生引擎。若程序不在 PATH，使用 --tesseract 指定自己的可执行程序。中文需安装 chi_sim 语言数据，再指定 --language eng+chi_sim。

Linux CI 在隔离安装包测试时强制执行真实 Tesseract 合成图片测试，缺少引擎、缺少依赖或测试被跳过均视为失败。真实论文第 3 页的可选本地回归通过环境变量 `LITSEARCH_DPANTHENOL_PDF` 指定已持有的 PDF，不随发行包提供。合成 OCR 验证文字及数字识别，实际扫描表仍需核对单元格、数字和单位。

安装后可使用 `literature-service-probe`、`literature-discover`、`literature-parse` 和 `literature-parse-remote`。目录型输出应使用新的独立目录。

## 3：真实服务验证工具

```sh
# 只写计划，不联网
python -m litsearch.service_probe --out-dir validation/service-plan
# 将占位文字替换成已知公开数据后，才执行真实请求
python -m litsearch.service_probe --online --query "公开检索词" --doi "替换成真实DOI" --title "该DOI对应完整题名" --email "your-real-email@example.org" --out-dir validation/service-live
```

在线验证包含 Europe PMC、Crossref、PubMed 搜索分页、响应结构、精确身份，以及故意换标题后的拒绝检查。身份测试的 DOI 须同时被这些服务收录；not_indexed 和请求失败会在报告中区分。OpenAlex 通过 --openalex 显式启用，从 OPENALEX_API_KEY 环境变量读取凭据；凭据不写进命令示例或响应诊断。--download-pdf 另外启用元数据明确标为 OA 的 PDF 获取及首页身份核对，失败时继续后续候选。

默认 --page-size 2、--max-pages 3、--max-bytes 5242880、--timeout 30、--retries 2、--max-pdf-candidates 3。宽查询很容易达到页数预算；truncated 表示此次覆盖未完成，不等于服务断线。退出码 0 表示离线计划生成或所有已请求阶段通过，1 表示失败/截断，2 表示无效输入输出；被跳过的可选项不会标成全部服务已验证。

probe_report.json 保存阶段状态、UTC 时间、返回数量和响应摘要，response_*.bin 保存脱敏快照。每个快照区分原始响应哈希与保存后哈希；可核对逐阶段检查点，不使用旧项目核验缓存。该工具测接口及适配器，不产生准确率或科学审批。

## 4：补漏检工具

独立课题可用 `--keyword` 多次指定专业词。`--alias` 扩展已有课题，省略 `--topic` 会扩展默认泛酸课题。完整示例见[从专业词到人工复核](REVIEW_QUICKSTART.md)。

候选中若有记录只在带前缀的名称里命中，会生成 `keyword_contexts.csv`，每条记录给出一个片段。程序逐一检查所有检索词在题名和筛选所用摘要中的命中位置。只要出现一次独立写法，就不列入这张表。请结合原文判断是目标物、衍生物还是同一领域的细分类别。

主流程用独立关键词筛选后，`keyword_gaps.csv` 每条记录至多一行。只对合并后仍在范围外、待审且没有书目冲突、撤稿或更新标记的记录做提示。题名和摘要分开匹配，已核验时仅用核验摘要。程序尝试部分单复数、英美拼写、希腊字母和连写变体，也会单列缺少 D、β 等前缀的宽泛名称。两类都命中时优先列出写法差异。它不自动添加同义词，不校验化学等价性，不产生新网络请求。`run_manifest.json` 中的 `keyword_gaps.checked` 是参与抽查的记录数，`records` 是有提示的记录数，两者都不能用来计算召回率。

例如，检索 `β熊果苷` 后，可以在范围外记录中看到 `β-熊果苷` 或 `beta 熊果苷` 等写法提示。为免误拆普通英文词，只在字母与汉字、希腊字母与拉丁字母等交界处尝试拆开连写前缀。期刊中不同的横线也可能产生提示。保留原来的检索词时，候选集合不变。

```sh
# 默认只生成离线计划
python -m litsearch.discovery --topic lysine --alias "额外的目标物别名" --out-dir validation/discovery-plan
# 在使用者准备好输入后显式启用检索和引用追踪
python -m litsearch.discovery --topic lysine --aliases-json aliases.json --seeds-json seeds.json --online --out-dir validation/discovery-live
# 非生命科学主题可使用自定义课题配置和 Crossref 候选检索
python -m litsearch.discovery --topic custom-topic.json --source crossref --online --out-dir validation/crossref-live
# 用先前快照离线复放；原计划、预算和哈希都要相符
python -m litsearch.discovery --replay validation/discovery-live --out-dir validation/discovery-replay
```

aliases.json 是普通短语数组，例如 ["目标物的另一种写法", "明确的同义词"]；不接受检索语法。seeds.json 是标识符数组，每项必须是 {"source":"MED","id":"已知PMID"} 或 {"doi":"已知DOI"} 的形状；请将占位文字替换成有效标识符。没有种子时只检索，不虚构引用图。

Europe PMC 支持检索、向后找参考文献、向前找引用文章。Crossref 可检索一般学科论文并提供已登记的向后引用；它没有本工具所用的向前引用接口。覆盖范围会保存到报告，不宣称查全所有文献。--source 可指定检索源；未指定时使用 Europe PMC。相同 DOI/来源 ID 的候选保留全部发现途径及冲突信息；没有可靠标识符的参考条目保留为 unresolved。

默认请求/页/观察条目/引用深度预算是 50/30/1000/1；--page-size 默认为 100。计划中的用户别名是独立检索路线；种子先登记，DOI 解析与向后/向前引用路线分别审计。调度先轮流请求别名、种子路线、来源基线和主题词的首页，再按路线轮流请求后续页，避免宽泛词分页耗尽预算而跳过具体别名或种子。请求失败不重试。预算计数包含重复观察和未解析条目；请求数包含失败请求，page_attempts 记录发起的页请求，pages 只计通过响应结构验证的页面，因此网络失败不会伪装成成功页或消耗页预算。请求/页预算及未完成的路线都会保留在报告中。

`discovery.json` 使用 schema_version 2；coverage 按 source/provider、query/seed、route_class、方向和深度列路线及页数、API 报告总数、返回数和原因。`priority_order` 给出固定顺序：1 用户别名，2 显式种子解析/引文，3 来源基线，4 主题词，5 新发现邻居；即使预算截断，未尝试路线仍保留并带预算原因，部分路线标为 budget_truncated。状态包括 unattempted、failed、zero_hit、partial、api_reported_end、budget_truncated；Crossref 未提供的向前接口或无法解析的 DOI 会标为 unavailable，不与失败或零命中混为一谈。counts.requests、counts.page_attempts 和 counts.pages 分别是请求总数、页请求尝试数和已验证页面数。达到预算或待扩展深度边界会明确报告 partial。plan.json 保存课题快照、指纹、查询和预算；discovery.json 保存候选、引用边、冲突、覆盖和失败；responses.json 及 response_*.json 保存请求索引和原响应哈希。

退出码 0 表示离线计划或所声明范围内的读取结束，2 表示部分结果，1 表示输入、复放或输出错误。候选一直保持未审阅状态，不自动进入稿件或人工批准清单。

单次运行不会自动反复请求失败项。需要补查时显式传入 `--online --retry-failed 原结果目录`，不可修改原计划。`--replay` 完全离线。命令行 `request_usage` 将新联网请求、快照复用和缺失分开。`coverage` 中的 `term_matches` 记录各路线题名或摘要的字面命中，`crossref_types` 显示返回的文献类型。`--crossref-journal-only` 仅对 Crossref 文本检索生效，保留登记为 journal-article 的结果。`python -m litsearch --from-discovery 原结果目录 --out-dir 新目录` 直接进入筛选和核验，默认只使用本地缓存。

## 5、6：复杂表格及 OCR

### 本地 JATS 全文 XML

```bash
literature-parse article.nxml --review-html --review-xlsx --out-dir validation/article-tables
```

支持 UTF-8 的单篇 JATS `<article>`，含 `front/article-meta`、文章标识或题名及 `table-wrap`。接受 `.xml` 和 `.nxml`。单文件上限 12 MB，最多 512 个表格容器，另受单元格、跨度和输出大小限制。不会抓取 DTD、链接或附图，不加载书目库。不接受内部 DTD 子集、实体声明、嵌套文章或含糊的表格归属。

- `jats` 记录文件中的题名和文章编号，尚未联网核验。JSON 的 `page=1` 仅代表一个逻辑文件。按 `source_label`、`source_id`、表题和文件内的表格顺序回查，不能据此填写 PDF 页码。
- 按显式的 `rowspan` 和 `colspan` 展开。`grid` 的合并格指向同一编号，缺格保留 `null`。原文空格有独立的单元格。图像表缺少行列时只保留表号和可用说明。行列跨组或重叠会停止解析。
- 单独解析 JATS 时，若最后一组里的格子跨过表尾，整张表暂停使用。有其他可读表时，保留那些表并标记 `partial`。查看问题表的 `overflow`，四个数依次为首个越界格的 XML 行号、该行内的格子序号、声明跨度、原表总行数。行和格都从 1 数，计入表头和表尾，按文件中 `tr` 和 `th`、`td` 的出现顺序定位。不要换算成展开后的列号或 PDF 行号。没有其他可读表时停止解析。PDF 配对核验仍会拒绝跨出表尾的 XML。
- 复核时优先看 `review_text`。`raw_text` 和 `raw_matrix` 是平面字符，可能将上标脚注和数字相连。无文字的文献或脚注链接在格中只列文件里的标识。简单 MathML 用 `^{…}` 和 `_{…}` 区分上下标，不计算公式。未支持的内容保留待回查提示。
- 在“跨表查找”旁输入整格显示文字，按回车跳到匹配位置。再按一次可看下一处。只忽略首尾空白，正负号、上标、单位和小数位都要一致。查找覆盖报告中已拆出的非空单元格，排除缺格和空白的提示文字。命中后切到“全部位置”，仍需逐处核对行列、表注和数值含义。未找到时请回查原表。
- 在 JATS 复核页选中单元格，可查看本格、行标题或同列表头明确引用的表注。行标题优先按 `th scope="row"` 定位，未标明时另列本行首格的线索。多个行标题或标题跨行时请点选原格。只有在同一张表内且标识在全文中唯一的脚注才能定位。缺号、重复、跨表或内容无法展开时，请回查原表。
- `footnote_refs` 中的 `lines` 按本表 `notes` 的 `raw_text` 用换行拼接后从 1 起计，包含首尾两行。邻格引用的表注只帮助定位，仍需核对适用条件和数值。
- MathML 同时含上下标时分开显示，例如 `K_{i}^{est}`。标题里简单的 TeX 符号会以 `〔TeX …〕` 标出。保留原词、括号和单位，有限转写希腊字母和空白，不执行 TeX。`raw_text` 可能含排版指令，不能直接当作数值。遇到不支持的标记请查原表。
- 整格只有一个标记时，复核视图可原样显示 TeX 命令 `\checkmark`、`\times`，或直接嵌入表格的 MathML 字符 `✓`、`×`。这些格子仍标为 `unresolved`，`raw_text` 仍为空。请按原表图例确认含义，不要据此推断有无效果。
- 网页按 XML 结构排版。切换到“全部位置”可换表，表注列在网格下。Excel 的“原表目录”用表格编号关联“逐格复核”。表格中看不到的内容仍须对照原文。

### 同篇论文的 PDF 和 JATS 并排核对

```bash
literature-parse article.pdf --pages 2 --compare-jats article.nxml --review-html --review-xlsx --out-dir validation/page2-paired
```

两份文件都在本地。主文件必须为 PDF，不能同时使用 `--table-area`。XML 最多 12 MB，文件总大小与表格总格数分别受 `--max-input-bytes` 和 `--max-cells` 限制。XML 须提供题名和 DOI。即使只选后面的页，也要用首页文字核对身份。可识别的其他 DOI、补充材料或正文身份不明会使对照停止。重复印出的同一 DOI 允许通过。文件内容变动时重新运行。

- 文中标为更正、撤稿、评论等类型的 XML 不参与正文对照。仅在本地对照时，程序识别全角印刷字符和明确标注的 DOI 斜线两侧空格。对于标为研究论文的 ACS 文件，须同时有固定的文章导航、紧随的摘要及指向同一 DOI 的本地链接标注，才把导航中的 Supporting Information 视为链接。不会访问链接。这些版式处理会写入 `opening_notes`，不更改书目或引文核验。
- 只比较已选页的 PDF 文字层表格。按规范化表号唯一匹配，要求行列位置、跨行和跨列范围一致。XML 中的独立数字表号 `7` 可对应 `表 7`、`Tab. 7` 或 `Table 7`。局部表、缺格、附录或补充材料中的表格会跳过。首行、首列或 XML 标明的其他表头行明显换序、唯一名称移动时，标记 `axis_reordered`，跳过对照。首行或首列有多个名称改变时，也会检查对应整列或整行是否换序。请回到原表核对同名列和未标明的表头。只对照所选页，不能排除未选页上有同号续表，也不能识别所有列名或样本变化。
- `xml_comparison` 列出 XML 的 SHA-256、对照数量和跳过原因。已配对的格子在 `xml_check` 中保留对应 XML 的格子编号、复核文字和状态。比较文字前压缩连续空白，`same_text` 仅表示显示文字一致。特定排版空格差异归入 `spacing`，其他文字差异归入 `different`，空白、未解码字符或含义待核的标注可归入 `unresolved`。后三类都保留待核对提示。
- `table_review.html` 里的“XML 差异”只列出 `different`。疑似数值会排在前面。橙底标出两份文字去掉相同开头和结尾后的范围，中间可能包含相同字符。
- “空格与标注”按原表顺序列出已配对的 `spacing` 和 `unresolved`，包括空白或未读出的格子。没有对应项时按钮隐藏。看完这两组选项，请回到“全部提示”和“全部首读”，继续核对其他读数。“逐格复核”与“来源与说明”也分别列出两份读数和对照范围。配对不改写 PDF 原值，不替代书目核验或人工审阅。
- 如果 PDF 文字层仅能定位区域，表号仍唯一且 XML 网格完整，`region_references` 会单独保留同号的 XML 表、表题和表注。其行列均来自 XML，无 PDF 格子坐标，状态为 `unpaired_xml`。终端列为 `reference_only_tables`，不计入已配对表格或格子数。Excel 独立列在“同号 XML 参考”，不写入“逐格复核”。

### PDF 和图片

遇到 PDF 内嵌图形（Form XObject）时，图框外的字和线可能仍存在于文字层。对原点为零、未旋转的页面，表格解析只排除能在直接包含它的图框里明确判定为完全越界、且与可见对象位置不冲突的内容。图框须与坐标轴平行、方向为正。`native.form_exclusions` 按对象类型记录排除数量。边界附近的字、旋转图形和多层嵌套仍需对照原图。

书目匹配和正文摘录另行检查已经绘出的图形内的水平文字。首页有明显越界文字或无法完成图框检查时，暂停身份匹配和 XML 对照。后续页出现疑点时，已匹配的首页身份保留，暂停本篇 Results 自动摘录，在 `pdf_extract` 事件中标明首个相关页。不会把疑似残缺的前后页拼成一段。该检查不能排除任意遮挡、透明文字或所有矢量裁切路径。

如果只想知道某个数来自哪里，可先使用电脑上的 PDF 做一次本地对照。

```bash
python -m litsearch.document_parse local-paper.pdf --pages 3 --review-html --review-xlsx --out-dir validation/page3
```

要在双栏页面单独读一张表，优先用文献库助手的[框选窗口](REVIEW_QUICKSTART.md#4-表格单独逐格看)。命令行可以给出四个百分数，按左、上、右、下排列。横坐标从页面左侧起算，纵坐标从顶端起算。示例读取第 3 页，横向从 4% 到 49.5%，纵向从 10% 到 75%。

```bash
python -m litsearch.document_parse local-paper.pdf --pages 3 --table-area 4,10,49.5,75 --ocr auto --ocr-layout column --dpi 290 --review-html --review-xlsx --out-dir validation/page3-left
```

`--table-area` 只接受 PDF 或图片以及一个明确的文件页码，最多两位小数。可用 `--source-sha256` 绑定文件内容，预览窗口会自动核对。选择范围按显示页定位。普通 PDF 的原生单元格沿用整页坐标，旋转或另设裁切框的 PDF 可能需要 OCR。扫描件的原始读数保留局部像素坐标，`region.origin_pixels` 记录换算到整页的偏移。表格复核网页和 Excel 均按整页定位。

指定选区时，`--ocr auto` 在框内没有文字表格时尝试 OCR。可用 `--ocr-check-layout auto` 以不同版面设置复读上例的同一区域。不能同时指定半页复查或自动表框复查。选区不会降低对整页像素数、文件大小和处理时间的限制，且无法保证发现完全落在框外的行列。

打开 `table_review.html`，橙框会标出当前格。点选表格或按左右键切换，旁边会显示这格的原图细节。如果同列首行在这张图中也能定位，下方还会显示首行原图，方便核对单位。只有文字参照时，请回原页核对。细节图保留少量周边内容，例如两次 OCR 都显示 `84.08 + 0.71` 时，仍需看原图确认中间的符号是否为 `±`。出现红色虚线框时，请检查框内是否有漏读的内容。

点“OCR 差异”只看两次位置已对齐且有 `check_ocr_difference` 的不同读数，疑似数值优先。标色仅提示文字差异范围。未配对的复查读数独立列在“复查未对齐”。差异数为零时，仍需检查对照格数、未对齐格数以及未拆格区域。

打开“全部提示”可以查看两次读数中带提醒的格子。提示较多时，可先点“重点提示”，检查数值、单位、表头和部分读数未对齐的情况。这个筛选只改变查看范围，未标重点的格子仍要核对。若第二次没有拆出表格，请整表回查。首行同列与本行首格只给出位置参照，请自行确认它们是否对应表头和行名。

连续的行编号也可能读错。例如字母 l 和数字 1 很相似。首列存在可核对的编号序列时，遇到易混淆的读数，程序会把该格列为优先核对。即使两次 OCR 一致，也请查看原图。程序保留首次读数，既不推填空格，也不替换字母。

两次 OCR 无法对齐时，数据区最低词置信度低于 80 的数字也列为重点。这个分数只帮助安排核对顺序。高分读数、两次读成同一结果的数字仍可能出错。

若提示“疑似目录”，先看原页，确认最右列是否为页码。双分辨率复查时，一次识别可能看清了目录标题，另一次只读到成排的数字。程序会在版面和数字排列也符合目录特征时提醒，保留原读数。若只有第二次找到了表格候选，可打开“复查未对齐”查看。

带表题的宽数值表略有倾斜时，程序可用缩略图估计角度。只有方向明确、首行数据有行名和读数、至少三行提供宽度支持且先前候选的文字全部保留，才采用按角度对齐的行。遇到多行表头时，程序还会在不超过 600 万像素的图像副本中查找表头分隔线。如果横线穿过表头文字、数据行无法可靠对齐，可能只保留原表区域供复核。

若表题无法辨认，仅在已有两列带单位的读数、复算后每个原始单元格仍对应原行及相邻两列时，才允许扩展候选。明显错行又无法可靠分组时，程序会保留 OCR 原文并提示人工查看。不会根据邻行推算数值。

对倾斜的 PDF 或图片，可用 `literature-parse scan.png --ocr always --ocr-check-deskew --review-html --review-xlsx --out-dir scan-check`。只在复查时旋转扩展画布上的灰度副本。单独指定此参数时也会换分栏方式，可与第二个 PDF 分辨率或指定复查版式配合，最多识别两次。倾角不稳定、扩展画布可能超出像素上限或原生表题和扫描图混排时，复查继续使用未旋转的图像。

框选也可使用“转正复查”。例如 `literature-parse scan.png --pages 1 --table-area 2,11,46,42 --ocr auto --ocr-layout column --ocr-check-layout auto --ocr-check-deskew --review-html --review-xlsx --out-dir area-check`。请将四个百分数换为本页的左、上、右、下边界。桌面版保留选区和原文件校验值。只有进入 OCR 时才复查，原页坐标会计入框选偏移和旋转。

`ocr_check.deskew.status` 记录实际处理方式。值为 `applied` 时，`degrees_ccw` 是副本逆时针旋转的角度，`source_size_pixels` 是旋转前的识别区域大小。复查 TSV 和复查单元格框沿用副本坐标。比较和高亮时先将四角逆变换到旋转前的区域，再加上裁剪偏移。只有下标和位置都能对上的格子才比较，未对齐的复查结果单独列出。

程序不改写 TSV，也不会为了估算角度额外运行 OCR。`layout_rotation_degrees_ccw` 记录分行角度，按横线分组时该字段位于 `rule_evidence` 内。格子和词框仍使用原图坐标，选区以左上角为原点。斜拍透视、折痕、同页多表和不同方向的栏仍需人工核对。

相邻列的间距很窄时，先核对标记了 `check_column_split` 的表头。少量读数损坏时，只有两侧各有单位且多行小数分列位置相符才会尝试分列。若多行读数右边都有未识别的印迹，`check_reading_tail` 会提示检查误差项或单位。图像中词首的 A 呈空心三角形且底部封闭时，`check_triangle` 提示核对 A 和 Δ。两项都保留原读数。

若行距明显大于常规行距，且中间至少三列都有印迹，`check_row_gap` 会标记从空隙下方开始的读数。HTML 复核页在现有裁切范围内用虚线框显示能定位的印迹。复查表格与首读对齐时，先把复查坐标转回原页，再按首读比例绘制。不会自动插入一行。

`check_digit_shape` 只检查同一表中被 OCR 整体读出且各位字形可分离的小数，每组最多 32 格。若一个数字与另外两格中同一数字的字形高度吻合，但识别结果不同，会提示逐位核对。程序保留全部原始字符。小号字、粘连、字体混用或整列都读错时，可能漏报或误报。

Excel 中可在“逐格复核”的 G 列筛选以“重点”开头的提示，在“复查未对齐”的 H 列单独筛选。后者按第二次读数的位置编号。网页的重点提示包括两部分，Excel 的“来源与说明”只统计主表。请在 Excel 的人工备注列记录复核意见。

第二次只多读出一个数时，在“复查未对齐”查看 J、K 列。它们列出第二次识别中本行的第一格和本列的第一格。网页也会显示这两格，方便找到对应的样本和单位。第一格可能是数据或空白，须看原图确认。请勿按行号补回首读表。参照文字过长时，请在 `document.json` 中查看原始位置和文字。

两次读到的表头单位不一致时，`check_unit_disagreement` 会把这一格列为重点。两次也可能把同一个字母读成数字，例如把 dB 读成 4B。若有明确的分列横线和其他单位作参照，这类读数会收到 `check_unit_shape` 提示。程序保留原始读数，不会代改单位。

遇到能定位分组或双层表头的 PDF 表格时，`table_review.xlsx` 的“逐格复核”表附上两列位置参照。筛选数字后，先对照“组名与行名”和“上层表头与列名”。例如两列都叫 Red，`Readings / Red` 与 `Category / Red` 分别对应读数和类别。续表未读到的组名会显示“（空白）”，不会从上一页补入。原文或识别值仍在 F 列，启用第二次 OCR 时第二次读数仍在 P 列。

同一页有多张表时，请用“原表号线索”对照 PDF。只有附近表题、表框和已提取区域可以唯一对应时才标注。`table-1` 指本次结果的第一个编号。比如只提取第 8 页，编号 `table-1` 可能对应论文里的 `Table 3`。该线索会追加在最后一列，不移动原有列。

如果表头残缺、单位行混入数据，或开头几格看起来已经是成对读数，请先核对第一行数据的位置（`check_row_origin`）。行号错一行，后面的数字就可能对应错样本。遇到加号下方疑似有短横的提示（`check_lower_bar`），可依据 `symbol_evidence.word_index` 定位到 `word_records` 中的原始字词，索引从 0 开始。程序保留原读数，不会自行把 `+` 改成 `±`，也不会补填单位或小数点。

表头居中、下面的数字却靠左或靠右时，先看 `check_header_alignment` 标注的列名和单位。扫描页上有明确表题、至少两列带单位的读数、四行以上完整数据且列间有连续空白时，程序允许表头稍微偏移，数字仍按原来的对齐要求逐行检查。

扫描件中的目录可能很像三列表格。若程序保留了候选表，右侧数字旁的 `check_ocr_page_number` 提醒你先看原页，确认它是页码还是数据。程序不会据此改写数字。

`check_row_boundary` 提醒你查看原图上互相重叠的两行。程序保留两行和空位，从可能错位的地方开始提示复核。即使两次 OCR 读数相同，这一页仍需核对。`table_detection.uncertain_rows` 记录从 0 开始的表格序号和起始行号。在带单位的列中，如果仅有的几个小数和另外两列的小数位数一致，位数相符的长整数也可能收到小数点提示。若字形紧凑、比同列的小数窄且识别置信度高，程序会减少这类提醒。

若同一列的小数位数一致，程序还会在对应的数字间隙查找偏低的点迹、较淡的印迹或异常宽的间隙。在两个数字之间只有很淡的印迹时，还会比较相邻数字的中心间距，减少把较窄的数字误判为漏点的情况。如果 OCR 把一个数拆成了两个数字块，只有在空隙下方也看到了印迹、且位置与同列小数位数一致时，才会给出 `low_mark_between_tokens` 提醒。复核时请分清分组空格、逗号和小数点。`separator_evidence` 记录观察到的现象。`check_decimal_separator` 只提示人工查看，原始读数和标点保持不变。印迹也可能来自污点，缺少提示的值仍需核对。

双栏扫描页的正文有时会干扰另一栏的数字表。整页无法成表时，程序会检查两栏之间是否有连续的空隙，表题、行名和多列读数能否共同定位表格。如果表题模糊或有文字无法归入行列，请检查原页以及“复查未对齐”中的读数，避免把相邻正文或错行数字当成数据。

带有“备注”“说明”或 Notes 列的无框表要对照原页检查。程序会结合表题位置、备注列名、逐行对齐和同一列反复出现的小数读数，尝试保留表格左端或右端的长备注。推断出的备注会提示逐行复核。遇到续行、缺行或列间距过大时，可能无法恢复整张表。请核对原文，空白不等于零。

相邻栏有“讨论”“结论”等独立标题、连续空隙和正文时，程序可以只提取有表题和多列读数的区域。首格会提示检查表格两侧是否漏列。如果有文字层的 PDF 把外侧单词切开，程序会放弃这一组边界并尝试用原文中的词重新定位。数字、单位、行名和备注都需要人工确认。

扫描页上带横线的表格也支持 `Table IV`、`Table 4A`、`Table A.3`、`Supplementary Table S4` 等表题。若少量读数损坏，但分列横线、行列位置和其他数值能互相印证，读数会原样保留并标为“重点”。如果只能定位原图，请打开“未拆格原表”手动核对，不能把缺少的格子当作零。

对带行号的论文，程序还会检查两栏文字的长度和页边编号的连续性，降低把行号误当作读数的风险。若数字其实是表中的序号，请对照原页检查是否漏表。

页面不会联网，内嵌表格附近的原图和识别内容，请按原文的权限管理。PDF 文字层若遇到旋转、裁切或坐标异常，程序会停用不可靠的框选并提示回查原页。HTML 输入只显示表格内容。生成 PDF 或图片的复核页需要安装解析依赖。JSON、复核页和 Excel 合计受 `--max-output-bytes` 限制，超出时可分批选页。

加 `--review-xlsx` 可生成 `table_review.xlsx`，逐格定位原文，优先提示可疑的小数点、符号和单位等。加 `--omit-page-characters` 可省略整页的逐字位置，仍保留表格内的字符位置。

如果扫描件只有一栏，可以用两种版面设置读同一页。以下命令先按自动版面识别，再按单栏复查。使用中英文混排时，请先装好 Tesseract 的简体中文和英语语言包。

如果语言包放在单独的本地文件夹，可为解析命令和 `scripts.benchmark_tables` 增加 `--tessdata-dir "path/to/tessdata"`。该文件夹须直接包含所选语言的全部 `.traineddata` 文件。首读和复查使用同一目录，不修改系统设置。JSON 仅以 `options.custom_tessdata` 标明是否指定了目录，不写出语言包路径。若需要 OCR 时缺少任一模型，报告会列出缺失的语言。

```sh
python -m litsearch.document_parse scan.png --ocr always --language chi_sim+eng --ocr-check-layout column --review-html --review-xlsx --out-dir validation/layout
```

在 `table_review.html` 中先看读数有差异的格子，再看“复查未对齐”。如果首读漏了整张表，第二次读出的表也在这里，不能直接当作首读的缺失行。两次使用同一个引擎，仍需核对原图。

`--ocr-check-layout` 适用于图像和已启用 OCR 的 PDF。首读用 `--ocr-layout column` 时，复查请选 `--ocr-check-layout auto`。默认不启用版面复查。PDF 同时指定复查版面和复查 DPI 时，程序把两种设置用在同一次复查中。两次识别共用时间和单元格数量上限。

终端输出的 `tables` 保留所有候选，`tables_with_cells` 和 `without_cells` 分别表示有、无单元格的候选数。结构不可靠的候选不提供单元格。一个物理表格可能同时有文字层和 OCR 两个结果。带局部表题、上下边线及分段表头线的数字表还会检查行名中的括号换行。`check_wrapped_label` 提醒核对行归属，`check_pdf_glyph` 提醒查阅未能解码的原始字形。不会猜测缺失的字符。

#### 怎样核对有表题的 PDF 表格

- 先看 `table_review.html` 的“未拆格原表”。当表题和多条横线能定位表格，但分列依据不足时，页面会列出原图区域。`pages[].table_regions` 中的 `located_only` 只表示找到了位置。该区域没有可引用的单元格，也不计入 `tables_with_cells`。
- PDF 可以按底色分隔的表头、独立底线和对齐的多行读数定位列。底色重叠时不按色块推断列宽。`check_pdf_superscript` 与 `check_pdf_subscript` 提示可疑的上下标，`review_text` 保留可见标注，原始字符见 `raw_text` 和 `raw_characters`。核对脚注、指数和单位时请以原图为准。
- 扫描稿的表题有时靠左，表格却居中。程序会查找连续表题、端点对齐的三条或更多横线，以及表头和数据行。若只能读出一部分，`check_table_fragment` 会提醒你核对整表。复核页能确定对应位置时，可点“查看原表区域”，对照后用“返回刚才的单元格”回到原处。没有边线、严重倾斜或表题模糊的表格仍可能漏掉。
- 终端的 `located_only_regions` 只在有未拆格区域时出现。不要把它和表格候选数相加，同一张原表也可能有局部读数。`table_regions` 里的 `pdf_points_top_left` 是 PDF 页面的点坐标，`page_pixels_top_left` 是整页图像的像素坐标，后者附有 `page_size_pixels` 和对应的 OCR 轮次 `reading`。坐标原点都在左上角。
- 三线表的所有行都留有稳定列间空白，数据完整对齐时，可推断列界。`check_pdf_alignment` 提醒逐列复核表头和单位。若字形重叠、列间混有注释或同一格疑似印了两个数，优先看原图。
- 在依靠文字位置推断的列名中，如果同一行的两段文字间隔异常大，`check_pdf_header_gap` 会提醒你查看表头。请对照原图检查单位或注释属于哪一列。程序保留原始文字和读数，不自动挪动单元格。
- 含有文字和数字的对照表若有明确表题、贯穿表格的横线、稳定的列界和整行对齐的数字，可按行列查看（`check_pdf_comparison`）。请核对单位和上下标。行名中间隔过大（`check_pdf_label_gap`）或字形重叠（`check_pdf_overprint`）时，先回看原图。
- 提示 `check_pdf_frame_coverage` 时，表框内有字没有进入单元格。点“查看原表区域”检查是否缺字或缺列。提示 `check_pdf_table_tail` 时，请回到原页查看最后一条横线下面是否还有数据。两项检查只提醒，不补造读数。
- 左右外框缺线时，只在多行横线的端点、表题、边列文字和原有格子都能核对时补入边列（`check_pdf_open_side`）。整表仍须人工复核。表题印在表格下方时也检查相邻表和分隔线，无法确认归属就不标表号。
- PDF 页脚里的小图形有时会影响分格。若分界线偏离本表的印刷线，程序用更小的容差重读。重新定位的格子标 `check_pdf_rule_shift`，要对照原图核实跨行范围和小数点。分界线仍不明确时标 `check_pdf_rule_alignment`，保留首读供核对。
- 有下划线的上层表头可能同时说明多列的单位。点一格读数，查看“上层表头与列名”（`check_pdf_shared_heading`）。单独列名下的单位会保留在同一个表头格内。若上层表头的范围有疑问（`check_pdf_uncertain_heading`），请回看原图，不能只按首行同列判断单位。若读数延伸到了横线下方（`check_pdf_below_frame`），还要确认它是否属于本表。
- 逐对比较表（`check_pdf_triangular_pairs`）中，请同时核对行名、指标和列名。保留成对出现的数字及 `±`，其具体含义请查表注。原表中的横线（`check_pdf_dash`）不填零，不从对角线另一侧补数。表头没有写出指标名时该格仍为空。
- 有些表将同一套行名重复排在多组横线之间。只有分组横线、跨列表头、居中组名和重复的行名顺序能相互印证时，才推断共享的组名。查看 `check_pdf_group` 的提示，点一个读数，同时核对组名、行名与上下两层表头。合并格的文字只记录一次，`grid` 中多个位置可指向同一格。
- 如果组名横跨整行，点读数时可同时核对组名、行名和列名（`check_pdf_section`）。例如上午和下午各有一行“西侧”，请先确认所属时段。原表只在首列印了一次的参考值不会填到其他列。读数中的括号不完整时，程序保留原文并提示 `check_pdf_parenthesis`，请回看原图。组名的原始单元格可由 `section_label_cell` 找到。
- 如果行名在不同区段重复出现，但分组证据不足，平铺读数会标出 `check_pdf_section_order`。请根据原页确定每行所属的组。程序会保留原始数字，不自动分配组名。
- 最右列表头有时比下方的读数更长。横排分组表会用印刷边框重新核对末列。只有所有读数仍在原位、表头原有字符也全部保留时，才会显示补全的表头并提示 `check_pdf_header_extension`。首轮提取的表头在 `previous_header_text` 中，补全后的表头仍需确认。
- 表中若有两组同名列，点击数值时请同时看“上层表头与列名”和“组名与行名”。例如两个组都有“红光”，前一组可能是数值，后一组可能是等级。仅当横线分组、竖排组名、上层表头下划线和重复列名都能对应时，才尝试拆格，并标记 `check_pdf_column_groups`。续表开头没有印出的组名留空。组名中的空格根据字形间距推定，请回看原图。
- 对于未旋转且能确定裁切范围的页面，复核图会扣除页边偏移。表格被裁掉或页幅无法核对时，请直接查阅原页。检查原图时仍需回看表题、脚注和上下文。

OCR 返回少量位于左边缘、宽度为零的空白标记时，程序保留原始 TSV 和 `table_detection.empty_edge_markers` 计数，提示检查该页。带内容的无效坐标仍按异常处理。

```sh
# 本地 UTF-8 HTML，保留 rowspan/colspan、表头和脚注
python -m litsearch.document_parse local-table.html --out-dir validation/html-table
# 有文字的 PDF；只读取指定页
python -m litsearch.document_parse local-paper.pdf --pages 1,3-5 --out-dir validation/pdf-table
# 扫描页自动 OCR；原生文字与 OCR 分层保存
python -m litsearch.document_parse scanned.pdf --ocr auto --language eng+chi_sim --out-dir validation/ocr
# 同一张 PDF 表格按两种分辨率对照，不覆盖第一次结果
python -m litsearch.document_parse scanned.pdf --pages 3 --ocr always --dpi 200 --ocr-check-dpi 300 --review-xlsx --out-dir validation/check
# 已确认整张表都在页面右半边，第二次只识别这一边
python -m litsearch.document_parse scanned.pdf --pages 3 --ocr always --ocr-check-side right --review-html --review-xlsx --out-dir validation/right
# 双栏扫描页首次没有读到表格时，允许第二次只查有明确边线的局部区域
python -m litsearch.document_parse scanned.pdf --pages 3 --ocr always --dpi 200 --ocr-check-dpi 300 --ocr-check-region --review-xlsx --out-dir validation/region
# 无框线表可显式尝试文字位置策略
python -m litsearch.document_parse local-paper.pdf --table-strategy text --out-dir validation/text-table
```

document.json 保存来源 SHA-256、页码、原生字符、OCR 词位置与置信度，以及表格的单元格、合并跨度、原始矩阵和位置。空格不被猜填。HTML 表头及 tfoot 按显式结构记录；PDF 的表头、单位、邻近图注和脚注是待核对线索。PDF 无框表优先在表题附近、同一栏的局部区域找表；检测到双栏时避免把整页两栏正文并入同一张表。结构或几何可信度不足的候选标为 `untrusted` / `not_reliably_extracted`，不暴露伪造单元格，并将该页标为 partial。跨页续表仅标候选关系，不自动拼接或继承实验条件。

OCR 默认关闭。`always` 强制识别整页并保留独立的文字层结果。`auto` 在原生文字不足时识别整页，默认阈值为 20 个字符。对有足够文字的页面，自动模式也会检查表题下的图片。`--min-native-chars 0` 可禁用这两种自动尝试。数字、单位和实验条件保留原始读数。所有结果保持 AI pending、science approval none、human review null。

局部自动识别限于未旋转、原点为零且裁切框与页面一致的 PDF。页面应有一个可辨认的表题（例如 `Table 2`、`Tab. 3` 或“表 4”），其下有一张位置匹配、至少 108 × 40 点的图片。表题与图之间、图上均不能有其他原生文字。`ocr_focus` 记录尝试范围和原生表题。图片自身还须有行列或框线证据。未读出表格时会标记 `partial`。因排版不满足条件而未尝试的页面可能仍有表格，请看原文。表题识别和图片中的文字识别互相独立，中文 OCR 另需简体中文语言包。

局部 OCR 的原始 TSV、单词框和表格单元格使用含留白的局部图片坐标。左上角加上 `ocr.region.origin_pixels` 即为整页像素坐标，第二次识别使用 `ocr_check.region`。两次识别按各自整页的尺寸检查位置。Excel 和 HTML 已换算位置。若首次自动识别只读取表题和图片，第二次使用相同范围。

引擎通过 `-c tessedit_create_tsv=1` 输出带位置的识别词，不依赖外部 `configs/tsv` 文件。引擎报告请求的语言包加载失败时，即使退出码是零也会丢弃该次 OCR，保留已读到的独立文字层和成功的首读。终端摘要以 `missing_ocr_languages` 提示缺失项。语言包名称来自用户指定的语言列表。引擎未提示错误也不能保证识别质量。

输入大小、页数、格数、跨度、像素、OCR 超时、总时间和输出大小均有显式限额。输出采用紧凑 JSON，保留原字段和字符位置，按实际写入的 UTF-8 字节检查 `--max-output-bytes`。整篇触及上限时可选页运行，或显式提高输出预算。CLI 使用隔离解析进程；缺少依赖、损坏文件或失败页面会报错或返回部分结果。退出码 0 表示提取完成但待核对，3 表示部分结果，2 表示失败。详细参数用 --help 查看。

`--ocr-check-dpi` 只处理已经启动 OCR 的 PDF 页。表格顺序、行列号相同，且两个包围框归一化后横纵方向的重合长度分别至少达到较大边长的 60% 时才比较原始读数。首读与复查未对齐的格数分开统计。复查保留第二份原始 TSV、候选矩阵和已对齐的读数。分歧或复查异常会标记 `partial`。表格总数只计首次 OCR 和独立提取的文字层。两种分辨率使用同一引擎，可能重复同一个错误。

在双栏扫描件上，先读复核表的“来源与说明”，再看每个数字的页码、行名、单位和小数位。已对齐的复查读数在逐格表 P 列。两次读数一致时，复查中新出现的提醒也会显示。第二次读到但没法和第一次对应的格子单列在“复查未对齐”。那里用的是第二次识别的行列号，不能按行号粘回第一张表。

中文 OCR 表格中，同一行内紧邻的纯汉字片段之间会省去程序添加的空格。原始识别词、坐标和置信度保存在 `word_records`，识别引擎的整份输出保存在 `raw_tsv`。首行括号残缺、数字成对出现且连接符可疑时，复核表会提示检查。

如果表头的第二行有至少两个单位、每列下方有重复数字，程序可以把单位放回对应表头。少读的单位会提示回查，保留列名，不补单位。双栏正文偶尔把同一行的读数切成两段。只有两段的高度重合、列位置互补且其他行也有相同的数值结构时，程序才合回一行并提示复核。若表题末句靠近表头并被单独分出，首格会提示核对分界。原始片段保存在 `preceding_words`。

在有完整边框和清晰列分隔的表格中，若同列另有至少三个对齐的数字，允许保留一个未读清的短片段并提示复核。片段按原样显示，不猜数字、不从邻列补字。查看 `table_detection.uncertain_readings` 可定位这些单元格，`uncertain_headers` 列出需要核对表头的表格。两次识别都要检查，即便读数相同也可能需要人工看图。

同列有至少四个可比较的数字时，还会检查两种情况。

- 若至少三格且不少于一半的数字置信度达到 90，会提醒核对置信度低于 80 且尚未标记的读数。`--min-ocr-confidence` 仍控制一般的低置信度提示。
- 如果同列单位和小数分隔符一致，只有一格小数位较少，会提示查看原图。原文可能有意使用不同精度，程序不会补零或改值。

这些阈值用于安排复核顺序。置信度是识别引擎的评分，不能当作数字正确的概率。

即使每个词的置信度都很高，OCR 也可能漏掉整列。程序会检查列间和表格两侧较宽的空隙。列间有至少三行、且不低于半数行出现分散印迹时，相邻两列会提示回查。表格外侧还需要至少三行、且不少于四分之三的数据行位置对齐。若左侧可能漏列，请先核对行名和所有列号。右侧有疑点时，请检查末列。程序保留已有的行列和读数，页面标为 `partial`。

在 `table_detection.unassigned_ink` 中可查看虚线框位置和支持行。`before_column` 从 0 开始，表示这片区域右边的列号。外侧区域另有 `edge`，左侧为 `left` 且列号为 0，右侧为 `right` 且列号等于已读列数。装饰图形有时也会触发提示，过窄的间隔或仅少数行有印迹时仍可能漏报。

若读数以小数点开头，且原图在点号左侧还有明显印迹，请检查整数部分是否漏读。两个数字间的“士”、开头的“一”和末尾的等号也需要对照原图，分别核对运算符、正负号和单位。程序不会代填数字或改写符号。

`--ocr-check-region` 需要同时指定 `--ocr-check-dpi`。若首次识别了整页但没有候选表，且页内只有一个明确表题、局部有上下边线、分段表头线和多行数字，第二次会尝试截取该区域并留白。其他情况沿用首次范围。仍只读两次。局部识别可能漏掉旁边的内容。

`--ocr-check-side left` 或 `right` 适用于双栏 PDF。按显示方向沿中线切分，复查所选半页。第一次的识别范围、读数和表格计数保持原样。若设置了 `--ocr auto` 且本页无需 OCR，不会单独启动复查。可同时选用复查分辨率和版面，两项都在这一次复查中生效。与 `--ocr-check-region` 只能选一种。整页渲染仍受像素上限约束。

一页左右各有一张表时，先检查两边的表号和单位。两个不同的表号、贯通的栏间空白和两组独立的测量行都清楚时，程序会尝试分表。只有一条宽空白、重复表号或段落中提到另一张表，都不足以拆表。若表号模糊或页面倾斜，两表仍可能连在一起，需对照原页。

例如首次整页识别有左右两张表，复查只选右半页。两张表分处中线两侧，右表与复查表的位置、行列数一致时，程序可把第二张表和复查结果中的第一张表逐格比较。表序发生变化的配对会在 `check_reading.matrix` 中记录复查表序号，从 0 开始。位置不符的格子仍单列。复查只覆盖一侧，另一侧没有第二次读数是正常的。

复查表的局部坐标和偏移量保存在 `pages[].ocr_check.region`。导出到复核页和 Excel 的位置已换算成整页坐标。若在复查表的上下沿各检测到跨中线的横线，程序将这组读数留在“复查未对齐”，同时提示按整页核对。无框线、倾斜或边线模糊的跨栏表可能检测不到，使用前请先看原页。

轻微歪斜时，程序会在原图上检查至少两条不同高度的平行线。确认表头和数据行的结构后才输出。角度只用于分组，单元格和原始词的坐标始终指向未经旋转的图像。若 `rule_evidence.coordinates` 为 `deskewed_image_pixels_top_left`，仅表格外框、表头分界线和列切分点使用校正后的坐标。`rotation_center_pixels`、`layout_rotation_degrees_ccw` 分别记录旋转中心及逆时针角度。没有清晰表题、表线破损或行列混杂时仍可能漏表。

## 按链接读取全文

对有权访问的直链，可按需读取远程 PDF 或 JATS XML。工具将原文响应读入内存，向标准输出返回提取结果。PDF 支持原生文字和可选 OCR，OCR 可能生成短期临时图像。若要保留证据快照，可保存提取结果或所需的核对片段，其体积取决于所选内容。

~~~sh
literature-parse-remote "https://example.org/article.pdf" --doi "10.0000/example" --pages 1-5 --ocr auto
literature-parse-remote "https://example.org/article.xml" --doi "10.0000/example"
~~~

单次读取上限为 20 MB，PDF 每次最多选 30 页。JSON 保留实际提取范围、来源字节数、SHA-256、取回时间和移除查询参数值的最终地址。PDF 的 DOI 由调用者提供，需核对首页标题和 DOI。JATS 要求文首 DOI 匹配并含有可提取的正文，正文段落及图表题注带定位信息。遇到未解析的 XML 实体时会报错，可改用 PDF。引用扫描页、图或表前应对照原文。退出码 0 表示所选范围已提取并待核对，3 表示部分提取，2 表示失败。

## 合成验证与发布

```sh
python -m unittest discover -v
python scripts/run_engineering_tools_demo.py --out-dir validation/synthetic-tools
python scripts/release_check.py --root . --prepare-stage validation/source-stage
```

演示只生成手写 HTML，核对合并表头、空格和脚注，并生成两个离线计划；过程中阻断 socket 连接。它不读取真实论文，不验证真实服务，也不声称已实测原生 OCR 引擎。PDF 和 OCR 适配器另有合成/故障注入测试；原生引擎可用时才执行相应集成测试。

发行门禁检查新模块、命令入口和 optional extras 是否进入 wheel/sdist。CI 安装解析依赖并在 Linux 安装 Tesseract，使用合成输入验证。默认 CI 不联网检索学术服务。可在源码目录用 `python -m scripts.benchmark_tables --repeat 1 --seed 42 --ocr-layout auto` 进行小规模离线对照，需要 parsing、test 依赖及 Tesseract 英语数据。省去 `--ocr-layout auto` 只评测 PDF 文字层。

用 `python -m scripts.benchmark_tables --repeat 1 --seed 42 --ocr-layout auto --compare-ocr` 比较同一批首次读数在增加对照前后的复核提示。复查分辨率取 300 和首次 DPI 加 100 中较大者。对照 `totals.auto` 和 `totals.auto_checked` 中的 `numeric_wrong_flagged`（标出的错格）和 `numeric_correct_flagged`（标出的对格）。同时看未识别格数 `numeric_missing` 和无表对照页误报数 `false_positive_pages`。这个试验按原始行列和字符串逐格评分，不等同于真实论文准确率。

`numeric_spacing_only` 单列数字与单位之间或 `±` 两侧仅有空格差异的格子。它们仍计入 `numeric_wrong`。对应已提示的数量为 `numeric_spacing_only_flagged`。数字内部的空格、符号、单位大小写或小数位数不同均不能归入这一类。

双栏试验每组有 6 张表和 6 页无表对照，包含正文、图注和目录。第一条命令比较有文字层的 PDF 与整页 OCR。第二条只给程序一张模糊、压缩和倾斜过的图片，无法借用 PDF 文字层。把 `--scan-angle` 改为 `0`，可保留相同的模糊与压缩参数，单独比较倾斜的影响。角度范围是 0 至 2 度，每页方向由种子决定。纯图片试验不能与 `--compare-ocr` 同用。

```bash
python -m scripts.benchmark_tables --corpus two-column --seed 975522 --repeat 1 --ocr-layout auto --compare-ocr
python -m scripts.benchmark_tables --corpus two-column --seed 975522 --repeat 1 --ocr-layout auto --scan-angle 1.4
```

`python -m scripts.benchmark_tables --corpus mixed --seed 15367 --repeat 1 --ocr-layout auto --compare-ocr` 在可搜索的双栏 PDF 中嵌入 8 张图片表格和 4 页无表对照。每页都有文字版表题。试验使用 `--ocr auto` 判定是否要读图，`--ocr-layout` 只控制 OCR 引擎如何分栏。未启动 OCR 的页数记作 `skipped_pages`，漏读仍计入分母。

### 在自己的电脑上验证中文表格

在源码目录运行下面的命令。需要安装 Pillow、Tesseract、简体中文和英文模型，并指定本机已有的简体中文字体。请根据实际情况替换示例字体路径。

```powershell
python -m scripts.benchmark_tables --corpus chinese --cjk-font "$env:WINDIR\Fonts\msyh.ttc" --seed 42 --repeat 1 --ocr-layout auto --ocr-layout column --output chinese-check.json
```

每组先生成标准答案，再把 6 张表和 6 页无表对照交给真实 OCR。对照包括双栏正文、目录、参考文献、图中刻度和编号段落。程序只看图片，默认使用 `chi_sim+eng`。可另用 `--language eng` 和不同的输出文件作同批对照。语言加载失败会报错。中文图片不使用 PDF 复读或倾斜参数。

比较 `totals.auto` 和 `totals.column`。先看无表页的 `false_positive_pages` 和行列数正确的 `dimensions_ok`，再看含汉字的格子有多少逐字正确（`han_correct / han_cells`）、有多少数字格原样读对（`numeric_correct / numeric_cells`）。整表全对另计为 `exact_pages`。两个模式使用同一批页面，不能把分母相加。换字体或版本后结果可能变化。报告保留字体和样本摘要，不附带本机字体或原图。

`dimensions_ok` 只表示行列数一致，`exact_pages` 要求整张表逐格一致。数字按原行列核对，`numeric_correct`、`numeric_wrong`、`numeric_missing` 相加应为 `numeric_cells`。漏掉整张表时，表中的数字仍计入分母。需要逐页对照时，用 `--output` 指定尚不存在的 JSON 路径并比较样本指纹。

首列行名另计。核对 `row_labels_correct`、`row_labels_wrong`、`row_labels_missing` 之和是否等于 `row_labels`。同时看 `row_labels_wrong_flagged` 和 `row_labels_correct_flagged`，分别表示有复核提示的错读和正确读数。表头不计入行名，首列的编号也不计入测量值。

## 参考的一手资料与开源案例

实现独立编写，参考接口和设计，没有复制上游结果或采用其准确率作为本项目指标：

- [Crossref REST API 文档](https://github.com/CrossRef/rest-api-doc)：搜索游标、DOI 元数据和参考文献字段。
- [rOpenSci EuropePMC](https://github.com/ropensci/europepmc)：检索、参考文献及被引文章访问；同时核对其 API 文档。
- [pdfplumber](https://github.com/jsvine/pdfplumber)：基于几何位置提取文字、表格和单元格，适用于文字 PDF。
- [Tesseract](https://github.com/tesseract-ocr/tesseract)：原生 OCR、语言数据及 TSV 词坐标/置信度。
- [pypdfium2 Python API](https://pypdfium2.readthedocs.io/en/stable/python_api.html)：页面渲染和像素/PDF 坐标转换。

跨课题的离线初筛参照见[公开标签实测](SCREENING_VALIDATION.md)。要估计新课题的查准率和召回率，仍需独立抽样标注。
