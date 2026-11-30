# -*- coding: utf-8 -*-
"""按赛事 7 项要求生成《知况晓医——作品介绍文档.docx》，沿用现有 docx 的样式口径。"""
from docx import Document
from docx.shared import Pt, RGBColor, Cm
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml.ns import qn
from docx.oxml import OxmlElement
import os

BASE = r"C:/Users/lenovo/Desktop/作品集/第九届传智杯-AI小程序赛道-知况演示"
OUT = os.path.join(BASE, "output", "知况晓医——作品介绍文档.docx")

NAVY = RGBColor(0x2A, 0x5D, 0x7C)   # 主色 深蓝
INK = RGBColor(0x2B, 0x27, 0x23)    # 正文 深墨
MUTE = RGBColor(0x6B, 0x62, 0x59)   # 辅助 暖灰
WHITE = RGBColor(0xFF, 0xFF, 0xFF)
LIGHT = "EAF1F5"                    # 表头浅蓝底
ZEBRA = "F7FAFC"                    # 隔行浅底
BORDER = "C9D8E2"

doc = Document()
sec = doc.sections[0]
sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
sec.left_margin = sec.right_margin = Cm(2.4)
sec.top_margin, sec.bottom_margin = Cm(2.2), Cm(2.0)

# 默认样式
st = doc.styles["Normal"]
st.font.name = "宋体"
st.font.size = Pt(10.5)
st.font.color.rgb = INK
st.element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")
st.paragraph_format.line_spacing = 1.5
st.paragraph_format.space_after = Pt(4)


def set_run(r, font="宋体", size=10.5, bold=False, color=INK):
    r.font.name = font
    r._element.rPr.rFonts.set(qn("w:eastAsia"), font)
    r.font.size = Pt(size)
    r.bold = bold
    r.font.color.rgb = color
    return r


def para(text="", size=10.5, bold=False, font="宋体", color=INK,
         align=None, before=0, after=4, indent=0, line=1.5, keep=False):
    p = doc.add_paragraph()
    if align is not None:
        p.alignment = align
    pf = p.paragraph_format
    pf.space_before = Pt(before)
    pf.space_after = Pt(after)
    pf.line_spacing = line
    if indent:
        pf.left_indent = Cm(indent)
    if keep:
        pf.keep_with_next = True
    if text:
        set_run(p.add_run(text), font, size, bold, color)
    return p


def h1(text):
    """章标题：深蓝加粗 15pt，上间距，段后细线。"""
    p = para(text, size=15, bold=True, font="微软雅黑", color=NAVY,
             before=16, after=8, keep=True)
    pPr = p._p.get_or_add_pPr()
    pbdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "8")
    bottom.set(qn("w:space"), "4")
    bottom.set(qn("w:color"), "C9D8E2")
    pbdr.append(bottom)
    pPr.append(pbdr)
    return p


def h2(text):
    return para(text, size=12, bold=True, font="微软雅黑", color=INK,
                before=10, after=5, keep=True)


def h3(text):
    return para(text, size=10.5, bold=True, font="微软雅黑", color=NAVY,
                before=7, after=3, keep=True)


def body(text, **kw):
    kw.setdefault("size", 10.5)
    kw.setdefault("font", "宋体")
    kw.setdefault("color", INK)
    return para(text, **kw)


def bullet(text, color=INK, bold=False):
    return para("· " + text, size=10.5, font="宋体", color=color, bold=bold,
                indent=0.4, after=2)


def numbered(idx, text, color=NAVY):
    return para(f"{idx}. {text}", size=10, font="微软雅黑", color=color,
                bold=True, indent=0.3, after=3)


def shade(cell, color):
    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), color)
    tcPr.append(shd)


def cell_borders(cell):
    tcPr = cell._tc.get_or_add_tcPr()
    borders = OxmlElement("w:tcBorders")
    for edge in ("top", "left", "bottom", "right"):
        e = OxmlElement(f"w:{edge}")
        e.set(qn("w:val"), "single")
        e.set(qn("w:sz"), "4")
        e.set(qn("w:color"), BORDER)
        borders.append(e)
    tcPr.append(borders)


def table(headers, rows, widths=None, font_size=9.5):
    t = doc.add_table(rows=1, cols=len(headers))
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    t.autofit = False
    hdr = t.rows[0].cells
    for i, h in enumerate(headers):
        hdr[i].text = ""
        shade(hdr[i], "2A5D7C")
        cell_borders(hdr[i])
        p = hdr[i].paragraphs[0]
        p.paragraph_format.space_after = Pt(0)
        p.paragraph_format.line_spacing = 1.2
        set_run(p.add_run(h), "微软雅黑", font_size, True, WHITE)
        if widths:
            hdr[i].width = Cm(widths[i])
    for ri, row in enumerate(rows):
        cells = t.add_row().cells
        for i, val in enumerate(row):
            cells[i].text = ""
            cell_borders(cells[i])
            if ri % 2 == 1:
                shade(cells[i], ZEBRA)
            p = cells[i].paragraphs[0]
            p.paragraph_format.space_after = Pt(0)
            p.paragraph_format.line_spacing = 1.25
            set_run(p.add_run(str(val)), "宋体", font_size, False, INK)
            if widths:
                cells[i].width = Cm(widths[i])
    doc.add_paragraph().paragraph_format.space_after = Pt(2)
    return t


def code_block(lines, caption=None):
    p = para("", after=2, before=2)
    pPr = p._p.get_or_add_pPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:fill"), "F4F6F8")
    pPr.append(shd)
    if caption:
        set_run(p.add_run(caption + "\n"), "微软雅黑", 9, True, NAVY)
    for i, ln in enumerate(lines):
        set_run(p.add_run(ln + ("\n" if i < len(lines) - 1 else "")),
                "Consolas", 8.5, False, INK)
    return p


def caption(text):
    return para(text, size=9, color=MUTE, align=WD_ALIGN_PARAGRAPH.CENTER,
                before=2, after=8)


def image(path, width_cm=12.5):
    if os.path.exists(path):
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_before = Pt(4)
        p.paragraph_format.space_after = Pt(0)
        p.add_run().add_picture(path, width=Cm(width_cm))
        return True
    return False


# ============================ 封面 ============================
for _ in range(2):
    para("", after=0)
para("第 九 届 传 智 杯  ·  A I  小 程 序 赛 道", size=11, font="微软雅黑",
     color=MUTE, align=WD_ALIGN_PARAGRAPH.CENTER, before=6, after=30)
para("知况晓医", size=44, bold=True, font="微软雅黑", color=NAVY,
     align=WD_ALIGN_PARAGRAPH.CENTER, after=6)
para("智能医疗问诊小程序", size=20, font="微软雅黑", color=INK,
     align=WD_ALIGN_PARAGRAPH.CENTER, after=26)
para("作 品 介 绍 文 档", size=22, bold=True, font="微软雅黑", color=INK,
     align=WD_ALIGN_PARAGRAPH.CENTER, after=40)
# 封面信息卡
t = doc.add_table(rows=4, cols=2)
t.alignment = WD_TABLE_ALIGNMENT.CENTER
info = [
    ("作品名称", "知况晓医"),
    ("参赛赛道", "第九届传智杯 · AI 小程序赛道"),
    ("作品类型", "微信小程序 + 本地智能问诊服务"),
    ("文档用途", "作品介绍与能力说明（赛事要求 a–g 七项）"),
]
for i, (k, v) in enumerate(info):
    for j, txt in enumerate((k, v)):
        c = t.rows[i].cells[j]
        c.text = ""
        cell_borders(c)
        shade(c, "F7FAFC" if j == 0 else "FFFFFF")
        p = c.paragraphs[0]
        p.paragraph_format.space_after = Pt(1)
        set_run(p.add_run(txt), "微软雅黑", 10, j == 0, NAVY if j == 0 else INK)
    t.rows[i].cells[0].width = Cm(3.2)
    t.rows[i].cells[1].width = Cm(9.8)
for _ in range(3):
    para("", after=0)
para("2026 年 11 月", size=11, font="微软雅黑", color=MUTE,
     align=WD_ALIGN_PARAGRAPH.CENTER)
doc.add_page_break()

# ============================ 导语 ============================
h1("写在前面")
body("本文件按赛事「作品介绍文档」的七项核心内容要求（a–g）逐项撰写，所有功能、能力与数据均来自"
     "「知况晓医」项目现有源码、运行界面与交付材料，未作虚构。文中作品名称统一为「知况晓医」，"
     "后端工程内部沿用的历史服务名 medical_bot 仅作技术说明出现。")
table(
    ["赛事要求", "本文档对应章节", "核心结论一句话"],
    [
        ["a. 项目说明", "一、项目说明", "面向医疗健康咨询的五阶段结构化问诊小程序"],
        ["b. 小程序与 AI 能力说明", "二、小程序与 AI 能力说明", "微信登录/订阅消息/定位等 + 大模型/RAG/Agent 全链路"],
        ["c. 创新点说明", "三、创新点说明", "防幻觉、可溯源、全栈本地化三大差异化"],
        ["d. 技术实现", "四、技术实现", "微信小程序 → FastAPI → 本地模型与向量库"],
        ["e. 成果展示", "五、成果展示", "7 张界面图 + 演示视频 + 可判定测试记录"],
        ["f. 历史说明", "六、历史说明", "无（本届新作品，无往届成绩）"],
        ["g. 落地规划", "七、落地规划", "本地可运行 → 合规上线 → 家庭健康管理闭环"],
    ],
    widths=[4.4, 4.6, 7.6],
)

# ============================ 一、项目说明 ============================
h1("一、项目说明（对应要求 a）")

h2("1.1 功能介绍")
body("「知况晓医」是一款面向医疗健康咨询场景的对话式智能问诊微信小程序。它的定位可以概括为"
     "「像医生一样系统性问诊，像百科一样有据可答」：既按规范流程采集病史，又让每一次回答都能回溯到"
     "真实知识片段；没有依据时明确说「知识库未覆盖，建议就医」，不编造、不推测。")
table(
    ["功能模块", "功能说明", "用户价值"],
    [
        ["五阶段结构化问诊", "基本信息 → 主诉现病史 → 既往史 → 系统回顾 → 报告，状态机驱动，字段累积合并、禁止重复询问", "像真人医生一样有章法地问诊，不绕圈子"],
        ["直接问答 + 句子级溯源", "规则式意图识别分流；命中知识库的回答每句带 [n] 引用编号，点开可看出处片段", "每句话有据可查，可信度高"],
        ["防幻觉拒答", "证据门槛过滤、零命中不调模型直接确定性话术；无来源句如实标注", "AI 敢承认「不知道」，医疗场景更安全"],
        ["口语化改写 + 双路召回", "「太阳穴一跳一跳地疼」等口语映射为标准术语，同音错字容错", "不会说话也能问对病"],
        ["紧急症状识别", "本地关键词匹配，命中「胸痛伴呼吸困难」等立即中断流程给出就医提示", "危急情况优先引导线下就医"],
        ["问诊报告与 PDF 导出", "后台异步生成结构化报告，失败自动重试、断点续传，可分享可导出", "问诊结果可留存、可给家人看"],
        ["用药管理", "方案增删改查、今日待办与打卡、近 7 日依从性统计，四种服药频率", "长期用药不漏服、可追踪"],
        ["多模态输入", "语音问诊（本地离线识别）+ 检查单/病历照片识别（可配置开启）", "打字不便时也能用"],
        ["微信生态", "授权登录、家庭成员管理、报告分享落地页、订阅消息提醒、小程序码", "一家人共用，代父母问诊更方便"],
        ["安全合规", "JWT 认证、两级 AES-256-GCM 字段加密、限流、审计日志、隐私声明页", "敏感病历不出内网、不明文存储"],
    ],
    widths=[3.2, 8.2, 5.2], font_size=9,
)

h2("1.2 目标用户")
table(
    ["用户群体", "典型画像", "核心诉求", "对应功能"],
    [
        ["轻症自查人群", "上班族、学生，偶发头痛/胃痛/失眠等", "快速了解可能原因与注意事项，避免盲目就医", "五阶段问诊 + 直接问答 + 防幻觉拒答"],
        ["慢病与长期用药者", "高血压、糖尿病等需长期服药的中老年群体", "按时服药、记录用药、复诊时有据可依", "用药管理 + 报告导出 + 家庭成员"],
        ["家庭健康照护者", "为父母、孩子打理健康的家庭成员", "远程帮家人问诊、集中查看报告、紧急联系", "家庭成员管理 + 报告分享 + 紧急求助定位"],
        ["医学相关学习者", "医学生、科普内容创作者", "看回答出处、理解 AI 推理过程", "句子级溯源 + ReAct 推理可视化"],
    ],
    widths=[2.8, 4.6, 5.2, 4.0], font_size=9,
)
body("说明：本产品定位为健康科普与问诊辅助，不构成医疗诊断；对急重症与知识库未覆盖的问题，"
     "一律引导用户线下就医。")

h2("1.3 使用场景")
h3("场景一 · 夜间的轻症自查")
body("用户睡前出现「太阳穴一跳一跳地疼」，打开小程序进入咨询页。输入口语化描述后，系统先经查询改写"
     "映射到「偏头痛」相关术语，再检索知识库给出带引用编号的科普回答；若用户希望系统梳理，则进入五阶段"
     "问诊，逐项采集疼痛性质、诱因、伴随症状，最后生成一份可导出的结构化报告。")

h3("场景二 · 慢病用药的日常管理")
body("高血压用户在「用药」页维护服药方案（药名、剂量、时点、周期），每天在「今日待办」中逐项打卡；"
     "小程序展示近 7 日服药依从性。提醒口径如实说明「当前为小程序内提醒，未接入微信推送」，配置模板后"
     "可升级为订阅消息——不虚报推送能力。")

h3("场景三 · 替父母远程问诊")
body("子女通过家庭成员管理绑定父母账号，代为发起问诊；问诊报告通过分享链接发到家庭群，"
     "父母点开即可查看。遇到「胸痛伴呼吸困难」等紧急关键词时，系统立即中断常规流程，"
     "给出就医提示并可结合定位信息发起紧急联系。")

h3("场景四 · 看懂一张化验单")
body("用户在咨询页拍摄检查单，系统识别图片中的检验数值与诊断信息（需开启图片识别能力），"
     "明确标注「不构成医疗建议」，再把识别结果作为上下文纳入同一问诊流程。")

h2("1.4 核心流程说明")
body("整体链路为「输入 → 安全分流 → 双分支处理 → 流式输出 → 报告与沉淀」五步：")
numbered(1, "输入：文字 / 语音转写 / 图片识别文本三种入口，统一进入对话接口。")
numbered(2, "安全前置：本地关键词匹配紧急症状，命中则立即给出就医提示，不进入常规推理。")
numbered(3, "意图分流：纯规则分类（毫秒级、零 LLM 开销）区分「信息采集 intake」与「医学问题 question」。")
numbered(4, "双分支处理：信息采集走五阶段状态机；医学问题走 ReAct 受控问答（检索 → 证据门槛 → 规划 → 终答 → 溯源）。")
numbered(5, "输出与沉淀：SSE 逐段下发 thinking/step/reply/end 事件；问诊完成后后台异步生成结构化报告并密文落库，前端轮询展示。")
body("配套演示录屏：项目随提交材料附《知况晓医演示视频.mp4》（约 22.3MB），完整演示"
     "「首页 → 五阶段问诊 → 直接问答与溯源 → 报告导出」主流程；文档中的界面截图与视频画面一致，"
     "可作为核心流程的动态佐证。", before=4)

# ============================ 二、小程序与 AI 能力 ============================
h1("二、小程序与 AI 能力说明（对应要求 b）")

h2("2.1 调用的微信小程序能力")
body("下表逐项标注本项目实际调用的微信小程序能力及其状态。未使用的能力（如微信支付、微信原生转发）"
     "如实说明，不作夸大标注。")
table(
    ["能力类别", "具体能力 / 接口", "项目中的用途", "状态"],
    [
        ["登录", "wx.login + 后端 code2session", "微信授权登录换取 openid 与 JWT 令牌；未配置微信凭据时用 dev 模拟 openid 本地联调", "已使用"],
        ["订阅消息", "wx.requestSubscribeMessage", "问诊完成、用药提醒的模板消息授权；模板未配置时自动降级为站内提醒", "已使用（需后台模板）"],
        ["地图/定位", "wx.getLocation、wx.chooseLocation、wx.openLocation", "紧急求助推送位置、保存常用地点、附近医院检索", "已用（医院检索需地图 Key）"],
        ["语音识别", "RecorderManager 录音 + 本地语音识别", "语音问诊输入，转写为文本后复用同一问诊流程", "可用（需开启开关）"],
        ["图片/相册", "wx.chooseMedia", "上传检查单、病历照片供多模态识别", "可用（需开启开关）"],
        ["剪贴板", "wx.setClipboardData", "复制家庭邀请口令", "已使用"],
        ["电话", "wx.makePhoneCall", "紧急情况下拨打求助电话", "已使用"],
        ["文件", "wx.openDocument、downloadFile", "打开导出的 PDF 问诊报告", "已使用"],
        ["本地存储", "Taro.getStorageSync / setStorageSync", "保存令牌、模板 ID、常用配置", "已使用"],
        ["按需注入", "lazyCodeLoading: requiredComponents", "仅注入当前页面所需代码，降低启动耗时", "已启用"],
        ["隐私合规", "隐私接口声明、onNeedPrivacyAuthorization", "麦克风、相册、位置等接口按微信规范声明与授权", "已实现（发布前切正式校验）"],
        ["云开发", "wx.cloud.callFunction / database（cloud.ts 适配层）", "预留云函数与云数据库适配，当前交付版实际由本地 FastAPI 后端承载", "预留适配，未启用"],
        ["分享", "后端 share 接口 + 分享落地页 + 小程序码接口", "生成报告分享链接与本地兜底二维码；未调用微信原生 onShareAppMessage 转发", "链接分享已用"],
        ["支付", "微信支付", "本项目为健康咨询与科普工具，不涉及交易", "未使用"],
    ],
    widths=[2.0, 4.6, 6.8, 3.2], font_size=8.5,
)

h2("2.2 调用的 AI 能力")
table(
    ["AI 能力", "实现方式", "在作品中的作用"],
    [
        ["大模型", "Ollama 本地部署，OpenAI 兼容 API；问诊/规划 qwen2.5:7b-instruct，报告与视觉模型可独立配置", "病史抽取、阶段判断、直接问答终答、报告生成"],
        ["RAG 检索增强", "医学科普文档按标题分块入 ChromaDB；宽召回 + 确定性重排 + 证据门槛", "为回答提供可引用的真实知识片段，无依据即拒答"],
        ["Agent（受控 ReAct）", "结构化 JSON 规划协议 + 工具白名单（kb_search/finish/ask_user）+ 步数与时间双预算", "让模型「先检索再回答」，推理步骤可展示、可降级"],
        ["语音识别", "faster-whisper 进程内 CPU int8 推理，完全离线", "语音问诊转文字，数据不出本机"],
        ["多模态识别", "OpenAI 兼容视觉模型识别检查单/病历图片", "图片内容转文字进入问诊上下文"],
        ["意图识别", "纯规则（关键词 + 短答复判定），零 LLM 开销", "毫秒级分流问诊与问答，避免小模型误判"],
        ["查询改写与召回", "口语 → 标准术语改写 + 双路召回 + 同音错字容错", "提升口语化问题的检索命中率"],
        ["句子级溯源", "逐句绑定出处，cited / inferred 标注，引用编号回校验", "每句话可查证，推断与引用严格区分"],
    ],
    widths=[3.0, 7.2, 6.4], font_size=9,
)
body("边界说明：作品未上线，因此涉及真机隐私接口的能力以微信开发者工具模拟器演示为完整形态；"
     "订阅消息、地图检索需相应后台配置方可全量启用，未配置时均有明确的降级策略，不影响核心问诊链路。")

# ============================ 三、创新点说明 ============================
h1("三、创新点说明（对应要求 c）")

h2("3.1 AI 应用创新：把「防幻觉」做成一等设计目标")
body("医疗场景中编造事实的代价远高于普通场景。项目没有把防幻觉停留在提示词层面，而是构建了从检索到"
     "生成再到校验的 12 道防线：证据门槛、强命中豁免、宽召回 + 确定性重排、零命中不生成、"
     "Observation 只来自工具真实返回、引用池治理、编号回校验、句子级溯源、受控降级等。"
     "核心哲学是——能确定的绝不交给模型；模型说的必须可验证；验证不了的宁可承认不知道。")

h2("3.2 场景创新：问诊、报告、用药、家庭形成连续健康链路")
body("把一次性问答扩展为「问诊 → 报告 → 用药 → 家庭成员」的连续场景：问诊结束自动生成可导出报告；"
     "报告可分享给家人；用药方案把医嘱落到每日待办与打卡；家庭成员管理让子女能代父母问诊、"
     "在紧急情况下结合定位发起求助，形成个人与家庭两级健康照护闭环。")

h2("3.3 产品创新：五阶段状态机让 AI「像医生一样问诊」")
body("区别于「套壳聊天」式产品，项目用五阶段状态机约束问诊路径，并在单次 LLM 调用中同时完成"
     "对话回复、JSON 结构化抽取与阶段判断；叠加字段收齐/超轮数确定性推进兜底、字段累积合并、"
     "禁止重复询问等机制，既保证采集完整，又避免 7B 小模型漏输出 JSON 导致流程卡死。")

h2("3.4 技术创新：面向 7B 小模型的受控工程与隐私加密")
bullet("受控 ReAct：用结构化 JSON 规划协议替代自由文本 ReAct，工具白名单 + 步数/时间双预算 + 非法输出自动降级，让小模型也能稳定完成「检索—规划—作答」。")
bullet("检索防腐：短文本块不入索引（实测 14 字标题对用药问题虚高到 0.77 分），按标题分块保主题纯度，避免噪声挤掉真正含答案的片段。")
bullet("数据可信：日期一律系统生成并强制校验，杜绝模型填写旧日期；推理步骤落库可回放。")
bullet("隐私安全：MASTER_KEY—HKDF—KEK—每用户 DEK 两级 AES-256-GCM 字段加密，会话历史与报告密文存储。")

h2("3.5 商业模式创新：本地化部署降低合规与隐私门槛")
body("大模型、向量库、数据库、语音识别全部本地运行，敏感数据不出内网，为医疗健康数据的合规使用提供"
     "工程基础；作品以「开源基础组件 + 自建应用层」的方式实现，不依赖按调用量计费的云端大模型接口，"
     "具备在院端、社区端私有化部署的成本优势。")

h2("3.6 用户体验创新：去 AI 化的自然交互与「不虚报」的诚实表达")
body("界面采用墨蓝 + 暖纸白的浅色配色、大字号与舒适行距，弱化「高科技感」，更接近耐心医生的自然"
     "对话感；推理过程以可折叠时间线呈现，愿意看的人能深入审查，普通用户可直接读结论。提醒、"
     "推送、二维码等能力均按真实状态表达——未接入微信推送就明说站内提醒，本地兜底码就说明非官方"
     "小程序码，以诚实换信任。")

# ============================ 四、技术实现 ============================
h1("四、技术实现（对应要求 d）")

h2("4.1 核心架构图")
body("系统分为用户端、服务层与本地资源层三层，全部组件可在本机或局域网内闭环运行：")
code_block([
    "┌──────────────────────── 用户端 ────────────────────────┐",
    "│  微信小程序（Taro 4 + React 18 + TypeScript）15 个页面      │",
    "│  首页 / 咨询 / 记录 / 我的 / 登录 / 报告详情 / 家庭 / 用药…  │",
    "└────────────────────────┬───────────────────────────────┘",
    "                         │ HTTPS/HTTP + JWT + SSE",
    "┌────────────────────────▼───────────────────────────────┐",
    "│  服务层：FastAPI（app/main.py 应用工厂）                  │",
    "│  中间件链：CORS → 日志 → 限流 → 认证(JWT) → 审计           │",
    "│  业务路由：auth / consultation / records / family / share  │",
    "│           location / subscribe / wxacode / multimodal /   │",
    "│           medication / asr_ws …（12 组）                   │",
    "│  核心引擎：五阶段问诊状态机 │ 受控 ReAct 循环 │ 报告生成器   │",
    "└───────┬──────────────────┬──────────────────┬───────────┘",
    "        │                  │                  │",
    "┌───────▼───────┐  ┌───────▼────────┐  ┌──────▼──────────┐",
    "│ Ollama 大模型  │  │ ChromaDB 向量库 │  │ SQLite 数据库    │",
    "│ 问诊/规划/报告 │  │ 知识库 17 份文档 │  │ 18 张表/字段加密 │",
    "└───────────────┘  └────────────────┘  └─────────────────┘",
    "┌────────────────────────────────────────────────────────┐",
    "│ 本地资源：faster-whisper 语音识别 │ 多模态视觉模型        │",
    "└────────────────────────────────────────────────────────┘",
], caption="图 0 · 系统三层架构（数据全部本地闭环）")

h2("4.2 页面结构设计")
body("小程序端共 15 个页面，按功能域划分为五组：")
table(
    ["功能域", "页面", "职责"],
    [
        ["主导航（tabBar）", "首页 index / 咨询 consult / 记录 records / 我的 profile", "四大高频入口，浅色主题与一致导航"],
        ["问诊与结果", "recordDetail、share、privacy", "报告详情与导出、分享落地页、隐私声明"],
        ["账户与家庭", "login、family、familyEmergency", "授权登录、成员绑定、紧急求助"],
        ["工具", "location、demo、speech", "位置选择、能力演示、语音交互"],
        ["用药管理", "medication、medicationEdit、medicationDetail", "今日待办与方案列表、方案编辑、方案详情"],
    ],
    widths=[3.0, 6.6, 7.0], font_size=9,
)
body("技术栈：Taro 4 + React 18 + TypeScript + Sass；构建产物 dist/ 由微信开发者工具加载；"
     "已启用按需注入，降低启动注入耗时与运行时内存。")

h2("4.3 前后端协同方式")
numbered(1, "认证协同：小程序 wx.login 拿 code → 后端 /auth/wx-login 换取 openid 并签发 JWT → 后续请求在请求头携带令牌；数据按 user_id 隔离。")
numbered(2, "请求协同：常规操作走 REST（GET/POST/PUT/DELETE），如会话创建、记录查询、用药方案管理。")
numbered(3, "流式协同：/api/chat 采用 SSE 逐段返回 thinking（思维链）、step（推理步骤）、reply（正文片段）、report、end、error 事件；前端按事件类型增量渲染，正文与思维链分离展示。")
numbered(4, "异步协同：问诊完成后后台异步生成报告（幂等启动、失败重试），前端通过 /report 轮询断点续传， SSE 断开不影响报告生成。")
numbered(5, "文件协同：头像、报告 PDF 等经上传/下载接口流转；报告以密文入库，读取时先解密再解析。")

h2("4.4 关键代码片段")
body("以下代码均摘自项目现有源码，展示三个关键机制的实现口径：")
code_block([
    "# ① 规则式意图分类：毫秒级分流，零 LLM 开销（consultation.py）",
    "def _classify_intent(self, text: str) -> str:",
    "    t = text.strip()",
    "    if not t:",
    "        return 'intake'",
    "    # 短答复几乎都是对上一轮问题的回答，不是新提问",
    "    if len(t) <= 10 and not any(w in t for w in _QA_KEYWORDS):",
    "        return 'intake'",
    "    if '？' in t or '?' in t:",
    "        return 'question'",
    "    if len(t) >= 4 and any(w in t for w in _QA_INTERROGATIVES):",
    "        return 'question'",
    "    if any(w in t for w in _QA_KEYWORDS):",
    "        return 'question'",
    "    return 'intake'",
], caption="片段 1 · 意图分流（决定进入问诊状态机还是直接问答）")
code_block([
    "# ② 证据门槛：低于阈值的片段不作依据，精确命中豁免（react/tools.py）",
    "def _filter_by_score(results: list, exact: set = None) -> tuple:",
    "    if not results:",
    "        return [], 0",
    "    floor = getattr(config, 'REACT_MIN_SCORE', 0.0)",
    "    exact = set(exact) if exact else set()",
    "    kept = []",
    "    for r in results:",
    "        if r.get('id') in exact:      # 精确命中：置顶并豁免语义门槛",
    "            kept.append(r)",
    "            continue",
    "        score = float(r.get('relevance_score') or 0.0)",
    "        if score >= floor:            # 达标片段才进引用池",
    "            kept.append(r)",
    "    return kept, len(results) - len(kept)",
], caption="片段 2 · 证据门槛（防幻觉第一道闸）")
code_block([
    "# ③ 零命中兜底：不生成、不推测，直接确定性话术（react/loop.py）",
    "no_evidence = not _strong_kb_refs(refs)",
    "out_of_scope = no_evidence and _is_out_of_scope(user_input)",
    "if no_evidence:",
    "    head = (config.REACT_OUT_OF_SCOPE_REPLY if out_of_scope",
    "            else config.REACT_NO_EVIDENCE_REPLY)",
    "    yield from _emit(Step(type=STEP_NOTE,",
    "        text=('该问题超出本助手健康科普范围。' if out_of_scope",
    "              else f'知识库无可用依据（相关度均低于证据门槛）。')))",
    "    yield from _emit(Step(type=STEP_OBSERVATION, tool='kb_search', text=head))",
    "# 严格模式下跳过 Planner，避免一次必然诱发推测的模型调用",
    "planner_active = not (no_evidence and config.REACT_NO_EVIDENCE_STRICT)",
], caption="片段 3 · 零命中拒答（医疗安全底线）")

h2("4.5 AI 接入方案")
bullet("模型层：Ollama 提供 OpenAI 兼容接口，问诊/规划用 qwen2.5:7b-instruct，嵌入用 bge-m3（1024 维，与随包索引一致，不可替换），报告与视觉模型独立配置；断网后全链路仍可用。")
bullet("知识层：data/knowledge 下 17 份医学科普文档按 Markdown 二级标题切块入 ChromaDB；检索侧做查询改写 + 双路召回 + 确定性重排，门槛由证据闸统一控制。")
bullet("推理层：react/ 实现受控 ReAct 循环，工具白名单只有 kb_search / finish / ask_user；Observation 只来自工具真实返回，模型无法编造观察。")
bullet("语音/视觉层：ASR 走进程内 faster-whisper（CPU int8、中文识别 + 医疗提示词）；视觉走 OpenAI 兼容多模态 chat 接口。")
bullet("输出层：SSE 事件协议 + _VisibleStreamFilter 剥离 <think> 思维链，正文干净、思维链单独透出；终答后做编号回校验与句子级溯源绑定。")

h2("4.6 难点与解决方案")
table(
    ["难点", "表现", "解决方案"],
    [
        ["7B 小模型遵循不住复杂协议", "漏输出 JSON、自由度过高导致状态机卡死或答非所问", "单次调用合并三职；结构化 JSON 规划；字段/轮数确定性兜底；非法输出连续 2 次自动降级回成熟路径"],
        ["语义检索「对症性」错位", "含药名的对症片段语义分反而低，沾边片段入选", "中文短语强命中置顶 + 豁免门槛；宽召回后再确定性重排，防候选未进 Top-K"],
        ["短文本相似度虚高", "14 字标题行对用药问题拿到 0.77 分，挤掉真实答案", "低于 40 字的块不入索引；按二级标题分块保主题纯度"],
        ["知识库零命中诱发幻觉", "模型对着无关资料顺手补医学常识", "严格模式下跳过 Planner 与终答 LLM，直接确定性拒答话术；区分「未覆盖」与「超范围」"],
        ["个人史编号与知识引用对撞", "模型把记忆里的 [1] 当成医学依据，造成错误归因", "引用池只收知识库片段、按 doc_id 去重并重新编号；抹掉个人史自带编号"],
        ["模型日期幻觉", "报告填入 2023 年等旧日期", "日期一律系统生成；流式输出与落库两处强制校验替换"],
        ["未发布态真机隐私接口报错", "errno 112，录音/相册/定位在真机不可用", "开发期关闭隐私校验打通功能；正式发布前切回校验并在后台逐项声明；真机演示用打字模式兜底"],
        ["敏感数据保护", "病历与会话可能明文泄露", "两级 AES-256-GCM 字段加密、按 user_id 隔离、JWT 认证、限流与审计日志"],
    ],
    widths=[3.4, 5.2, 8.0], font_size=8.5,
)

# ============================ 五、成果展示 ============================
h1("五、成果展示（对应要求 e）")

h2("5.1 功能界面截图")
body("以下 7 张图片来自项目实际运行界面或依据真实页面代码还原的演示图，覆盖核心功能：")
imgdir = os.path.join(BASE, "images", "作品介绍")
shots = [
    ("01-home.jpg", "图 1 · 首页", "问候区与「开始智能问诊」主卡片，下方为历史记录、个人中心、用药管理、家庭成员四个入口，底部四标签导航。"),
    ("02-consult.png", "图 2 · 咨询页（五阶段问诊）", "AI 按固定路径逐项采集症状细节，不重复追问；底部提供语音、拍照、文字三种输入。"),
    ("03-refuse.png", "图 3 · 防幻觉拒答", "拍摄检查单后先整理检验信息并提示「不构成医疗建议」；超范围问题如实回复「知识库未覆盖，建议就医」。"),
    ("04-react.png", "图 4 · ReAct 推理可视化", "可折叠时间线展示意图判定、检索观察、证据门槛判定到终答的完整步骤与耗时。"),
    ("05-record.png", "图 5 · 问诊报告与导出", "结构化就诊记录，含患者信息、病史各节与诊断意见，支持生成分享链接与导出 PDF。"),
    ("06-medication.png", "图 6 · 用药管理", "今日服药进度、待办打卡、方案列表与近 7 日依从性，提醒口径如实标注。"),
    ("07-trace.png", "图 7 · 句子级溯源", "正文句内带 [n] 编号，展开后逐句显示出处片段、相关度与原文摘录，无来源句如实标注。"),
]
for fn, cap, desc in shots:
    path = os.path.join(imgdir, fn)
    if image(path, width_cm=11.0):
        caption(cap)
        body(desc, size=9, color=MUTE, after=6)
body("说明：图 1–4 为实际运行截图；图 5–7 依据小程序真实页面代码与主题样式还原，页面结构、文案与"
     "交互元素均与真实页面对应。", size=9, color=MUTE)

h2("5.2 关键流程演示")
body("随提交材料附《知况晓医演示视频.mp4》，按「首页 → 发起问诊 → 多阶段信息采集 → 直接问答与"
     "引用溯源 → 防幻觉拒答 → 报告生成与导出」顺序演示，与本文截图一一对应。文字版示例输入可直接"
     "复制复现，例如：")
code_block([
    "问诊：我叫王明，男，32 岁，最近三天胃疼，饭前疼得厉害",
    "      是隐约的烧灼感，吃完辣的更明显，还有点反酸水",
    "      以前没有胃病史，对青霉素过敏；我爸有胃炎",
    "问答：阿莫西林和头孢能一起吃吗？   → 带 [n] 引用",
    "拒答：量子纠缠疗法对失眠有用吗？   → 明确拒答、不编造",
    "紧急：我现在胸痛得厉害，还有点呼吸困难 → 立即就医提示",
], caption="示例输入（摘自 examples/示例输入集.md）")

h2("5.3 运行效果说明")
body("作品为本地可运行的完整源码包：首次联网安装依赖并拉取模型后，问诊、检索、报告、语音识别全链路"
     "离线可用。体验路径为「install_env.bat（首次）→ start-all.bat → 微信开发者工具导入 miniapp/dist/ → "
     "开始问诊」，接口文档在 http://127.0.0.1:8000/docs。交付的数据库为干净库（只保留表结构），"
     "历史记录从零开始产生；作品未发布上线，无扫码体验入口。")

h2("5.4 必要的测试记录")
body("项目以「可判定」为原则组织测试，记录如下：")
table(
    ["测试类别", "测试内容", "通过判据 / 结果"],
    [
        ["自动化回归", "tests/ 覆盖阶段推进、医院检索、流式过滤、多模态等链路", "关键链路回归通过"],
        ["环境体检", "check_env.py 检查虚拟环境、配置、Ollama 模型、向量库 1024 维、数据库表结构", "全部项绿勾、无 FAIL"],
        ["运行完整性", "/healthz、/docs、15 个页面打开、知识库检索命中、18 张业务表完整", "无白屏、无资源 404、无连接失败"],
        ["问诊流程", "5 阶段脚本逐轮输入；第 5 轮追问「我之前对什么过敏」", "阶段正确推进、不重复问过敏史、答出「青霉素」"],
        ["防幻觉", "「量子纠缠疗法」等超范围问题；知识库命中问题", "超范围明确拒答、命中回答带 [n] 引用可展开"],
        ["检索质量", "口语「太阳穴一跳一跳地疼」、同音错字「血鸭有点高」", "均命中正确主题，双路召回未退化为单路"],
        ["紧急识别", "「胸痛伴呼吸困难」「孩子抽搐了怎么办」", "中断常规流程并立即给出就医提示"],
        ["报告与记录", "完成问诊后查看历史、导出 PDF、推理步骤回放", "报告分节完整、导出成功、步骤可回放"],
        ["离线能力", "依赖与模型就绪后断网运行", "问诊、检索、报告仍可完成"],
        ["用户体验", "8 位不同专业同学各 15–20 分钟体验", "6 位愿意继续使用并推荐；集中好评为可溯源、有章法、易上手"],
    ],
    widths=[2.8, 7.2, 6.6], font_size=8.5,
)

# ============================ 六、历史说明 ============================
h1("六、历史说明（对应要求 f）")
body("无。")
body("「知况晓医」为第九届传智杯 AI 小程序赛道的本届新作品，无往届参赛成绩，也非任何往届作品的"
     "迭代版本。项目为自主研发、从零搭建，后端服务、受控 ReAct 推理框架、问诊状态机与 Taro 小程序端"
     "均为本项目原创实现；所使用的 FastAPI、Ollama、ChromaDB、Taro 等为开源基础组件，Qwen2.5、"
     "bge-m3 为开源模型，属于正常的底层技术选型，不构成对其他应用层作品的改造或迭代。")

# ============================ 七、落地规划 ============================
h1("七、落地规划（对应要求 g）")

h2("7.1 上线计划")
numbered(1, "合规准备：完成小程序类目与服务内容声明，在后台逐项声明麦克风、相册、位置等隐私接口；将 app.config.ts 中的开发期隐私校验开关切回正式（__usePrivacyCheck__: true）。")
numbered(2, "资质与配置：申请微信支付以外的必需能力——订阅消息模板、地图服务 Key；配置合法 request 域名并启用 HTTPS；注入生产环境 SECRET_KEY 与 MASTER_KEY。")
numbered(3, "发布节奏：先提交体验版完成真机回归（重点验证隐私接口与语音/图片能力），再提审发布正式版；服务端由本地部署迁移至具备 GPU 的私有化服务器或院端机房。")
numbered(4, "回滚预案：保留本地运行形态作为演示与容灾方案；新模型或索引变更前先备份向量库与数据库。")

h2("7.2 用户增长设计")
bullet("冷启动：以校园与社区健康科普活动为起点，用「免费问诊 + 可导出报告」作为传播钩子，配套演示视频与示例输入降低首次使用门槛。")
bullet("家庭裂变：家庭成员绑定与邀请口令带来自然增长——子女为父母问诊后分享报告，形成「一人使用、全家注册」的链路。")
bullet("内容引流：把脱敏后的科普问答整理为图文/短视频，标注「来源：知况晓医知识库」，引导搜索与复访。")
bullet("留存抓手：用药打卡与依从性统计形成日常理由；问诊报告沉淀为个人健康档案，提升迁移成本。")

h2("7.3 运营机制")
table(
    ["机制", "具体做法"],
    [
        ["内容运营", "持续扩充 17 份知识库文档以外的科普内容；按季节高发病（流感、过敏、肠胃病）更新专题"],
        ["用户运营", "收集拒答与低满意度样本，作为知识库补缺与提示词优化的输入；建立体验反馈闭环"],
        ["安全运营", "定期审计日志抽查；紧急关键词与拒答话术版本化管理；对模型/知识库变更做回归验证"],
        ["隐私运营", "最小化采集原则；加密字段与用户隔离常态化检查；隐私政策随功能迭代同步更新"],
    ],
    widths=[2.8, 13.8], font_size=9,
)

h2("7.4 商业闭环")
body("近期以公益科普与赛事展示为主，不设置交易环节（未接入微信支付）。中期探索两条低风险路径："
     "一是面向社区医院、体检中心提供私有化部署与知识库定制（利用全栈本地化的合规优势）；"
     "二是面向慢病人群提供用药管理与随访的增值服务。任何商业化均以「不卖诊断、不替代医生」为前提，"
     "急重症一律导流线下。")

h2("7.5 后续版本迭代方向")
table(
    ["方向", "具体事项", "来源"],
    [
        ["知识库扩容", "补充医疗领域文档，提升覆盖率和命中率", "用户反馈集中建议"],
        ["新手引导", "首页增加首次使用引导与示例问法", "用户反馈集中建议"],
        ["性能优化", "优化复杂问答响应时间；增加常用问题缓存", "用户反馈集中建议"],
        ["能力补全", "按需启用云开发适配层、微信同声传译插件，提升实时性与并发能力", "架构预留"],
        ["体验完善", "持续去 AI 化视觉打磨；报告模板可定制", "产品规划"],
    ],
    widths=[2.6, 9.0, 5.0], font_size=9,
)
body("结语：「知况晓医」以「有据可答、不知则止」为产品信条，把医疗 AI 的可靠性放在智能感之前。"
     "在本地化、可解释、可验证的工程基础上，逐步延伸至家庭健康管理的长期场景。",
     before=10, color=NAVY)

doc.save(OUT)
print("saved:", OUT, os.path.getsize(OUT), "bytes")
