# 综述编排与逐句核对

适用于大纲、证据分配、补查和修订。只做检索时无需生成工作稿。以下目录和主题是示例，用任务中的真实路径和研究问题替换。编排命令只读本地材料。

## 按要回答的问题规划

已有大纲时保留用户的章节、范围和命名。首次规划可只填题目和词，或直接载入主管线结果。多组结果重复传入 `--run`。

```text
python -m litsearch.synthesis --title "图神经网络跨域评估" --keyword "graph domain adaptation" --out-dir runs/plan-01
python -m litsearch.synthesis --run runs/screen --out-dir runs/review-01
```

打开 `index.html` 和 `outline.json`，把通用问题改成可用文献回答的具体问题。保存大纲副本。每个问题保留唯一 `id`，填写 `section`、`question`、`terms`。可设 `role` 为 `primary`、`background`、`method` 或 `any`，用 `min_papers`、`pdf`、`quantitative` 和 `dois` 表达证据要求。不要为了配齐篇数放宽用户的限制。

还没有检索结果时，可以只用上版目录和大纲副本继续。修改同一问题请保留原编号，否则会记作移除旧问题和新增问题。

```text
python -m litsearch.synthesis --previous runs/plan-01 --outline outline.next.json --out-dir runs/plan-02
```

## 先分配已有材料

- 按 `reading_leads.csv` 的来源组和总表序号回查记录。先核对撤稿、更正和身份冲突。题名或摘要出现检索词不保证能回答问题。
- 从 `claims.csv` 选择已审论点，核对证据原句、文献用途、页码和上下文后把确切编号写进相应问题的 `claims`。同一篇可以支持多个问题，不能据此增加独立研究数量。
- 无已审论点时，交付问题、待阅读条目、尚需核对的事项和检索计划，不生成替代审核的虚构决定。`search/001/plan.json` 等文件只是计划。需要实际补检索时，核对来源和预算，再按用户授权使用 `python -m litsearch.discovery --from-plan 路径 --online --out-dir 新目录`。新候选仍须经主管线核验与人审。

## 写作与复核分开进行

```text
python -m litsearch.synthesis --run runs/screen --previous runs/review-01 --outline outline.next.json --out-dir runs/review-02
python -m litsearch.synthesis --run runs/screen --previous runs/review-02 --draft edited.txt --out-dir runs/review-03
```

继续时重新指定所用结果目录。先改大纲，再用新一版 `draft.txt` 的副本改写。保留问题标题和顺序，一句一行，行末保留空格和 `[@论点编号]`。多项依据用 `[@编号一, @编号二]`。严格区分原文发现、作者解释和综合推断。若研究对象、终点、数据划分、对照或时间窗不同，先交代差异。未检出差异不能直接写成等效。

复核时从句子反查每个证据位置和相反结果，逐项检查否定词、数字、单位、分母、方向和适用条件。查看 `audit.csv`、`comparison.csv`、`evidence_map.csv` 和版本变动表 `changes.csv`。同一写作者的再次检查属于自查。没有独立审阅记录时不要声称通过独立评审。

`--lock` 只能用于审阅者明确确认过的上一版问题。不要为通过检查自行锁定、解锁或修改既有审核。交付时列明未纳入核对稿的问题、原因及下一步，注明 Word 中哪些引用仍需手工处理。导出 Word 的可选依赖是 `python-docx>=1.1,<2`。生成文件本身不会更新 Zotero 引文域。
