# 综述证据校验与写作

## 写作与复核

- 综合多项研究前，对照终点、获得方式、尺度或时间窗，以及比较对象。若这些差异影响结论，在相应句子中交代。观察测量、模型估计及代理指标各自支持不同范围的结论。只有终点和比较基线可比时，才直接归纳结果。
- 若研究先比较各组、随后基于合并样本报告结果，注明每项结果适用的分析组。原研究报告未检出显著差异时，保留原有表述。组间等效或某个单独组的结果需有相应的直接证据。
- 定量结论应留存原始值、单位、条件、比较基线及原文位置。引用 OCR、图像表格或图中读数前，对照原文核对。公开综述可用于发现论证或主题覆盖缺口，具体研究结果以原始证据为据。

## 本地校验工具

合成示例中，草稿用 `[E01]` 标记对应证据，证据文件为 UTF-8 JSON。所有命令只读取输入，将 JSON 报告写到标准输出。

一句话对应多张卡时，请逐个列出编号，如 `[E01, E02]` 或 `[E01、E02]`。也可用中文逗号或中英文分号分隔。每张被引用的卡都会核验，同一编号在一份稿件中只计一次。不要用 `[E01-E03]` 代替明确列出的三张卡。清单残缺时，按提示检查起始行。

若旧校验报告只统计了单独出现的编号，重查后可能发现数量不符。请保留原记录，核对新增识别的证据及其在稿件中的用途，再为新版本生成报告。

~~~json
{
  "evidence": [{
    "id": "E01",
    "doi": "10.0000/synthetic",
    "url": "https://example.org/article",
    "locator": "Results, paragraph 2",
    "level": "primary_full_text",
    "check": "matched",
    "note": "The source reports a measured temperature difference.",
    "kind": "quantitative",
    "metric": "temperature difference",
    "value": 0,
    "unit": "K",
    "conditions": "Synthetic treatment, one hour after setup",
    "baseline": "untreated control"
  }]
}
~~~

~~~sh
literature-evidence-audit gate --evidence evidence.json --draft draft.md
literature-evidence-audit verify-round --round-dir audit-package
~~~

`gate` 检查草稿所引用的证据记录、位置、来源及定量字段。对 `method` 标记为 `ocr`、`image_table` 或 `figure_readout` 的记录，`visual_check` 须为 `true` 或记录已完成核对的说明。`structural_pass` 只表示字段与引用关系通过结构检查。证据内容及定量读数仍需核对原文。

证据 JSON 的同一对象中不能重复写同一个字段。核对 `kind` 的 `quantitative` 标记和上述三种提取方式时，会忽略大小写及首尾空白。例如写作 `OCR` 时仍须记录人工核对。工具无法判断自由文本说明是否属实。

`verify-round` 用于有审核留档的工作。目录内需有 `run.json`、`evidence.json`、`baseline.md`、`revised.md`、两份 `gate` 输出（`baseline-gate.json`、`revised-gate.json`）和独立审核 Markdown。`run.json` 记录 `stage: "validated"`、`independent_review` 相对路径和以 `evidence`、`baseline`、`revised` 为键的 `sha256` 映射。独立审核首个正文行应以 `PASS` 开头。

有正式修订时，保留根目录的原始版本及首行标为 `REWORK` 的审核，在修订子目录保存同样的证据、两份稿件及两份校验报告。`run.json` 的 `correction` 记录 `status: "passed"` 和修订后的 `sha256`，`independent_review` 指向子目录的新审核。校验器重算两版稿件的校验报告和哈希，检查审核结论及相对路径，并检查包内是否有 PDF 文件。两个命令成功退出码为 0，失败为 2。

### 按原件回查每次引用

~~~sh
literature-evidence-audit review-map --evidence evidence.json --draft draft.md
~~~

`review-map` 在同一次读取中完成 `gate` 检查，并列出人工复核的位置。需要留存校验报告时，只将结果中的 `gate` 对象作为该稿的报告。整份清单不能直接用作校验报告。

- `sources` 按草稿中首次引用的顺序排列。只有 DOI 字段完全相同、登记的原件 `source_sha256` 也相同，才把卡片放在同一组。摘要须为 64 位十六进制，字母不区分大小写。每张卡保留自己的网址和完整 `locator`。先确认手中原件的版本，再逐卡核对条件、读数和上下文。
- `draft_lines` 的键是从 1 起算的草稿行号，值是本行对该卡的引用次数。例如 `{"2": 2, "7": 1}` 表示第 2 行有两处、第 7 行有一处。即使几张卡指向同一段，也要分别核对各自支持的结论。
- 缺少原件摘要或格式无效的卡片逐张列在 `unbound`。请先另行核实版本。清单不会打开原件、访问网址或猜测 XML 段落编号。图表及脚注按 `locator` 回到原件核对。

同一张卡在一行中出现多次时，可加 `--columns` 逐处定位。

~~~sh
literature-evidence-audit review-map --evidence evidence.json --draft draft.md --columns
~~~

该选项输出紧凑 JSON，把 `draft_lines` 换成 `draft_columns`。例如 `{"2":[6,25]}` 表示在原始草稿第 2 行，第 6 和第 25 个字符是该编号的 `E`。缺卡或字段有误时也按这个格式列出待修正的位置。要看次数，取数组长度即可。只需计数时沿用默认命令，密集引用会产生较长的列号列表。

行列从 1 起算，忽略文件开头的 UTF-8 BOM。CR、LF 和 CRLF 各算一次换行。列按 Unicode 码点计算，制表符只占一列，组合字符可占多列。编辑器的显示列、自动换行和 UTF-16 列号可能不同。工具沿用原始文本里的编号匹配规则，代码示例和转义文字中的 `[E01]` 也可能被计入。请在同一版草稿核对每处编号所支持的具体表述。

结构通过时，清单状态为 `pending_review`，仍需人工复核。若有缺卡或字段问题，命令返回 2，给出校验结果和各编号的引用行，不生成来源分组。文件无法解析或引用清单残缺时，请先按错误提示修正输入。

### 核对审核意见的版本

如需确认审核意见有没有变动，请在留档时把审核文件相对包根目录的路径及其原始字节的 SHA-256 写入 `run.json` 的 `additional` 对象。修订前后的审核意见各用自己的路径，例如 `independent-review.md` 和 `correction/independent-review.md`。旧包中的 `source_review` 仅指最终审核意见。同一文件只能登记一次。重复字段、等价路径重复登记、摘要格式错误或不匹配都会导致核验失败。即使正文看起来相同，换行或 BOM 变化也会影响摘要。

成功报告的 `review_checks` 按路径列出审核范围。标为 `sha256_and_verdict` 时，文件摘要与开头的结论均已核对。标为 `verdict_only` 时，原包未登记该审核文件的摘要，只核对了开头的结论。请保留旧记录并另外确认审核意见的版本。校验器不会根据 `additional` 遍历读取其余附件。`verified` 无法证明留档清单的来源或结论的科学正确性。

### 核对手中的读者稿

如果最终给读者的稿件另存为 `review.md`，请在留档时将它的原始字节 SHA-256 记在 `run.json` 的 `additional["review.md"]`。核对时可以指定另一目录中已改名的副本。

~~~sh
literature-evidence-audit verify-round --round-dir audit-package --reader-copy copies/final.md
~~~

默认不读取读者稿，成功报告中 `reader_copy` 为 `not_checked`。指定副本时，校验器先核验原包及修订记录，再读取指定文件一次。`sha256_matched` 仅表示文件字节与登记的读者稿一致。请另行复核读者稿中的表述及引文。缺少登记、摘要不符、根目录的 `review.md` 已用作审核意见或原包核验失败时，命令返回 2。不会用 `revised.md` 代替读者稿。
