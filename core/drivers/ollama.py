"""
Ollama Local Inference Driver for zero-copy-agent.
Directly communicates with local Ollama runtime (http://127.0.0.1:11434).
Zero cloud tokens, ultra-low latency, and 100% offline-ready.
"""
import json
import re
import uuid
import logging
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple
import httpx
from core.drivers.base import BaseDriver
from core.providers import build_httpx_client_kwargs

class OllamaDriver(BaseDriver):
    def __init__(self, base_url: str = "http://127.0.0.1:11434"):
        super().__init__(page=None)
        clean = (base_url or "http://127.0.0.1:11434").rstrip("/")
        if not clean.startswith("http://") and not clean.startswith("https://"):
            clean = f"http://{clean}"
        clean = clean.replace("://0.0.0.0", "://127.0.0.1")
        self.base_url = clean
        self.default_model = "qwen2.5:0.5b"
        self.is_local = any(h in self.base_url for h in ("127.0.0.1", "localhost", "::1", "0.0.0.0"))
        self._proxy_mode = "direct" if self.is_local else "auto"

    async def is_authenticated(self) -> bool:
        """Returns True if local Ollama daemon is active and responsive."""
        try:
            tags_url = f"{self.base_url}/api/tags"
            kwargs = build_httpx_client_kwargs(self._proxy_mode, tags_url, 2.0)
            async with httpx.AsyncClient(**kwargs) as client:
                r = await client.get(tags_url)
                return r.status_code == 200
        except Exception:
            return False

    async def list_models(self) -> List[str]:
        """Returns list of models installed locally in Ollama."""
        try:
            tags_url = f"{self.base_url}/api/tags"
            kwargs = build_httpx_client_kwargs(self._proxy_mode, tags_url, 3.0)
            async with httpx.AsyncClient(**kwargs) as client:
                r = await client.get(tags_url)
                if r.status_code == 200:
                    data = r.json()
                    models = [m.get("name") for m in data.get("models", []) if m.get("name")]
                    return models
        except Exception as e:
            logging.debug(f"[OLLAMA] list_models check failed: {e}")
        return []

    async def send_prompt(self, prompt: str, model: Optional[str] = None) -> str:
        """Non-streaming query to Ollama /api/generate."""
        chosen_model = model or self.default_model
        # Strip provider prefix if passed like 'ollama/qwen2.5:0.5b'
        if chosen_model.startswith("ollama/"):
            chosen_model = chosen_model[len("ollama/"):]

        payload = {
            "model": chosen_model,
            "prompt": prompt,
            "stream": False
        }
        gen_url = f"{self.base_url}/api/generate"
        kwargs = build_httpx_client_kwargs(self._proxy_mode, gen_url, 60.0)
        async with httpx.AsyncClient(**kwargs) as client:
            r = await client.post(gen_url, json=payload)
            r.raise_for_status()
            data = r.json()
            return data.get("response", "").strip()

    @staticmethod
    def _prepare_chat_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Normalizes OpenAI messages (including tool_calls and role='tool') for Ollama /api/chat."""
        prepared: List[Dict[str, Any]] = []
        for m in messages or []:
            if not isinstance(m, dict):
                continue
            role = str(m.get("role") or "user").lower()
            raw_content = m.get("content")
            if isinstance(raw_content, list):
                text_val = "\n".join(
                    str(p.get("text")) if isinstance(p, dict) and p.get("text") else (str(p) if isinstance(p, str) else "")
                    for p in raw_content
                ).strip()
            elif raw_content is None:
                text_val = ""
            else:
                text_val = str(raw_content)

            item: Dict[str, Any] = {"role": role, "content": text_val}
            if m.get("name"):
                item["name"] = str(m["name"])
            if m.get("tool_call_id"):
                item["tool_call_id"] = str(m["tool_call_id"])
            if isinstance(m.get("tool_calls"), list) and m["tool_calls"]:
                ol_tcs = []
                for tc in m["tool_calls"]:
                    fn = tc.get("function") or {}
                    raw_args = fn.get("arguments")
                    if isinstance(raw_args, str):
                        try:
                            args_dict = json.loads(raw_args) if raw_args.strip() else {}
                        except Exception:
                            args_dict = {"raw": raw_args}
                    elif isinstance(raw_args, dict):
                        args_dict = raw_args
                    else:
                        args_dict = {}
                    ol_tcs.append({
                        "function": {
                            "name": str(fn.get("name") or "tool"),
                            "arguments": args_dict,
                        }
                    })
                item["tool_calls"] = ol_tcs
            prepared.append(item)
        return prepared

    @staticmethod
    def _normalize_ollama_tool_calls(raw_calls: Any, start_index: int = 0) -> Optional[List[Dict[str, Any]]]:
        """Converts Ollama /api/chat tool_calls to OpenAI-compatible tool_calls."""
        if not isinstance(raw_calls, list) or not raw_calls:
            return None
        normalized: List[Dict[str, Any]] = []
        for idx, tc in enumerate(raw_calls):
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            args_val = fn.get("arguments")
            if isinstance(args_val, dict):
                args_str = json.dumps(args_val, ensure_ascii=False)
            elif isinstance(args_val, str):
                args_str = args_val
            else:
                args_str = "{}"
            normalized.append({
                "index": start_index + idx,
                "id": str(tc.get("id") or f"call_{uuid.uuid4().hex[:8]}"),
                "type": "function",
                "function": {
                    "name": str(fn.get("name") or "tool"),
                    "arguments": args_str,
                },
            })
        return normalized or None

    @staticmethod
    def _extract_allowed_tool_names(tools: Optional[List[Dict[str, Any]]]) -> set[str]:
        names: set[str] = set()
        for t in tools or []:
            if not isinstance(t, dict):
                continue
            fn = t.get("function")
            if isinstance(fn, dict) and fn.get("name"):
                names.add(str(fn["name"]))
            elif t.get("name"):
                names.add(str(t["name"]))
        return names

    @staticmethod
    def _extract_tool_calls_from_text(text: str, allowed_tool_names: set[str]) -> Optional[List[Dict[str, Any]]]:
        """
        Fallback parser for models (e.g. qwen2.5-coder:14b) that emit tool calls
        as raw JSON, <tool_call>...</tool_call>, or ```json ... ``` inside message.content.
        """
        if not text or not isinstance(text, str) or not allowed_tool_names:
            return None
        stripped = text.strip()
        if not stripped:
            return None

        candidates: List[str] = []
        tc_blocks = re.findall(r"<tool_call>\s*(.*?)\s*</tool_call>", stripped, flags=re.DOTALL | re.IGNORECASE)
        if tc_blocks:
            for block in tc_blocks:
                inner = block.strip()
                fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", inner, flags=re.DOTALL | re.IGNORECASE)
                if fence:
                    inner = fence.group(1).strip()
                if inner:
                    candidates.append(inner)
        elif stripped.startswith("```"):
            fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", stripped, flags=re.DOTALL | re.IGNORECASE)
            if fence:
                inner = fence.group(1).strip()
                if inner:
                    candidates.append(inner)
        elif stripped.startswith("{") or stripped.startswith("["):
            candidates.append(stripped)
        else:
            return None

        if not candidates:
            return None

        parsed_items: List[Dict[str, Any]] = []
        for cand in candidates:
            try:
                obj = json.loads(cand)
            except Exception:
                return None
            if isinstance(obj, dict):
                parsed_items.append(obj)
            elif isinstance(obj, list) and obj:
                for el in obj:
                    if not isinstance(el, dict):
                        return None
                    parsed_items.append(el)
            else:
                return None

        normalized: List[Dict[str, Any]] = []
        for idx, item in enumerate(parsed_items):
            name = item.get("name")
            if not isinstance(name, str) or name not in allowed_tool_names:
                return None
            if "arguments" not in item:
                return None
            raw_args = item["arguments"]
            if isinstance(raw_args, dict):
                args_str = json.dumps(raw_args, ensure_ascii=False)
            elif isinstance(raw_args, str):
                try:
                    parsed_args = json.loads(raw_args)
                except Exception:
                    return None
                if not isinstance(parsed_args, dict):
                    return None
                args_str = raw_args.strip()
            else:
                return None

            normalized.append({
                "index": idx,
                "id": str(item.get("id") or f"call_{uuid.uuid4().hex[:8]}"),
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": args_str,
                },
            })
        return normalized or None

    async def send_chat(
        self,
        messages: List[Dict[str, Any]],
        model: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[Any] = None,
    ) -> Tuple[str, Optional[List[Dict[str, Any]]]]:
        """Non-streaming chat completion via Ollama /api/chat with native tools support."""
        chosen_model = model or self.default_model
        if chosen_model.startswith("ollama/"):
            chosen_model = chosen_model[len("ollama/"):]

        payload: Dict[str, Any] = {
            "model": chosen_model,
            "messages": self._prepare_chat_messages(messages),
            "stream": False,
        }
        if tools:
            payload["tools"] = tools

        allowed_tool_names = self._extract_allowed_tool_names(tools) if tools else set()
        chat_url = f"{self.base_url}/api/chat"
        kwargs = build_httpx_client_kwargs(self._proxy_mode, chat_url, 120.0)
        async with httpx.AsyncClient(**kwargs) as client:
            r = await client.post(chat_url, json=payload)
            r.raise_for_status()
            data = r.json()
            msg = data.get("message") or {}
            content = str(msg.get("content") or "").strip()
            tcs = self._normalize_ollama_tool_calls(msg.get("tool_calls"))
            if not tcs and allowed_tool_names and content:
                extracted = self._extract_tool_calls_from_text(content, allowed_tool_names)
                if extracted:
                    return "", extracted
            return content, tcs

    async def send_chat_stream(
        self,
        messages: List[Dict[str, Any]],
        model: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[Any] = None,
    ) -> AsyncGenerator[Any, None]:
        """Streaming chat completion via Ollama /api/chat supporting tools and tool_calls."""
        chosen_model = model or self.default_model
        if chosen_model.startswith("ollama/"):
            chosen_model = chosen_model[len("ollama/"):]

        payload: Dict[str, Any] = {
            "model": chosen_model,
            "messages": self._prepare_chat_messages(messages),
            "stream": True,
        }
        if tools:
            payload["tools"] = tools

        allowed_tool_names = self._extract_allowed_tool_names(tools) if tools else set()
        buffering_state = "undecided" if allowed_tool_names else "passthrough"
        text_buffer = ""

        chat_url = f"{self.base_url}/api/chat"
        kwargs = build_httpx_client_kwargs(self._proxy_mode, chat_url, 120.0)
        tc_index = 0
        async with httpx.AsyncClient(**kwargs) as client:
            async with client.stream("POST", chat_url, json=payload) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line:
                        continue
                    try:
                        chunk = json.loads(line)
                    except Exception:
                        continue
                    msg = chunk.get("message") or {}
                    raw_tcs = msg.get("tool_calls")
                    if raw_tcs:
                        norm_tcs = self._normalize_ollama_tool_calls(raw_tcs, start_index=tc_index)
                        if norm_tcs:
                            if text_buffer:
                                yield text_buffer
                                text_buffer = ""
                            buffering_state = "passthrough"
                            tc_index += len(norm_tcs)
                            yield {"__zca_tool_calls__": norm_tcs}
                    token = msg.get("content") or ""
                    if token:
                        if buffering_state == "passthrough":
                            yield token
                        elif buffering_state == "buffering":
                            text_buffer += token
                        else:
                            text_buffer += token
                            stripped_start = text_buffer.lstrip()
                            if stripped_start:
                                low = stripped_start.lower()
                                if (
                                    stripped_start.startswith("{")
                                    or stripped_start.startswith("[")
                                    or low.startswith("<tool_call>")
                                    or stripped_start.startswith("```")
                                ):
                                    buffering_state = "buffering"
                                elif "<tool_call>".startswith(low) or "```".startswith(stripped_start):
                                    pass
                                else:
                                    buffering_state = "passthrough"
                                    yield text_buffer
                                    text_buffer = ""
                    if chunk.get("done", False):
                        break

                if text_buffer:
                    if tc_index == 0 and allowed_tool_names:
                        extracted = self._extract_tool_calls_from_text(text_buffer, allowed_tool_names)
                        if extracted:
                            yield {"__zca_tool_calls__": extracted}
                            text_buffer = ""
                    if text_buffer:
                        yield text_buffer

    async def send_prompt_stream(self, prompt: str, model: Optional[str] = None) -> AsyncGenerator[str, None]:
        """Streaming query to Ollama /api/generate (JSON lines stream)."""
        chosen_model = model or self.default_model
        if chosen_model.startswith("ollama/"):
            chosen_model = chosen_model[len("ollama/"):]

        payload = {
            "model": chosen_model,
            "prompt": prompt,
            "stream": True
        }
        gen_url = f"{self.base_url}/api/generate"
        kwargs = build_httpx_client_kwargs(self._proxy_mode, gen_url, 60.0)
        async with httpx.AsyncClient(**kwargs) as client:
            async with client.stream("POST", gen_url, json=payload) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if line:
                        try:
                            chunk = json.loads(line)
                            token = chunk.get("response", "")
                            if token:
                                yield token
                            if chunk.get("done", False):
                                break
                        except Exception:
                            continue
