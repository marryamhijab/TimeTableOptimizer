"""Read-only diagnostic for the configured staging MongoDB buildInfo command."""

import asyncio
import logging
import re
import sys
from pathlib import Path
from typing import Any

from pymongo import AsyncMongoClient
from pymongo.monitoring import (
    CommandFailedEvent,
    CommandListener,
    CommandStartedEvent,
    CommandSucceededEvent,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))

from staging_config import (  # noqa: E402
    StagingMongoSettings,
    create_staging_event_loop,
    load_staging_mongo_settings,
    make_srv_host_validator,
)


_PYMONGO_LOGGER_NAMES = (
    "pymongo",
    "pymongo.client",
    "pymongo.command",
    "pymongo.connection",
    "pymongo.ocsp_support",
    "pymongo.serverSelection",
    "pymongo.topology",
)


class _SilentCommandListener(CommandListener):
    def started(self, event: CommandStartedEvent) -> None:
        pass

    def succeeded(self, event: CommandSucceededEvent) -> None:
        pass

    def failed(self, event: CommandFailedEvent) -> None:
        pass


def _safe_code_name(exc: Exception) -> str:
    details = getattr(exc, "details", None)
    name = details.get("codeName") if isinstance(details, dict) else None
    if isinstance(name, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", name):
        return name
    return "unavailable"


def _error_code(exc: Exception) -> str:
    code = getattr(exc, "code", None)
    return str(code) if type(code) is int else "unavailable"


def _classification(exc: Exception) -> str:
    details: Any = getattr(exc, "details", None)
    message = details.get("errmsg", "") if isinstance(details, dict) else ""
    normalized = message.casefold() if isinstance(message, str) else ""

    if "bad auth" in normalized or "authentication failed" in normalized:
        return "authentication_failure"
    if any(
        term in normalized
        for term in (
            "not authenticated",
            "authentication required",
            "requires authentication",
        )
    ):
        return "authentication_required"
    if any(
        term in normalized
        for term in (
            "not authorized",
            "not authorised",
            "unauthorized",
            "authorization",
            "permission denied",
            "not permitted",
            "privilege",
        )
    ):
        return "authorization_restriction"
    if any(
        term in normalized
        for term in (
            "unsupported",
            "not supported",
            "not allowed",
            "restricted",
            "command restriction",
        )
    ):
        return "command_restriction"
    if "compatibility" in normalized or "version" in normalized:
        return "compatibility_restriction"
    if normalized:
        return "unclassified_server_error"
    return "server_message_unavailable"


def _print_result(
    *,
    success: bool,
    exc: Exception | None = None,
) -> None:
    print(f"result={'success' if success else 'failure'}")
    if exc is None:
        print("exception_class=none")
        print("error_code=none")
        print("error_code_name=none")
        print("sanitized_classification=buildInfo_succeeded")
        return

    print(f"exception_class={type(exc).__name__}")
    print(f"error_code={_error_code(exc)}")
    print(f"error_code_name={_safe_code_name(exc)}")
    print(f"sanitized_classification={_classification(exc)}")


async def _run_diagnostic(
    settings: StagingMongoSettings,
) -> Exception | None:
    client: AsyncMongoClient[Any] | None = None
    failure: Exception | None = None
    try:
        options: dict[str, Any] = {
            "serverSelectionTimeoutMS": 5000,
            "connectTimeoutMS": 5000,
            "tz_aware": True,
            "tls": True,
            "tlsAllowInvalidCertificates": False,
            "tlsAllowInvalidHostnames": False,
            "event_listeners": [_SilentCommandListener()],
        }
        if settings.srv_hosts:
            options["srv_host_validator"] = make_srv_host_validator(settings)

        client = AsyncMongoClient(settings.database_uri, **options)
        database = client.get_database(settings.database_name)
        await database.command({"buildInfo": 1})
    except Exception as exc:
        failure = exc
    finally:
        if client is not None:
            try:
                await client.close()
            except Exception as exc:
                if failure is None:
                    failure = exc
    return failure


def main() -> None:
    logger_states = []
    for logger_name in _PYMONGO_LOGGER_NAMES:
        logger = logging.getLogger(logger_name)
        logger_states.append((logger, logger.disabled))
        logger.disabled = True

    try:
        settings = load_staging_mongo_settings()
        loop = create_staging_event_loop(settings)
        try:
            failure = loop.run_until_complete(_run_diagnostic(settings))
        finally:
            loop.close()
        _print_result(success=failure is None, exc=failure)
    except Exception as exc:
        _print_result(success=False, exc=exc)
    finally:
        for logger, was_disabled in logger_states:
            logger.disabled = was_disabled


if __name__ == "__main__":
    main()
