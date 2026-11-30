# 医学问诊智能体 - 离线使用完整指南

## 📋 项目概述

这是一个基于 AI 的医学问诊系统，通过 5 阶段对话收集患者信息并生成标准医学报告。支持完全离线运行。

## 🚀 快速开始

### 方案一：一键启动（推荐）

1. **首次使用** - 一键安装环境（虚拟环境、依赖、`.env` 密钥、模型、数据库）：
   ```bash
   # 运行批处理文件（推荐）
   install_env.bat
   # 或命令行（跳过模型拉取：加 --skip-pull）
   python install_env.py
   ```

2. **日常使用** - 一键启动（自动体检 → 启动服务 → 打开接口文档）：
   ```bash
   start-all.bat
   # 或仅启动后端：
   start-api.bat
   # 或命令行
   .venv\Scripts\python -m uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000
   ```

3. **访问系统**：
   打开接口文档确认服务就绪：http://127.0.0.1:8000/docs

### 方案二：手动设置

#### 1. 安装 Ollama
- 下载：https://ollama.ai/download
- 安装并添加到系统 PATH
- 验证安装：`ollama --version`

#### 2. 下载模型
```bash
ollama pull qwen2.5:7b-instruct
ollama pull bge-m3
```
（`bge-m3` 1024 维嵌入模型不可替换；报告模型默认跟随主模型。）

#### 3. 启动服务
```bash
ollama serve
```

#### 4. 运行后端 API
```bash
start-api.bat
```

## 📁 项目结构

```
（项目根目录）/
├── app/                        # FastAPI 后端（主程序 app/main.py）
├── react/                      # ReAct 受控推理包
├── setup_offline.py            # 离线环境设置脚本
├── install_env.py              # 一键环境安装脚本
├── check_env.py                # 环境体检脚本
├── config.py                   # 配置定义（均可用 .env 覆盖）
├── .env.example                # 配置模板（首次生成 .env）
├── consultation.py             # 问诊逻辑（5阶段状态机）
├── llm_client.py               # AI 客户端
├── knowledge_base.py           # 知识库管理
├── database.py                 # 数据库操作
├── report_generator.py         # 报告生成
├── requirements.txt            # 依赖包
├── data/
│   ├── medical.db              # 患者数据库
│   ├── chroma_db/              # 知识库向量数据库
│   └── knowledge/              # 医学知识文档
├── static/
│   └── avatars/                # 小程序头像上传存储（运行时生成）
├── miniapp/dist/               # 小程序已编译产物（开发者工具直接导入）
├── models/                     # 模型文件说明
├── install_env.bat             # Windows 一键安装脚本
├── start-all.bat               # Windows 一键启动脚本
├── start-api.bat               # Windows 仅启动后端脚本
├── setup_offline.bat           # Windows 离线设置脚本
├── 一键体检.bat                # Windows 环境体检脚本
├── 一键同步IP.bat              # Windows 真机调试同步 IP 脚本
├── OFFLINE_SETUP.md            # 离线设置详细指南
├── TROUBLESHOOTING.md          # 故障排除指南
└── README.md                   # 完整项目说明
```

## 🔧 配置说明

### 关键配置项（项目根目录 `.env`，改后需重启服务）

以下为交付模板 `.env.example` 采用的值，首次运行 `install_env.bat` 会自动生成 `.env` 并填入随机密钥：

```bash
# AI 模型配置
API_BASE_URL=http://127.0.0.1:11434/v1       # Ollama 默认地址
MODEL_NAME=deepseek-r1:8b                     # chat() 默认回退值（正常路径不触发）
CONSULT_MODEL_NAME=qwen2.5:7b-instruct        # 问诊/问答模型（无思维链、低延迟）
REPORT_MODEL_NAME=qwen2.5:7b-instruct         # 报告生成模型
EMBEDDING_MODEL=bge-m3                        # 嵌入模型（1024 维，不可改）
EMBEDDING_DIMENSION=1024

# 生成参数
MAX_TOKENS=4096
DEFAULT_TEMPERATURE=0.3
LLM_TIMEOUT=300

# 路径配置（一般无需改动，默认在项目 data 下）
# DB_PATH=data/medical.db
# CHROMA_PATH=data/chroma_db
# KNOWLEDGE_DIR=data/knowledge
```

> 完整变量清单与说明见 `.env.example`；配置定义见 `config.py`（所有项均可用环境变量覆盖）。

### 性能优化配置

对于低配置机器，建议在 `.env` 中调整（改后重启服务生效）：

```bash
# 使用更小、无思维链的指令模型（需先 ollama pull）
CONSULT_MODEL_NAME=qwen2.5:3b-instruct
REPORT_MODEL_NAME=qwen2.5:3b-instruct

# 增加超时时间（秒）
LLM_TIMEOUT=300

# 减少资源占用
MAX_TOKENS=2048
SEARCH_TOP_K=3
```

> `EMBEDDING_MODEL=bge-m3` / `EMBEDDING_DIMENSION=1024` 为硬约束，勿改。

## 📚 5阶段问诊流程

1. **基本信息收集** - 姓名、性别、年龄、主诉
2. **现病史详询** - 症状详情、时间、诱因等
3. **既往史询问** - 相关病史、个人史、家族史
4. **系统回顾** - 针对性系统检查
5. **报告生成** - 生成完整医学报告

## 🛠️ 离线环境要求

### 最低配置
- **操作系统**: Windows 10/11（一键脚本为 Windows 批处理；手动方式亦支持 Linux / macOS）
- **内存**: 8GB RAM（推荐 16GB）
- **存储**: 10GB 可用空间
- **Python**: 3.9+（安装时勾选 Add to PATH）

### 推荐配置
- **内存**: 16GB+ RAM
- **存储**: SSD 硬盘
- **CPU**: 4核以上

## 🚨 紧急功能

系统会自动检测以下紧急症状并提醒就医：
- 胸痛、胸闷
- 呼吸困难
- 意识丧失、昏迷
- 大出血
- 剧烈头痛
- 持续高热
- 抽搐、窒息
- 心脏骤停、休克

## 📊 数据管理

### 患者数据
- 存储位置：`data/medical.db`
- 格式：SQLite 数据库
- 包含：患者信息、问诊记录、诊断报告

### 知识库
- 存储位置：`data/chroma_db`
- 格式：ChromaDB 向量数据库
- 支持：语义搜索、相似病例检索

### 数据备份
Windows（CMD）示例：
```bat
copy data\medical.db backup_medical_%date:~0,4%%date:~5,2%%date:~8,2%.db
xcopy /E /I /Y data\chroma_db backup_chroma\
```
Linux / macOS 示例：
```bash
cp data/medical.db backup_medical_$(date +%Y%m%d).db
cp -r data/chroma_db/ backup_chroma_$(date +%Y%m%d)/
```

## 🔒 安全说明

- 所有数据本地存储，不上传云端
- AI 分析仅供参考，不能替代医生诊断
- 系统包含免责声明
- 紧急症状会自动提醒就医

## 🐛 常见问题

### Q: 启动时提示"无法连接到 AI 服务"
A: 双击 `一键体检.bat` 查看具体失败项；确认 Ollama 已安装并运行、模型已拉取（`ollama list` 应有 `qwen2.5:7b-instruct` 与 `bge-m3`）；首次请运行 `install_env.bat`。

### Q: 模型下载很慢
A: 先拉取更小的指令模型 `qwen2.5:3b-instruct`，并在 `.env` 中设置 `CONSULT_MODEL_NAME` / `REPORT_MODEL_NAME`（改后重启服务生效）；或按 `models/模型文件说明.md` 离线导入。

### Q: 内存不足
A: 1. 关闭其他程序 2. 使用更小模型 3. 增加虚拟内存

### Q: 端口被占用
A: 修改 `start-all.bat` / `start-api.bat` 中 uvicorn 命令的 `--port` 参数（如 `--port 8080`），并同步修改小程序 `miniapp/src/config/index.ts` 的接口地址后重新构建。`.env` 的 `SERVER_PORT` 对脚本启动方式不生效（命令行 `--port` 优先）。排查：`netstat -ano | findstr :8000`。

## 📞 技术支持

1. 查看 `TROUBLESHOOTING.md` 故障排除指南
2. 检查日志输出（控制台显示）
3. 确保 Ollama 服务正常运行
4. 验证模型是否正确下载

## 🔄 更新维护

### 更新知识库
```bash
python init_knowledge.py
```

### 更新数据库结构
```bash
python init_db.py
```

### 添加新的医学知识文档
1. 将 `.txt` 或 `.md` 文件放入 `data/knowledge/`
2. 运行：`python init_knowledge.py`

## 📝 免责声明

本系统仅供学习和参考使用：
- AI 分析结果可能存在偏差
- 不能替代医生的面诊和正式诊断
- 如有不适请及时就医
- 本系统不承担因使用产生的任何后果

---

**开始使用：**
1. 首次运行 `install_env.bat` 一键安装环境（已装过可跳过）
2. 运行 `start-all.bat` 一键启动（含体检、启动服务、打开文档）
3. 打开 http://127.0.0.1:8000/docs 确认服务就绪（小程序端用微信开发者工具导入 `miniapp/dist/`）

**遇到问题：**
- 双击 `一键体检.bat` 自查，详见 `TROUBLESHOOTING.md`
- 需要重建离线环境时运行 `install_env.bat` 或 `python install_env.py`