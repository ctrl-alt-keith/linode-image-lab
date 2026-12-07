from __future__ import annotations

import json
from http.client import BadStatusLine
from io import BytesIO
import unittest
from unittest.mock import call, patch
from urllib.error import HTTPError

from linode_image_lab.linode_api import (
    LinodeApiError,
    LinodeClient,
    LinodePreflightError,
    LinodeTokenError,
    region_capabilities,
)

TOKEN_VALUE = "test-" + "token-value"
API_BASE_URL = "https://api.example/v4"


class FakeHTTPResponse:
    def __init__(self, body: dict[str, object] | bytes) -> None:
        self.body = body

    def __enter__(self) -> "FakeHTTPResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def getcode(self) -> int:
        return 200

    def read(self) -> bytes:
        if isinstance(self.body, bytes):
            return self.body
        return json.dumps(self.body).encode("utf-8")


def request_payload(request: object) -> dict[str, object]:
    data = getattr(request, "data")
    if not isinstance(data, bytes):
        raise AssertionError("request did not include a JSON body")
    parsed = json.loads(data.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise AssertionError("request body was not a JSON object")
    return parsed


class LinodeClientTests(unittest.TestCase):
    def http_error(
        self,
        status: int,
        message: str,
        headers: dict[str, str] | None = None,
        body: dict[str, object] | None = None,
    ) -> HTTPError:
        fp = BytesIO(json.dumps(body).encode("utf-8")) if body is not None else None
        error = HTTPError(f"{API_BASE_URL}/profile", status, message, headers or {}, fp)
        self.addCleanup(error.close)
        return error

    def test_from_env_missing_token_raises_token_error(self) -> None:
        with self.assertRaisesRegex(LinodeTokenError, "LINODE_TOKEN"):
            LinodeClient.from_env({})

    def test_from_env_missing_token_names_requested_option(self) -> None:
        with self.assertRaisesRegex(LinodeTokenError, "cleanup --discover"):
            LinodeClient.from_env({}, command="cleanup", option="--discover")

    def test_preflight_issues_profile_and_grants_requests(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL, timeout_seconds=7)
        responses = [FakeHTTPResponse({}), FakeHTTPResponse(b"")]
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            self.assertEqual(timeout, 7)
            return responses.pop(0)

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            client.preflight()

        self.assertEqual([request.get_method() for request in requests], ["GET", "GET"])
        self.assertEqual(
            [request.full_url for request in requests],
            [f"{API_BASE_URL}/profile", f"{API_BASE_URL}/profile/grants"],
        )
        self.assertEqual([request.get_header("Authorization") for request in requests], [f"Bearer {TOKEN_VALUE}"] * 2)
        self.assertEqual(responses, [])

    def test_provider_preflight_helpers_use_read_only_resource_paths(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            if request.full_url.endswith("/images/linode%2Fdebian12"):
                return FakeHTTPResponse({"status": "available"})
            return FakeHTTPResponse({})

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            client.preflight_region("us-east")
            client.preflight_instance_type("g6-nanode-1")
            client.preflight_image("linode/debian12")
            client.preflight_firewall(12345)

        self.assertEqual([request.get_method() for request in requests], ["GET", "GET", "GET", "GET"])
        self.assertEqual(
            [request.full_url for request in requests],
            [
                f"{API_BASE_URL}/regions/us-east",
                f"{API_BASE_URL}/linode/types/g6-nanode-1",
                f"{API_BASE_URL}/images/linode%2Fdebian12",
                f"{API_BASE_URL}/networking/firewalls/12345",
            ],
        )

    def test_get_region_details_returns_sanitized_capabilities(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return FakeHTTPResponse(
                {
                    "id": "us-west",
                    "capabilities": [
                        "Linodes",
                        " Object Storage ",
                        "Object Storage",
                        "",
                        123,
                    ],
                }
            )

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            details = client.get_region_details("us-west")

        self.assertEqual(details, {"region": "us-west", "capabilities": ["Linodes", "Object Storage"]})
        self.assertEqual([request.get_method() for request in requests], ["GET"])
        self.assertEqual([request.full_url for request in requests], [f"{API_BASE_URL}/regions/us-west"])

    def test_list_regions_uses_public_safe_region_metadata_without_token(self) -> None:
        client = LinodeClient(api_base_url=API_BASE_URL)
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return FakeHTTPResponse(
                {
                    "data": [
                        {
                            "id": "us-east",
                            "country": "US",
                            "capabilities": ["Linodes", "Object Storage"],
                            "resolvers": "ignored",
                        },
                        {"id": "", "capabilities": ["Linodes"]},
                        {"not_id": "ignored", "capabilities": ["Linodes"]},
                    ],
                    "page": 1,
                    "pages": 1,
                }
            )

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            regions = client.list_regions()

        self.assertEqual(
            regions,
            [{"region": "us-east", "country": "us", "capabilities": ["Linodes", "Object Storage"]}],
        )
        self.assertEqual([request.get_method() for request in requests], ["GET"])
        self.assertEqual([request.full_url for request in requests], [f"{API_BASE_URL}/regions?page=1&page_size=100"])
        self.assertIsNone(requests[0].get_header("Authorization"))

    def test_paginated_list_rejects_non_list_data(self) -> None:
        client = LinodeClient(api_base_url=API_BASE_URL)

        with patch(
            "linode_image_lab.linode_api.urlopen",
            return_value=FakeHTTPResponse({"data": {}, "pages": 1}),
        ):
            with self.assertRaisesRegex(LinodeApiError, "invalid pagination data for list_regions"):
                client.list_regions()

    def test_managed_inventory_rejects_non_object_item(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        response = FakeHTTPResponse(
            {"data": [{"id": 123, "tags": ["project=linode-image-lab"]}, None], "pages": 1}
        )

        with patch("linode_image_lab.linode_api.urlopen", return_value=response):
            with self.assertRaisesRegex(LinodeApiError, "invalid pagination data for list_managed_linodes"):
                client.list_managed_linodes()

    def test_paginated_list_rejects_invalid_page_count(self) -> None:
        client = LinodeClient(api_base_url=API_BASE_URL)

        with patch(
            "linode_image_lab.linode_api.urlopen",
            return_value=FakeHTTPResponse({"data": [], "pages": "1"}),
        ):
            with self.assertRaisesRegex(LinodeApiError, "invalid pagination metadata for list_regions"):
                client.list_regions()

    def test_paginated_list_rejects_malformed_metadata_after_first_page(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        responses = [
            FakeHTTPResponse(
                {
                    "data": [{"id": 123, "tags": ["project=linode-image-lab"]}],
                    "pages": 2,
                }
            ),
            FakeHTTPResponse(
                {
                    "data": [{"id": 456, "tags": ["project=linode-image-lab"]}],
                    "pages": True,
                }
            ),
        ]

        with patch("linode_image_lab.linode_api.urlopen", side_effect=responses):
            with self.assertRaisesRegex(LinodeApiError, "invalid pagination metadata for list_managed_linodes"):
                client.list_managed_linodes()

    def test_preflight_region_capability_requires_provider_capability(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        responses = [
            FakeHTTPResponse({"id": "us-east", "capabilities": ["Linodes", "Object Storage"]}),
            FakeHTTPResponse({"id": "us-west", "capabilities": ["Linodes"]}),
        ]

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            return responses.pop(0)

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            details = client.preflight_region_capability("us-east", "Object Storage")
            with self.assertRaises(LinodePreflightError) as raised:
                client.preflight_region_capability("us-west", "Object Storage")

        self.assertEqual(details, {"region": "us-east", "capabilities": ["Linodes", "Object Storage"]})
        self.assertEqual(
            str(raised.exception),
            "requested region us-west is missing required capability: Object Storage",
        )

    def test_region_capabilities_ignores_non_string_values(self) -> None:
        self.assertEqual(
            region_capabilities({"capabilities": ["Linodes", "Linodes", 123, "", "Object Storage"]}),
            ["Linodes", "Object Storage"],
        )

    def test_provider_preflight_failure_uses_sanitized_message(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL, retry_backoff_seconds=())

        with patch(
            "linode_image_lab.linode_api.urlopen",
            side_effect=self.http_error(404, "missing private/789"),
        ):
            with self.assertRaises(LinodePreflightError) as raised:
                client.preflight_image("private/789")

        self.assertEqual(str(raised.exception), "requested image is unavailable")
        self.assertNotIn("private/789", str(raised.exception))
        self.assertNotIn(TOKEN_VALUE, str(raised.exception))

    def test_malformed_json_response_raises_stable_public_safe_error(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        private_response_fragment = b'{"id":"private/789"'

        with patch(
            "linode_image_lab.linode_api.urlopen",
            return_value=FakeHTTPResponse(private_response_fragment),
        ):
            with self.assertRaises(LinodeApiError) as raised:
                client.get_instance(123)

        self.assertEqual(str(raised.exception), "Linode API returned a malformed response")
        self.assertEqual(raised.exception.failure_kind, "response_parse")
        self.assertNotIn("private/789", str(raised.exception))
        self.assertNotIsInstance(raised.exception.__cause__, LinodeApiError)

    def test_non_utf8_response_raises_stable_public_safe_error(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)

        with patch(
            "linode_image_lab.linode_api.urlopen",
            return_value=FakeHTTPResponse(b"\xffprivate/789"),
        ):
            with self.assertRaises(LinodeApiError) as raised:
                client.get_instance(123)

        self.assertEqual(str(raised.exception), "Linode API returned a malformed response")
        self.assertNotIn("private/789", str(raised.exception))

    def test_provider_preflight_image_requires_available_status(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)

        with patch(
            "linode_image_lab.linode_api.urlopen",
            return_value=FakeHTTPResponse({"id": "private/789", "status": "creating"}),
        ):
            with self.assertRaises(LinodePreflightError) as raised:
                client.preflight_image("private/789")

        self.assertEqual(str(raised.exception), "requested image is not available")
        self.assertNotIn("private/789", str(raised.exception))
        self.assertNotIn(TOKEN_VALUE, str(raised.exception))

    def test_provider_preflight_firewall_failure_uses_sanitized_message(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL, retry_backoff_seconds=())

        with patch(
            "linode_image_lab.linode_api.urlopen",
            side_effect=self.http_error(404, "missing firewall 12345"),
        ):
            with self.assertRaises(LinodePreflightError) as raised:
                client.preflight_firewall(12345)

        self.assertEqual(str(raised.exception), "requested firewall is unavailable")
        self.assertNotIn("12345", str(raised.exception))
        self.assertNotIn(TOKEN_VALUE, str(raised.exception))

    def test_firewall_rules_get_and_update_use_documented_paths(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        requests: list[object] = []
        payload = {
            "inbound": [],
            "outbound": [],
            "inbound_policy": "DROP",
            "outbound_policy": "ACCEPT",
        }

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return FakeHTTPResponse(payload)

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            fetched = client.get_firewall_rules(12345)
            updated = client.update_firewall_rules(12345, payload)

        self.assertEqual(fetched, payload)
        self.assertEqual(updated, payload)
        self.assertEqual([request.get_method() for request in requests], ["GET", "PUT"])
        self.assertEqual(
            [request.full_url for request in requests],
            [
                f"{API_BASE_URL}/networking/firewalls/12345/rules",
                f"{API_BASE_URL}/networking/firewalls/12345/rules",
            ],
        )
        self.assertEqual(request_payload(requests[1]), payload)

    def test_read_retries_transient_http_failures_with_deterministic_backoff(self) -> None:
        client = LinodeClient(
            token=TOKEN_VALUE,
            api_base_url=API_BASE_URL,
            max_retry_attempts=3,
            retry_backoff_seconds=(1.0, 2.0),
        )
        responses: list[FakeHTTPResponse | HTTPError] = [
            self.http_error(429, "rate limited"),
            self.http_error(500, "server failed"),
            FakeHTTPResponse({"data": [{"id": 456, "label": "root"}]}),
        ]
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            response = responses.pop(0)
            if isinstance(response, HTTPError):
                raise response
            return response

        with (
            patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen),
            patch("linode_image_lab.linode_api.time.sleep") as sleep,
        ):
            disks = client.list_disks(123)

        self.assertEqual([request.get_method() for request in requests], ["GET", "GET", "GET"])
        self.assertEqual([request.full_url for request in requests], [f"{API_BASE_URL}/linode/instances/123/disks"] * 3)
        self.assertEqual(disks, [{"id": 456, "label": "root"}])
        self.assertEqual(sleep.call_args_list, [call(1.0), call(2.0)])
        self.assertEqual(
            client.consume_retry_events(),
            [
                {
                    "operation": "list_disks",
                    "method": "GET",
                    "attempt": 1,
                    "next_attempt": 2,
                    "max_attempts": 3,
                    "reason": "status_429",
                    "retry_delay_seconds": 1.0,
                    "retry_delay_source": "deterministic_backoff",
                },
                {
                    "operation": "list_disks",
                    "method": "GET",
                    "attempt": 2,
                    "next_attempt": 3,
                    "max_attempts": 3,
                    "reason": "status_500",
                    "retry_delay_seconds": 2.0,
                    "retry_delay_source": "deterministic_backoff",
                },
            ],
        )

    def test_list_disks_rejects_incomplete_inventory(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        for response in ({}, {"data": None}, {"data": {}}, {"data": [{"id": 456}, None]}):
            with self.subTest(response=response):
                with patch("linode_image_lab.linode_api.urlopen", return_value=FakeHTTPResponse(response)):
                    with self.assertRaisesRegex(LinodeApiError, "invalid disk inventory"):
                        client.list_disks(123)

    def test_rate_limit_retry_honors_retry_after_header(self) -> None:
        client = LinodeClient(
            token=TOKEN_VALUE,
            api_base_url=API_BASE_URL,
            max_retry_attempts=2,
            retry_backoff_seconds=(1.0,),
        )
        responses: list[FakeHTTPResponse | HTTPError] = [
            self.http_error(429, "rate limited", {"Retry-After": "7"}),
            FakeHTTPResponse({"data": [{"id": 456, "label": "root"}]}),
        ]

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            response = responses.pop(0)
            if isinstance(response, HTTPError):
                raise response
            return response

        with (
            patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen),
            patch("linode_image_lab.linode_api.time.sleep") as sleep,
        ):
            disks = client.list_disks(123)

        self.assertEqual(disks, [{"id": 456, "label": "root"}])
        self.assertEqual(sleep.call_args_list, [call(7.0)])
        self.assertEqual(
            client.consume_retry_events(),
            [
                {
                    "operation": "list_disks",
                    "method": "GET",
                    "attempt": 1,
                    "next_attempt": 2,
                    "max_attempts": 2,
                    "reason": "status_429",
                    "retry_delay_seconds": 7.0,
                    "retry_delay_source": "retry_after",
                }
            ],
        )

    def test_rate_limit_retry_uses_reset_header_when_retry_after_is_invalid(self) -> None:
        client = LinodeClient(
            token=TOKEN_VALUE,
            api_base_url=API_BASE_URL,
            max_retry_attempts=2,
            retry_backoff_seconds=(1.0,),
        )
        responses: list[FakeHTTPResponse | HTTPError] = [
            self.http_error(
                429,
                "rate limited",
                {"Retry-After": "soon", "X-RateLimit-Reset": "115"},
            ),
            FakeHTTPResponse({"data": [{"id": 456, "label": "root"}]}),
        ]

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            response = responses.pop(0)
            if isinstance(response, HTTPError):
                raise response
            return response

        with (
            patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen),
            patch("linode_image_lab.linode_api.time.time", return_value=100.0),
            patch("linode_image_lab.linode_api.time.sleep") as sleep,
        ):
            disks = client.list_disks(123)

        self.assertEqual(disks, [{"id": 456, "label": "root"}])
        self.assertEqual(sleep.call_args_list, [call(15.0)])
        self.assertEqual(
            client.consume_retry_events(),
            [
                {
                    "operation": "list_disks",
                    "method": "GET",
                    "attempt": 1,
                    "next_attempt": 2,
                    "max_attempts": 2,
                    "reason": "status_429",
                    "retry_delay_seconds": 15.0,
                    "retry_delay_source": "x_ratelimit_reset",
                }
            ],
        )

    def test_delete_instance_does_not_retry_transient_network_failure(self) -> None:
        client = LinodeClient(
            token=TOKEN_VALUE,
            api_base_url=API_BASE_URL,
            max_retry_attempts=2,
            retry_backoff_seconds=(),
        )
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            raise OSError("network unavailable")

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(LinodeApiError) as raised:
                client.delete_instance(123)

        self.assertEqual(str(raised.exception), "Linode API request failed")
        self.assertEqual([request.get_method() for request in requests], ["DELETE"])
        self.assertEqual([request.full_url for request in requests], [f"{API_BASE_URL}/linode/instances/123"])
        self.assertEqual(client.consume_retry_events(), [])

    def test_create_instance_sends_expected_payload_and_maps_response(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        root_value = "generated-" + "root-pass"
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return FakeHTTPResponse(
                {
                    "id": 123,
                    "label": "lil-run-source",
                    "region": "us-east",
                    "status": "provisioning",
                    "tags": ["project=linode-image-lab"],
                }
            )

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            resource = client.create_instance(
                region="us-east",
                source_image="linode/debian12",
                instance_type="g6-nanode-1",
                label="lil-run-source",
                tags=["project=linode-image-lab"],
                root_password=root_value,
            )

        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, f"{API_BASE_URL}/linode/instances")
        self.assertEqual(
            request_payload(request),
            {
                "booted": True,
                "image": "linode/debian12",
                "label": "lil-run-source",
                "region": "us-east",
                "root_pass": root_value,
                "tags": ["project=linode-image-lab"],
                "type": "g6-nanode-1",
            },
        )
        self.assertEqual(
            resource,
            {
                "linode_id": 123,
                "label": "lil-run-source",
                "region": "us-east",
                "status": "provisioning",
                "tags": ["project=linode-image-lab"],
            },
        )

    def test_create_instance_includes_firewall_id_only_when_configured(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        root_value = "generated-" + "root-pass"
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return FakeHTTPResponse(
                {
                    "id": 123,
                    "label": "lil-run-source",
                    "region": "us-east",
                    "status": "provisioning",
                    "tags": ["project=linode-image-lab"],
                }
            )

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            client.create_instance(
                region="us-east",
                source_image="linode/debian12",
                instance_type="g6-nanode-1",
                label="lil-run-source",
                tags=["project=linode-image-lab"],
                root_password=root_value,
            )
            client.create_instance(
                region="us-east",
                source_image="linode/debian12",
                instance_type="g6-nanode-1",
                label="lil-run-source",
                tags=["project=linode-image-lab"],
                root_password=root_value,
                firewall_id=12345,
            )

        self.assertNotIn("firewall_id", request_payload(requests[0]))
        self.assertEqual(request_payload(requests[1])["firewall_id"], 12345)

    def test_create_instance_includes_authorized_keys_only_when_configured(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA operator@example"
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return FakeHTTPResponse(
                {
                    "id": 123,
                    "label": "lil-run-source",
                    "region": "us-east",
                    "status": "provisioning",
                    "tags": ["project=linode-image-lab"],
                }
            )

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            client.create_instance(
                region="us-east",
                source_image="linode/debian12",
                instance_type="g6-nanode-1",
                label="lil-run-source",
                tags=["project=linode-image-lab"],
                root_password="generated-" + "root-pass",
            )
            client.create_instance(
                region="us-east",
                source_image="linode/debian12",
                instance_type="g6-nanode-1",
                label="lil-run-source",
                tags=["project=linode-image-lab"],
                root_password="generated-" + "root-pass",
                authorized_keys=[public_key],
            )

        self.assertNotIn("authorized_keys", request_payload(requests[0]))
        self.assertEqual(request_payload(requests[1])["authorized_keys"], [public_key])

    def test_create_instance_includes_metadata_user_data_only_when_configured(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        encoded_user_data = "I2Nsb3VkLWNvbmZpZwo="
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return FakeHTTPResponse(
                {
                    "id": 123,
                    "label": "lil-run-source",
                    "region": "us-east",
                    "status": "provisioning",
                    "tags": ["project=linode-image-lab"],
                }
            )

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            client.create_instance(
                region="us-east",
                source_image="linode/debian12",
                instance_type="g6-nanode-1",
                label="lil-run-source",
                tags=["project=linode-image-lab"],
                root_password="generated-" + "root-pass",
            )
            client.create_instance(
                region="us-east",
                source_image="linode/debian12",
                instance_type="g6-nanode-1",
                label="lil-run-source",
                tags=["project=linode-image-lab"],
                root_password="generated-" + "root-pass",
                metadata_user_data=encoded_user_data,
            )

        self.assertNotIn("metadata", request_payload(requests[0]))
        self.assertEqual(request_payload(requests[1])["metadata"], {"user_data": encoded_user_data})

    def test_create_instance_does_not_retry_transient_failure(self) -> None:
        client = LinodeClient(
            token=TOKEN_VALUE,
            api_base_url=API_BASE_URL,
            max_retry_attempts=3,
            retry_backoff_seconds=(),
        )
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            raise self.http_error(500, "server failed")

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(LinodeApiError) as raised:
                client.create_instance(
                    region="us-east",
                    source_image="linode/debian12",
                    instance_type="g6-nanode-1",
                    label="lil-run-source",
                    tags=["project=linode-image-lab"],
                    root_password="generated-" + "root-pass",
                )

        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].get_method(), "POST")
        self.assertEqual(str(raised.exception), "Linode API request failed with status 500")
        self.assertEqual(client.consume_retry_events(), [])

    def test_capture_image_sends_expected_payload_and_maps_response(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return FakeHTTPResponse(
                {
                    "id": "private/789",
                    "label": "lil-run-image",
                    "status": "creating",
                    "tags": ["project=linode-image-lab"],
                }
            )

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            resource = client.capture_image(
                disk_id=456,
                label="lil-run-image",
                tags=["project=linode-image-lab"],
                description="linode-image-lab capture run run-test",
                cloud_init=True,
            )

        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, f"{API_BASE_URL}/images")
        self.assertEqual(
            request_payload(request),
            {
                "cloud_init": True,
                "description": "linode-image-lab capture run run-test",
                "disk_id": 456,
                "label": "lil-run-image",
                "tags": ["project=linode-image-lab"],
            },
        )
        self.assertEqual(
            resource,
            {
                "image_id": "private/789",
                "label": "lil-run-image",
                "status": "creating",
                "tags": ["project=linode-image-lab"],
            },
        )

    def test_shutdown_instance_uses_expected_path(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return FakeHTTPResponse({})

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            resource = client.shutdown_instance(123)

        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].get_method(), "POST")
        self.assertEqual(requests[0].full_url, f"{API_BASE_URL}/linode/instances/123/shutdown")
        self.assertEqual(request_payload(requests[0]), {})
        self.assertEqual(resource, {"linode_id": 123, "action": "shutdown"})

    def test_delete_instance_uses_expected_path(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return FakeHTTPResponse({})

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            resource = client.delete_instance(123)

        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].get_method(), "DELETE")
        self.assertEqual(requests[0].full_url, f"{API_BASE_URL}/linode/instances/123")
        self.assertIsNone(getattr(requests[0], "data"))
        self.assertEqual(resource, {"linode_id": 123, "deleted": True})

    def test_get_instance_uses_expected_path_and_maps_response(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return FakeHTTPResponse(
                {
                    "id": 123,
                    "label": "lil-run-capture",
                    "region": "us-east",
                    "status": "running",
                    "tags": ["project=linode-image-lab"],
                }
            )

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            resource = client.get_instance(123)

        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].get_method(), "GET")
        self.assertEqual(requests[0].full_url, f"{API_BASE_URL}/linode/instances/123")
        self.assertIsNone(getattr(requests[0], "data"))
        self.assertEqual(
            resource,
            {
                "linode_id": 123,
                "label": "lil-run-capture",
                "region": "us-east",
                "status": "running",
                "tags": ["project=linode-image-lab"],
            },
        )

    def test_get_image_uses_expected_path_and_maps_response(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return FakeHTTPResponse(
                {
                    "id": "private/789",
                    "label": "lil-run-image",
                    "status": "available",
                    "tags": ["project=linode-image-lab"],
                }
            )

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            resource = client.get_image("private/789")

        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].get_method(), "GET")
        self.assertEqual(requests[0].full_url, f"{API_BASE_URL}/images/private%2F789")
        self.assertIsNone(getattr(requests[0], "data"))
        self.assertEqual(
            resource,
            {
                "image_id": "private/789",
                "label": "lil-run-image",
                "status": "available",
                "tags": ["project=linode-image-lab"],
            },
        )

    def test_get_image_details_maps_region_replica_details_without_labels_or_tags(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return FakeHTTPResponse(
                {
                    "id": "private/789",
                    "label": "operator-image-label",
                    "status": "available",
                    "tags": ["project=private"],
                    "regions": [
                        {"region": "us-east", "status": "available"},
                        {"region": "us-west", "status": "pending replication"},
                    ],
                }
            )

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            resource = client.get_image_details("private/789")

        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].get_method(), "GET")
        self.assertEqual(requests[0].full_url, f"{API_BASE_URL}/images/private%2F789")
        self.assertEqual(
            resource,
            {
                "image_id": "private/789",
                "status": "available",
                "regions": [
                    {"region": "us-east", "status": "available"},
                    {"region": "us-west", "status": "pending replication"},
                ],
            },
        )

    def test_get_image_details_ignores_odd_region_payload_entries(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)

        with patch(
            "linode_image_lab.linode_api.urlopen",
            return_value=FakeHTTPResponse(
                {
                    "id": "private/789",
                    "status": "available",
                    "regions": [
                        {"region": "us-east", "status": "available"},
                        {"region": "", "status": "ignored"},
                        {"region": 123, "status": "ignored"},
                        {"status": "missing region"},
                        {"region": "us-west", "status": 123},
                        "not a mapping",
                    ],
                }
            ),
        ):
            resource = client.get_image_details("private/789")

        self.assertEqual(
            resource,
            {
                "image_id": "private/789",
                "status": "available",
                "regions": [
                    {"region": "us-east", "status": "available"},
                    {"region": "us-west"},
                ],
            },
        )

    def test_replicate_image_posts_regions_without_retrying_mutation(self) -> None:
        client = LinodeClient(
            token=TOKEN_VALUE,
            api_base_url=API_BASE_URL,
            max_retry_attempts=3,
            retry_backoff_seconds=(),
        )
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return FakeHTTPResponse(
                {
                    "id": "private/789",
                    "status": "available",
                    "regions": [{"region": "us-east", "status": "available"}],
                }
            )

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            resource = client.replicate_image(image_id="private/789", regions=["us-east", "us-west"])

        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].get_method(), "POST")
        self.assertEqual(requests[0].full_url, f"{API_BASE_URL}/images/private%2F789/regions")
        self.assertEqual(request_payload(requests[0]), {"regions": ["us-east", "us-west"]})
        self.assertEqual(
            resource,
            {
                "image_id": "private/789",
                "status": "available",
                "regions": [{"region": "us-east", "status": "available"}],
            },
        )
        self.assertEqual(client.consume_retry_events(), [])

    def test_replicate_image_does_not_retry_transient_failure(self) -> None:
        client = LinodeClient(
            token=TOKEN_VALUE,
            api_base_url=API_BASE_URL,
            max_retry_attempts=3,
            retry_backoff_seconds=(),
        )
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            raise self.http_error(500, "server failed")

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(LinodeApiError) as raised:
                client.replicate_image(image_id="private/789", regions=["us-east", "us-west"])

        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].get_method(), "POST")
        self.assertEqual(str(raised.exception), "Linode API request failed with status 500")
        self.assertEqual(client.consume_retry_events(), [])

    def test_replicate_image_exposes_sanitized_provider_error_details(self) -> None:
        client = LinodeClient(
            token=TOKEN_VALUE,
            api_base_url=API_BASE_URL,
            max_retry_attempts=3,
            retry_backoff_seconds=(),
        )
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            raise self.http_error(
                400,
                "bad request",
                body={
                    "errors": [
                        {
                            "reason": "Image private/789 cannot be replicated to requested region with token=secret",
                            "field": "regions",
                        }
                    ]
                },
            )

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(LinodeApiError) as raised:
                client.replicate_image(image_id="private/789", regions=["us-east", "us-west"])

        self.assertEqual(len(requests), 1)
        self.assertEqual(str(raised.exception), "Linode API request failed with status 400")
        self.assertEqual(raised.exception.failure_kind, "http_response")
        self.assertEqual(
            raised.exception.provider_error_details(),
            {
                "status_code": 400,
                "errors": [
                    {
                        "reason": "Image [REDACTED] cannot be replicated to requested region with token=[REDACTED]",
                        "field": "regions",
                    }
                ],
            },
        )
        self.assertEqual(client.consume_retry_events(), [])

    def test_wait_image_regions_available_polls_until_top_level_and_requested_regions_available(self) -> None:
        client = LinodeClient(
            token=TOKEN_VALUE,
            api_base_url=API_BASE_URL,
            poll_interval_seconds=0,
            max_wait_seconds=5,
            retry_backoff_seconds=(),
        )
        responses = [
            {
                "id": "private/789",
                "status": "pending",
                "regions": [
                    {"region": "us-east", "status": "available"},
                    {"region": "us-west", "status": "pending replication"},
                ],
            },
            {
                "id": "private/789",
                "status": "available",
                "regions": [
                    {"region": "us-east", "status": "available"},
                    {"region": "us-west", "status": "available"},
                ],
            },
        ]
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return FakeHTTPResponse(responses.pop(0))

        with (
            patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen),
            patch("linode_image_lab.linode_api.time.sleep") as sleep,
        ):
            resource = client.wait_image_regions_available("private/789", ["us-west"])

        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0].get_method(), "GET")
        self.assertEqual(requests[0].full_url, f"{API_BASE_URL}/images/private%2F789")
        sleep.assert_called_once_with(0)
        self.assertEqual(resource["status"], "available")
        self.assertEqual(resource["regions"][1], {"region": "us-west", "status": "available"})

    def test_wait_image_regions_available_fails_when_region_never_reports_available(self) -> None:
        client = LinodeClient(
            token=TOKEN_VALUE,
            api_base_url=API_BASE_URL,
            poll_interval_seconds=0,
            max_wait_seconds=0,
            retry_backoff_seconds=(),
        )

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            return FakeHTTPResponse(
                {
                    "id": "private/789",
                    "status": "available",
                    "regions": [{"region": "us-west", "status": "replicating"}],
                }
            )

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            with self.assertRaisesRegex(LinodeApiError, "timed out waiting"):
                client.wait_image_regions_available("private/789", ["us-west"])

    def test_delete_image_uses_expected_path(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return FakeHTTPResponse({})

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            resource = client.delete_image("private/789")

        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].get_method(), "DELETE")
        self.assertEqual(requests[0].full_url, f"{API_BASE_URL}/images/private%2F789")
        self.assertIsNone(getattr(requests[0], "data"))
        self.assertEqual(resource, {"image_id": "private/789", "deleted": True})

    def test_list_managed_linodes_maps_project_tagged_instances(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        responses = [
            FakeHTTPResponse(
                {
                    "page": 1,
                    "pages": 2,
                    "data": [
                        {
                            "id": 123,
                            "label": "lil-run-source",
                            "region": "us-east",
                            "status": "running",
                            "tags": ["project=linode-image-lab"],
                        },
                        {
                            "id": 999,
                            "label": "unmanaged",
                            "region": "us-east",
                            "status": "running",
                            "tags": ["project=other"],
                        },
                    ],
                }
            ),
            FakeHTTPResponse(
                {
                    "page": 2,
                    "pages": 2,
                    "data": [
                        {
                            "id": 456,
                            "label": "lil-run-deploy",
                            "region": "us-west",
                            "status": "offline",
                            "tags": ["project=linode-image-lab"],
                        }
                    ],
                }
            ),
        ]
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return responses.pop(0)

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            resources = client.list_managed_linodes()

        self.assertEqual([request.get_method() for request in requests], ["GET", "GET"])
        self.assertEqual(
            [request.full_url for request in requests],
            [
                f"{API_BASE_URL}/linode/instances?page=1&page_size=100",
                f"{API_BASE_URL}/linode/instances?page=2&page_size=100",
            ],
        )
        self.assertEqual([resource["linode_id"] for resource in resources], [123, 456])

    def test_list_managed_images_maps_project_tagged_images(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        responses = [
            FakeHTTPResponse(
                {
                    "page": 1,
                    "pages": 2,
                    "data": [
                        {
                            "id": "private/123",
                            "label": "lil-run-image",
                            "status": "available",
                            "tags": ["project=linode-image-lab"],
                        },
                        {
                            "id": "private/999",
                            "label": "deliverable",
                            "status": "available",
                            "tags": ["project=customer-image-lab"],
                        },
                    ],
                }
            ),
            FakeHTTPResponse(
                {
                    "page": 2,
                    "pages": 2,
                    "data": [
                        {
                            "id": "private/456",
                            "label": "lil-run-image-old",
                            "status": "available",
                            "tags": ["project=linode-image-lab"],
                        }
                    ],
                }
            ),
        ]
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return responses.pop(0)

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            resources = client.list_managed_images()

        self.assertEqual([request.get_method() for request in requests], ["GET", "GET"])
        self.assertEqual(
            [request.full_url for request in requests],
            [
                f"{API_BASE_URL}/images?page=1&page_size=100",
                f"{API_BASE_URL}/images?page=2&page_size=100",
            ],
        )
        self.assertEqual([resource["image_id"] for resource in resources], ["private/123", "private/456"])

    def test_wait_instance_ready_polls_until_running(self) -> None:
        client = LinodeClient(
            token=TOKEN_VALUE,
            api_base_url=API_BASE_URL,
            poll_interval_seconds=0,
            max_wait_seconds=1,
        )
        responses = [
            FakeHTTPResponse(
                {
                    "id": 123,
                    "label": "lil-run-deploy",
                    "region": "us-east",
                    "status": "provisioning",
                    "tags": ["project=linode-image-lab"],
                }
            ),
            FakeHTTPResponse(
                {
                    "id": 123,
                    "label": "lil-run-deploy",
                    "region": "us-east",
                    "status": "running",
                    "tags": ["project=linode-image-lab"],
                }
            ),
        ]
        requests: list[object] = []

        def fake_urlopen(request: object, timeout: float) -> FakeHTTPResponse:
            requests.append(request)
            return responses.pop(0)

        with patch("linode_image_lab.linode_api.urlopen", side_effect=fake_urlopen):
            resource = client.wait_instance_ready(123)

        self.assertEqual([request.get_method() for request in requests], ["GET", "GET"])
        self.assertEqual(
            [request.full_url for request in requests],
            [f"{API_BASE_URL}/linode/instances/123", f"{API_BASE_URL}/linode/instances/123"],
        )
        self.assertEqual(resource["status"], "running")
        self.assertEqual(responses, [])

    def test_unauthorized_auth_failure_names_invalid_or_expired_token(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)

        with patch(
            "linode_image_lab.linode_api.urlopen",
            side_effect=self.http_error(401, "auth failed"),
        ):
            with self.assertRaises(LinodeTokenError) as raised:
                client.preflight()

        self.assertEqual(str(raised.exception), "LINODE_TOKEN is invalid, expired, or rejected by the Linode API")
        self.assertEqual((raised.exception.status_code, raised.exception.failure_kind), (401, "http_response"))
        self.assertNotIn(TOKEN_VALUE, str(raised.exception))

    def test_forbidden_auth_failure_names_missing_permissions_or_scopes(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)

        with patch(
            "linode_image_lab.linode_api.urlopen",
            side_effect=self.http_error(403, "auth failed"),
        ):
            with self.assertRaises(LinodeTokenError) as raised:
                client.preflight()

        self.assertEqual(str(raised.exception), "LINODE_TOKEN lacks required Linode permissions or scopes")
        self.assertEqual((raised.exception.status_code, raised.exception.failure_kind), (403, "http_response"))
        self.assertNotIn(TOKEN_VALUE, str(raised.exception))

    def test_non_auth_failure_maps_to_api_error_without_token_value(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL, retry_backoff_seconds=())

        with patch(
            "linode_image_lab.linode_api.urlopen",
            side_effect=self.http_error(500, "server failed"),
        ):
            with self.assertRaises(LinodeApiError) as raised:
                client.preflight()

        self.assertNotIsInstance(raised.exception, LinodeTokenError)
        self.assertNotIn(TOKEN_VALUE, str(raised.exception))
        self.assertEqual(str(raised.exception), "Linode API request failed with status 500 after 3 attempts")

    def test_network_failure_maps_to_api_error_without_token_value(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL, retry_backoff_seconds=())

        with patch("linode_image_lab.linode_api.urlopen", side_effect=OSError("network unavailable")):
            with self.assertRaises(LinodeApiError) as raised:
                client.preflight()

        self.assertNotIn(TOKEN_VALUE, str(raised.exception))
        self.assertEqual(str(raised.exception), "Linode API request failed after 3 attempts")
        self.assertEqual(raised.exception.failure_kind, "transport")

    def test_acl_put_records_bounded_failure_kind_without_retry_or_body(self) -> None:
        client = LinodeClient(token=TOKEN_VALUE, api_base_url=API_BASE_URL)
        payload = {"enabled": True, "addresses": {"ipv4": ["198.51.100.0/24"], "ipv6": []}}
        for failure, kind, status in (
            (self.http_error(400, "private", body={"errors": [{
                "reason": f"CIDR 198.51.100.0/24 {TOKEN_VALUE}", "field": "acl.addresses.ipv4",
                "headers": f"Bearer {TOKEN_VALUE}", "request_payload": "private-payload",
            }]}),
             "http_response", 400),
            (BadStatusLine("token=private-value"), "transport", None),
        ):
            with self.subTest(kind=kind), patch("linode_image_lab.linode_api.urlopen", side_effect=failure) as opened:
                with self.assertRaises(LinodeApiError) as raised:
                    client.update_lke_control_plane_acl(12345, payload)
                self.assertEqual(opened.call_count, 1)
                self.assertEqual(opened.call_args.args[0].get_method(), "PUT")
                self.assertEqual((raised.exception.failure_kind, raised.exception.status_code), (kind, status))
                self.assertNotIn("private-value", str(raised.exception))
                if kind == "http_response":
                    self.assertEqual(set(raised.exception.provider_errors[0]), {"field", "reason"})
                    self.assertIn("198.51.100.0/24", raised.exception.provider_errors[0]["reason"])
                    self.assertNotIn(TOKEN_VALUE, str(raised.exception.provider_errors))
        with patch("linode_image_lab.linode_api.urlopen", return_value=FakeHTTPResponse(b"{token=private-value")) as opened:
            with self.assertRaises(LinodeApiError) as raised:
                client.update_lke_control_plane_acl(12345, payload)
            self.assertEqual(opened.call_count, 1)
            self.assertEqual(raised.exception.failure_kind, "response_parse")
            self.assertNotIn("private-value", str(raised.exception))

    def test_provider_error_details_are_bounded_after_redaction(self) -> None:
        error = LinodeApiError(
            "fixed message",
            provider_errors=[{"reason": "x" * 2000, "ignored": "private"}] * 20,
        )
        self.assertEqual(len(error.provider_errors), 16)
        self.assertEqual(len(error.provider_errors[0]["reason"]), 1024)
        self.assertEqual(set(error.provider_errors[0]), {"reason"})
        self.assertEqual(len(error.provider_error_details()["errors"]), 16)


if __name__ == "__main__":
    unittest.main()
