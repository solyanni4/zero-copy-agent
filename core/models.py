import time
from typing import List, Optional, Union, Dict, Any
from pydantic import BaseModel, Field, ConfigDict

class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: str
    content: Optional[Union[str, List[Dict[str, Any]], Any]] = None
    name: Optional[str] = None
    tool_calls: Optional[List[Dict[str, Any]]] = None
    tool_call_id: Optional[str] = None

class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str = "gemini-3-flash-preview"
    messages: List[ChatMessage]
    temperature: Optional[float] = 0.7
    top_p: Optional[float] = 1.0
    n: Optional[int] = 1
    stream: Optional[bool] = False
    max_tokens: Optional[int] = None
    max_completion_tokens: Optional[int] = None
    presence_penalty: Optional[float] = 0.0
    frequency_penalty: Optional[float] = 0.0
    user: Optional[str] = None
    response_format: Optional[Union[Dict[str, Any], Any]] = None
    tools: Optional[List[Dict[str, Any]]] = None
    tool_choice: Optional[Union[str, Dict[str, Any]]] = None
    functions: Optional[List[Dict[str, Any]]] = None
    parallel_tool_calls: Optional[bool] = None
    stop: Optional[Union[str, List[str]]] = None
    stream_options: Optional[Dict[str, Any]] = None

class AddKeyRequest(BaseModel):
    provider: Optional[str] = None
    name: Optional[str] = None
    id: Optional[str] = None
    protocol: Optional[str] = None  # "openai_compatible" | "anthropic" | "gemini" | "gemini_web_cookies"
    api_key: str = ""
    secure_1psid: Optional[str] = None
    secure_1psidts: Optional[str] = None
    alias: Optional[str] = None
    base_url: Optional[str] = None
    proxy: Optional[str] = "auto"
    models: Optional[List[str]] = None

class ProbeProviderRequest(BaseModel):
    provider: Optional[str] = None
    name: Optional[str] = None
    protocol: str = "openai_compatible"
    api_key: str = ""
    base_url: Optional[str] = None
    proxy: Optional[str] = "auto"
    models: Optional[List[str]] = None

class PlaygroundRequest(BaseModel):
    prompt: str
    model: Optional[str] = None

class ChoiceMessage(BaseModel):
    role: str = "assistant"
    content: Optional[str] = None
    tool_calls: Optional[List[Dict[str, Any]]] = None

class Choice(BaseModel):
    index: int = 0
    message: ChoiceMessage
    finish_reason: Optional[str] = "stop"

class DeltaMessage(BaseModel):
    role: Optional[str] = None
    content: Optional[str] = None
    tool_calls: Optional[List[Dict[str, Any]]] = None

class StreamChoice(BaseModel):
    index: int = 0
    delta: DeltaMessage
    finish_reason: Optional[str] = None

class Usage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

class ChatCompletionResponse(BaseModel):
    id: str
    object: str = "chat.completion"
    created: int = Field(default_factory=lambda: int(time.time()))
    model: str
    choices: List[Choice]
    usage: Usage

class ChatCompletionStreamResponse(BaseModel):
    id: str
    object: str = "chat.completion.chunk"
    created: int = Field(default_factory=lambda: int(time.time()))
    model: str
    choices: List[StreamChoice]

class ModelCard(BaseModel):
    id: str
    object: str = "model"
    created: int = 1731500000
    owned_by: str = "zero-copy-agent"
    contour: Optional[str] = None

class ModelListResponse(BaseModel):
    object: str = "list"
    data: List[ModelCard]
