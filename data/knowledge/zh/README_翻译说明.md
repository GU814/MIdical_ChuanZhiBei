# 中文知识库说明（MedlinePlus 全量中译）

本目录是 `medline_output` 的**中文镜像版**：原文（1,017 个 MedlinePlus 健康主题）的目录层级、
文档结构、字段组织完全保留，正文与各级标题均已译为简体中文，可直接用于 RAG 检索。

## 一、目录结构

```
zh/
├── knowledge_zh.jsonl              结构化中文知识库（1,017 条，JSONL）
├── 目录.md                          全库中文目录（大类 → 主题，标注英文原名）
├── txt/                            1,017 篇中文全文（与英文版逐行对应）
├── by_category/                    18 个大类
│   ├── {类名}.jsonl                 该类全部主题的中文记录
│   ├── {类名}.docx                  该类中文 Word 汇编（沿用原样式与标题层级）
│   ├── {类名}/txt/                  该类逐篇中文 txt
│   └── _分类总览.md                 分类统计
├── rag_chunks/                     中文 RAG 分块
│   ├── {类名}.jsonl                 按类切分
│   ├── chunks_all.jsonl            全量汇总
│   └── 分块报告.md                  分块统计
├── medical_knowledge_zh_part1-5.docx  五卷中文 Word（H1=主题、H2=小节）
└── 质检报告.md                      覆盖率、结构对齐、译名冲突检查结果
```

## 二、字段说明（knowledge_zh.jsonl）

| 字段 | 说明 |
|---|---|
| `title` | 中文主题名 |
| `title_en` | 英文原名（检索时可用于中英双向匹配） |
| `url` | MedlinePlus 原始链接 |
| `meta_desc` / `meta_desc_en` | 中文概要 / 英文概要 |
| `also_called` | 中文别名（英文缩写保留原样） |
| `groups` / `groups_en` | 中文分类（+ 英文原分类） |
| `mesh` / `mesh_en` | MeSH 主题词中文译名（+ 英文原词） |
| `text` | 中文正文，段落以空行分隔 |
| `related` | 相关主题（中文名 + 链接） |
| `see_refs` | 参见词（中文） |
| `sites` | 参考文献（中文标题 + 原链接） |
| `source` / `source_url` | 来源与原始链接 |

## 三、翻译规范

1. **结构保真**：正文按段落一一对应翻译（编号协议校验段落数），项目符号、编号、百分比、
   数字、英文缩写、URL 原样保留；txt 与英文版**行数完全一致**，docx 与英文版**段落数完全一致**，
   各级标题（H1 主题 / H2 小节）层级不变。
2. **术语一致**：全库共用一份译名表（`zh_pipeline/terms.json` + 人工校正表
   `zh_pipeline/title_fixes.tsv`），同一英文词在所有文档、目录、分块元数据中使用同一中文译名。
3. **病名规范**：疾病名采用国内临床通用病名（如 Cerebral Palsy→脑性瘫痪、Celiac Disease→乳糜泻、
   SIDS→婴儿猝死综合征），主题名经人工逐条校对。
4. **面向公众**：译文为健康科普语体，第二人称用「你」，避免翻译腔。

## 四、RAG 使用建议

- 分块目标 900 字符、重叠 120 字符，按句号/换行边界切分，避免切断句子。
- 每块带 `metadata`：`title`（中文主题名）、`title_en`、`category`、`groups`、`mesh`、`url`、
  `chunk_index`、`total_chunks`。
- 另提供 `embed_text` = `中文主题名｜正文`，用于向量化：把主题名带进向量可显著提升
  「按主题问」类问题的召回率；`text` 保持纯净，用于回答时引用。

## 五、重新生成

```bash
cd zh_pipeline
python step1_terms.py      # 短字符串（主题名/别名/MeSH/文献标题）译名表
python step1b_extra.py     # 概要 meta_desc、NIH 机构名、分类映射
python step2_body.py       # 正文段落翻译（断点续跑）
python step3_build.py      # 生成全部中文产物
python step4_verify.py     # 质检报告
```

所有步骤均可重复执行：已完成的条目自动跳过，中断后重跑即续。
