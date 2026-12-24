"""Calls to a sentinel sidecar for a provider whose SDK can't send a request to a path Inspect chooses."""

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx

from inspect_ai._util.http_defaults import default_async_client


class SidecarStatusError(Exception):
    """The proxy answered a request to the sidecar with an HTTP error status."""

    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"Error code: {status_code} - {body}")
        self.status_code = status_code
        """The status, which tells the probe whether there is a sidecar (`_no_answer`)."""


class SidecarHttpClient:
    """Sends the probe and the calls to the sidecar's endpoint for evals to a model's proxy, with the model's credentials.

    `get` and `post` take the arguments that `probe` and `Sidecar.call` pass to the Anthropic and OpenAI SDK clients, and raise `SidecarStatusError` for an error status, as those SDKs raise an error with a `status_code`. Each request uses an HTTP client of its own, as the Google provider builds a client for each of its model calls.

    A request refused with a 401 is sent once more where `credentials` gives other headers for it, as a token revoked before it expires is replaced. The proxy refused the first, so the sidecar never took it.
    """

    def __init__(
        self,
        base_url: str,
        credentials: Callable[[Mapping[str, str] | None], Awaitable[Mapping[str, str]]],
        verify: Any = True,
        principal: object = None,
    ) -> None:
        """Make a client for the proxy at a model's base URL.

        Args:
            base_url: The model's base URL.
            credentials: Gets the headers that carry the model's credentials, as its model requests send them, fresh for each request. It is given None, or the headers a request was just refused with (a 401), in place of which it gives new ones where the credentials can be renewed.
            verify: The model's TLS verification, as `httpx` takes it.
            principal: What tells the model's credentials apart from another model's with the same base URL and API key, or None where nothing does (hashable).
        """
        self.base_url = base_url
        self.principal = principal
        self._credentials = credentials
        self._verify = verify

    async def get(
        self, url: str, *, cast_to: type, options: Mapping[str, Any]
    ) -> httpx.Response:
        """Send a GET to the proxy, without retrying it."""
        return await self._send("GET", url, None, options)

    async def post(
        self, url: str, *, body: Any, cast_to: type, options: Mapping[str, Any]
    ) -> httpx.Response:
        """Send a POST of a JSON body to the proxy, without retrying it."""
        return await self._send("POST", url, body, options)

    async def _send(
        self, method: str, url: str, body: Any, options: Mapping[str, Any]
    ) -> httpx.Response:
        timeout = options.get("timeout", httpx.USE_CLIENT_DEFAULT)
        headers = dict(await self._credentials(None))
        async with default_async_client(verify=self._verify) as client:
            response = await client.request(
                method, url, headers=headers, json=body, timeout=timeout
            )
            if response.status_code == 401:
                renewed = dict(await self._credentials(headers))
                if renewed != headers:
                    response = await client.request(
                        method, url, headers=renewed, json=body, timeout=timeout
                    )
        if response.is_error:
            raise SidecarStatusError(response.status_code, response.text)
        return response
