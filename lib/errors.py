"""Errors whose message is written for the caller.

The MCP server sends these messages to the client, and so to the AI provider
behind it. Never put internal detail in one.
"""

from __future__ import annotations


class CallerError(Exception):
    """A mistake the caller can correct from the message."""


class InvalidInputError(CallerError, ValueError):
    """An argument is missing, malformed or not allowed."""


class NotFoundError(CallerError, LookupError):
    """The caller asked for something that does not exist."""
