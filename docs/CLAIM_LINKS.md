# 从现有稿件回查证据

保留主管线的完整已审输出目录。下面的命令仅在本地读取原稿和审核结果，报告写到输入目录之外的新目录，支持 `.docx`、`.md`、`.txt`。多轮审核可重复指定 `--run`。

```powershell
python -m litsearch.claim_links --run runs/reviewed --document draft.docx --out-dir runs/link-check
```

`--run` 指定的文件夹内应直接包含 `run_manifest.json`、`topic_snapshot.json`、`review_ready.json` 和原始筛选快照。请保留完整目录。只有 `synthesis_manifest.json` 的综述编排结果可以提供 `--document` 所需的稿件，无法代替审核目录。如果多批输入中有一批缺文件，提示会按命令行顺序指出是哪一批，补齐后再运行。

正文可写 `Model A accuracy was 82.1% [1].`，在“参考文献”或 `References` 标题后按 `[1]` 列出含 DOI 或 PMID 的条目。也可以在句末直接写 `[10.1234/synthetic-example]` 或 `[PMID: 12345678]`。编号引文中间的每个编号都要能解析。若 Word 含 Zotero 引文域，还需要 `.[citations]` 依赖，并核对正文域与文末数字的对应关系。

先看 `result.json` 的文档问题和句数，再按 `claim_links.csv` 的正文段落和句序回查。段落按去除空行后的正文计数。`claim_id` 只在所引文献与已审表述能唯一对应时填写。改写、混引、无引用的读数、数字冲突或多解均要人工核对，“候选编号”只用于查找，最多展示五个。返回码 0 表示本次识别的句子均匹配，2 表示需复核或没有可匹配句子，1 表示输入或运行失败。

即使两篇研究的已审句子完全相同，一句同时引用两篇也会提示 `multiple_sources`。例如两个模型都报告 82.1%，仍需分别核对数据集、实验组和条件。同一来源在两轮审核中重复出现，若身份、原句和证据一致，则只计一次。

多批回查时，`claim_links.csv` 的“审核批次”表示已审结论来自哪一批。“核对提示”会指出哪一批发现数值疑点。两列的批次都按 `--run` 的输入顺序从 1 开始计数。例如结论来自第 2 批，但第 1 批有疑点，先查第 1 批的 `review_claim_checks.csv`。如果提示“可能是同一篇”，还需要核对两条记录的论文编号。

如需回到原文，在 `result.json` 里取本句的 `claim_ids`，用其查 `claim_index`。每条结论只存一份定位记录。`review_runs` 按命令行指定的目录从 1 编号。`evidence` 给出每张卡的编号、区段、页码和所在原文的指纹。`start`、`end` 是证据卡在所用原文文本中的字符位置，`readings` 中的同名字段则对应该卡的原句。均从 0 算起，不含结束位置。可在 CSV 的“原句”列对照读数。候选关系不会创建本句的 `claim_ids`。

正文方括号内的 DOI 按字段原值核对，行文句号请放在括号外。文末 DOI 若带句点和不带句点各自对应一篇已知文献，会提示 `ambiguous_reference`，请查原文核实标识符。

普通链接如 `[1](https://example.org)` 不能充当编号引文。Markdown 的围栏代码块及其中的参考文献示例不参与计数或匹配。`excluded_markdown_lines` 记录略过的行数，围栏未闭合时需检查文稿。

该检查只覆盖正文可读文字及所支持的标记。未识别到引用、定量信号或已审原句的文字计入 `unassessed`。作者年份引文、脚注、文本框、图像、公式、复杂 Markdown 和跨句论证需另查。检查不会联网刷新出版状态、修改稿件或批准科学结论。
