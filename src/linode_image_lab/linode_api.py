"""Linode API boundary for explicit execution commands."""

from __future__ import annotations

import json
import math
import os
import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from typing import Any, Iterable, Protocol
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request

from .http_transport import open_without_redirect as urlopen
from .manifest import PROJECT, tags_to_dict
from .redaction import redact

TOKEN_ENV_NAME = "LINODE_TOKEN"
DEFAULT_API_BASE_URL = "https://api.linode.com/v4"
DEFAULT_RETRY_BACKOFF_SECONDS = (0.5, 1.0)
RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}


class LinodeApiError(ValueError):
    """Raised when the Linode API boundary cannot complete a requested action."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        provider_errors: list[dict[str, Any]] | None = None,
        failure_kind: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.failure_kind = failure_kind
        self.provider_errors = []
        for item in (provider_errors or [])[:16]:
            redacted = redact(item)
            if isinstance(redacted, dict):
                entry = {
                    key: value[:1024]
                    for key in ("field", "reason", "message")
                    if isinstance(value := redacted.get(key), str)
                }
                if entry:
                    self.provider_errors.append(entry)

    def provider_error_details(self) -> dict[str, Any] | None:
        if self.status_code is None and not self.provider_errors:
            return None
        details: dict[str, Any] = {}
        if self.status_code is not None:
            details["status_code"] = self.status_code
        if self.provider_errors:
            details["errors"] = self.provider_errors
        return details


class LinodeTokenError(LinodeApiError):
    """Raised when execute mode lacks a usable Linode token."""


class LinodePreflightError(LinodeApiError):
    """Raised when read-only provider input checks fail."""


class LinodeClientProtocol(Protocol):
    def preflight(self) -> None: ...

    def list_regions(self) -> list[dict[str, Any]]: ...

    def preflight_region(self, region: str) -> None: ...

    def get_region_details(self, region: str) -> dict[str, Any]: ...

    def preflight_region_capability(
        self,
        region: str,
        capability: str,
    ) -> dict[str, Any]: ...

    def preflight_instance_type(self, instance_type: str) -> None: ...

    def preflight_image(self, image_id: str) -> None: ...

    def preflight_firewall(self, firewall_id: int) -> None: ...

    def get_firewall_rules(self, firewall_id: int) -> dict[str, Any]: ...

    def get_firewall(self, firewall_id: int) -> dict[str, Any]: ...

    def update_firewall_rules(self, firewall_id: int, rules: dict[str, Any]) -> dict[str, Any]: ...

    def get_lke_cluster(self, cluster_id: int) -> dict[str, Any]: ...

    def get_lke_control_plane_acl(self, cluster_id: int) -> dict[str, Any]: ...

    def update_lke_control_plane_acl(self, cluster_id: int, acl: dict[str, Any]) -> dict[str, Any]: ...

    def create_instance(
        self,
        *,
        region: str,
        source_image: str,
        instance_type: str,
        label: str,
        tags: list[str],
        root_password: str,
        firewall_id: int | None = None,
        authorized_keys: list[str] | None = None,
        metadata_user_data: str | None = None,
    ) -> dict[str, Any]: ...

    def wait_instance_ready(self, linode_id: int) -> dict[str, Any]: ...

    def list_disks(self, linode_id: int) -> list[dict[str, Any]]: ...

    def shutdown_instance(self, linode_id: int) -> dict[str, Any]: ...

    def wait_instance_offline(self, linode_id: int) -> dict[str, Any]: ...

    def capture_image(
        self,
        *,
        disk_id: int,
        label: str,
        tags: list[str],
        description: str,
        cloud_init: bool,
    ) -> dict[str, Any]: ...

    def wait_image_available(self, image_id: str) -> dict[str, Any]: ...

    def get_image_details(self, image_id: str) -> dict[str, Any]: ...

    def replicate_image(self, *, image_id: str, regions: list[str]) -> dict[str, Any]: ...

    def wait_image_regions_available(self, image_id: str, regions: list[str]) -> dict[str, Any]: ...

    def list_managed_linodes(self) -> list[dict[str, Any]]: ...

    def list_managed_images(self) -> list[dict[str, Any]]: ...

    def get_instance(self, linode_id: int) -> dict[str, Any]: ...

    def get_instance_network_identity(self, linode_id: int) -> dict[str, Any]: ...

    def get_image(self, image_id: str) -> dict[str, Any]: ...

    def delete_instance(self, linode_id: int) -> dict[str, Any]: ...

    def delete_image(self, image_id: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class LinodeClient:
    """Small HTTP client used only after the user opts into execution."""

    token: str | None = field(default=None, repr=False)
    api_base_url: str = DEFAULT_API_BASE_URL
    timeout_seconds: float = 30
    poll_interval_seconds: float = 5
    max_wait_seconds: float = 900
    max_retry_attempts: int = 3
    retry_backoff_seconds: tuple[float, ...] = DEFAULT_RETRY_BACKOFF_SECONDS
    retry_events: list[dict[str, Any]] = field(default_factory=list, repr=False, compare=False)

    @classmethod
    def from_env(
        cls,
        env: dict[str, str] | None = None,
        *,
        command: str = "capture",
        option: str = "--execute",
    ) -> "LinodeClient":
        values = env if env is not None else os.environ
        token = values.get(TOKEN_ENV_NAME)
        if not token:
            raise LinodeTokenError(f"{TOKEN_ENV_NAME} is required for {command} {option}")
        return cls(token=token)

    def preflight(self) -> None:
        self._request("GET", "/profile", retry=True, operation="preflight_profile")
        self._request("GET", "/profile/grants", allow_empty=True, retry=True, operation="preflight_grants")

    def list_regions(self) -> list[dict[str, Any]]:
        regions: list[dict[str, Any]] = []
        for item in self._paginated_data("/regions", operation="list_regions"):
            region = self._region_resource(item)
            country = item.get("country")
            if isinstance(country, str) and country.strip():
                region["country"] = country.strip().lower()
            if isinstance(region.get("region"), str) and region["region"].strip():
                regions.append(region)
        return regions

    def preflight_region(self, region: str) -> None:
        escaped = quote(region, safe="")
        self._preflight_resource(f"/regions/{escaped}", "requested region is unavailable")

    def get_region_details(self, region: str) -> dict[str, Any]:
        escaped = quote(region, safe="")
        try:
            response = self._request("GET", f"/regions/{escaped}", retry=True, operation="get_region_details")
        except LinodeTokenError:
            raise
        except LinodeApiError as exc:
            raise LinodePreflightError("requested region is unavailable") from exc
        return self._region_resource(response)

    def preflight_region_capability(self, region: str, capability: str) -> dict[str, Any]:
        details = self.get_region_details(region)
        capabilities = region_capabilities(details)
        if capability not in capabilities:
            raise LinodePreflightError(
                f"requested region {region} is missing required capability: {capability}"
            )
        return details

    def preflight_instance_type(self, instance_type: str) -> None:
        escaped = quote(instance_type, safe="")
        self._preflight_resource(f"/linode/types/{escaped}", "requested Linode type is unavailable")

    def preflight_image(self, image_id: str) -> None:
        escaped = quote(image_id, safe="")
        try:
            response = self._request("GET", f"/images/{escaped}", retry=True, operation="preflight_resource")
        except LinodeTokenError:
            raise
        except LinodeApiError as exc:
            raise LinodePreflightError("requested image is unavailable") from exc
        if response.get("status") != "available":
            raise LinodePreflightError("requested image is not available")

    def preflight_firewall(self, firewall_id: int) -> None:
        escaped = quote(str(firewall_id), safe="")
        self._preflight_resource(f"/networking/firewalls/{escaped}", "requested firewall is unavailable")

    def get_firewall_rules(self, firewall_id: int) -> dict[str, Any]:
        escaped = quote(str(firewall_id), safe="")
        return self._request(
            "GET",
            f"/networking/firewalls/{escaped}/rules",
            retry=True,
            operation="get_firewall_rules",
        )

    def get_firewall(self, firewall_id: int) -> dict[str, Any]:
        escaped = quote(str(firewall_id), safe="")
        return self._request(
            "GET", f"/networking/firewalls/{escaped}",
            retry=True, operation="get_firewall",
        )

    def update_firewall_rules(self, firewall_id: int, rules: dict[str, Any]) -> dict[str, Any]:
        escaped = quote(str(firewall_id), safe="")
        return self._request(
            "PUT",
            f"/networking/firewalls/{escaped}/rules",
            rules,
            retry=False,
            operation="update_firewall_rules",
            expected_status=200,
        )

    def get_lke_cluster(self, cluster_id: int) -> dict[str, Any]:
        return self._request("GET", f"/lke/clusters/{cluster_id}", retry=True, operation="get_lke_cluster")

    def get_lke_control_plane_acl(self, cluster_id: int) -> dict[str, Any]:
        return self._request(
            "GET", f"/lke/clusters/{cluster_id}/control_plane_acl",
            retry=True, operation="get_lke_control_plane_acl",
        )

    def update_lke_control_plane_acl(self, cluster_id: int, acl: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "PUT", f"/lke/clusters/{cluster_id}/control_plane_acl",
            {"acl": acl}, retry=False, operation="update_lke_control_plane_acl",
        )

    def create_instance(
        self,
        *,
        region: str,
        source_image: str,
        instance_type: str,
        label: str,
        tags: list[str],
        root_password: str,
        firewall_id: int | None = None,
        authorized_keys: list[str] | None = None,
        metadata_user_data: str | None = None,
    ) -> dict[str, Any]:
        payload = {
            "booted": True,
            "image": source_image,
            "label": label,
            "region": region,
            "root_pass": root_password,
            "tags": tags,
            "type": instance_type,
        }
        if firewall_id is not None:
            payload["firewall_id"] = firewall_id
        if authorized_keys:
            payload["authorized_keys"] = list(authorized_keys)
        if metadata_user_data is not None:
            payload["metadata"] = {"user_data": metadata_user_data}
        response = self._request("POST", "/linode/instances", payload)
        return self._instance_resource(response)

    def wait_instance_ready(self, linode_id: int) -> dict[str, Any]:
        return self._wait_for_instance_status(linode_id, {"running"})

    def list_disks(self, linode_id: int) -> list[dict[str, Any]]:
        response = self._request("GET", f"/linode/instances/{linode_id}/disks", retry=True, operation="list_disks")
        disks = response.get("data")
        if not isinstance(disks, list) or any(not isinstance(disk, dict) for disk in disks):
            raise LinodeApiError("Linode API returned invalid disk inventory")
        return disks

    def shutdown_instance(self, linode_id: int) -> dict[str, Any]:
        self._request("POST", f"/linode/instances/{linode_id}/shutdown", {})
        return {"linode_id": linode_id, "action": "shutdown"}

    def wait_instance_offline(self, linode_id: int) -> dict[str, Any]:
        return self._wait_for_instance_status(linode_id, {"offline"})

    def capture_image(
        self,
        *,
        disk_id: int,
        label: str,
        tags: list[str],
        description: str,
        cloud_init: bool,
    ) -> dict[str, Any]:
        payload = {
            "cloud_init": cloud_init,
            "description": description,
            "disk_id": disk_id,
            "label": label,
            "tags": tags,
        }
        response = self._request("POST", "/images", payload)
        return self._image_resource(response)

    def wait_image_available(self, image_id: str) -> dict[str, Any]:
        escaped = quote(image_id, safe="")

        def current() -> dict[str, Any]:
            response = self._request("GET", f"/images/{escaped}", retry=True, operation="poll_image")
            return self._image_resource(response)

        return self._wait_until(current, lambda resource: resource.get("status") == "available")

    def get_image_details(self, image_id: str) -> dict[str, Any]:
        escaped = quote(image_id, safe="")
        try:
            response = self._request("GET", f"/images/{escaped}", retry=True, operation="get_image_details")
        except LinodeTokenError:
            raise
        except LinodeApiError as exc:
            raise LinodePreflightError("requested image is unavailable") from exc
        return self._image_details_resource(response)

    def replicate_image(self, *, image_id: str, regions: list[str]) -> dict[str, Any]:
        escaped = quote(image_id, safe="")
        response = self._request(
            "POST",
            f"/images/{escaped}/regions",
            {"regions": list(regions)},
            retry=False,
            operation="replicate_image",
        )
        return self._image_details_resource(response)

    def wait_image_regions_available(self, image_id: str, regions: list[str]) -> dict[str, Any]:
        requested_regions = {region.strip().lower() for region in regions if region.strip()}

        def current() -> dict[str, Any]:
            return self.get_image_details(image_id)

        def done(resource: dict[str, Any]) -> bool:
            if resource.get("status") != "available":
                return False
            statuses = {
                str(entry.get("region", "")).strip().lower(): str(entry.get("status", "")).strip().lower()
                for entry in resource.get("regions", [])
                if isinstance(entry, dict)
            }
            return all(statuses.get(region) == "available" for region in requested_regions)

        return self._wait_until(current, done)

    def list_managed_linodes(self) -> list[dict[str, Any]]:
        resources: list[dict[str, Any]] = []
        for item in self._paginated_data(
            "/linode/instances",
            operation="list_managed_linodes",
        ):
            resource = self._instance_resource(item)
            tags = tags_to_dict(resource.get("tags", []))
            if tags.get("project") == PROJECT:
                resources.append(resource)
        return resources

    def list_managed_images(self) -> list[dict[str, Any]]:
        resources: list[dict[str, Any]] = []
        for item in self._paginated_data("/images", operation="list_managed_images"):
            resource = self._image_resource(item)
            tags = tags_to_dict(resource.get("tags", []))
            if tags.get("project") == PROJECT:
                resources.append(resource)
        return resources

    def _paginated_data(self, path: str, *, operation: str) -> Iterable[dict[str, Any]]:
        page = 1
        while True:
            query = urlencode({"page": page, "page_size": 100})
            response = self._request(
                "GET",
                f"{path}?{query}",
                retry=True,
                operation=operation,
            )
            data = response.get("data")
            if not isinstance(data, list):
                raise LinodeApiError(f"Linode API returned invalid pagination data for {operation}")
            for item in data:
                if not isinstance(item, dict):
                    raise LinodeApiError(f"Linode API returned invalid pagination data for {operation}")
                yield item

            pages = response.get("pages")
            if isinstance(pages, bool) or not isinstance(pages, int) or pages < 1:
                raise LinodeApiError(f"Linode API returned invalid pagination metadata for {operation}")
            if page >= pages:
                return
            page += 1

    def get_instance(self, linode_id: int) -> dict[str, Any]:
        response = self._request("GET", f"/linode/instances/{linode_id}", retry=True, operation="get_instance")
        return self._instance_resource(response)

    def get_instance_network_identity(self, linode_id: int) -> dict[str, Any]:
        response = self._request("GET", f"/linode/instances/{linode_id}", retry=True,
                                 operation="get_instance_network_identity")
        return {key: response.get(key) for key in ("id", "label", "region", "status", "ipv4")}

    def get_image(self, image_id: str) -> dict[str, Any]:
        escaped = quote(image_id, safe="")
        response = self._request("GET", f"/images/{escaped}", retry=True, operation="get_image")
        return self._image_resource(response)

    def delete_instance(self, linode_id: int) -> dict[str, Any]:
        self._request("DELETE", f"/linode/instances/{linode_id}", retry=False, operation="delete_instance")
        return {"linode_id": linode_id, "deleted": True}

    def delete_image(self, image_id: str) -> dict[str, Any]:
        escaped = quote(image_id, safe="")
        self._request("DELETE", f"/images/{escaped}", retry=False, operation="delete_image")
        return {"image_id": image_id, "deleted": True}

    def _preflight_resource(self, path: str, unavailable_message: str) -> None:
        try:
            self._request("GET", path, retry=True, operation="preflight_resource")
        except LinodeTokenError:
            raise
        except LinodeApiError as exc:
            raise LinodePreflightError(unavailable_message) from exc

    def _wait_for_instance_status(self, linode_id: int, statuses: set[str]) -> dict[str, Any]:
        def current() -> dict[str, Any]:
            response = self._request("GET", f"/linode/instances/{linode_id}", retry=True, operation="poll_instance")
            return self._instance_resource(response)

        return self._wait_until(current, lambda resource: str(resource.get("status")) in statuses)

    def _wait_until(
        self,
        current: Any,
        done: Any,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + self.max_wait_seconds
        resource = current()
        while not done(resource):
            if time.monotonic() >= deadline:
                raise LinodeApiError("timed out waiting for Linode resource readiness")
            time.sleep(self.poll_interval_seconds)
            resource = current()
        return resource

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        allow_empty: bool = False,
        retry: bool = False,
        operation: str | None = None,
        expected_status: int | None = None,
    ) -> dict[str, Any]:
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        attempts = self._retry_attempt_limit(retry)
        for attempt in range(1, attempts + 1):
            headers = {
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
            if self.token is not None:
                headers["Authorization"] = f"Bearer {self.token}"
            request = Request(
                f"{self.api_base_url}{path}",
                data=body,
                method=method,
                headers=headers,
            )

            try:
                with urlopen(request, timeout=self.timeout_seconds) as response:
                    if expected_status is not None and response.getcode() != expected_status:
                        raise LinodeApiError("Linode API returned an unexpected success status",
                                             failure_kind="response_parse")
                    response_body = response.read()
                break
            except HTTPError as exc:
                if exc.code == 401:
                    raise LinodeTokenError("LINODE_TOKEN is invalid, expired, or rejected by the Linode API",
                                           status_code=401, failure_kind="http_response") from exc
                if exc.code == 403:
                    raise LinodeTokenError("LINODE_TOKEN lacks required Linode permissions or scopes",
                                           status_code=403, failure_kind="http_response") from exc
                if self._should_retry_status(exc.code, attempt=attempt, attempts=attempts):
                    delay, delay_source = self._retry_delay(exc, attempt)
                    self._record_retry_event(
                        method=method,
                        operation=operation,
                        attempt=attempt,
                        attempts=attempts,
                        reason=f"status_{exc.code}",
                        retry_delay_seconds=delay,
                        retry_delay_source=delay_source,
                    )
                    self._sleep_before_retry(delay)
                    continue
                raise LinodeApiError(
                    self._failure_message(f"Linode API request failed with status {exc.code}", attempt),
                    status_code=exc.code,
                    provider_errors=self._provider_errors(exc, token=self.token),
                    failure_kind="http_response",
                ) from exc
            except (OSError, HTTPException) as exc:
                if attempt < attempts:
                    delay, delay_source = self._deterministic_retry_delay(attempt)
                    self._record_retry_event(
                        method=method,
                        operation=operation,
                        attempt=attempt,
                        attempts=attempts,
                        reason=exc.__class__.__name__,
                        retry_delay_seconds=delay,
                        retry_delay_source=delay_source,
                    )
                    self._sleep_before_retry(delay)
                    continue
                raise LinodeApiError(self._failure_message("Linode API request failed", attempt),
                                     failure_kind="transport") from exc

        if not response_body:
            return {} if allow_empty else {}
        try:
            parsed = json.loads(response_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LinodeApiError("Linode API returned a malformed response", failure_kind="response_parse") from exc
        if isinstance(parsed, dict):
            return parsed
        raise LinodeApiError("Linode API returned an unexpected response", failure_kind="response_parse")

    def consume_retry_events(self) -> list[dict[str, Any]]:
        events = [dict(event) for event in self.retry_events]
        self.retry_events.clear()
        return events

    def _retry_attempt_limit(self, retry: bool) -> int:
        if not retry:
            return 1
        return max(1, self.max_retry_attempts)

    @staticmethod
    def _should_retry_status(status: int, *, attempt: int, attempts: int) -> bool:
        return status in RETRYABLE_STATUS_CODES and attempt < attempts

    def _retry_delay(self, exc: HTTPError, attempt: int) -> tuple[float | None, str | None]:
        if exc.code == 429:
            retry_after_delay = self._retry_after_delay(exc)
            if retry_after_delay is not None:
                return retry_after_delay, "retry_after"

            rate_limit_reset_delay = self._rate_limit_reset_delay(exc)
            if rate_limit_reset_delay is not None:
                return rate_limit_reset_delay, "x_ratelimit_reset"

        return self._deterministic_retry_delay(attempt)

    def _deterministic_retry_delay(self, attempt: int) -> tuple[float | None, str | None]:
        if not self.retry_backoff_seconds:
            return None, None
        delay = self.retry_backoff_seconds[min(attempt - 1, len(self.retry_backoff_seconds) - 1)]
        return delay, "deterministic_backoff"

    @classmethod
    def _retry_after_delay(cls, exc: HTTPError) -> float | None:
        value = cls._response_header(exc, "Retry-After")
        if value is None:
            return None

        text = str(value).strip()
        delay = cls._parse_non_negative_seconds(text)
        if delay is not None:
            return delay

        try:
            retry_at = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
        return cls._delay_until(retry_at.timestamp())

    @classmethod
    def _rate_limit_reset_delay(cls, exc: HTTPError) -> float | None:
        value = cls._response_header(exc, "X-RateLimit-Reset")
        if value is None:
            return None

        try:
            reset_at = float(str(value).strip())
        except ValueError:
            return None
        return cls._delay_until(reset_at)

    @staticmethod
    def _delay_until(timestamp: float) -> float | None:
        if not math.isfinite(timestamp):
            return None
        return max(0.0, timestamp - time.time())

    @staticmethod
    def _parse_non_negative_seconds(value: str) -> float | None:
        try:
            delay = float(value)
        except ValueError:
            return None
        if not math.isfinite(delay) or delay < 0:
            return None
        return delay

    @staticmethod
    def _response_header(exc: HTTPError, name: str) -> object | None:
        headers = exc.headers
        if not headers:
            return None
        get = getattr(headers, "get", None)
        if callable(get):
            value = get(name)
            if value is not None:
                return value
        items = getattr(headers, "items", None)
        if callable(items):
            for key, value in items():
                if str(key).lower() == name.lower():
                    return value
        return None

    @staticmethod
    def _sleep_before_retry(delay: float | None) -> None:
        if delay is not None and delay > 0:
            time.sleep(delay)

    @classmethod
    def _provider_errors(cls, exc: HTTPError, *, token: str | None = None) -> list[dict[str, Any]]:
        payload = cls._http_error_payload(exc)
        if not isinstance(payload, dict):
            return []

        raw_errors = payload.get("errors")
        if isinstance(raw_errors, list):
            errors = [cls._provider_error_entry(item, token=token) for item in raw_errors[:16] if isinstance(item, dict)]
            return [error for error in errors if error]

        for key in ("reason", "message", "error"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                text = value.strip().replace(token, "[REDACTED]") if token else value.strip()
                return [{"reason": redact(text)}]
        return []

    @staticmethod
    def _http_error_payload(exc: HTTPError) -> object | None:
        try:
            body = exc.read(65537)
        except (OSError, HTTPException, TypeError, ValueError):
            return None
        if not body or len(body) > 65536:
            return None
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return None

    @staticmethod
    def _provider_error_entry(item: dict[str, Any], *, token: str | None = None) -> dict[str, Any]:
        entry: dict[str, Any] = {}
        for key in ("reason", "message", "field"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                text = value.strip().replace(token, "[REDACTED]") if token else value.strip()
                entry[key] = redact(text)
        return entry

    def _record_retry_event(
        self,
        *,
        method: str,
        operation: str | None,
        attempt: int,
        attempts: int,
        reason: str,
        retry_delay_seconds: float | None = None,
        retry_delay_source: str | None = None,
    ) -> None:
        event = {
            "operation": operation or "linode_api_request",
            "method": method,
            "attempt": attempt,
            "next_attempt": attempt + 1,
            "max_attempts": attempts,
            "reason": reason,
        }
        if retry_delay_seconds is not None:
            event["retry_delay_seconds"] = retry_delay_seconds
        if retry_delay_source is not None:
            event["retry_delay_source"] = retry_delay_source
        self.retry_events.append(event)

    @staticmethod
    def _failure_message(message: str, attempt: int) -> str:
        if attempt <= 1:
            return message
        return f"{message} after {attempt} attempts"

    @staticmethod
    def _instance_resource(response: dict[str, Any]) -> dict[str, Any]:
        return {
            "linode_id": response.get("id"),
            "label": response.get("label"),
            "region": response.get("region"),
            "status": response.get("status"),
            "tags": response.get("tags", []),
        }

    @staticmethod
    def _image_resource(response: dict[str, Any]) -> dict[str, Any]:
        return {
            "image_id": response.get("id"),
            "label": response.get("label"),
            "status": response.get("status"),
            "tags": response.get("tags", []),
        }

    @staticmethod
    def _image_details_resource(response: dict[str, Any]) -> dict[str, Any]:
        return {
            "image_id": response.get("id"),
            "status": response.get("status"),
            "regions": LinodeClient._image_regions(response.get("regions", [])),
        }

    @staticmethod
    def _image_regions(value: object) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            return []
        regions: list[dict[str, Any]] = []
        for item in value:
            if not isinstance(item, dict):
                continue
            region = item.get("region")
            if not isinstance(region, str) or not region.strip():
                continue
            entry = {"region": region}
            status = item.get("status")
            if isinstance(status, str) and status.strip():
                entry["status"] = status
            regions.append(entry)
        return regions

    @staticmethod
    def _region_resource(response: dict[str, Any]) -> dict[str, Any]:
        return {
            "region": response.get("id"),
            "capabilities": region_capabilities(response),
        }


def region_capabilities(region: dict[str, Any]) -> list[str]:
    value = region.get("capabilities", [])
    if not isinstance(value, list):
        return []
    capabilities: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            continue
        capability = item.strip()
        if capability in seen:
            continue
        seen.add(capability)
        capabilities.append(capability)
    return capabilities
