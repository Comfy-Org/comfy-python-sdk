"""Backend profiles, the registry, and sessions built from them.

The key-isolation tests run two stub servers in one process: each session must
send its own key to its own origin and nothing to the other.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from comfy_sdk import API_KEY_ENV_VAR, AsyncComfy, Comfy, MissingApiKey
from comfy_sdk.integrations import (
    DEFAULT_PROXY_URL,
    AsyncSession,
    Backend,
    Backends,
    BoundWorkflow,
    Session,
)

FIXTURES = Path(__file__).parent / "fixtures" / "interface"


def _wf() -> BoundWorkflow:
    return BoundWorkflow.from_file(FIXTURES / "wrapper_comfy_interface.json")


# --- profiles -------------------------------------------------------------------


def test_factories() -> None:
    assert Backend.local().base_url == DEFAULT_PROXY_URL
    assert Backend.cloud().base_url == "https://cloud.comfy.org"
    assert Backend.router().base_url == "https://api.comfy.org"
    dep = Backend.deployment("https://example.invalid/d/1", name="studio")
    assert (dep.name, dep.kind) == ("studio", "deployment")


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"name": "x", "kind": "space", "base_url": "http://a"}, "kind"),
        ({"name": "", "kind": "local", "base_url": "http://a"}, "name"),
        ({"name": "x", "kind": "local", "base_url": "ftp://a"}, "http"),
        ({"name": "x", "kind": "local", "base_url": "http://a/?q=1"}, "query"),
    ],
)
def test_invalid_profiles(kwargs: dict, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        Backend(**kwargs)


def test_key_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(API_KEY_ENV_VAR, raising=False)
    with pytest.raises(MissingApiKey, match=API_KEY_ENV_VAR):
        Backend.cloud().resolve_key()
    assert Backend.cloud().has_key is False
    monkeypatch.setenv(API_KEY_ENV_VAR, "  env-key \n")
    assert Backend.cloud().resolve_key() == "env-key"
    # An explicit key (from host preferences) wins over the environment.
    assert Backend.cloud(api_key="pref-key").resolve_key() == "pref-key"
    assert Backend.cloud().with_key("pref-key").resolve_key() == "pref-key"
    # A custom variable is read instead of the default one.
    monkeypatch.setenv("STUDIO_KEY", "studio")
    assert Backend.deployment("https://d.invalid", api_key_env="STUDIO_KEY").resolve_key() == (
        "studio"
    )


def test_local_never_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(API_KEY_ENV_VAR, "cloud-key")
    assert Backend.local().resolve_key() is None
    assert Backend.local(token="proxy-token").resolve_key() == "proxy-token"


def test_repr_and_to_dict_never_hold_the_key() -> None:
    backend = Backend.cloud(api_key="secret-key-123")
    assert "secret-key-123" not in repr(backend)
    assert "key_set=True" in repr(backend)
    assert "secret-key-123" not in json.dumps(backend.to_dict())
    assert "secret-key-123" not in repr(Backend.local(token="secret-key-123"))


# --- registry -------------------------------------------------------------------


def test_registry_round_trip() -> None:
    data = {
        "backends": {
            "default": "local",
            "local": {"kind": "local", "base_url": "http://127.0.0.1:8189"},
            "cloud": {"kind": "cloud"},
            "studio": {
                "kind": "deployment",
                "base_url": "https://d.invalid",
                "api_key_env": "STUDIO_KEY",
            },
        }
    }
    backends = Backends.from_dict(data)
    assert backends.names == ["local", "cloud", "studio"]
    assert backends.get().kind == "local"
    assert backends.get("studio").api_key_env == "STUDIO_KEY"
    assert Backends.from_dict(backends.to_dict()).names == backends.names
    assert "studio" in backends and len(backends) == 3


def test_registry_errors() -> None:
    with pytest.raises(KeyError, match="defined: local"):
        Backends({"local": Backend.local()}).get("cloud")
    with pytest.raises(KeyError, match="no default"):
        Backends({"local": Backend.local()}).get()
    with pytest.raises(KeyError):
        Backends({}, default="local")
    with pytest.raises(ValueError, match="keys don't belong"):
        Backends.from_dict({"cloud": {"kind": "cloud", "api_key": "x"}})
    with pytest.raises(ValueError, match="needs base_url"):
        Backends.from_dict({"d": {"kind": "deployment"}})


def test_standard_and_add() -> None:
    backends = Backends.standard()
    assert backends.names == ["local", "cloud", "router"] and backends.default == "local"
    backends.add(Backend.deployment("https://d.invalid", name="studio"), default=True)
    assert backends.get().name == "studio"


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is 3.11+")
def test_from_toml(tmp_path: Path) -> None:
    path = tmp_path / "prefs.toml"
    path.write_text(
        '[backends]\ndefault = "cloud"\n[backends.cloud]\nkind = "cloud"\n'
        '[backends.local]\nkind = "local"\n'
    )
    backends = Backends.from_toml(path)
    assert backends.default == "cloud" and backends.names == ["cloud", "local"]


# --- sessions on backends -------------------------------------------------------


def test_two_backends_each_send_their_own_key(server, second_server) -> None:
    server.state.require_auth = True
    second_server.state.require_auth = True
    first = Backend.deployment(server.base_url, api_key="key-one", name="one")
    second = Backend.deployment(second_server.base_url, api_key="key-two", name="two")
    with Session(first) as a, Session(second) as b:
        a.run(_wf())
        b.run(_wf())
    assert server.state.last_auth_header == "Bearer key-one"
    assert second_server.state.last_auth_header == "Bearer key-two"


def test_local_sends_no_key_even_with_one_in_the_environment(
    server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(API_KEY_ENV_VAR, "cloud-key")
    with Session(Backend.local(server.base_url)) as session:
        session.run(_wf())
    assert server.state.last_auth_header == ""


def test_missing_key_fails_before_any_request(server, monkeypatch) -> None:
    monkeypatch.delenv(API_KEY_ENV_VAR, raising=False)
    with pytest.raises(MissingApiKey):
        Session(Backend.deployment(server.base_url))
    assert server.state.last_auth_header is None


def test_router_session_uses_models_and_refuses_workflows(server) -> None:
    backend = Backend.router(api_key="router-key", base_url=server.base_url)
    with Session(backend) as session:
        assert session.client._low.router_base_url == server.base_url
        with pytest.raises(ValueError, match="Comfy Router"):
            session.run(_wf())
        assert session.models is session.client.models


def test_session_from_a_client_does_not_close_it(server) -> None:
    with Comfy() as client:
        with Session(client) as session:
            assert session.backend is None
        client.jobs  # still usable: the session did not own it
        session.run(_wf())


async def test_async_sessions_on_two_backends(server, second_server) -> None:
    server.state.require_auth = True
    second_server.state.require_auth = True
    async with (
        AsyncSession(Backend.deployment(server.base_url, api_key="key-one")) as a,
        AsyncSession(Backend.deployment(second_server.base_url, api_key="key-two")) as b,
    ):
        await a.run(_wf())
        await b.run(_wf())
        with pytest.raises(ValueError, match="Comfy Router"):
            await AsyncSession(Backend.router(api_key="k")).run(_wf())
    assert server.state.last_auth_header == "Bearer key-one"
    assert second_server.state.last_auth_header == "Bearer key-two"
    async with AsyncComfy() as client:
        assert AsyncSession(client).backend is None


# --- credentials stay where they belong -----------------------------------------------


def test_a_local_profile_never_reads_the_shared_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COMFY_API_KEY", "cloud-key")
    built = Backend(name="local", kind="local", base_url="http://127.0.0.1:8189")
    assert built.api_key_env is None and built.resolve_key() is None
    with_token = Backend(name="local", kind="local", base_url="http://127.0.0.1:8189", api_key="t")
    assert with_token.resolve_key() == "t"
    monkeypatch.setenv("MY_PROXY_TOKEN", "p")
    own_env = Backend(
        name="local", kind="local", base_url="http://127.0.0.1:8189", api_key_env="MY_PROXY_TOKEN"
    )
    assert own_env.resolve_key() == "p"


def test_a_url_with_credentials_is_refused() -> None:
    with pytest.raises(ValueError, match="user name or password") as err:
        Backend.deployment("https://me:s3cret@deploy.example.com")
    assert "s3cret" not in str(err.value)


def test_a_disabled_key_source_survives_a_save(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COMFY_API_KEY", "cloud-key")
    profile = Backend.deployment("https://deploy.example.com", api_key_env=None, name="d")
    data = profile.to_dict()
    assert data["api_key_env"] == ""
    loaded = Backend.from_dict("d", data)
    assert loaded.api_key_env is None
    with pytest.raises(MissingApiKey):
        loaded.resolve_key()


def test_a_url_without_a_host_is_refused() -> None:
    with pytest.raises(ValueError, match="no host name"):
        Backend.deployment("http://:8189")
    assert Backend.deployment("http://10.0.0.5:8189/prefix").base_url.endswith("/prefix")


def test_default_is_not_a_profile_name() -> None:
    with pytest.raises(ValueError, match="reserved"):
        Backends().add(Backend.local(name="default"))
    with pytest.raises(ValueError, match="reserved"):
        Backends({"default": Backend.local(name="default")})
