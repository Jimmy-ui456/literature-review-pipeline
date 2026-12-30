# 微生物代谢工程文献检索与证据整理管线（v3）

> 本指南保留历史命令及其含义；当前唯一源码、安装、测试和发布入口是本仓库根目录，见 [README](../README.md) 和 [发布流程](RELEASING.md)。旧工作区的 `literature_pipeline.py` 只是转发器；在独立克隆中请使用 `python -m litsearch`。下文研究资料路径属于历史工作区，不随源码发行。

这是“找文献、核身份、筛相关性、整理可追溯证据”的工具，不是能自动保证结论正确的综述生成器。

最重要的变化：**找到文章 ≠ 确认是这篇文章 ≠ 与课题有关 ≠ 能支撑你的结论。** 这四件事现在分开记录。候选表不能直接当成综述参考文献表。

旧工作区入口 `literature_pipeline.py` 仅作转发，独立克隆使用 `python -m litsearch`；不需要 API key 的 Europe PMC 是默认检索源。OpenAlex 和 PubMed 可选。发行包名称暂留旧名称，避免破坏既有安装；功能不再局限于泛酸。

## 换课题怎么用

临时检索一个新课题时，重复使用 `--keyword` 传入各个拼写。主入口和补检索均支持。关键词模式按题名或摘要是否包含这些短语筛选，不使用生产研究分级，不接受 `--core-only`。需要保留既有课题并增加检索词时，在补检索中使用 `--topic` 和 `--alias`。操作示例见[快速入门](REVIEW_QUICKSTART.md)。

内置配置都在 `litsearch/profiles/`：

| 配置名 | 用途 |
|---|---|
| pantothenate | 泛酸、泛醇的微生物生产；中间体和酶学作为辅助 |
| lysine | 赖氨酸生产 |
| glutathione | 谷胱甘肽生产 |

复制一份配置到你自己的 JSON 文件，修改研究问题、目标物别名、通路、宿主、工程词和排除提示，然后用 `--topic 新配置.json`。配置严格校验，有指纹；旧课题的人工结论不能自动沿用到新课题。术语仅填词或短语，不要在其中写 AND/OR 检索表达式。

检索阶段采用较宽的目标物/通路词组合，不要求摘要里一定写出宿主。否则，一篇在正文才写明菌种的文章会被提前漏掉。规则按目标物、宿主/过程和工程信号排序，但最后仍要人工判断“生产对象究竟是不是我们的目标物”。排除词是提醒，不是一票否决。

## 安装与运行

需要 Python 3.10+；主要依赖为 openpyxl 和 pypdf。

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .

# 在线检索：默认不下载PDF，默认核实候选文献身份
.\.venv\Scripts\python.exe -m litsearch --topic lysine --source europepmc --search-max 500

# 用历史记录重新审查；此命令明确授权重新联网核验DOI/PMID
.\.venv\Scripts\python.exe -m litsearch --topic pantothenate --from-json outputs_core_final/pre_download_records.json --verify-online --pdf-dir zotero_pdf_staging

# 离线重跑：不发起检索/身份网络请求，只使用未过期核验缓存
.\.venv\Scripts\python.exe -m litsearch --topic pantothenate --from-json outputs_core_final/pre_download_records.json --skip-pdf-extraction

# 显式下载PDF：需自己的联系邮箱；只对身份核验通过的记录尝试下载
.\.venv\Scripts\python.exe -m litsearch --topic glutathione --download-pdfs --email your-real-email@example.org --max-pdfs 10
```

如果没有 `py`，用本机 Python 可执行文件的完整路径代替。上面的邮箱是示例，运行时换成自己的真实联系邮箱。

输出默认放在 `outputs_v3/<课题>/<UTC运行时间>/`。指定 `--out-dir` 时必须使用空目录；不会覆盖历史结果。JSON 导入的旧“已核验”“产量”“Results”“已批准”字段一律不作为证据复用，旧 `--reuse-derived-fields` 参数仅兼容解析、不再授信。

联网身份核验默认 3 并发、最多 4 并发，共享请求节流。可用 `--verification-workers 1` 串行运行。缓存默认 7 天有效。正式交稿前建议重新核对撤稿、更正及元数据。导入旧结果时同时加 `--verify-online --refresh-verification`，将结果写入一个新目录。这样会把标识符发给公开数据库。

书目信息匹配后，如果更新通知响应不完整、数量对不上或服务暂时不可用，可能看到 `verified_updates_unknown`。此时请打开 `identity_audit.csv` 查失败原因，稍后再查。若多个来源给出了相互矛盾的标识符，或 Europe PMC 返回了不一致的摘要，先核对论文版本和原始记录。两类情况都不能靠手填“已批准”进入 `review_ready.json`。

再次允许联网核验时，程序会补查缺失、过期、损坏的快照，以及上轮未返回任何记录的异常响应。例如更新总数无法解析且列表为空。正常的零条结果、实际返回的条目和有效通知继续按缓存期限复用。对异常空结果，每次运行每个地址最多触发一次缓存补查，底层网络重试仍遵循 `--network-retries`。补查前后的内容不同时，旧快照保存在核验缓存的 `incomplete/` 子目录，可通过 `url`、`fetched_at_utc` 和 `sha256` 对照旧核验明细。缓存含查询标识符，按本地研究资料保管。

`run_manifest.json` 中的 `metadata_cache.incomplete_rechecks` 只统计异常空结果触发的补查次数。缺失快照和主动全量刷新不计入这一项，补查次数也不能当作通过核验的篇数。

## 看哪些文件

| 文件 | 大白话用途 |
|---|---|
| topic_snapshot.json / run_manifest.json | 这次究竟搜什么、用什么参数、何时运行、是否截断或失败 |
| raw_records.json | 收到的候选原始元数据；数据源中途失败也尽量保留已收到的批次 |
| raw_records.batch-*.json | 运行期间按批保存，汇总成功后清理。如进程被强制终止，保留现场，核查批次完整性 |
| discovery_provenance.json | 通过 `--from-discovery` 导入时保留原计划、来源、冲突和未解决的记录 |
| review_queue.csv | 按优先级提示下一步，包含未保留的记录。“核验待查项”标出来源和失败环节。核查 DOI 和通知 DOI 分列，供查阅原通知 |
| all_screened_records.json | 包含被排除者的完整筛选结果，便于查漏和重新审阅 |
| same_title_groups.json | 只在存在超大同名组时生成。用 `duplicate_keys` 中的 `title-group:…` 查同名记录，`key_counts` 保留每个键的出现次数 |
| literature_candidates.csv / .xlsx | 候选阅读清单，不是“已证实的综述结论” |
| screening_decisions.csv | 规则筛选理由；“是否纳入”仅指是否进入候选阅读清单 |
| identity_audit.csv | 每篇 DOI/PMID 的核验结果、来源、时间和冲突理由 |
| evidence_cards.json | 原文句子、来源种类、文本指纹、位置、PDF指纹及数值线索 |
| review_decisions.template.json 或 review_decisions.part-*.template.json | 需要人填写的相关性和结论审核表，文件清单和各卷条数见 run_manifest.json 的 review_templates |
| review_ready.json / review_materials.md | 通过身份、人工相关性判断和证据门禁的写作材料 |
| review_claim_checks.csv | 按结论和证据卡逐条核对，含因数值或归属问题暂缓导出的记录 |
| review_claims.csv | 已通过的结论，每条一行。用 claim_id 关联证据核对表 |
| review_references.xml / .ris / .bib | 同一批人工审核通过的书目，分别适用于 EndNote、通用 RIS 软件和 JabRef。未审阅时均无条目 |
| library_import_issues.csv | 用 `--from-library` 时跳过的书目序号和原因，仅在有问题时生成 |
| library_sources.csv | 同轮多次使用 `--from-library` 时，各文件独有、与其他文件重叠和筛选保留的篇数 |
| library_records.csv | 多份书目中，每条成功导入的题录对应的文件、序号、合并组和筛选结果 |
| library_field_changes.csv | 多份书目中，同一合并组有不同写法的字段及原值，仅在有差异时生成 |
| events.jsonl | 失败、截断、无法核验等事件，不悄悄隐藏 |

同名只能提示查重。同名组的记录数乘以不同键数超过 250,000 时，命令行会把该组索引单独保存，避免给每一篇重复复制完整列表。可按 `run_manifest.json` 中的 `shared_titles` 核对文件和摘要。还原某行的同名键时，去掉只出现一次的自身键，保留出现多次的自身键，最后并入该行原有的其他键。Python 直接调用 `merge_records` 时默认仍返回展开列表。

自动表不再填“强化某酶导致增产”之类猜测。数值同句出现也只算线索：例如“葡萄糖80 g/L、泛酸2 g/L”不能直接认成“泛酸80 g/L”。浓度/效价（titer）、底物得率（yield）、单位时间产率（productivity）不可混排为同一个“产量”。

可用 `--from-library` 读取本地书目导出文件。导入时只建立候选，之后沿用同一套核验与审核流程。导回文献管理软件后，可用 `literature-library-check` 比较两个文件，详见[文献管理软件导入与核对](REFERENCE_MANAGERS.md)。

## 文献真实性怎样核验

1. DOI/PMID 必须符合标识符格式。可粘贴完整 DOI 编号或 `https://doi.org/` 链接。程序只解码链接路径一次，保留裸编号中原有的百分号、井号、问号等字符。不要先手动解码再粘贴。大小写比较只合并 ASCII 字母 A–Z。详见 [DOI 手册](https://www.doi.org/doi-handbook/DOIHandbook_2025.pdf#page=38) 和 [Crossref 特殊字符说明](https://www.crossref.org/documentation/member-setup/constructing-your-dois/suffixes-containing-special-characters)。
2. 向 Crossref 精确 DOI 接口、Europe PMC DOI/PMID 查询核对标题、年份和作者；不靠相似标题拼凑 DOI。B5/B 5等排版差异会规范化；在线/纸版年份差异须由返回的公开发表日期解释，不做任意“±1年容差”。保留来源快照、时间和内容哈希。
3. 检查 Crossref 反向更新通知，以及 Europe PMC 返回的撤稿/更正信号。发现更新通知暂不放行，先读通知。
4. PDF 文件名、下载成功和 PDF 文件头都不是身份依据。还须在首页匹配完整题名和 DOI/PMID，并排除补充文件/参考文献误匹配。

PDF 库会按当前名称、带内容后缀的名称和旧名称查找。不同目录的同名文件会依次核对。导入路径或链接指向库外时不会用于提取。一份文件之前与另一条记录不符，仍可用本条记录的题名和标识重新检查。`--max-pdfs` 只限制新增下载量，达到限额后仍核对已有文件。

通知、目录、评论和补充材料等首页标记，以及文件标题或覆盖文字的整页透明图层，都可能触发人工复查。此检查不解读水印内容，可能漏掉局部水印、纯图片、向量字或其他版式。只有文本时无法检查文件图层。若首页身份不符，程序会停止提取该候选的后续页。首页通过后仍核对所选页范围的页码标记。

同一轮下载和正文提取可复用相同文件内容、相同页数上限下的已解析文字。缓存最多 400 万个字符、256 项，仅在本次进程使用。每条记录都要单独匹配身份。更换 PDF 内容后会重新解析。文件在下载验收和解析之间可能变化，正式引用前仍请核对当前文件和证据卡的 SHA-256。

| 状态 | 意义 |
|---|---|
| verified | 请求的标识符和核验元数据相符，已执行所支持的更新检查 |
| metadata_conflict | 标题/年份/作者/标识符有冲突；可能是错误记录，也可能是版本或排版差异，须查证 |
| retracted / publication_update | 发现撤稿或更新信号；不能直接作为正常证据使用 |
| verified_updates_unknown | 身份匹配，但有更新检查或书目来源未能完整核对，写作门禁暂不放行 |
| unverified / not_indexed / invalid_identifier | 未核实、所查索引未收录或格式无效；不等于“证明是伪造论文” |

遇到[带尖括号的旧式 DOI](https://community.crossref.org/t/question-about-characters-in-doi-suffixes/3867)，请保留尖括号内外的完整编号。生成的链接会把尖括号编码为 `%3C` 和 `%3E`。只看尖括号前的部分可能把两条记录当成一条。

只有 PMID 时，如果 Europe PMC 的匹配记录给出 DOI，程序还会用这个 DOI 查 Crossref，并保留原 PMID 审核键。反向查询须核对通知数、列表长度、目标和类型。通知检查不完整时，即使书目信息匹配也不能进入写作材料。有明确撤稿或更正信号时优先处理风险。

在 `review_queue.csv` 的“版本提示”里查关联记录。Crossref 同一篇通知可能涉及多篇文章，反向查询只保留针对本篇的类型。原始配对保存在 `identity_checks[].notice_pairs`，同一来源内重复的配对只列一次。“更新通知DOI”和“更新类型”两列各自去重，不能按顺序配对。

如果 Crossref 更新列表异常，只有明确指向当前文章、类型可辨的通知编号才会作为待核实线索保留。它们出现在“版本提示”和 `identity_checks[].unconfirmed_notice_pairs` 中，不计入已核查的通知。PubMed 或 Europe PMC 首次检索时的更新信息若没有读全，即使稍后查到的书目信息一致、更新列表为空，记录也仍需补查。请先回查原始记录，再重新检索和核验。

Europe PMC 的关联类型和可确认的关联 PMID 保存在 `identity_checks[].publication_links`。根据 [NLM 的关联说明](https://www.nlm.nih.gov/bsd/policy/errata.html)，`Retraction in` 出现在被撤稿原文上，`Retraction of` 出现在通知上。通知本身、更新版和再版均需核对，程序标为 `publication_update`。若记录本身另有明确撤稿标记，则优先处理撤稿。普通评论或预印本链接本身不会触发撤稿。无法辨认的关联类型会使该项核验不完整。

独立关键词模式保留含 `error correction` 等技术用语的相关记录，标记 `document_type_check` 供人工区分技术校正和出版通知，暂时禁止用于写作。明确的更正通知和附件不作为独立研究。带 `RETRACTED` 等撤回标记的相关原文即使未进入候选，也会在有标识符且符合筛选预算的情况下单独核对通知，详见 `run_manifest.json` 中的 `notice_audits`。仅凭题名提示不会把数据库状态写成已证实撤稿。

`verified` 只说明记录相符，不说明实验一定可靠，不保证撤稿索引没有延迟，也不自动证明全文内容、相关性或因果关系。Crossref 不覆盖所有 DOI 注册机构；没有 DOI/PMID 的旧论文仍须补充可靠书目身份。缓存哈希防止意外损坏，不是防恶意本地篡改的数字签名；核验缓存目录必须可信。

## 如何把候选变成综述材料

将模板另存为 `review_decisions.json`，不要覆盖输出模板。对读过的文章填写 reviewer、reason、decision（include/exclude）、role（primary/background/method）和 claims。每个 claim 必须引用本次证据卡的 ID。

大模板按每份最多 25,000 项、8 MiB 分卷，为人工填写留出空间。每个分卷都保留完整的版本号和课题标识。读取时每份最多 10 MiB，合计最多 200 MiB。可重复指定 `--review-decisions a.json --review-decisions b.json`。所有分卷必须属于同一课题，不能有跨卷重复的记录键与指纹组合。只传其中几卷不会隐式加载其他决定。多卷输入会记录各卷和合并后内容的校验值，所有证据和身份检查仍适用。

例如一条人工填写的定性 claim 结构：

```json
{
  "kind": "qualitative",
  "text": "这里填写人工读原文后确认、且不超出证据的结论",
  "evidence_ids": ["从 evidence_cards.json 复制实际证据ID"]
}
```

这段是格式说明，不是可直接提交的真实审阅结果。定量 claim 要用 `kind: quantitative`，并在 context 中填写：product、host、strain、intervention、comparator、cultivation、medium、metric、value、unit、time、scale、limitations。缺失明确写 not_reported；不要猜。metric 只能是 titer/yield/productivity/conversion/other。代码不做跨条件的自动数值比较。

重跑时使用同一原始记录文件、同一课题和 PDF 库，传入 `--review-decisions review_decisions.json`。输出目录仍需换新。记录、课题或证据发生变化时旧审核会失效。人工可提出纳入规则漏筛的文章，程序会对其补做核验；没有证据卡时先输出新卡，再填结论重跑。综述文章只能以背景等用途使用，不能直接冒充原始增产实验。

从证据提取版本 `1.2.0` 起，证据卡编号还包含引用书目的校验值和原文页码列表。每个能唯一识别的条目在模板中都有 `reference_sha256`。同一篇文章补全了卷期、作者、文章编号等实际导出字段，也需要从新模板重新核对。仅查询时间变化不影响编号。摘要证据不依赖正文 PDF 和补充材料。

旧版模板缺少校验值时，`include` 无法直接沿用。书目校验值不符、证据卡变动或引用的页码对不上时，已通过身份和文献类型检查的条目会标为 `blocked_evidence`，人工原始理由单独保留。请按本次模板和证据卡重填，勿直接替换校验值。材料不变时也要留意提取版本是否升级。

提取版本 `1.2.1` 还保留了带空格的科学计数法、误差项和百分比写法，例如 `2.4e -3%`、`1.2 mg/L ± 0.2 mg/L` 和 `0.5 wt%`。定量检查也会识别部分统计量。遇到无法可靠分开的数字或单位，先回看原句和表头，再按原单位准确地写清含义。程序不会自动做单位换算，也不会凭相邻数字补出缺失的数值。

人工同意也不能绕过身份冲突、失效证据或撤稿门禁。程序能够检验证据引用存在，不能替人证明一句结论在逻辑上必然由原文推出；专业阅读仍是必要环节。

### 核对数值和归属

在 `review_overview.html` 里打开“逐条核对结论与证据”。同一条结论可引用多张卡，`review_claim_checks.csv` 为每张卡保留一行。用 `claim_id` 查找同一条结论，用 `evidence_id` 回查原句。结论顺序改变不影响编号，修改内容、条件、归属或证据集合会生成新编号。编号和核对结果由程序重算，手填无效。

把主读数分成 `context.value` 与 `context.unit`。例如 `82.1` 和 `%`，有误差时填写 `82.1 ± 0.2` 和 `%`。完整统计量和比例可填 `p < 0.01` 或 `20:1`。明确标注的无量纲指标，如 `F1 = 0.91 ± 0.02`，数值填 `0.91 ± 0.02`。这三种情况单位填 `not_applicable`。程序保留正负号、范围、比较符、单位大小写和原文位置。`matches_json` 的字符范围从原句第 0 个字符算起，不含结束位置。不得从另一张卡拼出研究对象或条件，也不自动换算。遇到不支持的写法，保留待复核状态，回查原文。

对照以下合成示例。原句为 `Model A accuracy was 82.1% and model B accuracy was 92.1%.`，拟写 `Model A accuracy was 82.1%.`。即便读数正确，同一句的两个百分数也需要区分。可在定量结论中加入与 `context` 同级的 `attribution`，明确指出所引卡片中只出现一次的连续片段。下例的编号须换成该结论 `evidence_ids` 中的实际编号。

```json
{
  "attribution": {
    "evidence_id": "替换为证据卡编号",
    "subject": "Model A",
    "excerpt": "Model A accuracy was 82.1%"
  }
}
```

对象名须在结论与片段中都能找到。片段必须保留读数和必要条件，不能截断符号、数字、单位或直接修饰读数的限定词。例如，“提高了 12%”表示变化量，“提高至 12%”表示终值。写作时还要区分上升与下降、上限与下限。即使读数相同，也不能把“最多 82%”改成“82%”。

核对时会保留紧邻读数的否定词。“不大于 82%”可与 “at most 82%” 对应，改成“大于 82%”会暂缓该篇。原文若把“A、B 组”合写在同一个读数前，不能凭这个数字推定它只属于 A 组。请回到原文确认是否有单独列明的结果。

程序只核对读数附近能明确识别的表达，不能覆盖所有措辞。若只写了“分别为”而对象与数据无法用原文片段区分，保留待核对，勿改写证据。可在 `context` 补充 `subject`、`group`、`model`、`dataset`、`split`、`condition`、`metric_name` 等原文字段。这些字段按字面比对，译名、对照是否适当、因果方向和数据可比性仍需逐项阅读。

结论、结构化主读数或原句不对应时，`review_queue.csv` 会提示“核对数值归属”。同篇只要一项存在此类冲突，状态即为 `blocked_quantity`，该篇暂不进入写作材料和正式书目。其他篇仍可通过。修改人工决定副本后在新目录重跑。身份、材料、格式检查仍优先执行，尚未通过这些检查的记录不进入这个数值核对表。

## 边界与未完成能力

- 规则词表不是训练过的相关性模型，目前没有经专家标注的跨课题金标准；不能给出可信的召回率/准确率保证。
- Europe PMC 支持游标翻页；超过 `--search-max` 会明确标截断。OpenAlex 当前保留单页预算（最多200/查询），PubMed最多10000；都不是自动穷尽检索。
- 只提供已实现索引的核验；尚未增加 DataCite 专用适配和无标识符论文的人工书目核验流程。引用追踪通过独立 `literature-discover` 工具执行，结果仍是待核验候选。
- 主入口 PDF Results 仍是标题启发式，缺少可匹配首页的 PDF 会被保守拦住。新增独立解析工具可提取 PDF/HTML 表格与 OCR 文字；补充材料对齐、跨段条件归属和科学语义判断仍需复核，见 [工程工具说明](ENGINEERING_TOOLS.md)。
- 公开可访问的 PDF 链接不自动代表开放许可；默认不下载、不扫描落地页。不会绕过付费墙。
- 网络客户端连接经过检查的公网 IP，并对跳转重新检查；默认禁用系统代理，以免代理重新解析绕过检查。需要企业代理的环境目前未支持。
- 历史报告生成器、旧 Word/Excel 成品、Zotero 附件脚本没有变成通用综述入口；它们保留供历史任务使用，不能据此宣称旧报告已完成真实性审核。

## 验证与参考

```powershell
.\.venv\Scripts\python.exe -m unittest discover -v
.\.venv\Scripts\python.exe -m compileall -q litsearch tests
# 可选实连小样本，不是准确率基准
.\.venv\Scripts\python.exe -m tests.live_probe --output outputs_v3/my_live_probe
```

历史发现、开源参考和 v2 说明保留在原研究工作区，不随本源码仓库发行；当前能力与限制以 [README](../README.md) 为准。

## 工程主题与Word报告预检

新增独立 `engineering-review` / `python -m litsearch.engineering` 入口，支持湿法刻蚀分面计划、Crossref候选检索及引用/条件预检。它使用独立工程配置，不改变旧微生物筛选和审批规则。运行流程、输入格式和边界见 [工程检索与预检说明](ENGINEERING_REVIEW.md)。

## 独立工程工具

新增 `literature-service-probe`（显式联网服务验证）、`literature-discover`（同义词检索及引用追踪）和 `literature-parse`（复杂表格与 OCR）。网络工具默认只生成计划，解析工具读取显式指定的本地文件；安装依赖、参数、状态和合成演示见 [工程工具说明](ENGINEERING_TOOLS.md)。这些工具的维护入口是本仓库，不再维护工作区副本。
