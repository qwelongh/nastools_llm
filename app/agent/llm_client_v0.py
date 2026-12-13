from app.utils.commons import singleton
from config import Config
import requests,re,json


@singleton
class LLMClient:
    def __init__(self):
        self.init_config()
    
    def init_config(self):
        conf = Config().get_config("llm") or {}
        self.TOOls = conf.get("TOOLS", [])
        self.PROMPT = conf.get("SYSTEM_PROMPT", "")
        self.API_URL = conf.get("API_URL", "")
        self.MCP_API_URL = conf.get("MCP_API_URL", "")
        self.Tools_call_rounds = conf.get("Tools_call_rounds", 5)
        self.temperature = conf.get("temperature", 0.1)
        self.top_p = conf.get("top_p", 0.9)
        self.timeout = conf.get("timeout", 120)


    # ============================================================
    # 主函数
    # ============================================================

    def extract_anime_info(self, filename: str) -> dict:

        messages = [
            {
                "role": "system",
                "content": self.PROMPT,
            },
            {
                "role": "user",
                "content": filename,
            },
        ]

        # 防止模型无限 tool calling
        MAX_ROUNDS = self.Tools_call_rounds or 5

        for round_no in range(MAX_ROUNDS):

            # ----------------------------------------------------
            # 尽量按照 WebUI Payload
            # ----------------------------------------------------
            payload = {
                "messages": messages,

                "stream": False,
                "temperature": self.temperature,
                "top_p": self.top_p,
                "chat_template_kwargs": {
                    "enable_thinking": False,
                },

                "tools": self.TOOls,
            }

            print(f"\n===== Round {round_no + 1} =====")

            resp = requests.post(
                self.API_URL,
                json=payload,
                timeout=self.timeout,
            )

            # ----------------------------------------------------
            # HTTP 检查
            # ----------------------------------------------------
            if resp.status_code != 200:
                raise RuntimeError(
                    f"LLM HTTP {resp.status_code}: "
                    f"{resp.text[:1000]}"
                )

            if "application/json" not in resp.headers.get(
                "Content-Type", ""
            ):
                raise RuntimeError(
                    f"LLM 返回非 JSON:\n"
                    f"{resp.text[:1000]}"
                )

            data = resp.json()

            # ----------------------------------------------------
            # OpenAI-compatible response
            # ----------------------------------------------------
            try:
                choice = data["choices"][0]
                msg = choice["message"]
            except (KeyError, IndexError) as e:
                raise RuntimeError(
                    f"LLM 返回结构异常:\n{data}"
                ) from e

            finish = choice.get("finish_reason")

            content = msg.get("content") or ""
            tool_calls = msg.get("tool_calls") or []

            print(
                f"finish_reason={finish}, "
                f"tool_calls={len(tool_calls)}"
            )

            # ====================================================
            # 模型要求调用工具
            # ====================================================

            if tool_calls:

                # 必须把 assistant tool_calls 原样加入历史
                messages.append({
                    "role": "assistant",
                    "content": content,
                    "tool_calls": tool_calls,
                })

                # ------------------------------------------------
                # 执行每一个 tool call
                # ------------------------------------------------

                for tool_call in tool_calls:

                    function = tool_call.get("function", {})

                    tool_name = function.get("name")
                    arguments_text = function.get(
                        "arguments",
                        "{}",
                    )

                    if not tool_name:
                        raise RuntimeError(
                            f"tool_call 没有 name:\n"
                            f"{tool_call}"
                        )

                    # llama.cpp 正常情况下这里是 JSON 字符串
                    try:
                        arguments = json.loads(arguments_text)
                    except json.JSONDecodeError as e:
                        raise RuntimeError(
                            f"工具参数 JSON 解析失败:\n"
                            f"tool={tool_name}\n"
                            f"arguments={arguments_text}"
                        ) from e

                    print(f"[Tool] {tool_name}")
                    print(f"[Args] {arguments}")

                    # --------------------------------------------
                    # 调用 HTTP MCP Gateway
                    # --------------------------------------------

                    try:
                        tool_result = self.__call_mcp_tool(
                            tool_name,
                            arguments,
                        )

                    except Exception as e:
                        print(f"[Tool Error] {e}")

                        tool_result = {
                            "error": str(e),
                        }

                    print(
                        "[Tool Result]",
                        str(tool_result)[:1000],
                    )

                    # --------------------------------------------
                    # 把工具结果加入 conversation
                    # --------------------------------------------

                    if isinstance(tool_result, str):
                        tool_content = tool_result
                    else:
                        tool_content = json.dumps(
                            tool_result,
                            ensure_ascii=False,
                        )

                    messages.append({
                        "role": "tool",
                        "tool_call_id": tool_call["id"],
                        "content": tool_content,
                    })

                # --------------------------------------------
                # 工具执行完成
                # 下一轮继续请求模型
                # --------------------------------------------
                continue

            # ====================================================
            # 模型已经给最终结果
            # ====================================================

            if content.strip():

                if finish == "length":
                    print(
                        "[警告] 模型因为 token limit 截断，"
                        "JSON 可能不完整"
                    )

                print("[Final]")
                print(content)

                return __extract_json_from_content(content)

            # ====================================================
            # 没有 content，也没有 tool call
            # ====================================================

            raise RuntimeError(
                f"模型没有返回内容:\n"
                f"finish_reason={finish}\n"
                f"message={msg}"
            )

        # ========================================================
        # 超过最大轮数
        # ========================================================

        raise RuntimeError(
            f"超过最大 tool calling 轮数: {MAX_ROUNDS}"
        )





    def __call_mcp_tool(self, name: str, arguments: dict):
        payload = {
            "tool": name,
            "params": arguments,
        }

        resp = requests.post(
            self.MCP_API_URL,
            json=payload,
            timeout=self.timeout,
        )

        if resp.status_code != 200:
            raise RuntimeError(
                f"MCP HTTP {resp.status_code}: {resp.text[:1000]}"
            )

        content_type = resp.headers.get("Content-Type", "")

        if "application/json" in content_type:
            return resp.json()

        return {
            "result": resp.text
        }


    # ============================================================
    # 从模型 content 中提取 JSON
    # ============================================================

    def __extract_json_from_content(self, content: str) -> dict:
        if not content or not content.strip():
            raise RuntimeError("模型返回的 content 为空")

        text = content.strip()

        # --------------------------------------------------------
        # 1. 去掉 ```json ... ``` 包裹
        # --------------------------------------------------------
        text = re.sub(
            r"^```(?:json)?\s*",
            "",
            text,
            flags=re.IGNORECASE,
        )

        text = re.sub(
            r"\s*```$",
            "",
            text,
        )

        text = text.strip()

        # --------------------------------------------------------
        # 2. 最直接的情况：整个内容就是 JSON
        # --------------------------------------------------------
        try:
            result = json.loads(text)

            if not isinstance(result, dict):
                raise ValueError("JSON 顶层不是 object")

            return result

        except (json.JSONDecodeError, ValueError):
            pass

        # --------------------------------------------------------
        # 3. 从额外文字中寻找第一个 JSON object
        # --------------------------------------------------------
        decoder = json.JSONDecoder()

        for match in re.finditer(r"\{", text):
            start = match.start()

            try:
                result, end = decoder.raw_decode(text[start:])

                if isinstance(result, dict):
                    return result

            except json.JSONDecodeError:
                continue

        # --------------------------------------------------------
        # 4. JSON 实在解析不了，给出完整错误
        # --------------------------------------------------------
        raise RuntimeError(
            "无法从模型输出中提取 JSON:\n"
            + text[:5000]
        )