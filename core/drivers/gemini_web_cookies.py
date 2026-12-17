"""
Isolated Gemini Web (Cookies) Driver for zero-copy-agent.
Uses gemini-webapi HTTP replay with __Secure-1PSID / __Secure-1PSIDTS cookies,
without browser automation or DOM selectors.
"""
import asyncio
import logging
import time
from typing import Any, AsyncIterator, Dict, List, Optional

from core.providers import resolve_http_proxy

logger = logging.getLogger("zcao.gemini_web_cookies")


class GeminiWebCookiesError(RuntimeError):
    """Explicit error from Gemini Web cookie session (auth_required / rate_limited / air_gapped / network_error)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _redact_cookies(text: str, psid: Optional[str] = None, psidts: Optional[str] = None) -> str:
    """Ensures cookie secret values never appear in logs or error payloads."""
    out = str(text or "")
    for secret in (psid, psidts):
        if secret and len(secret) >= 4:
            out = out.replace(secret, "***REDACTED_COOKIE***")
    return out


def format_messages_stateless(
    messages: Optional[List[Dict[str, Any]]] = None,
    fallback_prompt: str = "",
) -> str:
    """Flattens OpenAI messages (system + conversation turns) into a clean stateless prompt."""
    if not messages:
        return (fallback_prompt or "").strip()

    system_parts: List[str] = []
    turns: List[str] = []

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().lower()
        raw_content = msg.get("content")
        if isinstance(raw_content, list):
            content = "\n".join(
                str(p.get("text")) if isinstance(p, dict) and p.get("text") else (str(p) if isinstance(p, str) else "")
                for p in raw_content
            ).strip()
        elif raw_content is None:
            content = ""
        else:
            content = str(raw_content).strip()

        if not content:
            continue
        if role == "system":
            system_parts.append(content)
        elif role == "assistant":
            turns.append(f"Assistant:\n{content}")
        elif role == "tool":
            name = msg.get("name") or "tool"
            turns.append(f"Tool ({name}):\n{content}")
        else:
            turns.append(f"User:\n{content}")

    blocks: List[str] = []
    if system_parts:
        blocks.append("System Instructions:\n" + "\n\n".join(system_parts))
    if len(turns) == 1 and turns[0].startswith("User:\n") and not system_parts:
        return turns[0][len("User:\n"):].strip()
    if turns:
        blocks.extend(turns)
    result = "\n\n".join(blocks).strip()
    return result or (fallback_prompt or "").strip()


class GeminiWebCookiesDriver:
    """Stateless, lock-serialized HTTP-replay driver for Gemini Web via gemini-webapi."""

    def __init__(
        self,
        account_id: str,
        secure_1psid: str,
        secure_1psidts: Optional[str] = None,
        proxy: Optional[str] = "auto",
    ):
        self.account_id = account_id
        self.secure_1psid = (secure_1psid or "").strip()
        psidts_clean = (secure_1psidts or "").strip()
        self.secure_1psidts: Optional[str] = psidts_clean if psidts_clean else None
        self.raw_proxy = proxy or "auto"
        self.resolved_proxy: Optional[str] = resolve_http_proxy(self.raw_proxy)
        self._loop_locks: Dict[int, asyncio.Lock] = {}
        self._client: Any = None
        self._initialized: bool = False

    @property
    def _lock(self) -> asyncio.Lock:
        try:
            loop_id = id(asyncio.get_running_loop())
        except RuntimeError:
            loop_id = 0
        if loop_id not in self._loop_locks:
            self._loop_locks[loop_id] = asyncio.Lock()
        return self._loop_locks[loop_id]

    def _classify_exception(self, exc: Exception) -> GeminiWebCookiesError:
        """Maps gemini-webapi exceptions to explicit error codes without leaking cookies."""
        exc_name = type(exc).__name__.lower()
        msg = _redact_cookies(str(exc), self.secure_1psid, self.secure_1psidts)
        msg_low = msg.lower()

        if (
            "autherror" in exc_name
            or "auth" in msg_low
            or "cookie" in msg_low
            or "unauthorized" in msg_low
            or "401" in msg_low
            or "403" in msg_low
            or "snlm0e" in msg_low
        ):
            return GeminiWebCookiesError(
                "auth_required",
                "Сессия Gemini Web недействительна или куки протухли (auth_required). "
                "Обновите __Secure-1PSID / __Secure-1PSIDTS в «Модели и пул».",
            )

        if (
            "usagelimit" in exc_name
            or "temporarilyblocked" in exc_name
            or "429" in msg_low
            or "rate" in msg_low
            or "limit" in msg_low
            or "captcha" in msg_low
        ):
            return GeminiWebCookiesError(
                "rate_limited",
                f"Gemini Web временно ограничил запросы (rate_limited / 429): {msg or exc_name}",
            )

        return GeminiWebCookiesError(
            "network_error",
            f"Ошибка Gemini Web ({type(exc).__name__}): {msg or 'нет ответа'}",
        )

    async def _ensure_client(self) -> Any:
        if not self.secure_1psid:
            raise GeminiWebCookiesError(
                "auth_required",
                "Не задан cookie __Secure-1PSID для аккаунта Gemini Web (auth_required).",
            )
        if self._client is not None and self._initialized:
            return self._client

        try:
            from gemini_webapi import GeminiClient
        except ImportError as e:
            raise GeminiWebCookiesError(
                "dependency_missing",
                f"Библиотека gemini-webapi не установлена: {e}",
            ) from e

        # Resolve proxy strictly through resolve_http_proxy (never raw 'direct'/'auto')
        self.resolved_proxy = resolve_http_proxy(self.raw_proxy)
        client = GeminiClient(
            secure_1psid=self.secure_1psid,
            secure_1psidts=self.secure_1psidts,
            proxy=self.resolved_proxy,
        )
        try:
            await client.init(
                timeout=120,
                auto_close=False,
                auto_refresh=True,
                verbose=False,
            )
        except Exception as e:
            self._client = None
            self._initialized = False
            raise self._classify_exception(e) from e

        self._client = client
        self._initialized = True
        return self._client

    @staticmethod
    def _resolve_model_arg(model: Optional[str]) -> Optional[str]:
        if not model:
            return None
        m = model.strip().lower()
        if m in ("gemini-web", "gemini-advanced", "auto", "default"):
            return None
        return model.strip()

    async def stream(
        self,
        messages: Optional[List[Dict[str, Any]]] = None,
        *,
        prompt: str = "",
        model: Optional[str] = None,
        air_gapped: bool = False,
    ) -> AsyncIterator[str]:
        """Unified streaming interface: serializes access per account via asyncio.Lock."""
        if air_gapped:
            raise GeminiWebCookiesError(
                "air_gapped",
                "[Air-Gap Policy] Запрос к Gemini Web (Cookies) заблокирован в режиме Air-Gap.",
            )

        prompt_text = format_messages_stateless(messages, fallback_prompt=prompt)
        if not prompt_text:
            raise GeminiWebCookiesError("invalid_request", "Пустой запрос к Gemini Web.")

        model_arg = self._resolve_model_arg(model)

        async with self._lock:
            client = await self._ensure_client()
            try:
                if hasattr(client, "generate_content_stream"):
                    kwargs: Dict[str, Any] = {}
                    if model_arg:
                        kwargs["model"] = model_arg
                    emitted_text = ""
                    async for chunk in client.generate_content_stream(prompt_text, **kwargs):
                        delta = getattr(chunk, "text_delta", None)
                        if delta is None:
                            full = getattr(chunk, "text", None)
                            if isinstance(full, str):
                                if full.startswith(emitted_text):
                                    delta = full[len(emitted_text):]
                                else:
                                    delta = full
                                emitted_text = full
                            else:
                                delta = str(chunk) if chunk else ""
                        else:
                            emitted_text += str(delta)
                        if delta:
                            yield str(delta)
                else:
                    kwargs = {}
                    if model_arg:
                        kwargs["model"] = model_arg
                    resp = await client.generate_content(prompt_text, **kwargs)
                    text = getattr(resp, "text", None)
                    full_text = text if isinstance(text, str) else str(resp or "")
                    chunk_size = 48
                    for idx in range(0, len(full_text), chunk_size):
                        yield full_text[idx:idx + chunk_size]
            except GeminiWebCookiesError:
                raise
            except Exception as e:
                mapped = self._classify_exception(e)
                if mapped.code == "auth_required":
                    self._client = None
                    self._initialized = False
                logger.warning(f"[GeminiWebCookies:{self.account_id}] {mapped.code}: {mapped}")
                raise mapped from e

    async def check_health(self) -> Dict[str, Any]:
        """Validates cookie session initialization without exposing cookie values."""
        t0 = time.time()
        async with self._lock:
            self._client = None
            self._initialized = False
            try:
                await self._ensure_client()
                latency_ms = max(1, int((time.time() - t0) * 1000))
                return {
                    "ok": True,
                    "code": "ok",
                    "latency_ms": latency_ms,
                    "detail": "Сессия Gemini Web (Cookies) активна",
                }
            except GeminiWebCookiesError as e:
                latency_ms = max(1, int((time.time() - t0) * 1000))
                return {
                    "ok": False,
                    "code": e.code,
                    "latency_ms": latency_ms,
                    "detail": str(e),
                }

    async def close(self) -> None:
        if self._client is not None and hasattr(self._client, "close"):
            try:
                await self._client.close()
            except Exception:
                pass
        self._client = None
        self._initialized = False


class GeminiWebCookiesPool:
    """Maintains one persistent GeminiWebCookiesDriver (and asyncio.Lock) per account ID."""

    def __init__(self):
        self._drivers: Dict[str, GeminiWebCookiesDriver] = {}

    def get_driver(
        self,
        account_id: str,
        secure_1psid: str,
        secure_1psidts: Optional[str] = None,
        proxy: Optional[str] = "auto",
    ) -> GeminiWebCookiesDriver:
        psid_clean = (secure_1psid or "").strip()
        psidts_clean = (secure_1psidts or "").strip() or None
        proxy_clean = (proxy or "auto").strip()
        existing = self._drivers.get(account_id)
        if (
            existing is not None
            and existing.secure_1psid == psid_clean
            and existing.secure_1psidts == psidts_clean
            and existing.raw_proxy == proxy_clean
        ):
            return existing

        driver = GeminiWebCookiesDriver(
            account_id=account_id,
            secure_1psid=psid_clean,
            secure_1psidts=psidts_clean,
            proxy=proxy_clean,
        )
        self._drivers[account_id] = driver
        return driver


gemini_web_cookies_pool = GeminiWebCookiesPool()
