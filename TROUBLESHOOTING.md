# 故障排除指南

> 排查入口：任何启动问题先双击 `一键体检.bat`（或 `python check_env.py`），8 项全绿即就绪；带 `[FAIL]` 的项自带处理提示。带 `--fix` 可自动修复可修复项（`python check_env.py --fix`）。

## 安装 / 启动脚本问题

### 0. 双击 bat 后闪退，或提示找不到 python / node
- 确认 Python 3.9+ 已安装且勾选 Add to PATH（`where python` 有输出）；`.venv` 未生成时先运行 `install_env.bat`。
- `一键同步IP.bat`、`miniapp/build-weapp.bat` 需要 Node.js（仅真机调试/小程序构建时用），到 https://nodejs.org/ 安装 LTS 版并加入 PATH。
- bat 为中文 Windows 批处理：`install_env.bat`/`start-all.bat` 等用系统默认 GBK 代码页（勿在其中加 `chcp 65001`）；`一键同步IP.bat`/`build-weapp.bat` 使用 UTF-8，二者编码不同属正常设计。

### 0b. `install_env.bat` 报安装未完成
- 查看窗口上方 `[错误]` 输出；常见为网络导致依赖或模型拉取失败（依赖会自动切换清华镜像重试）。
- 模型拉取失败时可按提示用 `python install_env.py --skip-pull` 跳过，再按 `models/模型文件说明.md` 离线导入。

## 常见错误及解决方案

### 1. "无法连接到 AI 服务" 或 "AI 服务暂时不可用"

**可能原因：**
- Ollama 未安装
- Ollama 服务未启动
- 所需模型未下载
- 网络连接问题（离线环境）

**解决方案：**
1. 首次请双击 `install_env.bat` 完成一键安装（含 Ollama 模型拉取）
2. 手动检查 Ollama 安装：`ollama --version`
3. 启动 Ollama 服务：`ollama serve`
4. 拉取所需模型：`ollama pull qwen2.5:7b-instruct`、`ollama pull bge-m3`
5. 双击 `一键体检.bat` 查看具体是哪一项未就绪（`--fix` 可自动修复）

### 2. "Ollama 安装包不存在"
**原因：** 交付包不附带 `installer/OllamaSetup.exe`，首次需联网下载或自行安装。

**解决方案：**
1. 到 https://ollama.com/download 下载安装（推荐）；
2. 或在联网环境运行 `python setup_offline.py`，它会把安装程序下载到 `installer/OllamaSetup.exe`。
3. 安装后重新运行 `install_env.bat`。

### 3. 模型下载失败或很慢

**解决方案：**
1. 优先使用低延迟指令模型（在 `.env` 中设置，三处一起改并先 `ollama pull`）：
   ```bash
   # .env（改后重启服务生效）
   CONSULT_MODEL_NAME=qwen2.5:3b-instruct
   REPORT_MODEL_NAME=qwen2.5:3b-instruct
   # 如内存紧张，MODEL_NAME 也一并改为同名
   ```
2. 在有网络的环境下下载模型，然后按 `models/模型文件说明.md` 离线导入
3. 增加超时时间（`.env`，单位秒）：
   ```bash
   LLM_TIMEOUT=300
   ```

### 4. 内存不足错误

**解决方案：**
1. 使用更小的模型
2. 关闭其他占用内存的程序
3. 增加虚拟内存

### 5. 端口被占用

**错误信息：** `Error: Address already in use`

**解决方案：**
1. 修改启动脚本里的端口参数（`start-all.bat` / `start-api.bat`）：将 `uvicorn ... --port 8000` 的 `8000` 改为其他端口（如 8080）。注意：`.env` 的 `SERVER_PORT` 对脚本启动方式不生效，因为命令行 `--port` 优先。
2. 同步修改小程序接口地址 `miniapp/src/config/index.ts`（模拟器默认 `http://127.0.0.1:8000`），重新构建 `dist/` 后生效。
3. 查找并关闭占用端口的程序：
   ```bash
   netstat -ano | findstr :8000
   taskkill /PID <进程ID> /F
   ```

### 6. ChromaDB 初始化失败

**解决方案：**
1. 删除 data/chroma_db 目录重新初始化
2. 确保有足够的磁盘空间
3. 检查文件权限

### 7. 前端页面无法加载

**解决方案：**
1. 确保使用正确的 URL：http://localhost:8000
2. 检查防火墙设置
3. 尝试使用 127.0.0.1:8000

## 日志分析

### 修改日志级别
应用工厂在 `app/main.py`（根目录无 `main.py`）。若需临时开启 DEBUG，可在该文件 configure 处调整日志级别，或用环境变量/启动参数控制（以 `app/main.py` 实际实现为准）。健康检查接口 `/healthz` 返回 `{"status":"ok","mode":"miniapp-api"}` 表示服务正常。

### 常见日志信息解读

- `[INFO] Ollama 已安装` - Ollama 检测成功
- `[INFO] LLM 客户端已初始化` - AI 客户端初始化成功
- `[WARNING] Ollama 不可用` - Ollama 未安装或未运行
- `[ERROR] LLM 调用失败` - AI 服务调用失败

## 性能优化

### 降低资源占用

1. **减少历史记录长度**（consultation.py）：
   ```python
   history=self.conversation_history[-3:]  # 只保留最近3条
   ```

2. **减少知识库检索数量**（`.env`，改后重启服务生效）：
   ```bash
   SEARCH_TOP_K=3
   ```

3. **增加 LLM 超时时间**（`.env`）：
   ```bash
   LLM_TIMEOUT=180
   ```

### 提高响应速度

1. 使用本地 SSD 存储
2. 增加系统内存
3. 使用更小的模型版本

## 离线环境特殊注意事项

### 1. 确保所有依赖都已安装

```bash
pip install -r requirements.txt
```

### 2. 预下载所有必要组件

- Ollama 安装程序
- AI 模型文件
- 知识库文档

### 3. 测试离线功能

1. 断开网络连接
2. 启动系统
3. 进行完整的问诊流程测试

### 4. 备份重要数据

定期备份以下目录：
- `data/medical.db` - 患者数据
- `data/chroma_db/` - 知识库
- `data/knowledge/` - 知识文档

## 联系支持

如果以上方法都无法解决问题：

1. 收集日志信息
2. 记录错误发生的具体步骤
3. 检查系统配置（Python版本、内存大小等）
4. 尝试在另一台机器上复现问题

## 快速恢复方案

如果系统完全无法启动：

1. 删除 `__pycache__` 目录
2. 删除 `data/chroma_db` 目录（会丢失知识库）
3. 重新运行初始化：
   ```bash
   python init_db.py
   python init_knowledge.py
   ```
4. 重新启动系统