"""Request middleware for bounded allocation-file upload bodies."""

import json
from typing import Any

from starlette.exceptions import HTTPException


class AllocationUploadSizeLimitMiddleware:
    def __init__(
        self,
        app: Any,
        *,
        upload_path: str,
        max_file_bytes: int,
        max_file_count: int = 1,
        multipart_overhead_bytes: int = 64 * 1024,
    ) -> None:
        self.app = app
        self.upload_path = upload_path.rstrip("/")
        self.max_request_bytes = (
            max_file_bytes * max_file_count + multipart_overhead_bytes
        )

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if (
            scope.get("type") != "http"
            or scope.get("method") != "POST"
            or scope.get("path", "").rstrip("/") != self.upload_path
        ):
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", ()))
        content_length = headers.get(b"content-length")
        if content_length is not None:
            try:
                declared_size = int(content_length)
            except ValueError:
                declared_size = 0
            if declared_size > self.max_request_bytes:
                await self._send_too_large(send)
                return

        received_size = 0

        async def limited_receive() -> dict[str, Any]:
            nonlocal received_size
            message = await receive()
            if message.get("type") == "http.request":
                received_size += len(message.get("body", b""))
                if received_size > self.max_request_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            "Allocation upload exceeds the configured request-size limit."
                        ),
                    )
            return message

        await self.app(scope, limited_receive, send)

    @staticmethod
    async def _send_too_large(send: Any) -> None:
        body = json.dumps(
            {"detail": "Allocation upload exceeds the configured request-size limit."}
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
