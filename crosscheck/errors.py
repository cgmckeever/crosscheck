class CrossCheckError(Exception):
    """A refusal: reported on stderr with exit code 1, nothing persisted."""


class BlockedAddress(CrossCheckError):
    """A fetch refused by the SSRF guard. The message carries a fixed token."""

    def __init__(self, detail: str):
        super().__init__(f"blocked_address: {detail}")
