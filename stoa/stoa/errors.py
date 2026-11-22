"""The one exception type that maps onto an admin API error response."""

from __future__ import annotations


class ApiError(Exception):
    """An error that is reported to the API caller as ``{"error": message}`` with `status`."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
