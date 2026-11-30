# 离线使用设置指南

## 问题诊断

如果你在离线环境下使用医学问诊智能体时遇到"无法回答"的问题，通常是因为以下组件缺失：

1. **Ollama 未安装** - 本地 AI 推理引擎
2. **模型文件缺失** - 需要下载 AI 模型（问诊 `qwen2.5:7b-instruct` + 嵌入 `bge-m3`）
3. **Ollama 服务未启动** - 后台服务未运行

> 提示：评审/新机器的完整安装请用 `install_env.bat`（含虚拟环境、依赖、`.env` 密钥、模型、数据库），本页为纯离线设置补充说明。

## 解决方案

### 方法一：自动设置（推荐）

1. 运行离线设置脚本：
   ```bash
   python setup_offline.py
   ```

   这个脚本会自动：
   - 下载 Ollama Windows 安装程序
   - 检查 Ollama 是否已安装
   - 下载所需的 AI 模型
   - 启动 Ollama 服务

2. 如果 Ollama 未安装，脚本会提示你运行下载的安装程序：
   ```bash
   installer\OllamaSetup.exe
   ```

3. 安装完成后重新运行设置脚本：
   ```bash
   python setup_offline.py
   ```

### 方法二：手动设置

#### 1. 安装 Ollama

- 下载 Ollama Windows 安装程序：https://ollama.ai/download
- 运行安装程序
- 确保安装路径添加到系统环境变量

#### 2. 下载所需模型

打开命令提示符，运行：
```bash
ollama pull qwen2.5:7b-instruct
ollama pull bge-m3
```
（`bge-m3` 为 1024 维嵌入模型，与随包向量索引一致，**不可替换**；报告模型默认跟随主模型，如需独立配置见 `.env.example`。）

#### 3. 启动 Ollama 服务

```bash
ollama serve
```

#### 4. 运行后端 API

```bash
start-api.bat
```

## 验证安装

1. 检查 Ollama 是否安装成功：
   ```bash
   ollama --version
   ```

2. 检查模型是否下载成功：
   ```bash
   ollama list
   ```

3. 测试 Ollama API：
   ```bash
   curl http://localhost:11434/api/tags
   ```

## 常见问题

### Q: 启动时提示"Ollama 安装包不存在"
A: 运行 `python setup_offline.py` 下载必要的组件

### Q: 提示"无法连接到 AI 服务"
A: 1. 确保 Ollama 已安装
   2. 确保 Ollama 服务正在运行 (`ollama serve`)
   3. 检查模型是否已下载 (`ollama list`)

### Q: 模型下载很慢或失败
A: 可以尝试：
   1. 使用更小的指令模型，如 `qwen2.5:3b-instruct`（先 `ollama pull qwen2.5:3b-instruct`）
   2. 在项目根目录 `.env` 中修改 `CONSULT_MODEL_NAME` / `REPORT_MODEL_NAME`（改后重启服务生效）
   3. 在有网络的环境下下载，然后按 `models/模型文件说明.md` 离线导入

### Q: 双击 bat 后提示找不到 node
A: `一键同步IP.bat` 依赖 Node.js（仅真机调试需要），到 https://nodejs.org/ 安装 LTS 版并加入 PATH。

## 目录结构说明

设置完成后，项目目录应包含：

```
（项目根目录）/
├── installer/
│   └── OllamaSetup.exe          # Ollama 安装程序（首次联网下载，交付包不含）
├── models/                      # 模型文件说明（模型本体由 Ollama 管理）
├── data/
│   ├── medical.db              # 患者数据库
│   ├── chroma_db/              # 知识库向量索引
│   └── knowledge/              # 医学知识文档
├── app/                         # FastAPI 后端（主程序在 app/main.py）
├── miniapp/dist/                # 小程序已编译产物
├── install_env.bat / .py        # 一键环境安装
├── start-all.bat                # 一键启动
├── setup_offline.py            # 离线设置脚本
└── .env.example / config.py     # 配置模板 / 配置项定义
```

## 离线环境部署

要将系统部署到完全离线的环境：

1. 在有网络的环境下运行 `install_env.bat`（或 `python install_env.py`），并事先安装好 Ollama
2. 将整个项目目录复制到目标机器（模型本体在 Ollama 的模型目录，需一并迁移或离线导入）
3. 确保目标机器 Ollama 已安装且模型就绪
4. 运行 `start-all.bat` 一键启动（或 `start-api.bat` 仅启动后端 API）

## 性能优化

对于配置较低的机器，可以在项目根目录 `.env` 中调整（改后重启服务生效）：

```bash
# 使用更小、无思维链的指令模型（需先 ollama pull）
CONSULT_MODEL_NAME=qwen2.5:3b-instruct
REPORT_MODEL_NAME=qwen2.5:3b-instruct

# 增加超时时间（秒）
LLM_TIMEOUT=300

# 减少输出长度与检索数量
MAX_TOKENS=2048
SEARCH_TOP_K=3
```

> 注意：嵌入模型 `EMBEDDING_MODEL=bge-m3` / `EMBEDDING_DIMENSION=1024` 是硬约束，不可更换，否则与随包向量索引维度不匹配、RAG 失效。