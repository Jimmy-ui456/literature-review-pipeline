# 从综述大纲到逐句核对稿

每节先列要回答的问题，再查已有材料。编排只读取本地快照，不改动原始检索、人工审核、文献库或 Word 原稿。它能核对关联、篇数和部分数值问题。论点能否支持这句话、相反证据是否充分，仍由审阅者判断。

## 第一次使用

打开文献库助手的“综述编排”。还没检索时填写题目，已有结果时添加一个或多个**主管线结果目录**。选输出位置后生成。打开新目录下的 `index.html`，点“编辑大纲与关联”，将四个通用问题改为本次研究的问题，按节填写检索词。报告可直接离线打开，无需服务器。

1. 先查看“已有阅读线索”。按来源组和总表序号回到原始筛选记录，核对更新、标识符、摘要或正文。候选序号与总表序号不同。命中同一行的多个问题合并列出。一条线索不能满足篇数要求。
2. 打开原目录的审核模板，依照[人工复核指南](REVIEW_QUICKSTART.md)完成真实审核，使用新生成的主管线结果。若还没有通过的论点，仍可保存大纲与补检索计划。
3. 编辑问题，查看建议并勾选符合用途的已审论点。每个问题独立选择。检查正文、证据原句和上下文后，下载 `outline.next.json`。浏览器中的编辑不会直接修改本次报告。
4. 在助手中重新提供要纳入的全部来源，指定刚下载的大纲和上一版目录，生成下一版。核对稿只列出已满足条件且通过逐句检查的问题。缺口继续保留，未有任何可列入内容时不会生成空论文。

## 命令行示例

可以只用题目和词开始。以下命令在项目已安装的 Python 环境执行，每次使用新的输出目录。

```text
python -m litsearch.synthesis --title "图神经网络的跨域评估" --keyword "graph neural network" --out-dir runs/outline-01
```

继续规划时，打开报告，修改问题并下载 `outline.next.json`。没有检索结果也可以继续。只改措辞时请保留问题编号，换编号会记作移除旧问题和新增问题。

```text
python -m litsearch.synthesis --previous runs/outline-01 --outline outline.next.json --out-dir runs/outline-02
```

已有筛选或人工审核结果时，使用 `--run`。下例中的 `runs/screen` 是已有目录。使用上一版并不会自动查找或信任原始资料，后续各轮都要传入仍需使用的来源。多组目录重复写 `--run`。

```text
python -m litsearch.synthesis --run runs/screen --out-dir runs/review-01
python -m litsearch.synthesis --run runs/screen --previous runs/review-01 --outline outline.next.json --out-dir runs/review-02
```

源目录须有完成状态、课题快照、全量和候选记录、人工审核结果与相应校验值。`review_ready.json` 单文件、发现阶段的 `discovery.json` 或普通 RIS 不能直接用于写作。对旧结果缺少必要校验值或证据版本不兼容的情况，请回到主管线核对。摘要卡不等于查阅过全文。

## 大纲字段

以下是可从零运行的 `outline.json`。每个问题有稳定编号。更换检索词、题目、条件或论点后重新生成才能看到新结果。

```json
{
  "schema_version": 1,
  "title": "图神经网络的跨域评估",
  "sources": ["crossref", "dblp"],
  "points": [
    {
      "id": "shift",
      "section": "跨域性能",
      "question": "测试域改变后，模型相对同一基线的性能怎样变化？",
      "terms": ["graph domain adaptation", "out-of-distribution graph learning"],
      "role": "primary",
      "pdf": true,
      "quantitative": true,
      "min_papers": 2,
      "dois": [],
      "claims": []
    }
  ]
}
```

- `id` 以英文字母开头，后面可含字母、数字、下划线和连字符，最长 40 字符。大纲可有 1 至 500 个问题。章节按排列顺序输出。
- `terms` 是短语列表，单个短语不使用布尔表达式。`sources` 默认只选 Crossref。按课题选择 `crossref`、`dblp`、`openalex`、`openaire`、`doaj` 或 `europepmc`，注意各来源的覆盖和配置要求。
- `role` 选 `any`、`primary`、`background` 或 `method`。`pdf` 和 `quantitative` 分别要求有正文证据和已审定量论点。`min_papers` 按不同文献编号计数，同篇多条论点仅计一篇。文献数不能用作独立实验数。
- `dois` 指定必须关联的文献。需要补查这些 DOI 时填写相关检索词。`claims` 只能从 `claims.csv` 或编辑器选择已审论点编号。题名或词语命中只作提示，系统不会自动勾选。

## 缺口和补检索

先核对 `reading_leads.csv`、`claims.csv` 和 `evidence_map.csv`，区分还没看原文、已有结论未关联、证据不符和真正缺文献。`search/001/plan.json` 等文件按缺口合并相同检索词，`synthesis_manifest.json` 保留词和 DOI 对应的问题。计划不会自行联网。

如果报告里出现“跨批核对索引”，可先打开 `reading_checks.csv`。同一课题的多个批次中，待核书目的整条原记录、涉及问题和核对操作都相同时，索引将它们的位置并排列出。看到 `L1 L8` 可回到完整线索表的第 1、8 条数据，表头不计。也可按“来源位置”回查每批的总表和候选表。书目信息冲突、风险提示、已审核或同一批里的重复记录均保留独立位置。索引只供查找，每批仍需分别核验，证据数和缺口按原规则计算。

多个问题共用同一个指定 DOI 时，计划只安排一次查找。若某个问题的词在其他批次，或该问题没有填词，报告会在 DOI 下标出问题编号。可从清单的 `search[].doi_review` 回查，再到筛选总表确认文献是否保留及适用范围。

需要实际检索时，先检查词、来源、种子和请求预算。下列第一条命令会联网，指定 DOI 的查找还会使用 Europe PMC 和 Crossref。第二条命令将完整发现目录作为候选导入。若要求更换来源或预算，请重做计划。已存计划不能与改变检索范围的参数混用。

```text
python -m litsearch.discovery --from-plan runs/review-01/search/001/plan.json --online --out-dir runs/search-01
python -m litsearch --from-discovery runs/search-01 --out-dir runs/screen-02
```

检查检索状态、预算截断与失败来源。离线计划、部分完成、查无记录分别说明。新候选仍须按课题核验与人工审核。

## 工作稿、复核和版本

复制 `draft.txt` 到原目录外再编辑，保留全部 `## [编号]` 标题和顺序。每句单独一行，用空格隔开正文与行末的 `[@论点编号]`，综合多篇时写 `[@编号一, @编号二]`，实际编号为 24 位小写十六进制。以生成的行尾标记为准，不在正文混入其他引文号。先调整大纲并生成版本，再基于新版本改文字。

```text
python -m litsearch.synthesis --run runs/screen --previous runs/review-02 --draft edited.txt --out-dir runs/review-03
python -m litsearch.synthesis --run runs/screen --previous runs/review-03 --lock results --out-dir runs/review-04
```

将示例中的 `results` 换成实际问题编号。先读 `audit.csv`，回到原文检查数字、单位、主语、方向、否定词、比较基线、时间和适用条件。改写和跨研究综合需要人工确认。确认上一版文字和依据后才可锁定，存在阻止项时无法锁定。变更已锁问题前用 `--unlock` 明确解锁，旧目录始终保留。校验值可发现不一致，不能验证审稿人身份或实时撤稿状态。

`changes.csv` 按问题编号列出本轮变动、增删的论点编号、文字增删行数和锁定状态。移除的问题只保留编号和变动计数。自动生成的原句会随勾选和顺序更新，手写句、刻意清空的问题会保留。锁定还会检查总题目、文献用途和证据内容。旧版缺少绑定记录时，先解锁并核对新版本。

同一项研究的数值即使完全一样，将测试集写成训练集、把准确率换成召回率仍可能改变结论。系统会核对能定位到的读数和明确标签。无法确定读数属于哪个对象时，分句写清对象和依据，再交审阅者确认。

## 哪些问题依赖同一篇文献

展开报告里的“文献覆盖与共用”。每个问题只计算明确关联、符合用途和证据要求的已审文献。同一篇文章提供多个论点只算一篇。图中标出的共用篇数已经包含在该题的篇数里。竖线标明最低篇数，达到竖线后仍需检查指定 DOI 和失效关联。

首图是 `coverage.svg`。超过 12 个问题时，后续图按页编号，使用同一比例尺。`paper_usage.csv` 记录每篇文献关联的问题、不同论点数和来源组，可从问题编号回到 `evidence_map.csv` 查看原句位置。图表不计候选和自动建议。篇数不能代替独立研究数量或证据强度，仍需核对不同文章是否复用了同一数据集。

## 核对稿和书目

- `comparison.csv` 将定量论点与单位、条件和限制一起列出。相同指标名不保证可比。不要从计数图或异质数据推断效果和排名。
- `manuscript.md`、`manuscript.tex` 和 `cited.bib` 只纳入本版已引用的文献。LaTeX 使用 `ctexart` 并内置参考文献，可用支持中文的 XeLaTeX 编译。
- 标题里像引文的方括号会转成六角括号。单独使用“参考文献”等保留标题时会加上“正文”提示，防止引文工具误判边界。大纲保留原始文字。
- 需要 `manuscript.docx` 时从仓库根目录安装 `python -m pip install ".[writing]"`。缺少可选依赖时仍会生成其他格式。Word 中的 DOI 是普通文字，缺少可转换 DOI 时会标明需手动核对。要转换成动态引文，请按[Word 与 Zotero 说明](ZOTERO_DYNAMIC_CITATIONS.md)对副本操作，另行核验引文覆盖。
- 本地报告含题名、已审表述和证据原句。分享前检查资料授权和隐私。编排模块不会发送原稿或向外部模型提交材料。
