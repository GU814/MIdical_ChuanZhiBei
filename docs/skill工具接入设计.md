# Skill 类工具接入设计（`.skill` 声明式能力）

> 状态：**设计方案 + 最小参考骨架**。本轮不改现有问诊/ReAct 主链路；`ENABLE_SKILL_TOOLS` 默认 `false`。
>
> 术语澄清：本文的“工具”**只指 skill 类能力**（如“查看当地天气”），即由 `.skill` 文件声明、有固定入参与出参格式、可被模型选择并调用的能力。它不同于现有 `react/tools.py` 里的 `kb_search / finish / ask_user`——后者是写死在 Python 里的**内置控制动作**，继续保留，不混为一谈。

---

## 0. 设计边界

| 类型 | 例子 | 声明位置 | 是否纳入本次设计 |
|---|---|---|---|
| 内置控制动作 | `kb_search`、`finish`、`ask_user` | `react/tools.py:30-39` | 否，保持原样 |
| Skill 类工具 | 天气查询、快递查询、日历 | `skills/manifests/*.skill` | **是** |
| 泛化软件功能 | 页面跳转、录音、用药提醒 | 既有路由/服务 | 否 |

目标：让“用户说一句 → 系统找到对应 skill → 按固定格式传参 → 调用 → 按固定格式收结果 → 回复用户”这条链路可声明、可发现、可复用、可外部供给。

---

## 1. 总体架构

```mermaid
flowchart LR
  U[用户话语] --> M{Skill 触发匹配}
  M -->|命中| D[Skill Dispatcher]
  M -->|未命中| E[现有问诊/ReAct 链路]
  P[Planner 选择 skill.*] --> D
  D --> R[Skill Registry\n声明/发现/版本/白名单]
  R --> X[SkillExecutor\n参数校验/超时/调用]
  X --> S[外部 HTTP 或本地静态数据]
  S --> V[输出 Schema 校验 + 模板渲染]
  V --> O[SkillResult 固定信封]
  O --> F[Observation / SSE / 前端展示]
```

两条触发模式并存：

- **模式 A（推荐，确定性优先）**：在 `consultation.py` 的 `_classify_intent` **之前**做 skill 触发词匹配。像“北京天气怎么样”这类明确请求直接进 Dispatcher，不浪费一次 LLM，也不会被误判成医疗问题走知识库零命中兜底。
- **模式 B（模型自主选择）**：把已启用 skill 的工具描述符注入现有 ReAct Planner 的可用工具清单；Planner 输出 `{"name":"skill.weather.local","args":{...}}` 后由 Dispatcher 执行。适合多 skill、语义模糊或需要组合的场景。

两种模式共用同一个 Registry、Executor 和 `SkillResult`，因此“声明一次，处处可用”。

---

## 2. `.skill` 清单：固定格式

文件扩展名固定为 `.skill`，内容用 YAML（JSON 也是合法 YAML，可直接解析）。顶层字段固定如下：

| 字段 | 必填 | 类型 | 说明 |
|---|---|---|---|
| `schema_version` | 是 | string | 清单协议版本，当前 `"1.0"` |
| `id` | 是 | string | 全局唯一，小写字母/数字/点/横线，如 `weather.local` |
| `name` | 是 | string | 展示名，如“查询当地天气” |
| `version` | 是 | string | 语义化版本，如 `1.0.0` |
| `description` | 是 | string | 给 Planner 看的一句话说明 |
| `triggers` | 是 | string[] | 触发词/短语，用于模式 A 的确定性匹配 |
| `permissions` | 是 | object | `network` / `user_data` / `side_effect` 三个布尔值 |
| `input_schema` | 是 | JSON Schema | 入参固定格式；`type: object` 且 `additionalProperties: false` |
| `output_schema` | 是 | JSON Schema | 出参固定格式；同样禁止额外字段 |
| `invoke` | 是 | object | 调用方式：`kind: static` 或 `kind: http` |
| `render` | 是 | object | `template` + `fallback`，把结构化结果变成用户可读文本 |
| `enabled` | 是 | bool | 外部拉取的 skill 默认 `false`，审核后再打开 |
| `tags` | 否 | string[] | 分类标签 |
| `source` | 否 | object | 来源信息（本地/外部 URL/仓库、sha256） |

**固定格式的三个层次**

1. **声明固定**：`.skill` 字段集合固定，加载时校验；不合法的清单不进 Registry。
2. **入参/出参固定**：用 JSON Schema 描述，Dispatcher 执行前校验入参，Executor 返回后校验出参。
3. **结果信封固定**：所有 skill 统一返回 `SkillResult`，不因来源不同而变形。

完整示例见 `skills/manifests/weather.local.skill` 与 `skills/manifests/weather.http.skill`。

### `invoke.kind` 约束

| kind | 行为 | 适用 |
|---|---|---|
| `static` | 按入参查清单内置 `values`，命中 `location` 精确值或 `*` 默认值 | 离线演示、无外部依赖 |
| `http` | 用 `{{arg}}` 模板替换入参、`${ENV_VAR}` 注入密钥，发起 GET/POST；必须声明 `allowed_hosts` | 真实天气/快递等外部 API |
| `python`（后续） | 只允许调用预先登记的白名单适配器函数，**不执行下载的任意代码** | 复杂本地能力 |

> 本轮参考实现只支持 `static` 和 `http`；`python` 只写在设计中，不实现，避免引入任意代码执行风险。

---

## 3. 发现与注册

`skilltools.registry.Registry` 负责把分散的 `.skill` 变成运行时工具表：

1. **本地发现**：扫描 `skills/manifests/*.skill`（配置 `SKILL_MANIFEST_DIR`）。本地目录视为可信源，`enabled: true` 直接生效。
2. **外部发现**：扫描 `SKILL_CACHE_DIR/manifests/`（由第 4 节拉取写入）。外部 skill 默认隔离，`enabled: false`，需审核后开启。
3. **去重与优先级**：按 `id` 去重；本地清单优先于外部缓存；同 ID 的外部新版本不自动覆盖，需显式确认。
4. **版本与完整性**：记录每个清单的 `sha256`；加载失败（YAML 错、字段缺失、Schema 非法）只跳过该 skill 并写 `Registry.errors()`，不影响其他工具。
5. **生成工具描述符**：把启用 skill 转成 Planner 可用的描述行与 JSON Schema 参数：
   - 名称统一前缀 `skill.<id>`，与内置工具天然隔离；
   - 描述包含 `description + 入参摘要 + 出参摘要`，让模型知道该不该选、要传什么；
   - `parameters` 直接引用 `input_schema`。

`skilltools/cli.py list` 可打印当前发现的 skill、启用状态与校验错误，便于排障。

---

## 4. 外部来源拉取

来源配置示例见 `skills/sources.example.json`：

```json
{
  "sources": [
    {"kind": "local", "path": "skills/incoming"},
    {"kind": "http", "name": "partner-skills", "url": "https://example.com/skills/index.json"},
    {"kind": "git", "name": "community", "repo": "https://example.com/skill-library.git", "path": "skills"}
  ]
}
```

- `kind: local`：复制目录下的 `*.skill` 到缓存。
- `kind: http`：拉取索引 JSON（`[{id,version,url,sha256}]`），逐个下载并校验 sha256 后写入缓存。
- `kind: git`：浅克隆到临时目录，复制指定子目录的 `*.skill`，同样校验后写入缓存。
- 命令：`python -m skilltools.cli pull`。
- 配置入口：`config.SKILL_SOURCES_JSON`（env `SKILL_SOURCES_JSON`），或直接读取 `skills/sources.json`。
- **接入使用**分三步：拉取到缓存 → 人工确认 `enabled` 与权限 → Registry 重新发现并暴露给 Dispatcher/Planner。绝不“下载即执行”。

安全约束：

- 外部 skill 首次拉取一律 `enabled: false`；
- `invoke.kind: http` 必须声明 `allowed_hosts`，并受全局 `SKILL_ALLOWED_HOSTS` 二次限制，防 SSRF；
- 密钥只能来自环境变量 `${NAME}`，不得写进 `.skill`；
- 单工具超时 `SKILL_HTTP_TIMEOUT_MS`，结果截断 `SKILL_MAX_RESULT_CHARS`；
- 所有调用记审计日志（skill id、参数摘要、耗时、结果状态）。

---

## 5. 调用与结果处理

### 5.1 Dispatcher 调用步骤

1. 解析工具名：`skill.weather.local` → `weather.local`。
2. 白名单检查：Registry 中存在且 `enabled=true`，否则返回 `not_found` / `disabled`。
3. 权限检查：`network` 需要 host 在允许列表；`user_data` 需要当前用户授权；`side_effect` 需要显式确认。
4. 入参校验：按 `input_schema` 检查必填、类型、枚举、默认值，拒绝额外字段。
5. 调用执行：`SkillExecutor.invoke()`，线程外执行 + 超时控制（沿用 ReAct 的 `asyncio.to_thread + wait_for` 思路）。
6. 出参校验：按 `output_schema` 校验；不合法不展示原始脏数据，返回 `schema_mismatch`。
7. 渲染：优先 `render.template` 生成 `display`；失败时用 `render.fallback`。
8. 统一返回 `SkillResult`。

### 5.2 `SkillResult` 固定信封

```json
{
  "ok": true,
  "tool_id": "weather.local",
  "display": "北京当前晴，气温 26℃。",
  "data": {
    "location": "北京",
    "condition": "晴",
    "temperature_c": 26,
    "humidity": 40,
    "observed_at": "2026-11-24T15:00:00+08:00",
    "source": "demo"
  },
  "error": null,
  "latency_ms": 12,
  "source": "local"
}
```

失败时 `ok=false`，`error` 为固定枚举之一：
`invalid_args` / `not_found` / `disabled` / `permission_denied` / `network_error` / `http_error` / `schema_mismatch` / `timeout` / `internal_error`。

### 5.3 结果如何回到对话

- **对模型**：只把 `display` + 必要的结构化字段拼成 Observation；模型看不到原始 HTTP 响应，无法编造工具输出。
- **对用户**：SSE 可新增 `event: skill_result`，`data` 就是上面的 `SkillResult`；老前端忽略未知事件，不破坏现有协议。
- **对引用体系**：天气等生活类 skill 不写入 `session_steps` 的医学引用池，`refs` 恒为空；医疗知识检索仍走原 ReAct 的 `kb_search`。
- **失败兜底**：返回 `render.fallback` 或“暂不可用”，不把错误堆栈透给用户；模式 B 下可回到 Planner 重新规划，连续失败 2 次降级到原单次问答。

---

## 6. 与现有代码的集成点（已接线）

| 位置 | 改动 | 开关 |
|---|---|---|
| `config.py:660-691` | `ENABLE_SKILL_TOOLS` / `SKILL_MODE_A` / `SKILL_MODE_B` / `SKILL_DEFAULT_LOCATION` 等 | 代码默认 `false`，当前 `.env` 已打开 |
| `consultation.py:1994` | 模式 A：`skilltools.bridge.try_direct()` 命中后由 `_stream_skill_result()` 下发 `skill_result` + `reply` + `end`，零 LLM | `ENABLE_SKILL_TOOLS=true` + `SKILL_MODE_A=true` |
| `react/loop.py` | 模式 B：`describe_tools()` 追加 skill 行；Planner 可选 `skill.*`；白名单改走 `is_tool_allowed()`；工具结果原样下发；成功结果直接终答 | `ENABLE_SKILL_TOOLS=true` + `SKILL_MODE_B=true` |
| `react/tools.py` | `ToolResult.skill_result` 字段；`execute_tool` 转发 `skill.*`；内置 `kb_search/finish/ask_user` 逻辑不变 | 同上 |
| `skilltools/bridge.py` | 新增发现缓存、名称白名单、触发匹配与调用转发；所有结果仍是 `SkillResult` 固定信封 | 总开关 |
| `skilltools/matcher.py` | 触发词之外要求 `required` 入参可确定性抽出，防医疗问题被天气触发词抢走 | 模式 A |
| 前端 `miniapp/src/components/SkillResultCard/` | 新增卡片组件，消费 `skill_result` 事件；`ChatBubble` 有卡片时不再重复渲染正文 | 前端可忽略未知事件 |

**接线后仍未改变的部分**：五阶段采集、报告生成、语音助手意图链、ReAct 内置工具逻辑均保持原样。`ENABLE_SKILL_TOOLS=false` 时模式 A 不执行、Planner 看不到任何 skill、工具名白名单不含 `skill.*`，行为与接线前一致。

---

## 7. 端到端示例：用户问“北京今天天气怎么样”

1. 用户在小程序输入“北京今天天气怎么样”。
2. `ENABLE_SKILL_TOOLS=true`，模式 A 的触发匹配命中 `weather.local`（触发器“天气”“气温”）。
3. Registry 找到 `weather.local`，`enabled=true`，权限 `network=false`，允许本地静态调用。
4. 入参抽取得到 `{"location":"北京","unit":"c"}`；`unit` 用清单默认值补齐。
5. `static` 调用命中 `values["北京"]`，返回结构化天气数据。
6. 出参通过 `output_schema` 校验；`render.template` 生成“北京当前晴，气温 26℃。”
7. 返回固定 `SkillResult`；SSE 下发 `skill_result`，同时把 `display` 作为回复文本；小程序渲染卡片，老前端只看正文。
8. 模式 B 下若模式 A 未命中（如"当地天气"但未配置默认地点），Planner 会看到 `skill.weather.local` 的入参/出参说明，可自主选择该工具；工具返回后写入 Observation，并以真实 `display` 直接终答。
9. 若用户问"上海天气"，静态清单无精确值但有 `*` 默认，返回"上海当前多云，气温 22℃。"；若外部 HTTP skill 超时，则返回 `render.fallback`。
10. "当地"的解析：当前用 `SKILL_DEFAULT_LOCATION`（本机 `.env` 设为北京）作演示兜底；正式部署应由定位服务/用户资料在服务端注入，不能把写死城市当成真实定位。

---

## 8. 验收清单

- [x] `python -m skilltools.cli validate` 全部通过（2 个清单合法，启用 1 个）。
- [x] `python -m skilltools.cli list` 能看到本地两个天气 skill。
- [x] `python -m skilltools.cli call weather.local --args '{"location":"北京"}'` 返回固定 `SkillResult`。
- [x] 模式 A 端到端：北京天气 / 当地天气命中并下发 `skill_result`；"室内温度高会不会中暑"不误命中。
- [x] 模式 B 端到端：模拟 Planner 输出后，`skill.weather.local` 被调用、结果写进 Observation 并直接终答。
- [x] `enabled=false` 的 skill 不会被 Planner 看到、也不能被调用。
- [x] `ENABLE_SKILL_TOOLS=false` 时主链路行为与接线前一致（无 `skill_result` 事件）。
- [ ] 外部来源拉取后 sha256 不匹配被拒绝（骨架已有逻辑，未做端到端测试）。
- [ ] HTTP skill 的 host 不在允许列表时被拒绝（骨架已有逻辑，模板 skill 默认 `enabled=false`，未实际请求外网）。
- [ ] 真实 Ollama 在线时 Planner 自主选 skill 的联调（本次用 mock Planner 验证）。

---

## 9. 假设与待确认

1. 外部来源先按“HTTP 索引 + 本地目录 + Git 仓库”三类设计；若实际是某个特定平台（如企业内部 Skill 市场），只需新增一个 source adapter。
2. 天气示例用 `static` 保证离线可验证；真实天气需用户提供 API 与密钥，再启用 `weather.http.skill`。
3. 参考实现不支持下载代码执行；若未来需要 `python` 适配器，必须走人工审核与白名单注册，不能由 `.skill` 自行声明任意模块。
4. 模式 A/B 已接线；Planner 选工具仍走提示词 JSON 协议（非原生 function calling），参数只按 `input_schema` 做类型/枚举校验，小模型可能漏参，届时由固定 `invalid_args` 信封兜底并在预算内重试。
5. 模式 B 的成功结果直接作为终答，不再经过 LLM 改写，避免 7B 模型把固定结果说错；多份结果按调用顺序去重后拼接。
