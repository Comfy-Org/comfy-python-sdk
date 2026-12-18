"""Backend profiles: Local, Cloud, a deployment or Router, chosen by name.

The core client picks its target from ``COMFY_BASE_URL`` once per process. An
integration needs more: a local ComfyUI and Comfy Cloud side by side,
switchable at run time from the host's preferences. A :class:`Backend` names
one target and where its key comes from; :class:`Backends` holds several and
loads them from a dict or a TOML file.

Key rules match the core client's:

* Cloud, a deployment and Router need a key. A missing one raises
  :class:`~comfy_sdk.exceptions.MissingApiKey` when the client is built,
  before any request.
* Local sends no key, unless the profile sets a token for the proxy.
* A key goes only to its own backend's origin. Each backend gets its own
  client, and each client attaches its key only to the origins it targets.

A Cloud or deployment profile may name a ``project_id`` (Projects, preview):
every job and upload in a session on it then lands in that project.

A profile never renders its key: ``repr`` reports only whether one is set.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from os import PathLike
from typing import Any
from urllib.parse import urlsplit

from comfy_low.transport import validate_project_id

from ..client import (
    API_KEY_ENV_VAR,
    COMFY_CLOUD_BASE_URL,
    COMFY_ROUTER_BASE_URL,
    _check_url,
)
from ..exceptions import MissingApiKey

#: The backend kinds whose jobs and uploads can be placed in a project.
PROJECT_KINDS = ("cloud", "deployment")

#: The backend kinds a profile may name.
BACKEND_KINDS = ("local", "cloud", "deployment", "router")
#: Where comfy-api-proxy listens by default.
DEFAULT_PROXY_URL = "http://127.0.0.1:8189"


def _has_userinfo(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.username is not None or parts.password is not None


@dataclass(frozen=True)
class Backend:
    """One target: a name, a kind, a base URL and where its key comes from.

    Build one with :meth:`local`, :meth:`cloud`, :meth:`deployment` or
    :meth:`router`. ``api_key`` holds a key from the host's own preferences;
    when it is unset, the key is read from the ``api_key_env`` environment
    variable as the client is built.
    """

    name: str
    kind: str
    base_url: str
    api_key_env: str | None = API_KEY_ENV_VAR
    api_key: str | None = field(default=None, repr=False, compare=False)
    #: The project (preview) this backend's jobs and uploads go into; Cloud
    #: and deployments only. ``None`` or ``""`` means the workspace default.
    project_id: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in BACKEND_KINDS:
            raise ValueError(f"backend kind {self.kind!r} is not one of {', '.join(BACKEND_KINDS)}")
        if not self.name:
            raise ValueError("a backend needs a name")
        if _has_userinfo(self.base_url):
            # Checked before _check_url, whose message echoes the URL.
            raise ValueError(
                f"backend {self.name!r} base_url must not carry a user name or password; "
                "pass the key as api_key or api_key_env instead"
            )
        _check_url(self.base_url, f"backend {self.name!r} base_url")
        if not urlsplit(self.base_url).hostname:
            raise ValueError(f"backend {self.name!r} base_url has no host name: {self.base_url!r}")
        if self.kind == "local" and self.api_key_env == API_KEY_ENV_VAR:
            # The shared key is a Cloud key: never send it to a local proxy.
            # A proxy token comes from api_key, or an api_key_env of its own.
            object.__setattr__(self, "api_key_env", None)
        if not self.project_id:
            object.__setattr__(self, "project_id", None)
        elif self.kind not in PROJECT_KINDS:
            raise ValueError(
                f"backend {self.name!r} ({self.kind}) can't take a project_id: "
                "only cloud and deployment backends run jobs in a project"
            )
        else:
            validate_project_id(self.project_id)

    # -- factories --------------------------------------------------------

    @classmethod
    def local(
        cls,
        proxy_url: str = DEFAULT_PROXY_URL,
        *,
        token: str | None = None,
        name: str = "local",
    ) -> Backend:
        """A local ComfyUI behind comfy-api-proxy at ``proxy_url``.

        No key is sent unless ``token`` is set (for a proxy started with
        one). The environment is never read for a local key, so a Cloud key
        in ``COMFY_API_KEY`` stays away from the local proxy.
        """
        return cls(name=name, kind="local", base_url=proxy_url, api_key_env=None, api_key=token)

    @classmethod
    def cloud(
        cls,
        *,
        api_key: str | None = None,
        api_key_env: str | None = API_KEY_ENV_VAR,
        name: str = "cloud",
        project_id: str | None = None,
    ) -> Backend:
        """Comfy Cloud. The key comes from ``api_key``, else ``api_key_env``.

        ``project_id`` (preview; workspaces with Projects enabled) places every
        job and upload of a session on this backend in that project.
        """
        return cls(
            name=name,
            kind="cloud",
            base_url=COMFY_CLOUD_BASE_URL,
            api_key_env=api_key_env,
            api_key=api_key,
            project_id=project_id,
        )

    @classmethod
    def deployment(
        cls,
        base_url: str,
        *,
        api_key: str | None = None,
        api_key_env: str | None = API_KEY_ENV_VAR,
        name: str = "deployment",
        project_id: str | None = None,
    ) -> Backend:
        """A serverless or self-hosted deployment at ``base_url``. Needs a key.

        ``project_id`` places every job and upload in that project, as on
        :meth:`cloud`.
        """
        return cls(
            name=name, kind="deployment", base_url=base_url, api_key_env=api_key_env,
            api_key=api_key, project_id=project_id,
        )  # fmt: skip

    @classmethod
    def router(
        cls,
        *,
        api_key: str | None = None,
        api_key_env: str | None = API_KEY_ENV_VAR,
        base_url: str = COMFY_ROUTER_BASE_URL,
        name: str = "router",
    ) -> Backend:
        """Comfy Router, for single partner-model calls through ``client.models``."""
        return cls(
            name=name, kind="router", base_url=base_url, api_key_env=api_key_env,
            api_key=api_key,
        )  # fmt: skip

    # -- keys -------------------------------------------------------------

    @property
    def needs_key(self) -> bool:
        """Whether this backend refuses requests without a key."""
        return self.kind != "local"

    @property
    def has_key(self) -> bool:
        """Whether a key resolves right now (from ``api_key`` or the environment)."""
        return self.resolve_key(required=False) is not None

    def resolve_key(self, *, required: bool | None = None) -> str | None:
        """The key to send: ``api_key``, else ``api_key_env``'s value.

        Blank values count as unset. With ``required`` (default: whether the
        backend :attr:`needs_key`), a missing key raises
        :class:`~comfy_sdk.exceptions.MissingApiKey` naming where it was
        looked for.
        """
        candidates = [self.api_key]
        if self.api_key_env:
            candidates.append(os.environ.get(self.api_key_env))
        for candidate in candidates:
            if candidate and candidate.strip():
                return candidate.strip()
        if self.needs_key if required is None else required:
            where = f"set {self.api_key_env} or " if self.api_key_env else ""
            raise MissingApiKey(
                f"backend {self.name!r} ({self.kind}) needs an API key: "
                f"{where}pass api_key to the profile"
            )
        return None

    def with_key(self, api_key: str | None) -> Backend:
        """A copy of this profile using ``api_key`` (from host preferences)."""
        return replace(self, api_key=api_key)

    def with_project(self, project_id: str | None) -> Backend:
        """A copy of this profile placing its jobs in ``project_id`` (``None``: the default)."""
        return replace(self, project_id=project_id)

    # -- serialization ----------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """The profile as plain data, **without** its key, for saving to settings."""
        data: dict[str, Any] = {"kind": self.kind, "base_url": self.base_url}
        if self.kind != "local":
            # "" records a disabled source, so loading it doesn't fall back to
            # COMFY_API_KEY (TOML has no null).
            data["api_key_env"] = self.api_key_env or ""
        elif self.api_key_env:
            # a local proxy's own token source; it is never COMFY_API_KEY
            data["api_key_env"] = self.api_key_env
        if self.project_id:
            data["project_id"] = self.project_id
        return data

    @classmethod
    def from_dict(cls, name: str, data: Mapping[str, Any]) -> Backend:
        """Build a profile from ``{"kind": ..., "base_url": ..., "api_key_env": ...}``.

        ``base_url`` may be left out for ``cloud`` and ``router``.
        ``project_id`` is read for ``cloud`` and ``deployment`` and refused
        for the others. An ``api_key_env`` of ``""`` means no environment
        key source (what :meth:`to_dict` writes for one). Keys are never read
        from this data: keep them in host preferences or the environment, and
        add one with :meth:`with_key`.
        """
        if "api_key" in data or "token" in data:
            raise ValueError(
                f"backend {name!r}: keys don't belong in profile data; "
                "use api_key_env or Backend.with_key()"
            )
        kind = data.get("kind")
        base_url = data.get("base_url")
        env = data.get("api_key_env", API_KEY_ENV_VAR)
        if env is not None and not isinstance(env, str):
            raise ValueError(f"backend {name!r}: api_key_env must be a string")
        env = env or None  # "" or null: no environment key source
        project = data.get("project_id")
        if project is not None and not isinstance(project, str):
            raise ValueError(f"backend {name!r}: project_id must be a string")
        if project and kind not in PROJECT_KINDS:
            raise ValueError(
                f"backend {name!r} ({kind}) can't take a project_id: "
                "only cloud and deployment backends run jobs in a project"
            )
        if kind == "local":
            local = cls.local(base_url or DEFAULT_PROXY_URL, name=name)
            if "api_key_env" in data and env:
                # the constructor still drops a shared COMFY_API_KEY source
                local = replace(local, api_key_env=env)
            return local
        if kind == "cloud":
            return cls(
                name=name, kind="cloud", base_url=base_url or COMFY_CLOUD_BASE_URL,
                api_key_env=env, project_id=project,
            )  # fmt: skip
        if kind == "router":
            return cls.router(
                base_url=base_url or COMFY_ROUTER_BASE_URL, api_key_env=env, name=name
            )
        if kind == "deployment":
            if not base_url:
                raise ValueError(f"backend {name!r}: a deployment needs base_url")
            return cls.deployment(base_url, api_key_env=env, name=name, project_id=project)
        raise ValueError(
            f"backend {name!r}: kind {kind!r} is not one of {', '.join(BACKEND_KINDS)}"
        )

    def __repr__(self) -> str:
        return (
            f"Backend(name={self.name!r}, kind={self.kind!r}, base_url={self.base_url!r}, "
            f"key_set={self.api_key is not None}"
            + (f", project_id={self.project_id!r})" if self.project_id else ")")
        )


def _check_profile_name(name: str) -> None:
    # Saved settings keep the default's name under "default" beside the profiles.
    if name == "default":
        raise ValueError("'default' is reserved for the default profile's name; pick another")


class Backends:
    """A named set of :class:`Backend` profiles with one default.

    Load from host preferences with :meth:`from_dict` or :meth:`from_toml`::

        [backends]
        default = "local"

        [backends.local]
        kind = "local"
        base_url = "http://127.0.0.1:8189"

        [backends.cloud]
        kind = "cloud"
    """

    def __init__(self, backends: Mapping[str, Backend] | None = None, default: str | None = None):
        for name in backends or {}:
            _check_profile_name(name)
        self._backends: dict[str, Backend] = dict(backends or {})
        if default is not None and default not in self._backends:
            raise KeyError(f"default backend {default!r} is not defined")
        self._default = default

    @classmethod
    def standard(cls) -> Backends:
        """``local`` (the default), ``cloud`` and ``router`` with their usual URLs."""
        return cls(
            {"local": Backend.local(), "cloud": Backend.cloud(), "router": Backend.router()},
            default="local",
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Backends:
        """Load ``{"default": name, name: {kind, base_url, api_key_env}, ...}``.

        A top-level ``backends`` table is unwrapped, so a whole TOML or JSON
        settings file can be passed as is.
        """
        table = data.get("backends", data)
        if not isinstance(table, Mapping):
            raise ValueError("backends must be a table")
        default = table.get("default")
        if default is not None and not isinstance(default, str):
            raise ValueError("backends.default must be a backend name")
        profiles = {}
        for name, entry in table.items():
            if name == "default":
                continue
            if not isinstance(entry, Mapping):
                raise ValueError(f"backend {name!r} must be a table")
            profiles[name] = Backend.from_dict(name, entry)
        return cls(profiles, default=default)

    @classmethod
    def from_toml(cls, path: str | PathLike[str]) -> Backends:
        """:meth:`from_dict` on a TOML file. Needs Python 3.11+ (``tomllib``)."""
        try:
            import tomllib
        except ModuleNotFoundError:  # Python 3.10
            raise RuntimeError(
                "reading TOML needs Python 3.11 or later; load the file yourself "
                "and pass the data to Backends.from_dict()"
            ) from None
        with open(path, "rb") as fh:
            return cls.from_dict(tomllib.load(fh))

    def to_dict(self) -> dict[str, Any]:
        """The profiles as plain data, without keys, under ``backends``."""
        table: dict[str, Any] = {}
        if self._default is not None:
            table["default"] = self._default
        for name, backend in self._backends.items():
            table[name] = backend.to_dict()
        return {"backends": table}

    def add(self, backend: Backend, *, default: bool = False) -> None:
        """Add or replace a profile; ``default=True`` also makes it the default."""
        _check_profile_name(backend.name)
        self._backends[backend.name] = backend
        if default:
            self._default = backend.name

    def get(self, name: str | None = None) -> Backend:
        """The profile called ``name``, or the default one. ``KeyError`` lists the names."""
        key = name if name is not None else self._default
        if key is None:
            raise KeyError("no backend name given and no default set")
        try:
            return self._backends[key]
        except KeyError:
            raise KeyError(
                f"unknown backend {key!r}; defined: {', '.join(self._backends) or '(none)'}"
            ) from None

    @property
    def default(self) -> str | None:
        """The default profile's name."""
        return self._default

    @property
    def names(self) -> list[str]:
        """Every profile name, in the order added."""
        return list(self._backends)

    def __iter__(self) -> Iterator[Backend]:
        return iter(self._backends.values())

    def __len__(self) -> int:
        return len(self._backends)

    def __contains__(self, name: object) -> bool:
        return name in self._backends

    def __repr__(self) -> str:
        return f"Backends(names={self.names!r}, default={self._default!r})"


__all__ = ["BACKEND_KINDS", "DEFAULT_PROXY_URL", "Backend", "Backends"]
