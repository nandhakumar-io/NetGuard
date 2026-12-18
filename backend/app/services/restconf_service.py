"""RESTCONF configuration service (httpx).

Thin JSON/HTTP client for a device's RESTCONF root (Device.restconf_url,
e.g. https://10.0.0.1/restconf). Every call returns a RestconfResult with
enough detail (status code, request/response body, execution time) to be
persisted as a ProtocolOperation audit record.
"""
import json
import threading
import time
from dataclasses import dataclass

import httpx

RESTCONF_HEADERS = {
    "Content-Type": "application/yang-data+json",
    "Accept": "application/yang-data+json",
}

_POOL_LOCK = threading.Lock()
_CLIENT_POOL: dict[tuple[int, bool | str, float], httpx.Client] = {}


def _get_pooled_client(verify_tls: bool | str, timeout: float) -> tuple[httpx.Client, bool]:
    """Return a reusable keep-alive httpx.Client when using the real httpx.Client,
    or instantiate a fresh one per call when tests patch httpx.Client."""
    client_cls = httpx.Client
    if client_cls is not _REAL_HTTPX_CLIENT:
        return client_cls(verify=verify_tls, timeout=timeout), True
    key = (id(client_cls), verify_tls, timeout)
    with _POOL_LOCK:
        client = _CLIENT_POOL.get(key)
        if client is None or getattr(client, "is_closed", False):
            client = client_cls(
                verify=verify_tls,
                timeout=timeout,
                limits=httpx.Limits(max_connections=64, max_keepalive_connections=32, keepalive_expiry=60.0),
            )
            _CLIENT_POOL[key] = client
        return client, False


_REAL_HTTPX_CLIENT = httpx.Client


@dataclass
class RestconfResult:
    success: bool
    method: str
    url: str
    request_body: str | None
    response_body: str
    http_status: int | None
    execution_time_ms: float
    error: str | None = None


def _build_auth_and_headers(
    username: str | None,
    password: str | None,
    auth_type: str = "basic",
    token: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[tuple[str, str] | None, dict[str, str]]:
    headers = dict(RESTCONF_HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    if auth_type == "bearer" and (token or password):
        secret = token or password or ""
        headers["Authorization"] = secret if secret.lower().startswith("bearer ") else f"Bearer {secret}"
        return None, headers
    if auth_type == "api_key" and (token or password):
        headers.setdefault("X-API-Key", token or password or "")
        return None, headers
    if username is not None and password is not None:
        return (username, password), headers
    return None, headers


def _request(
    method: str,
    url: str,
    username: str | None,
    password: str | None,
    json_body: dict | None,
    timeout: float = 15.0,
    *,
    auth_type: str = "basic",
    token: str | None = None,
    extra_headers: dict[str, str] | None = None,
    verify_tls: bool | str = False,
):
    start = time.perf_counter()
    # json.dumps, not str(): str({...}) produces Python repr (single-quoted
    # keys, None/True/False) which is *not* valid JSON and corrupts the
    # audit trail (ProtocolOperation.request_payload) -- anyone replaying
    # or diffing a logged RESTCONF request body needs it to actually be
    # the JSON that was sent on the wire.
    body_str = None if json_body is None else json.dumps(json_body)
    auth, headers = _build_auth_and_headers(username, password, auth_type=auth_type, token=token, extra_headers=extra_headers)
    try:
        client, should_close = _get_pooled_client(verify_tls, timeout)
        if should_close:
            with client as active:
                resp = active.request(
                    method,
                    url,
                    json=json_body,
                    headers=headers,
                    auth=auth,
                )
        else:
            resp = client.request(
                method,
                url,
                json=json_body,
                headers=headers,
                auth=auth,
            )
        elapsed = (time.perf_counter() - start) * 1000
        success = 200 <= resp.status_code < 300
        return RestconfResult(success, method, url, body_str, resp.text, resp.status_code, elapsed)
    except Exception as exc:  # noqa: BLE001
        elapsed = (time.perf_counter() - start) * 1000
        return RestconfResult(False, method, url, body_str, "", None, elapsed, error=str(exc))


def get(restconf_base: str, path: str, username: str | None, password: str | None, **kwargs) -> RestconfResult:
    return _request("GET", f"{restconf_base.rstrip('/')}/{path.lstrip('/')}", username, password, None, **kwargs)


def patch(restconf_base: str, path: str, username: str | None, password: str | None, payload: dict, **kwargs) -> RestconfResult:
    return _request("PATCH", f"{restconf_base.rstrip('/')}/{path.lstrip('/')}", username, password, payload, **kwargs)


def put(restconf_base: str, path: str, username: str | None, password: str | None, payload: dict, **kwargs) -> RestconfResult:
    return _request("PUT", f"{restconf_base.rstrip('/')}/{path.lstrip('/')}", username, password, payload, **kwargs)


def delete(restconf_base: str, path: str, username: str | None, password: str | None, **kwargs) -> RestconfResult:
    return _request("DELETE", f"{restconf_base.rstrip('/')}/{path.lstrip('/')}", username, password, None, **kwargs)
