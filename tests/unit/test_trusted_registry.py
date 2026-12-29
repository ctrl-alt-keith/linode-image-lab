from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from linode_image_lab.trusted_registry import (
    ACCESS_KEY_ENV,
    SECRET_KEY_ENV,
    RegistryFetchError,
    RegistryValidationError,
    fetch_registry_from_object_storage,
    validate_registry,
)


ROOT = Path(__file__).resolve().parents[2]
PRODUCER_REGISTRY_FIXTURE = ROOT / "tests/fixtures/sanitized/trusted-network-registry.v1.example.json"


class FakeHTTPResponse:
    def __init__(self, body: dict[str, object] | bytes, version_id: str | None = None) -> None:
        self.body = body
        self.headers = {"x-amz-version-id": version_id} if version_id is not None else {}

    def __enter__(self) -> "FakeHTTPResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        if isinstance(self.body, bytes):
            return self.body
        return json.dumps(self.body).encode("utf-8")


def registry_payload(*, valid_until: str = "2030-01-01T00:00:00Z", cidr: str = "198.51.100.0/24") -> dict[str, object]:
    return {
        "schema_version": 1,
        "registry": {
            "name": "trusted-network-registry",
            "generated_at": "2029-12-31T23:00:00Z",
            "valid_until": valid_until,
            "publisher_version": "0.1.0",
        },
        "entries": [
            {
                "id": "admin-static-example",
                "cidr": cidr,
                "address_family": "ipv6" if ":" in cidr else "ipv4",
                "kind": "static",
                "source_type": "config",
                "source_ref": "static-admin",
                "status": "active",
            },
            {
                "id": "admin-static-ipv6-example",
                "cidr": "2001:db8:100::/64",
                "address_family": "ipv6",
                "kind": "static",
                "source_type": "config",
                "source_ref": "static-admin-ipv6",
                "status": "active",
            },
        ],
        "summary": {
            "entry_count": 2,
            "static_count": 2,
            "discovered_count": 0,
        },
    }


class TrustedRegistryTests(unittest.TestCase):
    def test_current_registry_version_check_requests_latest_and_rejects_drift(self) -> None:
        kwargs = dict(endpoint_url="https://us-east-1.linodeobjects.com",
                      bucket="example-bucket", object_key="registry.json",
                      environ={ACCESS_KEY_ENV: "test-access", SECRET_KEY_ENV: "test-value"},
                      expected_current_version_id="synthetic-version")
        with patch("linode_image_lab.trusted_registry.urlopen",
                   return_value=FakeHTTPResponse(registry_payload(), "synthetic-version")) as fetch:
            self.assertEqual(fetch_registry_from_object_storage(**kwargs)["schema_version"], 1)
        self.assertTrue(fetch.call_args.args[0].full_url.endswith("/example-bucket/registry.json"))
        with patch("linode_image_lab.trusted_registry.urlopen",
                   return_value=FakeHTTPResponse(registry_payload(), "different-version")):
            with self.assertRaisesRegex(RegistryFetchError, "response mismatch"):
                fetch_registry_from_object_storage(**kwargs)

    def test_exact_version_is_signed_and_response_must_match(self) -> None:
        requests: list[object] = []
        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return FakeHTTPResponse(registry_payload(), "synthetic+version/1")
        kwargs = dict(endpoint_url="https://us-east-1.linodeobjects.com",
                      bucket="example-bucket", object_key="registry.json",
                      environ={ACCESS_KEY_ENV: "test-access", SECRET_KEY_ENV: "test-secret"},
                      exact_version_id="synthetic+version/1")
        with patch("linode_image_lab.trusted_registry.urlopen", side_effect=fake_urlopen):
            self.assertEqual(fetch_registry_from_object_storage(**kwargs)["schema_version"], 1)
        self.assertEqual(len(requests), 1)
        self.assertIn("?versionId=synthetic%2Bversion%2F1", requests[0].full_url)
        self.assertIn("AWS4-HMAC-SHA256", requests[0].get_header("Authorization"))
        for observed in (None, "synthetic-other", "null"):
            with self.subTest(observed=observed), patch(
                "linode_image_lab.trusted_registry.urlopen",
                return_value=FakeHTTPResponse(registry_payload(), observed),
            ):
                with self.assertRaisesRegex(RegistryFetchError, "response mismatch"):
                    fetch_registry_from_object_storage(**kwargs)
        for bad in ("", "null", "bad\nvalue", "x" * 1025):
            with self.subTest(bad=bad), patch("linode_image_lab.trusted_registry.urlopen") as fetch:
                with self.assertRaisesRegex(RegistryFetchError, "version is invalid"):
                    fetch_registry_from_object_storage(**{**kwargs, "exact_version_id": bad})
                fetch.assert_not_called()
        with patch("linode_image_lab.trusted_registry.urlopen", side_effect=HTTPError(
            "https://example.test", 404, "missing", {}, None,
        )):
            with self.assertRaisesRegex(RegistryFetchError, "fetch failed"):
                fetch_registry_from_object_storage(**kwargs)

    def test_concurrent_latest_replacement_does_not_change_pinned_reads(self) -> None:
        latest_version = "synthetic-new"
        seen_urls: list[str] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            nonlocal latest_version
            seen_urls.append(request.full_url)
            if "?versionId=synthetic-old" in request.full_url:
                result = FakeHTTPResponse(registry_payload(cidr="198.51.100.0/24"), "synthetic-old")
            else:
                result = FakeHTTPResponse(registry_payload(cidr="203.0.113.0/24"), latest_version)
            latest_version = "synthetic-newer"
            return result

        kwargs = dict(endpoint_url="https://us-east-1.linodeobjects.com",
                      bucket="example-bucket", object_key="registry.json",
                      environ={ACCESS_KEY_ENV: "test-access", SECRET_KEY_ENV: "test-secret"})
        with patch("linode_image_lab.trusted_registry.urlopen", side_effect=fake_urlopen):
            pinned = [fetch_registry_from_object_storage(**kwargs, exact_version_id="synthetic-old")
                      for _ in ("mac", "lke")]
            latest = fetch_registry_from_object_storage(**kwargs)
        self.assertEqual(pinned[0], pinned[1])
        self.assertNotEqual(pinned[0], latest)
        self.assertEqual(sum("?versionId=synthetic-old" in url for url in seen_urls), 2)
        self.assertNotIn("?", seen_urls[-1])

    def test_registry_fetch_success_uses_object_storage_credentials(self) -> None:
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            self.assertEqual(timeout, 30)
            return FakeHTTPResponse(registry_payload())

        with patch("linode_image_lab.trusted_registry.urlopen", side_effect=fake_urlopen):
            payload = fetch_registry_from_object_storage(
                endpoint_url="https://us-east-1.linodeobjects.com",
                bucket="example-bucket",
                object_key="registry.json",
                environ={ACCESS_KEY_ENV: "test-access", SECRET_KEY_ENV: "test-secret"},
            )

        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].full_url, "https://us-east-1.linodeobjects.com/example-bucket/registry.json")
        self.assertIn("AWS4-HMAC-SHA256", requests[0].get_header("Authorization"))

    def test_https_endpoint_is_accepted(self) -> None:
        with patch("linode_image_lab.trusted_registry.urlopen", return_value=FakeHTTPResponse(registry_payload())):
            payload = fetch_registry_from_object_storage(
                endpoint_url="https://us-east-1.linodeobjects.com/",
                bucket="example-bucket",
                object_key="registry.json",
                environ={ACCESS_KEY_ENV: "test-access", SECRET_KEY_ENV: "test-secret"},
            )

        self.assertEqual(payload["schema_version"], 1)

    def test_http_endpoint_is_rejected_before_fetch(self) -> None:
        with patch("linode_image_lab.trusted_registry.urlopen") as fetch:
            with self.assertRaisesRegex(RegistryFetchError, "must use https"):
                fetch_registry_from_object_storage(
                    endpoint_url="http://us-east-1.linodeobjects.com",
                    bucket="example-bucket",
                    object_key="registry.json",
                    environ={ACCESS_KEY_ENV: "test-access", SECRET_KEY_ENV: "test-secret"},
                )

        fetch.assert_not_called()

    def test_endpoint_with_path_is_rejected_before_fetch(self) -> None:
        with patch("linode_image_lab.trusted_registry.urlopen") as fetch:
            with self.assertRaisesRegex(RegistryFetchError, "endpoint URL is invalid"):
                fetch_registry_from_object_storage(
                    endpoint_url="https://us-east-1.linodeobjects.com/prefix",
                    bucket="example-bucket",
                    object_key="registry.json",
                    environ={ACCESS_KEY_ENV: "test-access", SECRET_KEY_ENV: "test-secret"},
                )

        fetch.assert_not_called()

    def test_endpoint_with_unsupported_url_components_is_rejected_before_fetch(self) -> None:
        credential_bearing_endpoint = (
            "https://" + ":".join(("access", "secret")) + "@us-east-1.linodeobjects.com"
        )
        for endpoint_url in (
            credential_bearing_endpoint,
            "https://us-east-1.linodeobjects.com?version=1",
            "https://us-east-1.linodeobjects.com#registry",
        ):
            with self.subTest(endpoint_url=endpoint_url), patch("linode_image_lab.trusted_registry.urlopen") as fetch:
                with self.assertRaisesRegex(RegistryFetchError, "endpoint URL is invalid"):
                    fetch_registry_from_object_storage(
                        endpoint_url=endpoint_url,
                        bucket="example-bucket",
                        object_key="registry.json",
                        environ={ACCESS_KEY_ENV: "test-access", SECRET_KEY_ENV: "test-secret"},
                    )

                fetch.assert_not_called()

    def test_registry_fetch_failure_fails_closed(self) -> None:
        error = HTTPError("https://example.invalid", 403, "forbidden", {}, None)
        self.addCleanup(error.close)
        with patch("linode_image_lab.trusted_registry.urlopen", side_effect=error):
            with self.assertRaisesRegex(RegistryFetchError, "trusted registry fetch failed"):
                fetch_registry_from_object_storage(
                    endpoint_url="https://us-east-1.linodeobjects.com",
                    bucket="example-bucket",
                    object_key="registry.json",
                    environ={ACCESS_KEY_ENV: "test-access", SECRET_KEY_ENV: "test-secret"},
                )

    def test_malformed_registry_response_fails_closed(self) -> None:
        cases = (
            (b"\xff", "trusted registry JSON could not be parsed"),
            (b"not JSON", "trusted registry JSON could not be parsed"),
            (b"[]", "trusted registry JSON must be an object"),
        )

        for body, expected_error in cases:
            with self.subTest(body=body), patch(
                "linode_image_lab.trusted_registry.urlopen",
                return_value=FakeHTTPResponse(body),
            ):
                with self.assertRaisesRegex(RegistryValidationError, expected_error):
                    fetch_registry_from_object_storage(
                        endpoint_url="https://us-east-1.linodeobjects.com",
                        bucket="example-bucket",
                        object_key="registry.json",
                        environ={ACCESS_KEY_ENV: "test-access", SECRET_KEY_ENV: "test-secret"},
                    )

    def test_stale_registry_is_rejected(self) -> None:
        with self.assertRaisesRegex(RegistryValidationError, "valid_until is stale"):
            validate_registry(
                registry_payload(valid_until="2029-12-31T23:30:00Z"),
                now=dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc),
            )

    def test_invalid_registry_validity_window_is_rejected(self) -> None:
        cases = (
            ("not-a-timestamp", "registry.generated_at must be an RFC3339 timestamp"),
            ("2030-01-01T00:00:00Z", "validity window is invalid"),
            ("2030-01-02T00:00:00Z", "validity window is invalid"),
        )
        for generated_at, expected_error in cases:
            with self.subTest(generated_at=generated_at):
                payload = registry_payload()
                payload["registry"]["generated_at"] = generated_at
                with self.assertRaisesRegex(RegistryValidationError, expected_error):
                    validate_registry(payload, now=dt.datetime(2029, 12, 31, tzinfo=dt.timezone.utc))

    def test_invalid_cidr_is_rejected(self) -> None:
        with self.assertRaisesRegex(RegistryValidationError, "invalid CIDR"):
            validate_registry(registry_payload(cidr="198.51.100.1/24"))

    def test_universal_allow_cidr_is_rejected(self) -> None:
        with self.assertRaisesRegex(RegistryValidationError, "universal allow"):
            validate_registry(registry_payload(cidr="0.0.0.0/0"))

    def test_inactive_registry_entry_is_rejected(self) -> None:
        payload = registry_payload()
        payload["entries"][0]["status"] = "stale"

        with self.assertRaisesRegex(RegistryValidationError, "inactive entries"):
            validate_registry(payload)

    def test_address_family_must_match_cidr(self) -> None:
        for cidr, address_family in (
            ("198.51.100.0/24", "ipv6"),
            ("2001:db8:100::/64", "ipv4"),
        ):
            with self.subTest(cidr=cidr, address_family=address_family):
                payload = registry_payload(cidr=cidr)
                payload["entries"][0]["address_family"] = address_family

                with self.assertRaisesRegex(RegistryValidationError, "address_family does not match cidr"):
                    validate_registry(payload)

    def test_ipv4_and_ipv6_cidrs_are_supported(self) -> None:
        registry = validate_registry(registry_payload())

        self.assertEqual(registry.ipv4_cidrs, ("198.51.100.0/24",))
        self.assertEqual(registry.ipv6_cidrs, ("2001:db8:100::/64",))

    def test_accepts_vendored_producer_registry_v1_fixture(self) -> None:
        payload = json.loads(PRODUCER_REGISTRY_FIXTURE.read_text(encoding="utf-8"))

        registry = validate_registry(
            payload,
            now=dt.datetime(2026, 5, 17, 0, 30, tzinfo=dt.timezone.utc),
            require_fresh_discovery=True,
        )

        self.assertEqual(registry.name, "trusted-network-registry")
        self.assertEqual(registry.ipv4_cidrs, ("198.51.100.0/24", "203.0.113.10/32"))
        self.assertEqual(registry.ipv6_cidrs, ("2001:db8::10/128", "2001:db8:100::/64"))

    def test_rejects_invalid_discovery_windows_when_required(self) -> None:
        now = dt.datetime(2026, 5, 17, 0, 30, tzinfo=dt.timezone.utc)
        cases = (
            ("observed_at", None),
            ("observed_at", "0001-01-01T00:00:00+14:00"),
            ("observed_at", "2026-05-17T00:31:00Z"),
            ("expires_at", None),
            ("expires_at", "2026-05-17T00:30:00"),
            ("expires_at", "2026-05-17T00:30:00Z"),
        )
        for field, value in cases:
            with self.subTest(field=field, value=value):
                payload = json.loads(PRODUCER_REGISTRY_FIXTURE.read_text(encoding="utf-8"))
                entry = next(entry for entry in payload["entries"] if entry["kind"] == "discovered")
                if value is None:
                    entry.pop(field)
                else:
                    entry[field] = value
                with self.assertRaises(RegistryValidationError):
                    validate_registry(payload, now=now, require_fresh_discovery=True)

    def test_rejects_unsupported_registry_schema_version(self) -> None:
        payload = json.loads(PRODUCER_REGISTRY_FIXTURE.read_text(encoding="utf-8"))
        payload["schema_version"] = 2

        with self.assertRaisesRegex(RegistryValidationError, "schema_version is not supported"):
            validate_registry(
                payload,
                now=dt.datetime(2026, 5, 17, 0, 30, tzinfo=dt.timezone.utc),
            )

    def test_rejects_boolean_registry_schema_version(self) -> None:
        payload = registry_payload()
        payload["schema_version"] = True

        with self.assertRaisesRegex(RegistryValidationError, "schema_version is not supported"):
            validate_registry(payload)


if __name__ == "__main__":
    unittest.main()
