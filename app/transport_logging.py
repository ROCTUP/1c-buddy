"""Metadata-only HTTP transport diagnostics."""

import logging


class RequestMetadataFilter(logging.Filter):
    """Keep query strings and request headers out of transport diagnostics."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not isinstance(args, tuple):
            return True
        if record.name == "uvicorn.access" and len(args) == 5 and isinstance(args[2], str):
            record.args = (*args[:2], args[2].partition("?")[0], *args[3:])
        if record.name == "uvicorn.asgi" and len(args) == 3 and isinstance(args[2], dict):
            message = dict(args[2])
            if "query_string" in message:
                message["query_string"] = b""
            if "headers" in message:
                message["headers"] = "<...>"
            record.args = (*args[:2], message)
        if record.name == "httpx" and record.msg == 'HTTP Request: %s %s "%s %d %s"' and len(args) == 5:
            record.msg = "Upstream HTTP %s status=%d"
            record.args = (args[0], args[3])
        if record.name == "uvicorn.error" and record.msg == "Exception in ASGI application\n" and record.exc_info:
            record.msg = "Exception in ASGI application (%s)"
            record.args = (record.exc_info[0].__name__,)
            record.exc_info = None
            record.exc_text = None
        return True


def install_request_metadata_filters() -> None:
    for name in ("uvicorn.access", "uvicorn.asgi", "uvicorn.error", "httpx"):
        logger = logging.getLogger(name)
        if not any(isinstance(item, RequestMetadataFilter) for item in logger.filters):
            logger.addFilter(RequestMetadataFilter())
    # httpcore's debug response-header traces can include raw Set-Cookie values.
    logger = logging.getLogger("httpcore")
    logger.setLevel(max(logging.INFO, logger.level))
