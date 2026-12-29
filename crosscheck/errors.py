"""Domain and validation error types for CrossCheck."""


class CrossCheckError(Exception):
    """Base error for validation and domain refusals (exit code 1)."""

    exit_code: int = 1


class BlockedAddressError(CrossCheckError):
    """Raised when SSRF guard blocks a scheme, host, or resolved IP address."""

    def __init__(self, detail: str) -> None:
        if "blocked_address" not in detail:
            detail = f"blocked_address: {detail}"
        super().__init__(detail)
