# LLM 识番功能说明

本仓库在 [nas-tools](https://github.com/wangyan/nas-tools) 基础上增加了**大模型辅助识别动漫文件名**的能力，并附带可直接本地构建的 Dockerfile。

## 一、它能做什么

在动漫识别阶段，（可选地）把种子/文件名交给一个 OpenAI 兼容的大模型，让模型提取：

- 字幕组 / 压制组
- 标题（中/英/罗马音）
- 季、集
- 分辨率
- TMDB 的 id 与名称（需要配合工具查询）

模型可以什么都不带，只按文件名推理；也可以接入一个 MCP 工具服务端，让模型自己查网页和 TMDB。

## 二、配置（`config/config.yaml` 的 `llm` 段）

```yaml
llm:
  enable: true

  # 本地模型示例
  api_url: http://你的机器:端口/v1/chat/completions
  api_key:
  model:

  # 或者商用 API
  # api_url: https://api.deepseek.com/v1/chat/completions
  # api_key: sk-xxxxxxxx
  # model: deepseek-chat
```

要点：

| 配置 | 本地模型 | 商用 API |
|---|---|---|
| `api_key` | 留空 | **必填** |
| `model` | 可留空（不发送该字段） | **必填**（缺了会 400） |
| `mcp_api_url` | 可选 | 可选 |

**Docker 里 `api_url` 不要写 `127.0.0.1`**，那指的是容器自己；要写宿主机在内网中的地址。

## 三、prompt 和 tools 在哪改

不是代码，而是配置目录（Docker 中为 `/config`）下的两个普通文件：

```
/config/llm_prompt.txt    系统提示词
/config/llm_tools.json    工具定义（OpenAI function calling 格式的数组）
```

- 启动时缺失会**自动从镜像内模板生成**
- 保存后**自动重载**，不用重启容器
- 写坏 `llm_tools.json` 会自动回退到默认模板

## 四、完全不使用工具（推荐给商用 API）

只想让模型看文件名出结果、不把内网工具暴露给云服务时：

```yaml
llm:
  mcp_api_url:
  use_mcp_tools: false
```

并把 `llm_tools.json` 写成：

```json
[]
```

此时请求里不会带任何工具定义，模型一轮直接输出 JSON。

## 五、MCP 工具服务（可选）

支持标准 **MCP Streamable HTTP**（JSON-RPC 2.0，响应可为 `application/json` 或 `text/event-stream`）。

```
initialize -> notifications/initialized -> tools/list / tools/call
```

配置：

```yaml
  mcp_api_url: http://你的MCP地址:端口/mcp
  mcp_tool_prefix: mcp_tools_   # 暴露给模型的工具名前缀，需与 llm_prompt.txt 一致
  use_mcp_tools: true           # 从服务端 tools/list 动态获取工具
```

`llm_tools.json` 里的工具定义只是兜底，`use_mcp_tools: true` 且服务端可用时以服务端为准。

## 六、Docker 构建

根目录的 `Dockerfile` 是**本地源码固化**版（不会构建时去 GitHub 拉上游代码）：

```bash
docker build -t nastools-llm:latest .

docker run -d --name nas-tools -p 3000:3000 \
  -v /宿主机/config:/config \
  -v /你的媒体目录:/容器内可见目录 \
  -e PUID=$(id -u) -e PGID=$(id -g) -e UMASK=000 \
  nastools-llm:latest
```

依赖安装默认走国内镜像（pip 清华、npm npmmirror、apt 清华），可覆盖：

```bash
docker build \
  --build-arg PYPI_MIRROR= \
  --build-arg NPM_REGISTRY= \
  --build-arg DEBIAN_MIRROR=deb.debian.org \
  -t nastools-llm:latest .
```

## 七、更新日志

- **LLM 调用**：`api_key` 可为空（本地模型）；新增 `model` 配置；`chat_template_kwargs` 仅在显式配置 `enable_thinking` 时发送（兼容云端）；超时默认放宽到 300s
- **MCP**：改为标准 MCP 协议（原自定义网关格式会 406）；SSE 按 UTF-8 解析（修复中文乱码）；工具列表动态加载并支持前缀映射
- **prompt / tools**：从 Python 模块迁到配置文件，启动时自动补齐、保存自动重载
- **修复**：`metaanime.py` 在 LLM 未启用时 `anime_info` 为 `None` 导致识别中断；`_base.py` 配置节点大小写错误（`"LLM"` 取不到值）
