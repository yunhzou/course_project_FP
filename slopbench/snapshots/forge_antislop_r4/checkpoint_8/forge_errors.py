"""Errors reported by the Forge command line."""


class ForgeError(Exception):
    """An error with a category and human-readable detail."""

    def __init__(self, category: str, detail: str) -> None:
        super().__init__(detail)
        self.category = category
        self.detail = detail
