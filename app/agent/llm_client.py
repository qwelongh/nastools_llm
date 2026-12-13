"""LLM 客户端（OpenAI 兼容接口 + MCP 工具调用）。

系统提示词和工具定义不再是 Python 代码，而是配置目录下的两个文本文件
（Docker 里即 /config），启动时缺失会自动从镜像内模板生成，保存后自动重载::

    /config/llm_prompt.txt   系统提示词
    /config/llm_tools.json   工具定义（OpenAI function calling 格式的数组）

config.yaml 配置示例（api_key 可以省略：本地模型一般不需要鉴权）::

    llm:
      enable: True
      api_url: http://127.0.0.1:8080/v1/chat/completions
      api_key:                  # 本地模型留空即可，云端填服务商 Key
      model:                    # 云端必填（如 deepseek-chat）；本地单模型可留空
      mcp_api_url: http://你的MCP地址:端口/mcp   # MCP Streamable HTTP 端点
      mcp_api_key:              # MCP 服务需要鉴权时才填
      mcp_tool_prefix: mcp_tools_   # 工具名加前缀，和系统 prompt 对应
      timeout: 300
      max_rounds: 5
      temperature: 0.1
      top_p: 0.9
      enable_thinking:        # 留空 = 不发送该参数（云端兼容），本地 llama.cpp 需要时写 true/false
"""

import hashlib
import json
import os
import re
import shutil
import threading

import requests

import log
from app.utils.commons import singleton
from config import Config

# 放在配置目录下的文件名，随 /config 一起挂载，可直接编辑
PROMPT_FILE = "llm_prompt.txt"
TOOLS_FILE = "llm_tools.json"


@singleton
class LLMClient:
    def __init__(self):
        self._semaphore = threading.Semaphore(1)
        self.init_config()

    # ============================================================
    # 配置加载
    # ============================================================

    def init_config(self):
        conf = Config().get_config("llm") or {}

        self.enable = self._to_bool(conf.get("enable"), False)
        self.api_url = (conf.get("api_url") or "").strip()
        # 本地模型（llama.cpp / Ollama / vLLM 等）通常不校验 Key，
        # 因此 api_key 允许为空（None），此时请求不携带 Authorization 头。
        self.api_key = self._normalize_api_key(conf.get("api_key"))
        # 模型名称：商用 API（OpenAI/DeepSeek/通义等）必填，缺了会 400；
        # 本地 llama.cpp 单模型部署留空即可，此时请求体不带 model 字段。
        self.model = (conf.get("model") or "").strip()
        self.mcp_api_url = (conf.get("mcp_api_url") or "").strip()
        self.mcp_api_key = self._normalize_api_key(conf.get("mcp_api_key"))
        # MCP 协议版本与工具名前缀（系统 prompt 里写的是 mcp_tools_xxx）
        self.mcp_protocol_version = str(
            conf.get("mcp_protocol_version") or "2024-11-05"
        )
        self.mcp_tool_prefix = conf.get("mcp_tool_prefix", "mcp_tools_") or ""
        # 是否用 MCP 的 tools/list 动态替换本地工具定义
        self.use_mcp_tools = self._to_bool(conf.get("use_mcp_tools"), True)
        # 本地大模型 + 工具调用往往很慢，默认超时放宽到 300 秒
        self.timeout = self._to_int(conf.get("timeout"), 300)
        self.max_rounds = self._to_int(conf.get("max_rounds"), 5)
        self.temperature = self._to_float(conf.get("temperature"), 0.1)
        self.top_p = self._to_float(conf.get("top_p"), 0.9)
        thinking_raw = conf.get("enable_thinking", None)
        self.enable_thinking = self._to_bool(thinking_raw, False)
        # 只有配置里明确写了 enable_thinking 才发送 chat_template_kwargs：
        # 该参数是 llama.cpp 专有扩展，云端 OpenAI 兼容接口遇到未知顶层
        # 参数会直接返回 400。
        self.thinking_configured = (
            thinking_raw is not None and str(thinking_raw).strip() != ""
        )

        # ---------- MCP 会话状态 ----------
        self._model_warned = False
        self._mcp_session_id = None
        self._mcp_tools_loaded = False
        self._mcp_tool_names = set()
        self._rpc_id = 0

        # ---------- prompt / tools ----------
        # 都在配置目录里，启动时缺失会自动从镜像内模板补齐
        self._ensure_config_files()

        self.prompt = self._load_text(self._get_prompt_path(), "")
        if not self.prompt.strip():
            log.error("【LLM】prompt 文件为空，模型缺少约束，识别结果可能异常")

        # 注意：空数组 [] 是合法配置，表示“明确不启用任何工具”
        # （适合不把工具暴露给商用模型的场景）；只有缺失/JSON 写坏才回退模板
        broken = object()
        tools = self._load_json(self._get_tools_path(), broken)
        if tools is broken or not isinstance(tools, list):
            tools = self._load_json(self._get_template_path(TOOLS_FILE), [])
            if not isinstance(tools, list):
                tools = []
            log.error("【LLM】tools 文件缺失或格式错误，已回退到默认模板")
        elif not tools:
            log.info("【LLM】llm_tools.json 为空数组，本次不启用任何工具")

        # 应用禁用清单（MCP 动态工具列表也复用它）
        self.disabled_tools = set(conf.get("disabled_tools", []) or [])
        self.tools = self._filter_disabled_tools(tools)

        log.debug(
            f"【LLM】配置: enable={self.enable}, api_url={self.api_url}, "
            f"model={self.model or '未设置(不发送)'}, "
            f"api_key={self._mask_key(self.api_key)}, "
            f"mcp_api_url={self.mcp_api_url}, "
            f"mcp_tool_prefix={self.mcp_tool_prefix!r}, "
            f"timeout={self.timeout}, "
            f"max_rounds={self.max_rounds}, temperature={self.temperature}, "
            f"top_p={self.top_p}, "
            f"enable_thinking={(self.enable_thinking if self.thinking_configured else '未设置(不发送)')}, "
            f"prompt_len={len(self.prompt)}, tools={len(self.tools)}"
        )

    # ============================================================
    # 配置值归一化
    # ============================================================

    @staticmethod
    def _normalize_api_key(value) -> str:
        """把配置中的 api_key 归一化为字符串。

        空值、None 以及常见的占位写法一律视为“未配置”（本地模型场景），
        返回空字符串，调用方据此决定是否发送鉴权头。
        """
        if value is None:
            return ""
        key = str(value).strip()
        if key.lower() in ("", "none", "null", "nil", "~"):
            return ""
        return key

    @staticmethod
    def _mask_key(key: str) -> str:
        if not key:
            return "未配置(本地模型)"
        if len(key) <= 8:
            return "***"
        return f"***{key[-4:]}"

    @staticmethod
    def _to_int(value, default: int) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _to_float(value, default: float) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _to_bool(value, default: bool) -> bool:
        if value is None or value == "":
            return default
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")

    def _warn_model_if_needed(self):
        """云端接口（有 api_key）却没配 model 时给出明确提示。

        本地 llama.cpp 单模型部署不带 model 也能跑，所以只在配了 key 时提醒。
        """
        if self.model or not self.api_key or self._model_warned:
            return
        self._model_warned = True
        log.warn("【LLM】已配置 api_key 但未配置 model；"
                 "多数商用接口要求必填 model，若请求报 400 请补上该配置")

    def list_models(self) -> list:
        """查询服务端可用模型名（GET {api_url 去掉末段}/models）。"""
        if not self.api_url:
            return []
        url = self.api_url.replace("/chat/completions", "/models")
        try:
            resp = requests.get(
                url,
                headers=self._build_headers(self.api_key),
                timeout=min(self.timeout, 30),
            )
            if resp.status_code != 200:
                return []
            data = resp.json().get("data") or []
            return [m.get("id") for m in data if m.get("id")]
        except Exception as e:
            log.warn(f"【LLM】获取模型列表失败: {e}")
            return []

    # ============================================================
    # 请求头
    # ============================================================

    @staticmethod
    def _build_headers(api_key: str = "") -> dict:
        """按需构造请求头：没有 Key（本地模型）时不发送 Authorization。"""
        headers = {"Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def _auth_hint(self) -> str:
        if self.api_key:
            return "请检查 api_key 是否正确或已过期"
        return "未配置 api_key；若使用本地模型，请确认服务端未开启鉴权"

    def _filter_disabled_tools(self, tools: list) -> list:
        """按 disabled_tools 过滤工具定义。"""
        if not self.disabled_tools:
            return tools
        valid_names = {t.get("function", {}).get("name") for t in tools}
        invalid = self.disabled_tools - valid_names
        if invalid:
            log.warn(f"【LLM】disabled_tools 含无效名称: {invalid}")
        return [
            t for t in tools
            if t.get("function", {}).get("name") not in self.disabled_tools
        ]

    # ============================================================
    # 路径与文件加载
    # ============================================================

    @staticmethod
    def _get_config_dir() -> str:
        config_dir = Config().get_config_path()
        return config_dir or ""

    @classmethod
    def _get_template_path(cls, filename: str) -> str:
        """镜像/工程内的默认模板文件（config 目录）。"""
        inner_dir = Config().get_inner_config_path()
        return os.path.join(inner_dir, filename) if inner_dir else ""

    @classmethod
    def _get_prompt_path(cls) -> str:
        d = cls._get_config_dir()
        return os.path.join(d, PROMPT_FILE) if d else ""

    @classmethod
    def _get_tools_path(cls) -> str:
        d = cls._get_config_dir()
        return os.path.join(d, TOOLS_FILE) if d else ""

    def _ensure_config_files(self):
        """检查配置目录，缺失的 prompt/tools 用镜像内模板补齐。

        Docker 部署时 /config 是单独映射的卷，初始只有 config.yaml。
        补齐之后，用户直接改宿主机挂载目录里的这两个文件即可，
        不用进容器、也不用重新打镜像。
        """
        config_dir = self._get_config_dir()
        if not config_dir:
            log.error("【LLM】未获取到配置目录，跳过 prompt/tools 检查")
            return

        for filename in (PROMPT_FILE, TOOLS_FILE):
            target = os.path.join(config_dir, filename)
            if os.path.exists(target):
                continue
            template = self._get_template_path(filename)
            if not template or not os.path.exists(template):
                log.error(f"【LLM】默认模板不存在: {template}")
                continue
            try:
                os.makedirs(config_dir, exist_ok=True)
                shutil.copyfile(template, target)
                log.info(f"【LLM】已生成默认配置文件: {target}")
            except Exception as e:
                log.error(f"【LLM】生成 {target} 失败: {e}")

    @staticmethod
    def _load_text(path: str, default: str) -> str:
        if not path or not os.path.exists(path):
            return default
        try:
            with open(path, encoding="utf-8") as f:
                return f.read()
        except Exception as e:
            log.error(f"【LLM】读取 {path} 失败: {e}")
            return default

    @staticmethod
    def _load_json(path: str, default):
        if not path or not os.path.exists(path):
            return default
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            log.error(f"【LLM】解析 {path} 失败: {e}")
            return default

    # ============================================================
    # 对外入口
    # ============================================================

    def extract_anime_info(self, filename: str) -> dict:
        if not self.enable:
            log.debug("【LLM】未启用，跳过")
            return None
        if not self.api_url:
            log.error("【LLM】api_url 未配置")
            return None
        self._warn_model_if_needed()

        # 缓存
        cache_key = "llm_meta_" + hashlib.md5(
            filename.encode("utf-8")
        ).hexdigest()
        try:
            from app.utils import cacheman
            cache = cacheman["llm_meta"]
        except Exception:
            cache = None

        if cache:
            cached = cache.get(cache_key)
            if cached:
                log.debug(f"【LLM】命中缓存: {filename[:60]}")
                return cached

        with self._semaphore:
            try:
                # 首次调用时用 MCP 服务端的工具列表对齐本地定义
                self._ensure_tools()
                result = self._run_tool_loop(filename)
                if result and cache:
                    cache.set(cache_key, result)
                return result
            except Exception as e:
                log.exception(f"【LLM】识别失败: {e}")
                return None

    # ============================================================
    # Tool calling 主循环
    # ============================================================

    def _run_tool_loop(self, filename: str) -> dict:
        messages = [
            {"role": "system", "content": self.prompt},
            {"role": "user", "content": filename},
        ]

        for round_no in range(self.max_rounds):
            payload = {
                "messages": messages,
                "stream": False,
                "temperature": self.temperature,
                "top_p": self.top_p,
            }
            # 配了 model 才发送：云端必填，本地单模型留空则不带该字段
            if self.model:
                payload["model"] = self.model
            # 仅当配置里显式写了 enable_thinking 才发送该扩展参数
            if self.thinking_configured:
                payload["chat_template_kwargs"] = {
                    "enable_thinking": self.enable_thinking,
                }
            # 部分服务端不接受空 tools 数组，禁用全部工具时不发送该字段
            if self.tools:
                payload["tools"] = self.tools

            log.debug(f"【LLM】Round {round_no + 1}")

            resp = requests.post(
                self.api_url,
                json=payload,
                headers=self._build_headers(self.api_key),
                timeout=self.timeout,
            )

            if resp.status_code in (401, 403):
                raise RuntimeError(
                    f"LLM 鉴权失败 HTTP {resp.status_code}"
                    f"（{self._auth_hint()}）: {resp.text[:500]}"
                )

            if resp.status_code != 200:
                raise RuntimeError(
                    f"LLM HTTP {resp.status_code}: {resp.text[:1000]}"
                )

            if "application/json" not in resp.headers.get("Content-Type", ""):
                raise RuntimeError(f"LLM 返回非 JSON: {resp.text[:1000]}")

            try:
                data = resp.json()
            except ValueError as e:
                raise RuntimeError(
                    f"LLM 返回 JSON 解析失败: {resp.text[:1000]}"
                ) from e

            try:
                choice = data["choices"][0]
                msg = choice["message"]
            except (KeyError, IndexError) as e:
                raise RuntimeError(f"LLM 返回结构异常: {data}") from e

            finish = choice.get("finish_reason")
            content = msg.get("content") or ""
            tool_calls = msg.get("tool_calls") or []

            log.debug(f"【LLM】finish={finish}, tool_calls={len(tool_calls)}")

            if tool_calls:
                messages.append({
                    "role": "assistant",
                    "content": content,
                    "tool_calls": tool_calls,
                })
                for tool_call in tool_calls:
                    self._handle_tool_call(messages, tool_call)
                continue

            if content.strip():
                if finish == "length":
                    log.warn("【LLM】模型因 token limit 截断，JSON 可能不完整")
                log.debug(f"【LLM】Final: {content[:500]}")
                return self._extract_json_from_content(content)

            raise RuntimeError(
                f"模型没有返回内容: finish={finish}, message={msg}"
            )

        raise RuntimeError(f"超过最大 tool calling 轮数: {self.max_rounds}")

    # ============================================================
    # 工具调用
    # ============================================================

    def _handle_tool_call(self, messages: list, tool_call: dict):
        function = tool_call.get("function", {})
        tool_name = function.get("name")
        arguments_text = function.get("arguments", "{}")

        if not tool_name:
            raise RuntimeError(f"tool_call 缺少 name: {tool_call}")

        try:
            arguments = (
                json.loads(arguments_text)
                if isinstance(arguments_text, str)
                else arguments_text
            )
        except json.JSONDecodeError as e:
            raise RuntimeError(
                f"工具参数 JSON 解析失败: tool={tool_name}, args={arguments_text}"
            ) from e

        log.info(f"【LLM】Tool: {tool_name}")

        try:
            tool_result = self._call_mcp_tool(tool_name, arguments)
        except Exception as e:
            log.error(f"【LLM】Tool 调用失败: {e}")
            tool_result = {"error": str(e)}

        tool_content = (
            tool_result
            if isinstance(tool_result, str)
            else json.dumps(tool_result, ensure_ascii=False)
        )
        messages.append({
            "role": "tool",
            "tool_call_id": tool_call.get("id", ""),
            "content": tool_content,
        })

    # ============================================================
    # MCP 调用（Streamable HTTP + JSON-RPC 2.0）
    #
    # 之前这里直接把 {"tool": .., "params": ..} POST 给 mcp_api_url，
    # 只能对接自定义网关；标准 MCP 服务端会返回 406/400。正确流程：
    #   initialize -> notifications/initialized -> tools/list / tools/call
    # 响应可能是 application/json，也可能是 text/event-stream(SSE)。
    # ============================================================

    def _next_rpc_id(self) -> int:
        self._rpc_id += 1
        return self._rpc_id

    def _mcp_headers(self) -> dict:
        headers = {
            # MCP 规范要求同时声明 JSON 与 SSE，否则服务端返回 406
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if self.mcp_api_key:
            headers["Authorization"] = f"Bearer {self.mcp_api_key}"
        if self._mcp_session_id:
            headers["Mcp-Session-Id"] = self._mcp_session_id
        return headers

    @staticmethod
    def _parse_mcp_body(resp) -> list:
        """解析 MCP 响应正文，统一返回 JSON-RPC 对象列表。

        SSE 的 Content-Type 不带 charset，requests 会按 iso-8859-1 解码，
        中文工具结果会变成乱码，所以统一按 UTF-8 解 content。
        """
        body = resp.content.decode("utf-8", errors="replace")
        content_type = resp.headers.get("Content-Type", "")

        if "text/event-stream" in content_type:
            messages, data_lines = [], []
            for line in body.splitlines():
                if line.startswith("data:"):
                    data_lines.append(line[5:].strip())
                elif not line.strip() and data_lines:
                    messages.append(json.loads("\n".join(data_lines)))
                    data_lines = []
            if data_lines:
                messages.append(json.loads("\n".join(data_lines)))
            return messages

        body = body.strip()
        if not body:
            return []
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            log.warn(f"【LLM】MCP 返回非 JSON: {body[:300]}")
            return []
        return data if isinstance(data, list) else [data]

    def _mcp_post(self, payload: dict) -> list:
        resp = requests.post(
            self.mcp_api_url,
            json=payload,
            headers=self._mcp_headers(),
            timeout=self.timeout,
        )

        # 会话过期时服务端返回 400/404，重新握手后再试一次
        if (
            resp.status_code in (400, 404)
            and self._mcp_session_id
            and payload.get("method") != "initialize"
        ):
            log.warn("【LLM】MCP 会话已失效，重新初始化")
            self._mcp_session_id = None
            self._mcp_initialize()
            resp = requests.post(
                self.mcp_api_url,
                json=payload,
                headers=self._mcp_headers(),
                timeout=self.timeout,
            )

        if resp.status_code >= 400:
            raise RuntimeError(
                "MCP HTTP %s: %s" % (
                    resp.status_code,
                    resp.content.decode("utf-8", errors="replace")[:500],
                )
            )

        session_id = resp.headers.get("Mcp-Session-Id")
        if session_id:
            self._mcp_session_id = session_id

        return self._parse_mcp_body(resp)

    def _mcp_initialize(self):
        if self._mcp_session_id:
            return

        messages = self._mcp_post({
            "jsonrpc": "2.0",
            "id": self._next_rpc_id(),
            "method": "initialize",
            "params": {
                "protocolVersion": self.mcp_protocol_version,
                "capabilities": {},
                "clientInfo": {"name": "nas-tools", "version": "1.0"},
            },
        })
        for msg in messages:
            if "error" in msg:
                raise RuntimeError(f"MCP initialize 失败: {msg['error']}")

        # 通知服务端初始化完成（无 id，服务端返回 202）
        self._mcp_post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        log.info(
            f"【LLM】MCP 会话已建立: {self._mcp_session_id or '(无 session id)'}"
        )

    def _mcp_list_tools(self) -> list:
        """调用 tools/list，转成 OpenAI function-calling 的工具定义。"""
        if not self.mcp_api_url:
            return []

        self._mcp_initialize()
        messages = self._mcp_post(
            {"jsonrpc": "2.0", "id": self._next_rpc_id(), "method": "tools/list"}
        )

        tools = []
        for msg in messages:
            if "error" in msg:
                raise RuntimeError(f"MCP tools/list 失败: {msg['error']}")
            for tool in (msg.get("result") or {}).get("tools", []):
                name = tool.get("name")
                if not name:
                    continue
                self._mcp_tool_names.add(name)
                tools.append({
                    "type": "function",
                    "function": {
                        "name": f"{self.mcp_tool_prefix}{name}",
                        "description": (tool.get("description") or "").strip(),
                        "parameters": tool.get("inputSchema")
                        or {"type": "object", "properties": {}},
                    },
                })
        return tools

    def _ensure_tools(self):
        """首次调用时用 MCP 服务端的工具列表覆盖本地静态定义。"""
        if self._mcp_tools_loaded or not self.use_mcp_tools:
            return

        self._mcp_tools_loaded = True
        if not self.mcp_api_url:
            return
        if not self.tools:
            # 工具被明确清空（llm_tools.json 写成 []）时不要把 MCP 工具拉回来
            log.info("【LLM】未配置任何本地工具，跳过 MCP 工具加载")
            return

        try:
            mcp_tools = self._mcp_list_tools()
        except Exception as e:
            log.warn(f"【LLM】无法从 MCP 获取工具列表，沿用本地定义: {e}")
            return

        if not mcp_tools:
            log.warn("【LLM】MCP 未返回任何工具，沿用本地定义")
            return

        self.tools = self._filter_disabled_tools(mcp_tools)
        log.info(
            "【LLM】已从 MCP 加载 %d 个工具: %s" % (
                len(self.tools),
                [t["function"]["name"] for t in self.tools],
            )
        )

    def _call_mcp_tool(self, name: str, arguments: dict):
        if not self.mcp_api_url:
            raise RuntimeError("mcp_api_url 未配置")

        self._mcp_initialize()

        # 模型看到的是带前缀的名字，调用服务端时要还原成真实工具名
        tool_name = name
        if self.mcp_tool_prefix and tool_name.startswith(self.mcp_tool_prefix):
            tool_name = tool_name[len(self.mcp_tool_prefix):]
        if self._mcp_tool_names and tool_name not in self._mcp_tool_names:
            if name in self._mcp_tool_names:
                tool_name = name
            else:
                raise RuntimeError(
                    f"MCP 服务端没有该工具: {name}"
                    f"（可用: {sorted(self._mcp_tool_names)}）"
                )

        messages = self._mcp_post({
            "jsonrpc": "2.0",
            "id": self._next_rpc_id(),
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments or {}},
        })

        for msg in messages:
            if "error" in msg:
                raise RuntimeError(f"MCP 工具错误: {msg['error']}")

            result = msg.get("result") or {}
            texts = [
                item.get("text", "")
                for item in result.get("content", [])
                if isinstance(item, dict)
            ]
            text = "\n".join(t for t in texts if t)

            if result.get("isError"):
                return {"error": text or "工具执行失败"}
            if not text:
                return result
            try:
                return json.loads(text)
            except (json.JSONDecodeError, ValueError):
                return {"result": text}

        raise RuntimeError(f"MCP 未返回工具结果: {name}")

    # ============================================================
    # JSON 提取
    # ============================================================

    @staticmethod
    def _extract_json_from_content(content: str) -> dict:
        if not content or not content.strip():
            raise RuntimeError("模型返回的 content 为空")

        text = content.strip()
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text).strip()

        try:
            result = json.loads(text)
            if isinstance(result, dict):
                return result
        except (json.JSONDecodeError, ValueError):
            pass

        decoder = json.JSONDecoder()
        for match in re.finditer(r"\{", text):
            start = match.start()
            try:
                result, _ = decoder.raw_decode(text[start:])
                if isinstance(result, dict):
                    return result
            except json.JSONDecodeError:
                continue

        raise RuntimeError("无法从模型输出中提取 JSON:\n" + text[:5000])