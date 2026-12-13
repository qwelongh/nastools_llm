# nas-tools LLM 增强版

基于 [wangyan/nas-tools](https://github.com/wangyan/nas-tools) **v2.9.1** 的个性化修改版本。

在原版基础上，为动漫识别引入了**大模型辅助解析**能力：把种子 / 文件名交给本地或商用的 OpenAI 兼容模型，由模型提取字幕组、标题、季、集、分辨率，并可选择接入 MCP 工具服务去查询 TMDB 做交叉验证。

> 除下列 LLM 相关改动外，其余功能与原版 nas-tools 保持一致，原版的使用方法、站点配置、媒体库整理逻辑均未改变。

---

## 与原版的区别

| 模块 | 改动 |
|---|---|
| `app/agent/llm_client.py` | 重写：支持本地/商用模型、标准 MCP 协议、工具列表动态加载 |
| `app/agent/prompts.py` | **删除**，迁移到配置文件 `config/llm_prompt.txt` |
| `app/agent/tools.py` | **删除**，迁移到配置文件 `config/llm_tools.json` |
| `app/media/meta/metaanime.py` | 修复 LLM 未启用/失败时崩溃的问题 |
| `app/indexer/client/_base.py` | 修复配置节点大小写错误导致 LLM 预筛保护失效 |
| `run.py` | 启动时补齐 LLM 配置文件；prompt/tools 改动热重载 |
| `Dockerfile`（根目录） | 新增，本地源码固化构建 + 国内镜像加速 |

---

## LLM 特性

### 1. 本地模型与商用 API 同一套代码

只要接口兼容 OpenAI 的 `chat/completions`，本地 llama.cpp / Ollama / vLLM 和云端 DeepSeek / OpenAI / 通义都能直接用。

```yaml
llm:
  enable: true

  # 本地模型
  api_url: http://你的机器:8080/v1/chat/completions
  api_key:            # 留空，不发送 Authorization 头
  model:              # 留空，不发送 model 字段

  # 或商用 API
  # api_url: https://api.deepseek.com/v1/chat/completions
  # api_key: sk-xxxx
  # model: deepseek-chat
```

| 配置项 | 本地模型 | 商用 API |
|---|---|---|
| `api_key` | 可留空 | 必填 |
| `model` | 可留空 | 必填（缺了服务端返回 400） |
| `enable_thinking` | 需要时写 `true/false` | 留空（不发该参数，兼容性最好） |

细节处理：

- `api_key` 为 `None` / 空串 / `null` / `none` / `~` / 纯空白，一律视为未配置，不会发出 `Bearer None` 这种无效头
- 日志里 key 只显示 `***后四位`，不会泄露
- 鉴权失败（401/403）时，会区分「没配 key」和「key 不对」给出针对性提示
- `enable_thinking` 是 llama.cpp 专有参数，只有显式配置时才发送 `chat_template_kwargs`，避免云端接口因未知参数直接报错
- 超时默认 300 秒（本地大模型 + 多轮工具调用较慢）

### 2. prompt 与 tools 是普通配置文件

不再是 Python 代码，放在配置目录（Docker 中为 `/config`）下：

```
/config/llm_prompt.txt    系统提示词
/config/llm_tools.json    工具定义（OpenAI function calling 格式的数组）
```

- **启动时自动补齐**：Docker 部署时 `/config` 是独立挂载卷，首次启动会从镜像内模板复制这两个文件过去，不用手动创建
- **保存即生效**：修改后自动重载 LLM 配置，不必重启容器
- **改坏了有兜底**：`llm_tools.json` 为空或格式错误时回退到镜像内模板并记 error；`llm_prompt.txt` 为空时记 error 但不中断流程
- 已存在的文件**永远不会被自动覆盖**

### 3. 标准 MCP 工具调用

支持 MCP **Streamable HTTP** 协议（JSON-RPC 2.0），完整实现：

```
initialize → notifications/initialized → tools/list / tools/call
```

- 自动维护 `Mcp-Session-Id`，会话失效（400/404）会自动重新握手
- 响应同时兼容 `application/json` 和 `text/event-stream`（SSE）
- SSE 按 UTF-8 解析，**修复了中文工具结果乱码**的问题
- 工具列表从服务端 `tools/list` **动态加载**，无需手动同步 `llm_tools.json`
- 工具名支持前缀映射：配置 `mcp_tool_prefix: mcp_tools_`，模型看到 `mcp_tools_search_tmdb`，调用时自动还原成服务端的 `search_tmdb`
- MCP 不可达时自动回退到本地 `llm_tools.json` 里的定义，不影响识别流程

### 4. 可以不使用任何工具

只让模型看文件名直接出结果，不把内网工具暴露给商用模型：

```yaml
llm:
  mcp_api_url:
  use_mcp_tools: false
```

```json
[]
```

此时请求体里不含 `tools` 字段，模型一轮直接输出 JSON，单条识别耗时从 35~45 秒降到 2~5 秒。

### 5. 识别容错

- LLM 返回 `None`、非 dict、字段缺失、`season: "S01"`、`episode: "第5集"`、`season: [1,2]` 这类异常结构，都会被归一化处理，不会抛异常
- LLM 未启用或识别失败时，自动回退到 anitopy 的识别结果，**不再中断整个动漫识别流程**
- 结果按文件名 md5 缓存，重复文件名直接命中、不发起请求

### 6. 修复的两个原有问题

| 问题 | 影响 |
|---|---|
| `metaanime.py` 直接取 `anime_info['tmdbName']`，而 LLM 关闭时返回 `None` | **未启用 LLM 时动漫识别整体崩溃**，年份/季/集/类型全部解析不到 |
| `_base.py` 写成 `get_config("LLM")`，而配置 key 是 `llm`（大小写敏感） | 「搜索结果过多时抽取 3 条交 LLM 识别」的保护从未生效 |

---

## 配置说明

完整的 `llm` 配置段见 `config/config.yaml`，每一项都有中文注释。最小可用示例：

```yaml
llm:
  enable: true
  api_url: http://192.168.1.10:8080/v1/chat/completions
  api_key:
  model:
  mcp_api_url:
  timeout: 300
  max_rounds: 5
  temperature: 0.1
  top_p: 0.9
```

> Docker 部署时 `api_url` **不要写 `127.0.0.1`**，那指的是容器自己；应填写宿主机在内网中的地址。

---

## Docker 构建

根目录的 `Dockerfile` 是**本地源码固化**版，构建时不会去 GitHub 拉上游代码：

```bash
docker build -t nastools-llm:latest .

docker run -d --name nas-tools -p 3000:3000 \
  -v /宿主机/config:/config \
  -v /你的媒体目录:/容器内可见目录 \
  -e PUID=$(id -u) -e PGID=$(id -g) -e UMASK=000 \
  nastools-llm:latest
```

依赖安装默认走国内镜像（pip 清华、npm npmmirror、apt 清华），可覆盖为官方源：

```bash
docker build \
  --build-arg PYPI_MIRROR= \
  --build-arg NPM_REGISTRY= \
  --build-arg DEBIAN_MIRROR=deb.debian.org \
  -t nastools-llm:latest .
```

`docker/Dockerfile` 等文件保留自上游，构建的是官方镜像（会从 GitHub clone 上游代码），**不包含本项目的修改**。

---

## 更新日志

**v2.9.1_llm 相对上游的改动**

- `api_key` 允许为空，适配本地模型；新增 `model` 配置，商用 API 必填
- `chat_template_kwargs` 仅在显式配置 `enable_thinking` 时发送，兼容云端接口
- MCP 调用改为标准 Streamable HTTP + JSON-RPC 2.0，SSE 按 UTF-8 解析
- MCP 工具列表动态加载，支持工具名前缀映射
- `llm_prompt.txt` / `llm_tools.json` 迁移到配置目录，支持自动补齐与热重载
- 支持「完全不使用工具」的纯文本模式
- 修复 `metaanime.py` 在 LLM 未启用时崩溃
- 修复 `_base.py` 配置节点大小写错误
- 根目录新增本地构建用 `Dockerfile`，依赖走国内镜像

---

## 致谢

本项目基于 [wangyan/nas-tools](https://github.com/wangyan/nas-tools)，感谢原作者及所有贡献者。

原版文档：https://github.com/wangyan/nas-tools/wiki

本仓库仅包含 LLM 识番相关的个性化修改，使用前请先阅读原版文档中的安装与配置说明。
