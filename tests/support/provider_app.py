"""The in-process ``/api/v1`` provider app for the pact verifier (ADR-029).

``build_provider_app(world)`` serves the production route table of
``nextcloud_mcp_server.app.management_routes`` in ``login_flow`` mode, the
mode Astrolabe's deployments run, without ``get_app()``: no OIDC discovery and
no lifespan. What the lifespan would publish on ``app.state`` is set from a
:class:`ProviderWorld`, a mutable bag of fakes that the provider states edit.

Only what lies behind the handlers is faked (the token verifier, the stored
credentials, the Nextcloud client, the vector store, the task producer); the
handlers and their validation are the real ones.

Built to grow: ``get_app()`` mounts the MCP app at ``/`` last, after these
routes. A verifier for ``POST /mcp`` appends that ``Mount("/", ...)`` to the
list :func:`provider_routes` returns, and adds the MCP ``verify_token`` method
to :class:`FakeTokenVerifier`. This module mounts no ``/mcp``.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from mcp.server.auth.provider import AccessToken
from starlette.applications import Starlette
from starlette.routing import BaseRoute

#: The one bearer the provider accepts: the fake verifier's token, the
#: webhook secret and the ``vector_store_*`` tokens. Invented, not a credential.
TEST_BEARER = "pact-provider-test-bearer"  # noqa: S105
TEST_USER = "pact-user"
TEST_HOST = "https://cloud.example.test"


class FakeTokenVerifier:
    """Accepts exactly ``bearer`` as ``user`` with ``semantic.read``.

    Stands in for ``login_flow_verifier`` behind
    ``app.state.oauth_context["token_verifier"]``, so the real
    ``validate_token_and_get_user`` runs. Any other token verifies as ``None``,
    which the handlers answer with 401.
    """

    def __init__(
        self,
        bearer: str = TEST_BEARER,
        user: str = TEST_USER,
        scopes: tuple[str, ...] = ("semantic.read",),
    ) -> None:
        self.bearer = bearer
        self.user = user
        self.scopes = list(scopes)

    async def verify_token_for_management_api(self, token: str) -> AccessToken | None:
        if token != self.bearer:
            return None
        return AccessToken(
            token=token,
            client_id="astrolabe",
            scopes=list(self.scopes),
            expires_at=int(time.time()) + 3600,
            resource=self.user,
        )


class FakeTaskProducer:
    """Accepts every queued document task and keeps it for inspection."""

    def __init__(self) -> None:
        self.tasks: list[Any] = []

    async def send(self, task: Any) -> None:
        self.tasks.append(task)

    def send_nowait(self, task: Any) -> None:
        self.tasks.append(task)


@dataclass
class ProviderWorld:
    """The fakes one provider run serves from; provider states edit them.

    ``settings`` is a real ``Settings`` in ``login_flow`` mode. Handlers that
    call ``get_settings()`` read it (the caller patches ``get_settings`` to
    return it), so a state may flip a field such as ``vector_sync_enabled`` at
    request time.
    """

    settings: Any
    verifier: FakeTokenVerifier = field(default_factory=FakeTokenVerifier)
    producer: FakeTaskProducer | None = field(default_factory=FakeTaskProducer)
    extras: dict[str, Any] = field(default_factory=dict)


def provider_settings(**overrides: Any):
    """Settings in ``login_flow`` mode with vector sync and the webhook on, so
    every gated route is assembled; states turn fields off at request time."""
    from nextcloud_mcp_server.config import Settings  # noqa: PLC0415

    values: dict[str, Any] = {
        "deployment_mode": "login_flow",
        "nextcloud_host": TEST_HOST,
        "vector_sync_enabled": True,
        "webhook_secret": TEST_BEARER,
        "vector_store_status_token": TEST_BEARER,
        "vector_store_failures_token": TEST_BEARER,
    }
    values.update(overrides)
    return Settings(**values)


def provider_routes(world: ProviderWorld) -> list[BaseRoute]:
    """The routes ``get_app()`` mounts between the health routes and the
    OAuth/PRM routes, for ``world.settings`` in ``login_flow`` mode. A ``/mcp``
    verifier appends the ``/`` MCP mount to this list, last."""
    from nextcloud_mcp_server.app import management_routes  # noqa: PLC0415
    from nextcloud_mcp_server.config_validators import AuthMode  # noqa: PLC0415

    return management_routes(world.settings, AuthMode.LOGIN_FLOW)


def build_provider_app(world: ProviderWorld) -> Starlette:
    """A Starlette app of :func:`provider_routes`, with the ``app.state`` the
    lifespan would publish (``_install_login_flow_oauth_context``) taken from
    ``world``."""
    app = Starlette(routes=provider_routes(world))
    app.state.oauth_context = {
        "storage": world.extras.get("storage"),
        "oauth_client": None,
        "token_verifier": world.verifier,
        "config": {
            "mcp_server_url": "http://localhost",
            "discovery_url": f"{TEST_HOST}/.well-known/openid-configuration",
            "client_id": "pact-provider",
            "client_secret": "invented",  # noqa: S106
            "scopes": "openid",
            "nextcloud_host": TEST_HOST,
            "nextcloud_resource_uri": TEST_HOST,
            "oauth_provider": "nextcloud",
        },
    }
    app.state.task_producer = world.producer
    return app
