# OpenAI-compatible schema models for chat completions API

from typing import List, Optional, Literal, Dict, Any, Union
from pydantic import BaseModel

class ContentPart(BaseModel):
    # OpenAI content part (we only need 'text' now; allow extras for forward-compat)
    type: Optional[str] = None
    text: Optional[str] = None
    image_url: Optional[Any] = None
    model_config = {"extra": "allow"}

class FunctionDefinition(BaseModel):
    name: str
    description: str | None = None
    parameters: dict[str, Any] | None = None
    strict: bool | None = None


class FunctionTool(BaseModel):
    type: Literal["function"]
    function: FunctionDefinition


class FunctionArguments(BaseModel):
    name: str
    arguments: str


class FunctionToolCall(BaseModel):
    id: str
    type: Literal["function"] = "function"
    function: FunctionArguments


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    # Accept both string and array-of-parts per OpenAI SDKs
    content: Union[str, List[Union[str, ContentPart, Dict[str, Any]]], None] = None
    tool_calls: list[FunctionToolCall] = []
    tool_call_id: str | None = None
    is_error: bool | None = None
    status: str | None = None
    structured_content: dict[str, Any] | None = None
    details: dict[str, Any] | None = None


class StreamOptions(BaseModel):
    include_usage: bool = False

class ChatCompletionsRequest(BaseModel):
    model: str
    messages: List[ChatMessage]
    stream: Optional[bool] = False
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    presence_penalty: Optional[float] = None
    frequency_penalty: Optional[float] = None
    stop: Optional[List[str]] = None
    n: Optional[int] = None
    user: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
    tools: list[FunctionTool] | None = None
    tool_choice: str | dict[str, Any] | None = None
    parallel_tool_calls: bool | None = None
    stream_options: StreamOptions | None = None
    response_format: Any = None

class ChatMessageResponse(BaseModel):
    role: Literal["assistant"] = "assistant"
    content: str

class ChatChoice(BaseModel):
    index: int = 0
    message: ChatMessageResponse
    finish_reason: Optional[str] = None

class Usage(BaseModel):
    model_config = {"extra": "allow"}
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

class ChatCompletion(BaseModel):
    id: str
    object: Literal["chat.completion"] = "chat.completion"
    created: int
    model: str
    choices: List[ChatChoice]
    usage: Optional[Usage] = None

class DeltaMessage(BaseModel):
    role: Optional[Literal["assistant"]] = None
    content: Optional[str] = None

class ChatCompletionChunkChoice(BaseModel):
    index: int = 0
    delta: DeltaMessage
    finish_reason: Optional[str] = None

class ChatCompletionChunk(BaseModel):
    id: str
    object: Literal["chat.completion.chunk"] = "chat.completion.chunk"
    created: int
    model: str
    choices: List[ChatCompletionChunkChoice]

class ModelData(BaseModel):
    id: str
    object: Literal["model"] = "model"
    created: int
    owned_by: str = "onec-ai"

class ModelList(BaseModel):
    object: Literal["list"] = "list"
    data: List[ModelData]
