# 🚀 医学问诊智能体 - 快速开始指南

## 🎯 一句话总结

这是一个可以完全离线运行的 AI 医学问诊系统，通过 5 阶段对话收集患者信息并生成标准医学报告。

## ⚡ 30秒快速开始

### 如果是第一次使用：
1. 双击运行 **`install_env.bat`**（创建虚拟环境、装依赖、生成 `.env` 密钥、拉取 AI 模型、初始化数据库）
2. 等待设置完成（首次需联网，模型较大）
3. 双击运行 **`start-all.bat`**（自动体检 → 启动服务 → 打开接口文档）
4. 浏览器打开 http://127.0.0.1:8000/docs 确认服务就绪

### 如果已经设置过：
1. 双击运行 **`start-all.bat`**
2. 打开 http://127.0.0.1:8000/docs 确认服务就绪

> 备用方式：仅需启动后端时可用 `start-api.bat`；仅重建离线环境时用 `setup_offline.bat`（详见 `OFFLINE_SETUP.md`）。

## 📋 详细步骤

### 第一步：环境安装（仅首次需要）

```bash
# 方法1：使用批处理文件（推荐）
双击运行: install_env.bat

# 方法2：命令行运行
python install_env.py
# 跳过模型拉取（离线导入见 models/模型文件说明.md）：
python install_env.py --skip-pull
```

**安装过程包括：**
- ✅ 创建 Python 虚拟环境 `.venv`
- ✅ 安装 `requirements.txt` 依赖（失败自动切换清华镜像）
- ✅ 生成 `.env`（随机 `MASTER_KEY` / `SECRET_KEY`，重启不再变化）
- ✅ 检查 Ollama 服务，缺失时尝试自动拉起，并拉取所需模型
- ✅ 初始化 SQLite 数据库 `data/medical.db`

### 第二步：启动后端

```bash
# 方法1：使用批处理文件（推荐，含体检+自动打开文档）
双击运行: start-all.bat

# 方法2：仅启动后端 API
双击运行: start-api.bat

# 方法3：命令行运行
.venv\Scripts\python -m uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000
```

### 第三步：使用系统

1. 打开接口文档确认服务已就绪：**http://127.0.0.1:8000/docs**（健康检查 `/healthz`）
2. 用微信开发者工具导入 `miniapp/dist/` 目录即可预览（`dist/` 为已编译产物，无需重新构建；修改 `miniapp/src` 后才需 `cd miniapp && npm run build:weapp`）
3. 按提示完成 5 阶段问诊并查看生成的医学报告

## 🔧 系统要求

### 最低配置
- **操作系统**: Windows 10/11（一键脚本为 Windows 批处理；手动方式亦支持 Linux/macOS）
- **内存**: 8GB RAM
- **存储**: 10GB 可用空间
- **Python**: 3.9+（安装时勾选 Add to PATH）

### 推荐配置
- **内存**: 16GB+ RAM
- **存储**: SSD 硬盘
- **CPU**: 4核以上处理器

## 🎯 核心功能

### 5阶段智能问诊
1. **基本信息** - 姓名、性别、年龄、主诉
2. **现病史** - 症状详情、时间、诱因等
3. **既往史** - 相关病史、个人史、家族史
4. **系统回顾** - 针对性系统检查
5. **报告生成** - 完整医学报告

### 智能功能
- 🤖 **AI 对话** - 自然的医患对话体验
- 🔍 **知识库检索** - 基于医学知识的智能分析（句子级溯源）
- 📊 **历史记录** - 患者就诊历史追踪
- 🚨 **紧急提醒** - 自动检测紧急症状
- 📋 **标准报告** - 专业医学报告生成，支持 PDF 导出

## 🛠️ 常见问题

### Q: 启动时提示"Ollama 未安装"或"无法连接 AI 服务"
A: 先安装 Ollama（https://ollama.com/download），再运行 `install_env.bat`；确认 `ollama list` 中有 `qwen2.5:7b-instruct` 与 `bge-m3`。

### Q: 提示"端口被占用"
A: 关闭占用 8000 端口的程序，或修改 `start-all.bat` / `start-api.bat` 中 uvicorn 的 `--port` 参数（同时同步小程序 `miniapp/src/config/index.ts` 的接口地址）。排查命令：`netstat -ano | findstr :8000`。

### Q: AI 响应很慢
A: 1. 确保使用 SSD 2. 关闭其他程序 3. 显式配置无思维链的指令模型（见下条）

### Q: 如何更换 AI 模型
A: 修改项目根目录 `.env` 中的 `MODEL_NAME` / `CONSULT_MODEL_NAME` / `REPORT_MODEL_NAME`（三处一起改），并先 `ollama pull <模型名>`，改后重启服务。注意嵌入模型 `bge-m3`（1024 维）不可更换，否则与随包向量索引维度不匹配。

## 📁 项目结构

```
（项目根目录）/
├── install_env.bat / install_env.py       # 一键环境安装 ⭐
├── start-all.bat                          # 一键启动（体检+服务+文档）⭐
├── start-api.bat                          # 仅启动后端 API
├── setup_offline.bat / setup_offline.py   # 离线环境设置（备用）
├── 一键体检.bat / check_env.py            # 环境体检与自动修复
├── 一键同步IP.bat                         # 真机调试同步局域网 IP
├── .env.example                           # 配置模板（首次生成 .env）
├── config.py                              # 配置项（均可用 .env 覆盖）
├── app/                                   # FastAPI 后端
├── data/
│   ├── medical.db                         # 患者数据
│   ├── chroma_db/                         # 知识库向量索引
│   └── knowledge/                         # 医学知识文档
├── miniapp/                               # 微信小程序：src 源码 + dist 已编译产物
└── requirements.txt                       # 依赖清单
```

## 🔍 验证系统状态

运行环境体检（8 项，全绿即就绪；`--fix` 可自动修复可修复项）：
```bash
双击: 一键体检.bat
# 或命令行
python check_env.py
python check_env.py --fix
```

体检覆盖：Python 版本、`.venv`、核心依赖、`.env` 与密钥、数据库、知识库、Ollama 服务与模型、小程序构建产物。

## 📚 相关文档

- [启动说明.md](启动说明.md) - 评审一键启动（先看这一页）
- [体验说明.md](体验说明.md) - 可体验范围与验收标准
- [README.md](README.md) - 完整项目说明
- [OFFLINE_README.md](OFFLINE_README.md) - 完整离线使用指南
- [OFFLINE_SETUP.md](OFFLINE_SETUP.md) - 详细设置说明
- [TROUBLESHOOTING.md](TROUBLESHOOTING.md) - 故障排除
- [OFFLINE_STATUS.md](OFFLINE_STATUS.md) - 功能状态报告

## 🚨 重要提醒

- 🔒 **数据安全** - 所有数据本地存储，不上传云端
- ⚠️ **医疗 disclaimer** - AI 分析仅供参考，不能替代医生诊断
- 🚑 **紧急情况** - 如遇紧急症状请立即就医
- 📞 **技术支持** - 查看 TROUBLESHOOTING.md 获取帮助

## 🎉 开始使用

1. 首次运行 `install_env.bat` 安装环境（已装过可跳过）
2. 运行 `start-all.bat` 一键启动
3. 打开 http://127.0.0.1:8000/docs 确认服务就绪，再用微信开发者工具导入 `miniapp/dist/` 开始问诊
