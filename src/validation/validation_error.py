from __future__ import annotations


class ValidationError(Exception):
    """A repository rule is violated. The message names the file and the rule."""
