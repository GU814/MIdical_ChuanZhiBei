"""
配置文件 - 医学问诊智能体
所有配置项均支持环境变量覆盖，优先使用环境变量
"""

import os
import sys
import json

# ==================== 路径基础 ====================
# 打包后数据应存放在 EXE 同级目录，而非临时解压目录
if getattr(sys, 'frozen', False):
    _app_dir = os.path.dirname(sys.executable)
else:
    _app_dir = os.path.dirname(os.path.abspath(__file__))

# ==================== .env 加载 ====================
# 之前的坑：项目里装了 python-dotenv，但代码从未调用 load_dotenv()，
# 导致 .env 中配置的 MASTER_KEY / SECRET_KEY / WX_* 全部不生效。
# 这里显式加载（已存在的真实环境变量优先，不覆盖）。
try:
    from dotenv import load_dotenv  # type: ignore
    load_dotenv(os.path.join(_app_dir, ".env"), override=False)
except Exception:
    # python-dotenv 未安装时静默跳过，完全依赖真实环境变量
    pass

# ==================== LLM 配置 ====================
API_BASE_URL = os.environ.get("API_BASE_URL", "http://localhost:11434/v1")

API_KEY = os.environ.get("API_KEY", "ollama")

MODEL_NAME = os.environ.get("MODEL_NAME", "deepseek-r1:8b")

EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", "nomic-embed-text")

EMBEDDING_DIMENSION = int(os.environ.get("EMBEDDING_DIMENSION", "768"))

# 嵌入模型服务地址（可选）。默认复用对话模型的 API_BASE_URL（即 Ollama）。
# 当使用自训嵌入模型 + serve_embed.py 时，设为该服务地址，例如 http://127.0.0.1:8002/v1
EMBEDDING_API_BASE_URL = os.environ.get("EMBEDDING_API_BASE_URL", API_BASE_URL)

MAX_TOKENS = int(os.environ.get("MAX_TOKENS", "4096"))

DEFAULT_TEMPERATURE = float(os.environ.get("DEFAULT_TEMPERATURE", "0.3"))

# ==================== 双模型 / 性能优化配置 ====================
# 问诊与直接问答使用轻量「指令模型」，延迟更低、不会输出冗长思维链；
# 报告深度分析仍可保留「推理模型」（如 deepseek-r1）以获得更严谨的分析。
# 若留空则回退到 MODEL_NAME。
CONSULT_MODEL_NAME = os.environ.get("CONSULT_MODEL_NAME", MODEL_NAME)
REPORT_MODEL_NAME = os.environ.get("REPORT_MODEL_NAME", MODEL_NAME)

# 问诊/问答的单次回复 token 上限。
# 注意：deepseek-r1 等「推理模型」会先把额度消耗在思维链上，只有思维链结束后才输出正文。
# 额度过小（如 1200）时会出现「整段只有思考、正文为空」的情况，因此给足预算。
CONSULT_MAX_TOKENS = int(os.environ.get("CONSULT_MAX_TOKENS", "2048"))

# ==================== 响应速度优化（简洁输出）====================
# 本地实测：deepseek-r1:8b 在本机约 16 tokens/s，耗时几乎完全由「输出 token 数」决定
# （推理内容 + 正文都在 max_tokens 预算内）。因此缩短输出是最直接的加速手段。
# 追加到系统提示词的简洁性约束；置空字符串可关闭。注意措辞必须强调「末尾 JSON 块照常输出」，
# 否则模型会为了省字而省略结构化数据，导致阶段无法推进。
CONSULT_BRIEF_OUTPUT = os.environ.get("CONSULT_BRIEF_OUTPUT", "true").strip().lower() in ("1", "true", "yes", "on")

CONSULT_BRIEF_HINT = os.environ.get(
    "CONSULT_BRIEF_HINT",
    "【响应速度要求】先用最简短的方式想清楚(思考过程不要超过 100 字),"
    "然后直接给出回复。正文控制在 120 字以内,一次只问最关键的 1 个问题,"
    "不要罗列条目、不要重复已确认的信息。"
    "注意:正文之后末尾的 JSON 块必须照常完整输出。",
)

DIRECT_QA_BRIEF_HINT = os.environ.get(
    "DIRECT_QA_BRIEF_HINT",
    "【响应速度要求】请直接给出结论与最关键的 1-3 条建议,控制在 200 字以内,"
    "不要展开罗列、不要复述问题。分析过程请尽量简短。",
)

# 简洁性约束会把「末尾必须输出 JSON 块」这条要求挤到提示词中间,模型随即开始漏输出 JSON
# (实测:JSON 要求在前时命中率 0/9,压在最末尾时 9/9)。故追加简洁约束后必须再补一句提醒,
# 保证结构化数据不丢 —— 否则问诊阶段永远无法推进、报告也生成不了。
CONSULT_JSON_REMINDER = os.environ.get(
    "CONSULT_JSON_REMINDER",
    "【重要-必须遵守】上述简洁要求不影响结构化输出:正文之后,仍必须在回复的最末尾\n"
    "附上 JSON 块(含 patient_name/patient_gender/patient_age/chief_complaint/present_illness/\n"
    "past_history/personal_history/family_history/system_review/stage_complete/next_stage 字段)。\n"
    "只提取对话中明确提到的信息,JSON 块不得省略。",
)

# ==================== 阶段推进兜底 ====================
# 问诊状态机原完全依赖模型返回的 stage_complete。实测某些轮次模型会完全不输出
# JSON 块(或未收齐信息也持续 false),状态机随即永久卡在 stage 1 —— 问诊永远出
# 不了报告、"记录"页永远为空。开启后由确定性规则兜底推进(见 consultation
# .ConsultationSession._fallback_stage_advance)。置 false 可退回纯 LLM 判定。
ENABLE_STAGE_GUARD = os.environ.get(
    "ENABLE_STAGE_GUARD", "true").strip().lower() in ("1", "true", "yes", "on")

# ==================== 输出与交互开关 ====================
# 流式输出：true 时 /chat 走 SSE 逐段返回，体验更友好；false 时回退到一次性 JSON。
STREAMING_OUTPUT = os.environ.get("STREAMING_OUTPUT", "true").strip().lower() in ("1", "true", "yes", "on")

# 直接问答路由：true 时启用轻量意图识别，对「用药/疾病咨询」类问题直接回答，
# 不再机械套用 5 阶段采集流程；false 时维持原 5 阶段行为。
ENABLE_DIRECT_QA = os.environ.get("ENABLE_DIRECT_QA", "true").strip().lower() in ("1", "true", "yes", "on")

# 思维链(思考过程)透出：true 时向后端实时转发推理模型的「思考过程」(thinking 事件),
# 前端以可折叠的「💭 思考过程」块展示,降低长思维链带来的"空等"感并提升可解释性。
# 仅当使用推理模型(如 deepseek-r1)时才有内容;使用非推理指令模型或关闭时静默(无 thinking 事件)。
# 关闭可进一步缩短首字前的等待,但会失去可解释性。
SHOW_THINKING = os.environ.get("SHOW_THINKING", "true").strip().lower() in ("1", "true", "yes", "on")

# ==================== ReAct 推理过程(可解释性)配置 ====================
# 在「直接问答」分支启用 ReAct 受控循环:Thought/Action 由 Planner 产出,
# Observation 只来自工具真实返回值(不由模型编造),并把完整推理步骤下发给前端。
# Planner 与终答均复用 CONSULT_MODEL_NAME(不引入新模型标识)。
ENABLE_REACT = os.environ.get("ENABLE_REACT", "false").strip().lower() in ("1", "true", "yes", "on")

# Planner 最大步数(含第 0 步确定性步骤):超过即强制进入终答
REACT_MAX_STEPS = int(os.environ.get("REACT_MAX_STEPS", "3"))

# 单轮推理编排预算(毫秒)。作用于「Planner 循环 + 工具调用」阶段,
# 超限立即进入终答(终答全程流式,不再受此预算约束)。
REACT_BUDGET_MS = int(os.environ.get("REACT_BUDGET_MS", "8000"))

# 单个工具调用超时(毫秒),超时按空观察处理并降级,不中断整轮
REACT_TOOL_TIMEOUT_MS = int(os.environ.get("REACT_TOOL_TIMEOUT_MS", "4000"))

# 是否向前端下发 step 事件(false 时仅落库供追溯)
REACT_SHOW_STEPS = os.environ.get("REACT_SHOW_STEPS", "true").strip().lower() in ("1", "true", "yes", "on")

# 是否把推理步骤落库到 session_steps 表
REACT_PERSIST = os.environ.get("REACT_PERSIST", "true").strip().lower() in ("1", "true", "yes", "on")

# 终答句子级溯源:解析正文每句携带的 [n] 引用编号,回校验后绑定到知识片段
REACT_SENTENCE_CITATION = os.environ.get("REACT_SENTENCE_CITATION", "true").strip().lower() in ("1", "true", "yes", "on")

# 引用编号回校验:剥离正文里未定义的 [n](防止小模型乱标)
REACT_CITATION_CHECK = os.environ.get("REACT_CITATION_CHECK", "true").strip().lower() in ("1", "true", "yes", "on")

# ==================== 防幻觉:证据门槛与零命中兜底 ====================
# kb_search 片段的相关度下限(0~1,score = 1 - cosine_distance)。
# 低于该值的片段不进引用池、不作为作答依据 —— 避免「沾边段落」被当成医学证据。
REACT_MIN_SCORE = float(os.environ.get("REACT_MIN_SCORE", "0.50"))

# 术语级豁免的地板分:查询改写产出的标准术语(如「肚子痛」→「腹痛」)命中片段正文时,
# 可豁免 REACT_MIN_SCORE,但仍须不低于本下限。避免「腹痛」这种高频词把 0.2 以下的
# 擦边片段(肠易激综合征/肝硬化等只是正文顺带提到腹痛)一并放进引用池。
# 标定依据:实测 ## 腹痛 片段 0.499、科普腹痛 0.429 需放行;下一名 0.245 应拦住。
TERM_HIT_MIN_SCORE = float(os.environ.get("TERM_HIT_MIN_SCORE", "0.35"))

# 零命中(经 REACT_MIN_SCORE 过滤后无任何可引用片段)时的确定作答语。
# 语义是「不推测、不编造」,直接把就医建议给用户。
REACT_NO_EVIDENCE_REPLY = os.environ.get("REACT_NO_EVIDENCE_REPLY", "知识库未覆盖，建议就医。")

# True(默认):零命中时直接以上述话术作答,跳过终答 LLM —— 结果 100% 可预期,
#   也省掉一次几十秒的无效生成(没有任何依据时,生成得越好越危险)。
# False:仍生成,但会用后置校验强制话术,未命中则整段替换(保留回滚空间)。
REACT_NO_EVIDENCE_STRICT = os.environ.get(
    "REACT_NO_EVIDENCE_STRICT", "true").strip().lower() in ("1", "true", "yes", "on")

# 话题明显超出健康科普范围时的二级兜底引导(C 期)。
REACT_OUT_OF_SCOPE_REPLY = os.environ.get(
    "REACT_OUT_OF_SCOPE_REPLY",
    "本助手的知识库目前只覆盖用药、症状、疾病与日常护理等健康科普内容，"
    "这个问题超出了我的覆盖范围。建议直接描述你的具体健康问题（如症状、用药、护理），"
    "或及时就医询问。",
)

# ==================== 数据库配置 ====================
DB_PATH = os.environ.get("DB_PATH", os.path.join(_app_dir, "data", "medical.db"))

# ==================== 知识库配置 ====================
CHROMA_PATH = os.environ.get("CHROMA_PATH", os.path.join(_app_dir, "data", "chroma_db"))

KNOWLEDGE_DIR = os.environ.get("KNOWLEDGE_DIR", os.path.join(_app_dir, "data", "knowledge"))

CHUNK_SIZE = int(os.environ.get("CHUNK_SIZE", "500"))

CHUNK_OVERLAP = int(os.environ.get("CHUNK_OVERLAP", "100"))

# 分块策略。"heading"(默认):按 Markdown 的 ## 标题层级切分,一个块 = 一个 ## 主题
#   (标题行 + 其下直到下一个 ## 之前的全部内容,含 ### 子标题、正文与代码块);
#   第一个 ## 之前的 # 级标题与引言单独成块。
#   "legacy":回退到旧的「标题优先 + 贪心装箱到 CHUNK_SIZE」行为。
# 实测本库 11 篇文档按 ## 切分后最大块 1337 字,主题纯度显著高于装箱方案
#   (旧方案 114/117 块跨多个标题)。
CHUNK_STRATEGY = os.environ.get("CHUNK_STRATEGY", "heading").strip().lower()

# 单个 ## 块超过该长度时才二次切分(先在 ### 处断开,再按字符+重叠兜底)。
# 设得足够大,是为了让「一个 ## 主题 = 一个块」成为常态,二次切分只作安全阀。
CHUNK_H2_MAX_SIZE = int(os.environ.get("CHUNK_H2_MAX_SIZE", "2000"))

# 低于该长度的块不写入向量库(切分时仍会产出,只是不参与检索)。
# 起因:按 ## 切分后,12 个文档的引言块只剩一行 H1 标题(11~16 字)。这类块
#   没有任何可用信息,但短文本的余弦相似度会虚高 —— 实测一个 14 字的标题行
#   对「发烧能不能吃对乙酰氨基酚」拿到 0.77 分,把真正含药名的片段挤出 Top-K。
# 本库内容块最短 76 字,取 40 可安全分离。置 0 可关闭该过滤。
CHUNK_MIN_INDEX_LEN = int(os.environ.get("CHUNK_MIN_INDEX_LEN", "40"))

SEARCH_TOP_K = int(os.environ.get("SEARCH_TOP_K", "5"))

# ==================== 查询改写(口语 → 标准术语) ====================
# 检索前把口语化描述规范化成标准症状名/病名,再拼进检索查询。
# 起因:口语与百科文本相似度天然偏低(实测「太阳穴一跳一跳地疼」对「偏头痛」仅 0.49,
# 过不了 0.55 的证据门槛)—— 不是知识库没有,是说法对不上。
ENABLE_QUERY_REWRITE = os.environ.get(
    "ENABLE_QUERY_REWRITE", "true").strip().lower() in ("1", "true", "yes", "on")

# 词典目录:query_lexicon.json(人工口语/缩写词典)+ disease_aliases.json(由语料生成)
QUERY_LEXICON_DIR = os.environ.get(
    "QUERY_LEXICON_DIR", os.path.join(_app_dir, "data", "lexicon"))

# 改写结果条数上限(拼进查询串的术语数)。过多会稀释原句语义。
QUERY_REWRITE_MAX_SYMPTOMS = int(os.environ.get("QUERY_REWRITE_MAX_SYMPTOMS", "6"))
QUERY_REWRITE_MAX_DISEASES = int(os.environ.get("QUERY_REWRITE_MAX_DISEASES", "3"))

# 口语修饰词隔字容错(电话/语音场景 P0-2)。
# 词典扫描原本是「连续子串最长匹配」,口语插一个程度/语气字就整词 miss:
# 实测「头很痛,有什么办法缓解一下」术语为空 -> term_hit 豁免拿不到入场券 -> 零命中拒答,
# 而打字用的「头痛怎么缓解」能命中 3 条。开启后对去掉填充字的压缩副本再扫一遍。
# 注意:这不是补别名,是修匹配机制;关掉即完整回到 11-29 的行为。
QUERY_REWRITE_FILLER_TOLERANCE = os.environ.get(
    "QUERY_REWRITE_FILLER_TOLERANCE", "true").strip().lower() in ("1", "true", "yes", "on")
# 允许插入的填充字上限:跨度差 > 该值的命中一律丢弃,防止把相隔很远的字拼成假词。
QUERY_REWRITE_MAX_FILLER_GAP = int(os.environ.get("QUERY_REWRITE_MAX_FILLER_GAP", "2"))

# ==================== 双路召回(精编库 + MedlinePlus 科普库) ====================
# A 路: data/knowledge 的 12 篇中文精编(medical_knowledge,问诊导向:鉴别/处理)
# B 路: MedlinePlus 1017 主题中译(medical_knowledge_medline,覆盖面:病种百科)
# 两路并行宽召回 -> 各自按短语加成重排 -> RRF 融合 -> 证据门槛 -> 引用池。
ENABLE_DUAL_RECALL = os.environ.get(
    "ENABLE_DUAL_RECALL", "false").strip().lower() in ("1", "true", "yes", "on")

# B 路集合名(与 A 路 medical_knowledge 完全隔离,可单独重建/删除)
MEDLINE_COLLECTION = os.environ.get("MEDLINE_COLLECTION", "medical_knowledge_medline")

# B 路分片上限。**硬约束,不要调大**:实测 chromadb 1.5.9(Windows)下,
# 单个集合写入 ≥1000 条后进程退出,重开时 HNSW 段回填直接失败
# ("Error sending backfill request to compactor: Error loading hnsw index"),
# 该集合从此不可读;≤900 条则稳定可重开(300/600/900 全通过,1000/1100/1200 全失败)。
# 故 B 路按 900 条一片拆成 medical_knowledge_medline_1..N,检索时并行查再合并。
MEDLINE_SHARD_SIZE = int(os.environ.get("MEDLINE_SHARD_SIZE", "900"))

# B 路语料来源(分块 JSONL,由 scripts/ingest_medline_zh.py 写入)
MEDLINE_CHUNKS_PATH = os.environ.get(
    "MEDLINE_CHUNKS_PATH",
    os.path.join(_app_dir, "data", "knowledge", "zh", "rag_chunks", "chunks_all.jsonl"))

# 每路召回窗口。A 路只有百级片段,窗口即全量;B 路千级,取 100 已覆盖同义主题。
DUAL_RECALL_PER_ROUTE = int(os.environ.get("DUAL_RECALL_PER_ROUTE", "100"))

# RRF 常数。60 是文献默认值:名次差 1 的分差约 1/(k+1)-1/(k+2)≈0.00027,
# 既能区分名次,又不会让第 1 名碾压第 5 名(避免单路候选垄断)。
DUAL_RECALL_RRF_K = int(os.environ.get("DUAL_RECALL_RRF_K", "60"))

# RRF 名次先验的力度。融合公式:final = 相似度 + effect * Σ w/(k+rank)。
# 1.0 时先验最大约 0.016(≈1.6 个相似度点),只够掰动近分、不足以翻盘真实差距。
# 置 0 即退化为"纯按相似度排"(两路同空间,分数可比),保留开关便于A/B。
DUAL_RECALL_RRF_EFFECT = float(os.environ.get("DUAL_RECALL_RRF_EFFECT", "1.0"))

# 两路权重。A 路是问诊精编(鉴别诊断/处理原则),B 路是面向公众的科普,
# 故 A 路权重高于 B 路;B 路只负责"补覆盖面",不该压过 A 路。
DUAL_RECALL_CORE_WEIGHT = float(os.environ.get("DUAL_RECALL_CORE_WEIGHT", "1.0"))
DUAL_RECALL_MEDLINE_WEIGHT = float(os.environ.get("DUAL_RECALL_MEDLINE_WEIGHT", "0.7"))

# B 路的证据门槛(相似度)。初值曾按"科普片段短、分数偏高"设为 0.60,
# 实测被证伪:B 组 12 条口语化查询的最佳命中落在 0.577~0.646,0.60 会把
# 「腰疼带血尿→肾结石」这类正确答案直接砍掉。故与 A 路同标定为 0.55。
DUAL_RECALL_MEDLINE_MIN_SCORE = float(
    os.environ.get("DUAL_RECALL_MEDLINE_MIN_SCORE", "0.55"))

# true: B 路仅在 A 路不足 top_k 时才补位(保守);false: 两路始终融合排序。
DUAL_RECALL_SUPPLEMENT_ONLY = os.environ.get(
    "DUAL_RECALL_SUPPLEMENT_ONLY", "false").strip().lower() in ("1", "true", "yes", "on")

# ==================== 药品说明书补召回(电话咨询 P0-1) ====================
# drug_labels(28 味药 / 252 个章节块)原本只服务拍照识别,问答的 kb_search 完全不查它。
# 「药名 + 身体感受」是电话咨询最高频问法,双路零命中就直吐"知识库未覆盖"。
# 这里按「用户词面点名了药 -> 只在该药章节里检索」补一路,结果置顶、数量封顶。
# 关掉即完整回退到原有两路,不影响 vision / resolve_drug 等既有调用方。
ENABLE_DRUG_RECALL = os.environ.get(
    "ENABLE_DRUG_RECALL", "true").strip().lower() in ("1", "true", "yes", "on")

# 一次最多补几条说明书章节。说明书章节短、信息密度高,2 条足够且不挤掉正文依据。
DRUG_RECALL_TOP_K = int(os.environ.get("DRUG_RECALL_TOP_K", "2"))
# 一次最多识别几味药(「对乙酰氨基酚和布洛芬能一起吃吗」这类会命中两味)。
DRUG_RECALL_MAX_DRUGS = int(os.environ.get("DRUG_RECALL_MAX_DRUGS", "2"))
# 药品路的证据门槛(相似度 = 1 - cosine_distance)。
# 标定依据:实测「吃了那个布洛芬以后胃不舒服,还能不能吃」命中
# 「布洛芬·常见不良反应」0.496;低于 0.40 的章节与问题基本无关,不进引用池。
DRUG_RECALL_MIN_SCORE = float(os.environ.get("DRUG_RECALL_MIN_SCORE", "0.40"))
# 定向检索的宽召回距离上限(相似度下限 = 1 - 该值),比 DEFAULT_DISTANCE 略宽,
# 先给上层门槛留出候选,再由 DRUG_RECALL_MIN_SCORE 定最终取舍。
DRUG_RECALL_MAX_DISTANCE = float(os.environ.get("DRUG_RECALL_MAX_DISTANCE", "0.65"))

# ==================== 上下文记忆范围 ====================
# 仅保留「本会话内」上下文记忆:短期 = session_messages(session_id 作用域),
# 中期 = consultation_sessions.history_summary(本会话滑出轮次的压缩)。
# 跨会话/跨对话记忆(原 consultation_memory 向量库 + memory_search 工具 +
# 患者历史记录自动播报)已整体移除,会话结束后记忆不再被任何流程读取。

# ==================== 问诊上下文与字段提取 ====================
# 注入 LLM 的历史消息条数(user+assistant 各算 1 条,12 条 ≈ 最近 6 轮)。
# 原实现四处硬编码 [-6:](≈3 轮):早期轮次提供的背景信息(用药过敏史、既往就诊等)
# 若当时没被 LLM 提取进结构化字段,3 轮后就从模型视野里彻底消失 ——
# 表现为「答非所问 / 重复问已问过的问题」。上下文记忆只在本会话内生效,
# 滑出窗口后唯一的补救通道就是本会话的滚动摘要(history_summary)。
# 故把窗口放宽到 6 轮;本地 7b 模型 32k 上下文,这点增量对首字延迟影响可忽略。
CONSULT_HISTORY_TURNS = int(os.environ.get("CONSULT_HISTORY_TURNS", "12"))

# 历史窗口的 token 预算(粗估,中文按 1 字 ≈ 0.9 token)。条数窗口与 token 预算同时生效,
# 谁先触顶谁生效 —— 单条超长消息(如整段报告)不会挤掉其余轮次。
# 2026-10-20:2000→3500。实测回复偏长时 2000 token 只装得下 3~4 轮,早期轮次
# 大量滑出窗口而摘要尚未覆盖,处于"双重不可见"状态 → 模型重复问已答问题。
# 本地 7b 模型 32k 上下文,3500(≈3900 字)无压力,CONSULT_CONTEXT_WARN_TOKENS
# 告警线(6000)不变。
CONSULT_HISTORY_MAX_TOKENS = int(os.environ.get("CONSULT_HISTORY_MAX_TOKENS", "3500"))

# ==================== 逐条消息表(session_messages)====================
# 读路径开关:关掉即刻退回「整段 conversation_history」旧行为,用于线上回滚。
READ_FROM_MESSAGES = os.environ.get("READ_FROM_MESSAGES", "true").strip().lower() in (
    "1", "true", "yes", "on")

# ==================== 滚动摘要 ====================
# 历史窗口滑出的轮次压缩成 ≤300 字摘要,注入 _build_context(),防止早期信息永久消失。
ENABLE_HISTORY_SUMMARY = os.environ.get("ENABLE_HISTORY_SUMMARY", "true").strip().lower() in (
    "1", "true", "yes", "on")
HISTORY_SUMMARY_MAX_TOKENS = int(os.environ.get("HISTORY_SUMMARY_MAX_TOKENS", "400"))
# 滑出多少轮之后才触发一次摘要(太小会频繁调用模型,太大会丢信息)
# 2026-10-20:2→1。滑出与摘要触发之间的轮次既不在窗口内也不在摘要里
# ("双重不可见"),是重复提问的截断层成因之一;滑出即摘要以消除该缝隙。
HISTORY_SUMMARY_TRIGGER_TURNS = int(os.environ.get("HISTORY_SUMMARY_TRIGGER_TURNS", "1"))

# ==================== 重复提问防线 ====================
# 生成本轮回复后,与「上一条 assistant 消息」比对;相似度超阈值视为原地重复,
# 触发一次带强约束的重生成,仍失败则用确定性话术兜底。
ENABLE_REPEAT_GUARD = os.environ.get("ENABLE_REPEAT_GUARD", "true").strip().lower() in (
    "1", "true", "yes", "on")
REPEAT_GUARD_THRESHOLD = float(os.environ.get("REPEAT_GUARD_THRESHOLD", "0.85"))

# ---- 问句级判重(2026-10-19)----
# 整段比对在「短追问 vs 长解释」时结构上必然偏低(实测 0.451),故新增问句级判重:
# 把本轮每个问句与**全部历史问句**比,同槽位(diet/onset/stool…)用更低阈值。
CONSULT_REPEAT_SLOT_GUARD = os.environ.get(
    "CONSULT_REPEAT_SLOT_GUARD", "true").strip().lower() in ("1", "true", "yes", "on")
# 同一槽位内认定为「换词重问」的相似度阈值(实测本次 case 0.733)
CONSULT_REPEAT_QUESTION_RATIO = float(os.environ.get("CONSULT_REPEAT_QUESTION_RATIO", "0.72"))

# ---- 字段级语义去重(2026-10-21)----
# 槽位判重比对历史问句,字段级语义判重比对「当前字段值是否已充分」,二者互补:
# 拦截「泛问句(如"最近有什么不舒服")与具体问句(已答"腹痛3天伴恶心")的语义重叠」。
CONSULT_SEMANTIC_DEDUPE = os.environ.get(
    "CONSULT_SEMANTIC_DEDUPE", "true").strip().lower() in ("1", "true", "yes", "on")

# ---- 流式逐句问句防火墙(2026-10-20)----
# 关掉后退回"只压住最后一句"(中段问句会在判定前就流给前端)。用于线上快速回滚。
CONSULT_STREAM_SENTENCE_GUARD = os.environ.get(
    "CONSULT_STREAM_SENTENCE_GUARD", "true").strip().lower() in ("1", "true", "yes", "on")
# 逐字/近乎逐字重复:无视该槽位是否已回答,一律删。
# 现场(会话 6475f6ad)三条问句的 ans 都是 asked(患者答"头沉和发烧一起的发生的"不沾 onset 关键词),
# 若要求"已答才删",这个 bug 修不掉 —— 这是 hard 级存在的唯一理由。
CONSULT_REPEAT_VERBATIM_RATIO = float(os.environ.get("CONSULT_REPEAT_VERBATIM_RATIO", "0.90"))
# 单句压住上限:超过则在逗号处先放出一部分,并放弃该句的删除权(避免吐出残缺半句)
CONSULT_TAIL_HOLD_MAX = int(os.environ.get("CONSULT_TAIL_HOLD_MAX", "200"))

# 派生式「问题台账」:从对话历史现算「问过什么、答了什么/否认了什么」,
# 不建表、不加列,重启后由 session_messages 自动重建。
CONSULT_QUESTION_LEDGER = os.environ.get(
    "CONSULT_QUESTION_LEDGER", "true").strip().lower() in ("1", "true", "yes", "on")

# 提示词增强(禁止「患者,您提到…」式复述开头 / 一次一问)
CONSULT_PROMPT_NO_RESTATE = os.environ.get(
    "CONSULT_PROMPT_NO_RESTATE", "true").strip().lower() in ("1", "true", "yes", "on")

# 直接问答(QA)分支也走重复防线(该分支原先完全没有防线)
CONSULT_QA_REPEAT_GUARD = os.environ.get(
    "CONSULT_QA_REPEAT_GUARD", "true").strip().lower() in ("1", "true", "yes", "on")

# ---- 上游字段与状态机修正 ----
# 模型漏输出 JSON 时,从用户原话确定性补抽症状句进 present_illness
CONSULT_SYMPTOM_FALLBACK = os.environ.get(
    "CONSULT_SYMPTOM_FALLBACK", "true").strip().lower() in ("1", "true", "yes", "on")

# 已否认槽位吸收为阴性发现写入结构化字段(2026-10-20):
# 否认句既不进 JSON 也不进症状句补抽,字段长期为空会让 _pending_hint
# 把已否认的项当"还没问"再列一遍,直接诱导模型重复提问。
CONSULT_ABSORB_DENIED = os.environ.get(
    "CONSULT_ABSORB_DENIED", "true").strip().lower() in ("1", "true", "yes", "on")
# 阶段 2 就绪判定改为「槽位覆盖」(旧值长度>=15 会把陈旧字段误判成信息已齐)
CONSULT_STAGE_SLOT_READY = os.environ.get(
    "CONSULT_STAGE_SLOT_READY", "true").strip().lower() in ("1", "true", "yes", "on")
# stage_complete=true 但 next_stage<=stage 时补走兜底(原为死分支)
CONSULT_STAGE_DEAD_BRANCH_FALLBACK = os.environ.get(
    "CONSULT_STAGE_DEAD_BRANCH_FALLBACK", "true").strip().lower() in ("1", "true", "yes", "on")

# 单轮输入 token 粗估超过该值时告警(便于发现 Ollama num_ctx 静默截断)
CONSULT_CONTEXT_WARN_TOKENS = int(os.environ.get("CONSULT_CONTEXT_WARN_TOKENS", "6000"))

# 自由文本字段(现病史/既往史/个人史/家族史/系统回顾)采用累积合并而非覆盖。
# 关闭则退回旧的「每轮整体覆盖」行为(实测会让前几轮采集的细节被更短的新值顶掉)。
CONSULT_FIELDS_MERGE = os.environ.get("CONSULT_FIELDS_MERGE", "true").strip().lower() in (
    "1", "true", "yes", "on")

# 单个自由文本字段合并后的最大长度(超出则保留尾部新内容,避免越攒越长拖慢生成)
CONSULT_FIELD_MAX_LEN = int(os.environ.get("CONSULT_FIELD_MAX_LEN", "600"))

# 在用户消息附近复述一份极简的「已收集项,禁止重复询问」提示。
# 上下文里完整的"已收集"清单在最前面,7b 模型对长提示开头的指令遵循度偏低,
# 光靠它压不住重复提问,故再贴一份紧凑版在靠近生成起点的位置(成本仅几十字)。
CONSULT_NO_REPEAT_HINT = os.environ.get("CONSULT_NO_REPEAT_HINT", "true").strip().lower() in (
    "1", "true", "yes", "on")

# 确定性兜底提取:LLM 未输出 JSON / 字段为空时,用规则从用户原话里补抽年龄与性别。
# 这是「字段校验仅判空」的补丁 —— 没有它,模型漏输出 JSON 的那一轮信息就永久丢失。
CONSULT_REGEX_FALLBACK = os.environ.get("CONSULT_REGEX_FALLBACK", "true").strip().lower() in (
    "1", "true", "yes", "on")

# ==================== 多模态输入(语音/图片识别)配置 ====================
# 语音识别(ASR):基于 OpenAI 兼容的 /v1/audio/transcriptions 接口。
# 本地 Ollama 需先 `ollama pull whisper`;OpenAI 则直接用 whisper-1。
# 默认关闭,避免在未配置语音模型时影响现有问诊流程。
ASR_ENABLED = os.environ.get("ASR_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
# 语音后端:ollama(OpenAI 兼容,需 Ollama 提供 whisper 模型) |
#           openai(OpenAI 云 whisper-1) | local(进程内 faster-whisper,完全离线)
# 注意:Ollama 官方库已下架 whisper 模型,本地离线方案请设 ASR_BACKEND=local
ASR_BACKEND = os.environ.get("ASR_BACKEND", "ollama").strip().lower()
ASR_MODEL = os.environ.get("ASR_MODEL", "whisper")
# local 后端专用:faster-whisper 模型尺寸 / 设备 / 精度
ASR_MODEL_SIZE = os.environ.get("ASR_MODEL_SIZE", "base")
ASR_DEVICE = os.environ.get("ASR_DEVICE", "cpu")
ASR_COMPUTE_TYPE = os.environ.get("ASR_COMPUTE_TYPE", "int8")
ASR_API_BASE_URL = os.environ.get("ASR_API_BASE_URL", API_BASE_URL)
ASR_API_KEY = os.environ.get("ASR_API_KEY", API_KEY)
ASR_MAX_SIZE_MB = int(os.environ.get("ASR_MAX_SIZE_MB", "10"))
ASR_SUPPORTED_FORMATS = tuple(
    o.strip().lower() for o in os.environ.get("ASR_SUPPORTED_FORMATS", "mp3,wav,m4a,amr,pcm").split(",") if o.strip()
)
# local 后端:预先下载到本地的权重目录(绝对路径)。设置后完全离线从本地目录加载,
# 不走 HuggingFace Hub,避免国内网络拉取权重失败。留空则兜底走 HF 镜像按需下载。
ASR_LOCAL_MODEL_DIR = os.environ.get("ASR_LOCAL_MODEL_DIR", "").strip()
# local 后端:识别语言。留空或 auto=自动检测;医疗问诊场景建议固定 zh(更快且避免误判为英语/日语)
# 方言场景可设 auto:自动检测在语种层面更宽容,避免把带口音的普通话强行按 zh 字典解码。
ASR_LANGUAGE = os.environ.get("ASR_LANGUAGE", "zh").strip()
# local 后端:初始提示词(给解码器一点领域先验,能提升医学术语准确率),留空则不使用
ASR_INITIAL_PROMPT = os.environ.get("ASR_INITIAL_PROMPT", "以下是一段中文医疗问诊对话。").strip()
# 解码参数
#   beam_size:越大越准越慢(5 为默认均衡点;方言/长句可提到 8)
ASR_BEAM_SIZE = int(os.environ.get("ASR_BEAM_SIZE", "5"))
#   vad_filter:先做语音活动检测剔除静音段。既提速又能减少静音导致的幻觉重复
ASR_VAD_FILTER = os.environ.get("ASR_VAD_FILTER", "true").strip().lower() in ("1", "true", "yes", "on")
#   temperature 回退链:解码失败/重复时逐级升温重试,显著降低"滚句子/死循环"
ASR_TEMPERATURE_FALLBACK = os.environ.get("ASR_TEMPERATURE_FALLBACK", "true").strip().lower() in (
    "1", "true", "yes", "on")
# 方言适配档位:off(关闭) | light(热词+解码参数+拼音纠错) | strong(light + 大模型 + LLM 纠错)
#   —— 方言口音的识别误差主要来自"音近字错",不是模型听不懂,所以纠错比换模型更划算。
ASR_DIALECT_MODE = os.environ.get("ASR_DIALECT_MODE", "light").strip().lower()
# 医疗热词表(逗号/顿号分隔)。会拼进 initial_prompt 做解码偏置:让模型"倾向于"输出这些词。
# 这是对同音/方言口音最廉价有效的手段(比微调便宜几个数量级)。
ASR_HOTWORDS = os.environ.get(
    "ASR_HOTWORDS",
    "血压,血糖,血脂,头疼,头晕,恶心,呕吐,胸闷,心慌,咳嗽,发热,乏力,腹痛,腹泻,"
    "便秘,失眠,降压药,降糖药,退烧药,阿莫西林,头孢,阿司匹林,布洛芬,对乙酰氨基酚,"
    "血常规,尿常规,肝功能,肾功能,心电图,CT,核磁共振,B超,胸片,胃炎,高血压,糖尿病",
).strip()
# 释义纠错(拼音同音/近音 + 医疗词表):把"血鸭"->"血压"、"头筒"->"头疼"类错误拉回来
ASR_CORRECTION_ENABLED = os.environ.get("ASR_CORRECTION_ENABLED", "true").strip().lower() in (
    "1", "true", "yes", "on")
# 纠错词表路径(每行一个词/词组,# 开头为注释);留空则用内置词表
ASR_TERMS_FILE = os.environ.get("ASR_TERMS_FILE", "").strip()
# LLM 二次纠错模型(留空=不启用)。方言较重时建议设为轻量模型(如 qwen2.5:3b-instruct),
# 让模型只做"结合医学上下文修正同音错字",不做改写。
ASR_CORRECT_MODEL = os.environ.get("ASR_CORRECT_MODEL", "").strip()
ASR_CORRECT_TIMEOUT = int(os.environ.get("ASR_CORRECT_TIMEOUT", "20"))
# 增量(准实时)识别:单次送解码的音频窗口上限(秒),防止长录音越滚越慢
ASR_CHUNK_MAX_SECONDS = int(os.environ.get("ASR_CHUNK_MAX_SECONDS", "20"))
# 小程序以 format=PCM 录音时产出的裸流参数(必须与前端 RecorderManager.start 一致)
ASR_PCM_SAMPLE_RATE = int(os.environ.get("ASR_PCM_SAMPLE_RATE", "16000"))
ASR_PCM_CHANNELS = int(os.environ.get("ASR_PCM_CHANNELS", "1"))

# ---------- 静音/噪声重复幻觉过滤(2026-11-30) ----------
# Whisper 系列在「纯静音 / 极短噪声」窗口上会进入自回归循环,吐出
# 「肩膀肩膀肩膀…」「3,2,1,2,1…」「体肤肤肤肤…」这类重复串。
# 这不是同音错字,拼音纠错与 LLM 纠错都修不回来,只能确定性丢弃。
ASR_HALLUCINATION_FILTER = os.environ.get("ASR_HALLUCINATION_FILTER", "true").strip().lower() in (
    "1", "true", "yes", "on")
# 分段级判据(faster-whisper Segment 属性),超过任一阈值即丢弃该分段。
# 取值与 faster-whisper 默认阈值一致,正常语音不会命中。
ASR_NO_SPEECH_MAX = float(os.environ.get("ASR_NO_SPEECH_MAX", "0.6"))
ASR_COMPRESSION_RATIO_MAX = float(os.environ.get("ASR_COMPRESSION_RATIO_MAX", "2.4"))
ASR_AVG_LOGPROB_MIN = float(os.environ.get("ASR_AVG_LOGPROB_MIN", "-1.0"))
# 增量链路是否开 temperature fallback:默认**关**。
# 实测开启会把单片从 0.9s 拖到 15s 且文本为空(每轮重解码都要重编码热词 prompt),
# 正是真机 uploadFile:fail time out 的根因。抑制重复幻觉改由
# 「增量不注入热词 + 分段/文本确定性过滤」承担,不牺牲实时性。
ASR_CHUNK_TEMPERATURE_FALLBACK = os.environ.get("ASR_CHUNK_TEMPERATURE_FALLBACK", "false").strip().lower() in (
    "1", "true", "yes", "on")

# ---------- 讯飞语音听写(流式版)WebAPI ----------
# 两条使用路径:
#   1) ASR_BACKEND=xfyun:POST /api/asr 整段转写走讯飞(失败按 XF_FALLBACK_LOCAL 回退 local)
#   2) /ws/asr/live 实时链路:小程序"边说边出字"的主识别路径(密钥即用此处配置)
# 密钥在讯飞开放平台控制台 → 我的应用 → 应用详情:https://console.xfyun.cn
XF_APPID = os.environ.get("XF_APPID", "").strip()
XF_API_KEY = os.environ.get("XF_API_KEY", "").strip()
XF_API_SECRET = os.environ.get("XF_API_SECRET", "").strip()
# 讯飞 iat v2 接口地址(一般不用改;签名所需的 host/path 会自动从 URL 解析)
XF_IAT_URL = os.environ.get("XF_IAT_URL", "wss://iat-api.xfyun.cn/v2/iat").strip()
# 口音:mandarin=普通话;粤语等方言值见讯飞文档(如 cantonese)
XF_ACCENT = os.environ.get("XF_ACCENT", "mandarin").strip()
# 动态修正(wpgs):开着才有"边说边改字"效果,关闭则逐段纯追加
XF_WPGS = os.environ.get("XF_WPGS", "true").strip().lower() in ("1", "true", "yes", "on")
# 单条会话音频上限(讯飞服务端硬限制 60s;后台会在上限前 2s 主动定稿防丢尾字)
XF_MAX_SESSION_SECONDS = int(os.environ.get("XF_MAX_SESSION_SECONDS", "60"))
# 发送尾帧后等待定稿结果的超时(秒);超时不报错,返回已识别内容
XF_FINAL_TIMEOUT = int(os.environ.get("XF_FINAL_TIMEOUT", "8"))
# 整段转写失败时回退本地 faster-whisper(保持语音功能可用)
XF_FALLBACK_LOCAL = os.environ.get("XF_FALLBACK_LOCAL", "true").strip().lower() in (
    "1", "true", "yes", "on")
# 帧发送节流(毫秒,0=不节流)。实时链路音频按自然节奏到达无需节流;
# 整段转写一次性灌入若遇服务端限速报错,可设 40 模拟真实说话节奏
XF_SEND_INTERVAL_MS = int(os.environ.get("XF_SEND_INTERVAL_MS", "0"))

# ---------- 讯飞在线语音合成(流式版)WebAPI ----------
# 语音播报:POST /api/tts 把问诊回复合成 mp3,小程序端 InnerAudioContext 播放。
# 密钥沿用上面的 XF_APPID/XF_API_KEY/XF_API_SECRET(同一应用,需另开通「在线语音合成」服务)。
XF_TTS_URL = os.environ.get("XF_TTS_URL", "wss://tts-api.xfyun.cn/v2/tts").strip()
# 发音人:需在讯飞控制台「在线语音合成 → 发音人授权」添加后才能用;
# x4_xiaoyan(晓燕)为基础音色,未授权会报 11200。可换 x4_yuanbao 等。
XF_TTS_VCN = os.environ.get("XF_TTS_VCN", "x4_xiaoyan").strip()
# 音频编码:lame=mp3(必须配合 sfl=1 流式返回);raw=pcm(小程序播放不便,默认 lame)
XF_TTS_AUE = os.environ.get("XF_TTS_AUE", "lame").strip()
XF_TTS_AUF = os.environ.get("XF_TTS_AUF", "audio/L16;rate=16000").strip()
# 语速/音量/语调:0-100,默认 50;医疗场景略慢一点更清晰
XF_TTS_SPEED = int(os.environ.get("XF_TTS_SPEED", "45"))
XF_TTS_VOLUME = int(os.environ.get("XF_TTS_VOLUME", "50"))
XF_TTS_PITCH = int(os.environ.get("XF_TTS_PITCH", "50"))
# 单次合成文本上限(字节,UTF8)。讯飞硬限 8000 字节,这里默认 2000(约 600 汉字),
# 既控制单段音频时长也控制费用;超限返回 413,前端降级为纯文字展示。
XF_TTS_MAX_TEXT_BYTES = int(os.environ.get("XF_TTS_MAX_TEXT_BYTES", "2000"))
# 合成超时(秒):含握手与全部音频分片;超时由前端降级为文字。
XF_TTS_TIMEOUT = int(os.environ.get("XF_TTS_TIMEOUT", "20"))

# 图片识别(Vision):基于 OpenAI 兼容多模态 chat(消息内含 image_url)。
# 需多模态模型:本地 Ollama 可 `ollama pull llava` 或 `qwen2.5vl`;OpenAI 用 gpt-4o-mini 等。
# 默认关闭,避免用非多模态主模型去识别图片导致失败。
VISION_ENABLED = os.environ.get("VISION_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
VISION_MODEL = os.environ.get("VISION_MODEL", MODEL_NAME)
VISION_API_BASE_URL = os.environ.get("VISION_API_BASE_URL", API_BASE_URL)
VISION_API_KEY = os.environ.get("VISION_API_KEY", API_KEY)
VISION_MAX_SIZE_MB = int(os.environ.get("VISION_MAX_SIZE_MB", "10"))
VISION_MAX_TOKENS = int(os.environ.get("VISION_MAX_TOKENS", "1500"))
VISION_SUPPORTED_FORMATS = tuple(
    o.strip().lower() for o in os.environ.get("VISION_SUPPORTED_FORMATS", "jpg,jpeg,png,webp,bmp,gif").split(",") if o.strip()
)
# VISION_MODEL 留空或设为 auto 时:自动从 Ollama 已拉取模型里挑一个多模态模型顶上,
# 避免"配置写了 llava 但没拉取"导致图片识别直接 404 不可用。
VISION_MODEL_AUTO_FALLBACK = os.environ.get("VISION_MODEL_AUTO_FALLBACK", "true").strip().lower() in (
    "1", "true", "yes", "on")
# 后端启动时若发现本地 Ollama 未运行,后台尝试拉起 `ollama serve`(仅本地地址生效)。
# 现场常绕过 start-all.bat 直接起 uvicorn,漏开 Ollama 会让图片/文本链路一起失效;
# 这里做一次兜底,不需要可设为 false。
VISION_AUTO_START_OLLAMA = os.environ.get("VISION_AUTO_START_OLLAMA", "true").strip().lower() in (
    "1", "true", "yes", "on")
# 已知多模态模型前缀(按此顺序优先匹配;越靠前越优先)
VISION_KNOWN_MODELS = tuple(
    o.strip().lower() for o in os.environ.get(
        "VISION_KNOWN_MODELS",
        "qwen2.5vl,qwen2-vl,minicpm-v,internvl,llava,llama3.2-vision,gemma3,moondream,bakllava",
    ).split(",") if o.strip()
)

# ==================== 服务配置 ====================
# 仅小程序后端 API 一种运行形态;默认监听 0.0.0.0 以便云端部署与真机联调
# (启动脚本 start-api.bat 会显式传 --host/--port)
SERVER_HOST = os.environ.get("SERVER_HOST", "0.0.0.0")

SERVER_PORT = int(os.environ.get("SERVER_PORT", "8000"))

LLM_TIMEOUT = int(os.environ.get("LLM_TIMEOUT", "300"))

LLM_MAX_RETRIES = int(os.environ.get("LLM_MAX_RETRIES", "3"))

# ==================== 后台报告生成配置 ====================
# 报告改为 asyncio.create_task 后台生成(不随 SSE 断开而中断)。
# REPORT_GEN_TIMEOUT: 单次尝试的整体超时(asyncio.wait_for,秒)。
# REPORT_MAX_ATTEMPTS: 最大尝试次数(失败自动重试 1 次)。
REPORT_GEN_TIMEOUT = int(os.environ.get("REPORT_GEN_TIMEOUT", "300"))
REPORT_MAX_ATTEMPTS = int(os.environ.get("REPORT_MAX_ATTEMPTS", "2"))

# ==================== 安全与认证配置 ====================
# JWT 签名密钥(必填,启动时校验非空;生产务必通过环境变量注入)
SECRET_KEY = os.environ.get("SECRET_KEY", "dev-insecure-secret-key-change-in-prod")
JWT_ALG = os.environ.get("JWT_ALG", "HS256")
JWT_TTL_DAYS = int(os.environ.get("JWT_TTL_DAYS", "7"))

# 字段加密主密钥(32 字节 base64,KEK 派生源;生产务必通过环境变量/KMS 注入,绝不入仓入日志)
MASTER_KEY = os.environ.get("MASTER_KEY", "")  # 为空时 dev 模式自动生成(仅开发,重启失效)

# ==================== 微信小程序配置 ====================
WX_APPID = os.environ.get("WX_APPID", "")
WX_SECRET = os.environ.get("WX_SECRET", "")

# code2session 调用基础地址
WX_API_BASE = os.environ.get("WX_API_BASE", "https://api.weixin.qq.com")

# 订阅消息模板:场景 -> 模板 ID,JSON 字符串注入(如 '{"consult_done":"TplIdxxx"}')
# 留空则进入 dev 降级(发信用 mock 返回,不触网)
WX_SUBSCRIBE_TEMPLATES = {}
_WX_SUB_RAW = os.environ.get("WX_SUBSCRIBE_TEMPLATES", "{}")
try:
    WX_SUBSCRIBE_TEMPLATES = json.loads(_WX_SUB_RAW) if isinstance(_WX_SUB_RAW, str) else _WX_SUB_RAW
except Exception:
    WX_SUBSCRIBE_TEMPLATES = {}

# ==================== 用药管理配置 ====================
# 提醒调度总开关。关闭后不启动后台扫描线程,创建方案时也不再排程 ——
# 但「今日待办 / 打卡 / 记录」全部照常可用(它们不依赖调度器)。
MEDICATION_REMINDER_ENABLED = os.environ.get(
    "MEDICATION_REMINDER_ENABLED", "true"
).strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int, low: int, high: int) -> int:
    """读取整型环境变量并夹到合法区间。

    不直接用 int(os.environ[...]):环境变量写错一个字就抛异常,
    会让 config 导入失败 → 整个服务起不来,代价远大于配置本身的价值。
    """
    try:
        v = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, v))


# 后台扫描间隔(秒)
MEDICATION_REMINDER_INTERVAL_SECONDS = _env_int("MEDICATION_REMINDER_INTERVAL_SECONDS", 60, 15, 3600)

# 提前排程的天数窗口(每次补排都覆盖「今天 ~ 今天+horizon」)
MEDICATION_REMINDER_HORIZON_DAYS = _env_int("MEDICATION_REMINDER_HORIZON_DAYS", 7, 1, 30)

# 漏服宽限:时点过后多少分钟内仍算「待服」,超过则计为漏服/已过点
MEDICATION_GRACE_MINUTES = _env_int("MEDICATION_GRACE_MINUTES", 30, 0, 720)

# 订阅消息模板字段映射(不同账号申请的模板字段名不同)。
# 形如 '{"drug":"thing1","time":"time2","tip":"thing3"}',留空用内置默认值。
MEDICATION_SUBSCRIBE_FIELDS = os.environ.get(
    "MEDICATION_SUBSCRIBE_FIELDS", '{"drug":"thing1","time":"time2","tip":"thing3"}'
)

# 小程序码默认落地页(仅 page 路径,不带 query)
WXACODE_DEFAULT_PAGE = os.environ.get("WXACODE_DEFAULT_PAGE", "pages/index/index")

# 小程序码本地兜底开关:
# 微信 /wxa/getwxacodeunlimit 在无凭证(dev)、页面未发布(41030)、IP 未白名单(40164)
# 等情况下拿不到图。开启后由后端用 segno 在本地直接画一张二维码返回,
# 保证开发者工具/PC 端仍能「生成并展示」二维码,不阻塞联调。
WXACODE_LOCAL_FALLBACK = os.environ.get("WXACODE_LOCAL_FALLBACK", "1") not in (
    "0", "false", "False", "no",
)

# 兜底二维码编码内容的基地址(如 http://192.168.1.20:8000,手机与 PC 同一局域网时可用)。
# 配置后兜底码编码 "{PUBLIC_BASE_URL}/invite?token=xxx"(扫码打开落地页看口令+说明);
# 留空则直接编码 token 原文(扫码只能看到一串字符)。
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")

# ==================== CORS 配置 ====================
# 小程序无 CORS 限制,但分享落地页/Web 调试需要;逗号分隔多域名
CORS_ORIGINS = [o.strip() for o in os.environ.get("CORS_ORIGINS", "*").split(",") if o.strip()]

# ==================== 限流配置 ====================
# code2session 登录限流:同一 IP 每分钟最大次数
LOGIN_RATE_LIMIT = int(os.environ.get("LOGIN_RATE_LIMIT", "10"))

# session_key 缓存 TTL(秒),用于解密手机号等 encrypted_data
SESSION_KEY_TTL = int(os.environ.get("SESSION_KEY_TTL", "300"))

# ==================== 紧急症状关键词 ====================
EMERGENCY_KEYWORDS = [
    "胸痛", "胸闷", "呼吸困难", "意识丧失", "昏迷", "大出血",
    "剧烈头痛", "持续高热", "抽搐", "窒息", "心脏骤停",
    "休克", "过敏性休克", "严重创伤", "中毒"
]

# ==================== 语音助手「小医」意图解析(L2) ====================
# 前端 L1 是确定性规则(<5ms),只有 L1 置信度不足时才调 L2(本地 7B)。
# 关闭 L2 后接口直接返回 fallback,前端会退化为「把话送进问诊」,不影响可用性。
ASSISTANT_L2_ENABLED = os.environ.get("ASSISTANT_L2_ENABLED", "true").lower() not in (
    "0", "false", "no", "off",
)
# L2 专用模型。
# ⚠️ 铁律(见 llm_client):换模型必须显式传 model=,否则会静默回退到 CONSULT_MODEL_NAME。
# 意图解析只需"一句话 -> 一个 JSON",用带思维链的问诊模型(huatuo-o1:7b,实测单轮 7.7s)
# 必然打满超时;这里默认指向 3B 指令模型,首字延迟压到 1s 内。
ASSISTANT_LLM_MODEL = os.environ.get("ASSISTANT_LLM_MODEL", "qwen2.5:3b-instruct")
# L2 单次超时(毫秒)。语音指令体感上限,超时即 fallback。
# 必须与前端 L1 超时(miniapp/src/services/assistant/api.ts 的 L2_TIMEOUT_MS)留出余量。
ASSISTANT_LLM_TIMEOUT_MS = int(os.environ.get("ASSISTANT_LLM_TIMEOUT_MS", "3000"))
# 意图 JSON 很短,256 tokens 足够;调大只会拖慢。
ASSISTANT_LLM_MAX_TOKENS = int(os.environ.get("ASSISTANT_LLM_MAX_TOKENS", "256"))
# 每用户每分钟的 L2 调用上限(超限返回 fallback,HTTP 仍 200)
ASSISTANT_RATE_PER_MIN = int(os.environ.get("ASSISTANT_RATE_PER_MIN", "20"))

# ==================== 紧急求助编排 ====================
# 幂等窗口(秒):同一用户在窗口内的重复触发只发一次,避免误触/双击群发家属。
EMERGENCY_DEDUPE_SECONDS = int(os.environ.get("EMERGENCY_DEDUPE_SECONDS", "60"))
# 事件级小时配额:超过直接 429,防止被脚本刷爆短信费用。
EMERGENCY_MAX_PER_HOUR = int(os.environ.get("EMERGENCY_MAX_PER_HOUR", "10"))

# ==================== 短信通道(紧急求助兜底) ====================
# 微信订阅消息是「一次授权一次下发」,家属未授权时会 43101;
# 此时若成员填了手机号,走短信兜底。未配置时逐级降级为「复制求助文案 + 一键拨号」。
SMS_ENABLED = os.environ.get("SMS_ENABLED", "false").lower() not in (
    "0", "false", "no", "off",
)
# null(不发送) / mock(只打日志,联调用) / tencent(腾讯云短信)
SMS_PROVIDER = (os.environ.get("SMS_PROVIDER", "null") or "null").strip().lower()
SMS_SECRET_ID = os.environ.get("SMS_SECRET_ID", "")
SMS_SECRET_KEY = os.environ.get("SMS_SECRET_KEY", "")
SMS_SDK_APP_ID = os.environ.get("SMS_SDK_APP_ID", "")
SMS_SIGN_NAME = os.environ.get("SMS_SIGN_NAME", "")
SMS_TEMPLATE_EMERGENCY = os.environ.get("SMS_TEMPLATE_EMERGENCY", "")
SMS_REGION = os.environ.get("SMS_REGION", "ap-guangzhou")
# 单个用户每小时短信条数上限(按 emergency_events.sms_count 统计)
SMS_RATE_LIMIT_PER_HOUR = int(os.environ.get("SMS_RATE_LIMIT_PER_HOUR", "5"))
# 单次 HTTP 超时(秒)
SMS_TIMEOUT = float(os.environ.get("SMS_TIMEOUT", "5"))
# 模板参数顺序,必须与审核通过的模板变量个数/顺序一致
SMS_TEMPLATE_PARAM_LAYOUT = os.environ.get(
    "SMS_TEMPLATE_PARAM_LAYOUT", "who,symptom,address,time"
)

# ==================== Skill 类工具(.skill 声明式能力) ====================
# 这里的"工具"特指由 .skill 文件声明、入参与出参固定格式的能力(如天气查询),
# 与 react/tools.py 里的内置控制动作(kb_search/finish/ask_user)是两套概念。
# 默认关闭:本轮只提供声明、发现、调用与结果处理的参考骨架,不接入问诊主链路。
ENABLE_SKILL_TOOLS = os.environ.get("ENABLE_SKILL_TOOLS", "false").strip().lower() in (
    "1", "true", "yes", "on",
)
SKILL_MANIFEST_DIR = os.environ.get(
    "SKILL_MANIFEST_DIR", os.path.join(_app_dir, "skills", "manifests")
)
SKILL_CACHE_DIR = os.environ.get(
    "SKILL_CACHE_DIR", os.path.join(_app_dir, "data", "skill_cache")
)
# 外部来源配置(JSON 字符串);为空时 CLI 会尝试读取 skills/sources.json
SKILL_SOURCES_JSON = os.environ.get("SKILL_SOURCES_JSON", "")
# 单次 HTTP 工具调用超时(毫秒)与展示文本上限
SKILL_HTTP_TIMEOUT_MS = int(os.environ.get("SKILL_HTTP_TIMEOUT_MS", "5000"))
SKILL_MAX_RESULT_CHARS = int(os.environ.get("SKILL_MAX_RESULT_CHARS", "2000"))
# 全局 host 允许列表(逗号分隔);为空时只用每个 .skill 自己声明的 allowed_hosts
SKILL_ALLOWED_HOSTS = os.environ.get("SKILL_ALLOWED_HOSTS", "")
# 接入模式:
#   A = 触发词确定性直调(命中即执行,零 LLM),在 consult 的 question 分支之前
#   B = Planner 自主选择 skill.* 工具(复用 ReAct 循环,受步数/时间预算约束)
SKILL_MODE_A = os.environ.get("SKILL_MODE_A", "true").strip().lower() in (
    "1", "true", "yes", "on",
)
SKILL_MODE_B = os.environ.get("SKILL_MODE_B", "true").strip().lower() in (
    "1", "true", "yes", "on",
)
# 用户说"当地天气"但尚未接入定位服务时的演示默认地点;留空则不做兜底,
# 由 Planner 走 ask_user 向用户追问城市。真实部署应改为从用户资料/定位服务注入。
SKILL_DEFAULT_LOCATION = os.environ.get("SKILL_DEFAULT_LOCATION", "").strip()