"""Errors raised by the experimental :mod:`comfy_sdk.integrations` layer.

All of them are local: each one is raised before any request is made, so a
caller can show it next to the field that caused it. They descend from
:class:`~comfy_sdk.exceptions.ComfyError`, so a broad ``except ComfyError``
still catches them.
"""

from __future__ import annotations

from .._errors import ComfyError


class InvalidInterface(ComfyError):
    """A workflow interface manifest is malformed.

    ``path`` names the offending field, such as ``inputs[2].type``, so a tool
    that writes manifests can point at it.
    """

    def __init__(self, message: str, *, path: str | None = None) -> None:
        super().__init__(message, code="invalid_interface")
        self.path = path


class UnknownInput(ComfyError):
    """A value was set for an input name the interface does not define.

    ``valid`` lists the names the interface does define.
    """

    def __init__(self, name: str, valid: list[str]) -> None:
        listed = ", ".join(valid) if valid else "(none)"
        super().__init__(
            f"unknown input {name!r}; this workflow's inputs are: {listed}",
            code="unknown_input",
        )
        self.name = name
        self.valid = valid


class InvalidInputValue(ComfyError):
    """A value does not fit its input's type, options or range."""

    def __init__(self, name: str, reason: str) -> None:
        super().__init__(f"input {name!r}: {reason}", code="invalid_input_value")
        self.name = name
        self.reason = reason


class ProxyError(ComfyError):
    """comfy-api-proxy could not be started, reached or reused."""

    def __init__(self, message: str, *, code: str = "proxy_error") -> None:
        super().__init__(message, code=code)


class ProxyNotInstalled(ProxyError):
    """The ``local`` extra (comfy-api-proxy) is not installed in this Python."""

    def __init__(self) -> None:
        super().__init__(
            "comfy-api-proxy is not installed; install it with "
            "pip install 'comfy-sdk[local]' (or bundle its wheel with your app)",
            code="proxy_not_installed",
        )


class SpendNotAllowed(ComfyError):
    """A run would spend Comfy Credits on a session with ``allow_spend=False``.

    Raised before any request that could charge. ``partner_nodes`` names the
    Partner Nodes that would charge; it is empty when the session couldn't
    read the backend's node list to check, and then ``reason`` says so.
    """

    def __init__(self, partner_nodes: tuple[str, ...] = (), *, reason: str | None = None) -> None:
        if reason is None:
            reason = "this workflow uses Partner Nodes, which spend Comfy Credits: " + ", ".join(
                partner_nodes
            )
        super().__init__(
            f"{reason}; create the session with allow_spend=True to run it",
            code="spend_not_allowed",
        )
        self.partner_nodes = partner_nodes
        self.reason = reason


__all__ = [
    "InvalidInputValue",
    "InvalidInterface",
    "ProxyError",
    "ProxyNotInstalled",
    "SpendNotAllowed",
    "UnknownInput",
]
