"""Errors exposed by the Forge command line."""


class ForgeError(Exception):
    """An operation failure with a public error category and detail."""

    def __init__(self, category: str, detail: str) -> None:
        super().__init__(detail)
        self.category = category
