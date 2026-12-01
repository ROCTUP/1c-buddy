# Configuration for OpenAI-compatible gateway to 1C.ai

from functools import lru_cache
from typing import Literal, Optional

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


OneCApiMode = Literal["edt", "public"]


class Settings(BaseSettings):
    """
    Settings loaded from environment variables only.
    In Docker: variables are injected via docker-compose env_file directive.
    In local dev: export variables or use docker-compose for consistency.
    """
    model_config = SettingsConfigDict(
        case_sensitive=True,
        extra="ignore",
    )

    # Gateway auth (optional - if not set, OpenAI-compatible API will be disabled)
    OPENAI_COMPAT_API_KEY: Optional[str] = Field(None, description="API key for the gateway", alias="OPENAI_COMPAT_API_KEY")

    # Upstream 1C.ai API
    ONEC_AI_TOKEN: str = Field(..., description="1C.ai API token", alias="ONEC_AI_TOKEN")
    ONEC_AI_BASE_URL: str = Field("https://code.1c.ai", description="Base URL for 1C.ai", alias="ONEC_AI_BASE_URL")
    ONEC_AI_API_MODE: OneCApiMode = "edt"
    ONEC_AI_TIMEOUT: int = Field(60, description="Network timeout in seconds", alias="ONEC_AI_TIMEOUT")

    # Model defaults
    ONEC_AI_UI_LANGUAGE: str = Field("russian", alias="ONEC_AI_UI_LANGUAGE")
    ONEC_AI_PROGRAMMING_LANGUAGE: str = Field("", alias="ONEC_AI_PROGRAMMING_LANGUAGE")
    ONEC_AI_SCRIPT_LANGUAGE: str = Field("", alias="ONEC_AI_SCRIPT_LANGUAGE")
    DEFAULT_SSL_VERSION: str = Field("", alias="DEFAULT_SSL_VERSION")
    DEFAULT_1C_CONFIGURATION: str = Field("", alias="DEFAULT_1C_CONFIGURATION")

    # Session management
    MAX_ACTIVE_SESSIONS: int = Field(5000, alias="MAX_ACTIVE_SESSIONS")
    SESSION_TTL: int = Field(3600, alias="SESSION_TTL")

    # MCP tools input limits
    MCP_TOOL_INPUT_MIN_LENGTH: int = Field(4, alias="MCP_TOOL_INPUT_MIN_LENGTH")
    MCP_TOOL_INPUT_MAX_LENGTH: int = Field(100000, alias="MCP_TOOL_INPUT_MAX_LENGTH")
    MCP_TOOL_CALL_MODE: str = Field(
        "direct",
        alias="MCP_TOOL_CALL_MODE",
        description="How MCP tools call upstream: standard prompt flow or direct exact tool calls",
    )

    # Global input length limit for upstream server (applies to all services: chat, OpenAI API, MCP)
    ONEC_AI_INPUT_MAX_LENGTH: int = Field(700000, alias="ONEC_AI_INPUT_MAX_LENGTH")

    # Outgoing HTTP / TLS
    SSL_VERIFY: bool = Field(
        True,
        alias="SSL_VERIFY",
        description="Verify TLS certificates for outgoing HTTPS requests",
    )

    # HTTP gateway access and request journal
    ADMIN_TOKEN: SecretStr | None = None
    CHAT_ACCESS_TOKEN: SecretStr | None = None
    MCP_ACCESS_TOKEN: SecretStr | None = None
    REQUEST_LOG_ENABLED: bool = True
    REQUEST_LOG_RETENTION_DAYS: int = Field(365, ge=1)

    # Chat file attachments
    MAX_ATTACHED_FILES_SIZE_KB: int = Field(100, alias="MAX_ATTACHED_FILES_SIZE_KB", description="Maximum total size of attached files in KB")

    # Chat customization
    CHAT_CUSTOM_INSTRUCTIONS_ENABLED: bool = Field(False, alias="CHAT_CUSTOM_INSTRUCTIONS_ENABLED")
    CHAT_CUSTOM_MCP_ENABLED: bool = Field(False, alias="CHAT_CUSTOM_MCP_ENABLED")
    CHAT_MCP_PRESETS_ENABLED: bool = True
    CHAT_MCP_PRESETS_FILE: Optional[str] = None
    CHAT_CUSTOM_INSTRUCTIONS_MAX_LENGTH: int = Field(4000, alias="CHAT_CUSTOM_INSTRUCTIONS_MAX_LENGTH")
    CHAT_CUSTOM_MCP_MAX_SERVERS: int = Field(10, alias="CHAT_CUSTOM_MCP_MAX_SERVERS")
    CHAT_CUSTOM_MCP_MAX_TOOLS_PER_SERVER: int = Field(100, alias="CHAT_CUSTOM_MCP_MAX_TOOLS_PER_SERVER")

    # Public model id to report to clients
    PUBLIC_MODEL_ID: str = Field("1c-buddy", alias="PUBLIC_MODEL_ID")

    @property
    def public_agent_api_enabled(self) -> bool:
        return self.ONEC_AI_API_MODE == "public" and bool(self.OPENAI_COMPAT_API_KEY)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def check_gateway_api_key(auth_header: Optional[str], settings: Optional[Settings] = None) -> bool:
    """
    Validate Authorization: Bearer <key> header.
    """
    if not auth_header:
        return False
    parts = auth_header.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    key = parts[1]
    s = settings or get_settings()
    return key == s.OPENAI_COMPAT_API_KEY


def check_gateway_auth_headers(
    authorization: Optional[str], api_key: Optional[str], settings: Settings,
) -> bool:
    return (
        (authorization is not None or api_key is not None)
        and (authorization is None or check_gateway_api_key(authorization, settings))
        and (api_key is None or check_gateway_api_key(f"Bearer {api_key}", settings))
    )
