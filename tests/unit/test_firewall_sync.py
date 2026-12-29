from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import unittest
from contextlib import nullcontext, redirect_stdout
from io import BytesIO, StringIO
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from linode_image_lab.cli import main
from linode_image_lab.firewall_sync import (
    MANAGED_RULE_DESCRIPTION,
    FirewallSyncError,
    firewall_sync_plan,
)
from linode_image_lab.firewall_sync import routine_outcome
from linode_image_lab.linode_api import LinodeClient
from linode_image_lab.trusted_registry import validate_registry


ROOT = Path(__file__).resolve().parents[2]
PRODUCER_REGISTRY_FIXTURE = ROOT / "tests/fixtures/sanitized/trusted-network-registry.v1.example.json"


class FakeFirewallClient:
    def __init__(self, rules: dict[str, object], *, update_failure: bool = False) -> None:
        self.rules = rules
        self.firewall: dict[str, object] = {"id": 12345, "label": "lke-lab-trusted-ingress", "status": "enabled"}
        self.update_failure = update_failure
        self.update_attempts = 0
        self.updates: list[dict[str, object]] = []

    def get_firewall_rules(self, firewall_id: int) -> dict[str, object]:
        return self.rules

    def get_firewall(self, firewall_id: int) -> dict[str, object]:
        return self.firewall

    def update_firewall_rules(self, firewall_id: int, rules: dict[str, object]) -> dict[str, object]:
        self.update_attempts += 1
        if self.update_failure:
            raise ValueError("provider response included private details")
        self.updates.append(rules)
        return rules


def registry_payload() -> dict[str, object]:
    return {
        "schema_version": 1,
        "registry": {
            "name": "trusted-network-registry",
            "generated_at": "2029-12-31T23:00:00Z",
            "valid_until": "2030-01-01T00:00:00Z",
            "publisher_version": "0.1.0",
        },
        "entries": [
            {
                "id": "admin-ipv4",
                "cidr": "198.51.100.0/24",
                "address_family": "ipv4",
                "kind": "static",
                "source_type": "config",
                "source_ref": "static-admin",
                "status": "active",
            },
            {
                "id": "admin-ipv6",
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


def firewall_rules(*, inbound: list[dict[str, object]] | None = None) -> dict[str, object]:
    return {
        "inbound": inbound or [],
        "outbound": [
            {
                "label": "preserve-outbound",
                "description": "operator-owned",
                "action": "ACCEPT",
                "protocol": "TCP",
                "addresses": {"ipv4": ["198.51.100.10/32"], "ipv6": []},
                "ports": "443",
            }
        ],
        "inbound_policy": "DROP",
        "outbound_policy": "ACCEPT",
    }


def managed_rule(*, ipv4: list[str] | None = None, ipv6: list[str] | None = None) -> dict[str, object]:
    return {
        "label": "tnr-allowlist",
        "description": MANAGED_RULE_DESCRIPTION,
        "action": "ACCEPT",
        "protocol": "TCP",
        "ports": "22",
        "addresses": {
            "ipv4": ipv4 or [],
            "ipv6": ipv6 or [],
        },
    }


class FirewallSyncTests(unittest.TestCase):
    def test_two_qualification_clients_use_same_version_without_writes(self) -> None:
        clients = [FakeFirewallClient(firewall_rules()) for _ in range(2)]
        kwargs = dict(firewall_id=12345,
                      registry_endpoint_url="https://us-east-1.linodeobjects.com",
                      registry_bucket="example-bucket", registry_object_key="registry.json",
                      ports="443", exact_version_id="synthetic-version",
                      version_proof_key=b"s" * 32)
        with patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage",
                   return_value=registry_payload()) as fetch:
            plans = [firewall_sync_plan(**kwargs, client=client) for client in clients]
        self.assertEqual(plans[0]["registry"], plans[1]["registry"])
        self.assertTrue(plans[0]["registry"]["exact_version_verified"])
        self.assertEqual(plans[0]["registry"]["currentness"], "unverified")
        self.assertEqual(len(plans[0]["registry"]["version_proof"]), 64)
        pinned_summary = routine_outcome(plans[0], execute=False)
        self.assertEqual(pinned_summary["version_proof"], plans[0]["registry"]["version_proof"])
        self.assertEqual(pinned_summary["currentness"], "unverified")
        self.assertTrue(all(call.kwargs["exact_version_id"] == "synthetic-version"
                            for call in fetch.call_args_list))
        self.assertTrue(all(client.update_attempts == 0 for client in clients))
        with patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage") as fetch:
            with self.assertRaisesRegex(FirewallSyncError, "only for dry-run"):
                firewall_sync_plan(**kwargs, execute=True, client=clients[0])
            fetch.assert_not_called()
        self.assertEqual(clients[0].update_attempts, 0)
        with patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage",
                   return_value=registry_payload()) as fetch:
            default = firewall_sync_plan(**{k: v for k, v in kwargs.items()
                                           if k not in {"exact_version_id", "version_proof_key"}}, client=clients[0])
        self.assertNotIn("exact_version_verified", default["registry"])
        self.assertNotIn("currentness", default["registry"])
        self.assertNotIn("exact_version_id", fetch.call_args.kwargs)
        self.assertNotIn("version_proof", routine_outcome(default, execute=False))

    def test_distinct_pins_with_identical_payloads_have_distinct_proofs(self) -> None:
        base = dict(firewall_id=12345,
                    registry_endpoint_url="https://us-east-1.linodeobjects.com",
                    registry_bucket="example-bucket", registry_object_key="registry.json",
                    ports="443", version_proof_key=b"s" * 32)
        with patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage",
                   return_value=registry_payload()):
            first = firewall_sync_plan(**base, exact_version_id="synthetic-a",
                                       client=FakeFirewallClient(firewall_rules()))
            second = firewall_sync_plan(**base, exact_version_id="synthetic-b",
                                        client=FakeFirewallClient(firewall_rules()))
        self.assertEqual(first["registry"]["generated_at"], second["registry"]["generated_at"])
        self.assertNotEqual(first["registry"]["version_proof"], second["registry"]["version_proof"])

    def test_pinned_stale_registry_fails_without_firewall_writes(self) -> None:
        client = FakeFirewallClient(firewall_rules())
        stale = registry_payload()
        stale["registry"]["generated_at"] = "1999-12-31T23:00:00Z"
        stale["registry"]["valid_until"] = "2000-01-01T00:00:00Z"
        with patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage",
                   return_value=stale) as fetch:
            with self.assertRaisesRegex(FirewallSyncError, "valid_until is stale"):
                firewall_sync_plan(
                    firewall_id=12345,
                    registry_endpoint_url="https://us-east-1.linodeobjects.com",
                    registry_bucket="example-bucket",
                    registry_object_key="registry.json",
                    exact_version_id="synthetic-version",
                    version_proof_key=b"s" * 32,
                    ports="443",
                    client=client,
                )
        self.assertEqual(fetch.call_args.kwargs["exact_version_id"], "synthetic-version")
        self.assertEqual(client.update_attempts, 0)

    def test_cli_refuses_pinned_execute_before_provider_access(self) -> None:
        output = StringIO()
        error = StringIO()
        with (
            patch("linode_image_lab.firewall_sync.LinodeClient.from_env") as client,
            patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage") as fetch,
            redirect_stdout(output),
            patch("sys.stderr", error),
        ):
            with self.assertRaises(SystemExit):
                main([
                    "firewall-sync", "--firewall-id", "12345",
                    "--registry-endpoint-url", "https://us-east-1.linodeobjects.com",
                    "--registry-bucket", "example-bucket",
                    "--registry-object-key", "registry.json",
                    "--ports", "443",
                    "--registry-version-file", "/synthetic/version.json", "--execute",
                ])
        client.assert_not_called()
        fetch.assert_not_called()
        self.assertEqual(output.getvalue(), "")
        self.assertIn("only for dry-run", error.getvalue())

    def test_expected_firewall_identity_and_policies_guard_ingress_target(self) -> None:
        client = FakeFirewallClient(firewall_rules())
        kwargs = dict(
            firewall_id=12345,
            registry_endpoint_url="https://us-east-1.linodeobjects.com",
            registry_bucket="example-bucket",
            registry_object_key="registry.json",
            ports="443",
            expected_firewall_label="lke-lab-trusted-ingress",
            client=client,
            environ={},
        )
        with patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage", return_value=registry_payload()):
            manifest = firewall_sync_plan(**kwargs)
            self.assertEqual(manifest["planned_action"], "add_managed_rule")
            for field, wrong in (("id", 999), ("label", "worker-firewall"), ("status", "disabled")):
                with self.subTest(field=field):
                    client.firewall = {"id": 12345, "label": "lke-lab-trusted-ingress", "status": "enabled"}
                    client.firewall[field] = wrong
                    with self.assertRaisesRegex(FirewallSyncError, "firewall identity"):
                        firewall_sync_plan(**kwargs)
            client.firewall = {"id": 12345, "label": "lke-lab-trusted-ingress", "status": "enabled"}
            client.rules = {**firewall_rules(), "inbound_policy": "ACCEPT"}
            with self.assertRaisesRegex(FirewallSyncError, "target firewall policies"):
                firewall_sync_plan(**kwargs)
            with self.assertRaisesRegex(FirewallSyncError, "--expected-firewall-label"):
                firewall_sync_plan(**{**kwargs, "expected_firewall_label": " "})
        self.assertEqual(client.updates, [])

    def test_expected_firewall_identity_rechecked_before_update(self) -> None:
        client = FakeFirewallClient(firewall_rules())
        calls = 0

        def changed_firewall(_firewall_id: int) -> dict[str, object]:
            nonlocal calls
            calls += 1
            return {"id": 12345, "label": "lke-lab-trusted-ingress" if calls == 1 else "worker-firewall", "status": "enabled"}

        client.get_firewall = changed_firewall  # type: ignore[method-assign]
        with patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage", return_value=registry_payload()):
            with self.assertRaisesRegex(FirewallSyncError, "firewall identity") as raised:
                firewall_sync_plan(
                    firewall_id=12345,
                    registry_endpoint_url="https://us-east-1.linodeobjects.com",
                    registry_bucket="example-bucket",
                    registry_object_key="registry.json",
                    ports="443",
                    expected_firewall_label="lke-lab-trusted-ingress",
                    execute=True,
                    client=client,
                    environ={},
                )
        self.assertIsNotNone(raised.exception.manifest)
        self.assertFalse(raised.exception.manifest["safety"]["mutates"])
        self.assertEqual(client.updates, [])

    def test_protocol_and_ports_validation_fails_closed_before_provider_calls(self) -> None:
        client = FakeFirewallClient(firewall_rules())

        cases = [
            (
                {"protocol": "TCP", "ports": None},
                "--ports is required for TCP firewall rules",
            ),
            (
                {"protocol": "udp", "ports": "   "},
                "--ports must be non-empty when provided",
            ),
            (
                {"protocol": "ICMP", "ports": "22"},
                "--ports is not allowed for ICMP firewall rules",
            ),
            (
                {"protocol": "gre", "ports": None},
                "--protocol must be one of TCP, UDP, ICMP, or IPENCAP",
            ),
        ]

        for overrides, expected_error in cases:
            with self.subTest(overrides=overrides):
                with self.assertRaisesRegex(FirewallSyncError, expected_error):
                    firewall_sync_plan(
                        firewall_id=12345,
                        registry_endpoint_url="https://us-east-1.linodeobjects.com",
                        registry_bucket="example-bucket",
                        registry_object_key="registry.json",
                        client=client,
                        environ={},
                        **overrides,
                    )

        self.assertEqual(client.updates, [])

    def test_managed_label_is_trimmed_and_rejects_blank_or_oversized_values(self) -> None:
        client = FakeFirewallClient(firewall_rules())

        with patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage", return_value=registry_payload()):
            manifest = firewall_sync_plan(
                firewall_id=12345,
                registry_endpoint_url="https://us-east-1.linodeobjects.com",
                registry_bucket="example-bucket",
                registry_object_key="registry.json",
                protocol="tcp",
                ports="22",
                managed_label="  custom-managed-label  ",
                client=client,
                environ={},
            )

        self.assertEqual(manifest["target"]["managed_label"], "custom-managed-label")
        self.assertEqual(manifest["managed_rule"]["label"], "custom-managed-label")

        for managed_label, expected_error in (
            ("  ", "--managed-label must be between 3 and 32 characters"),
            ("x" * 33, "--managed-label must be between 3 and 32 characters"),
        ):
            with self.subTest(managed_label=managed_label):
                with self.assertRaisesRegex(FirewallSyncError, expected_error):
                    firewall_sync_plan(
                        firewall_id=12345,
                        registry_endpoint_url="https://us-east-1.linodeobjects.com",
                        registry_bucket="example-bucket",
                        registry_object_key="registry.json",
                        ports="22",
                        managed_label=managed_label,
                        client=client,
                        environ={},
                    )

        self.assertEqual(client.updates, [])

    def test_dry_run_diff_adds_registry_cidrs_without_mutating(self) -> None:
        client = FakeFirewallClient(firewall_rules())

        with patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage", return_value=registry_payload()):
            manifest = firewall_sync_plan(
                firewall_id=12345,
                registry_endpoint_url="https://us-east-1.linodeobjects.com",
                registry_bucket="example-bucket",
                registry_object_key="registry.json",
                ports="22",
                client=client,
                environ={},
            )

        self.assertTrue(manifest["dry_run"])
        self.assertEqual(manifest["planned_action"], "add_managed_rule")
        self.assertEqual(manifest["diff"]["additions"]["ipv4"], ["198.51.100.0/24"])
        self.assertEqual(manifest["diff"]["additions"]["ipv6"], ["2001:db8:100::/64"])
        self.assertEqual(client.updates, [])

    def test_firewall_sync_accepts_vendored_producer_registry_fixture(self) -> None:
        client = FakeFirewallClient(firewall_rules())
        payload = json.loads(PRODUCER_REGISTRY_FIXTURE.read_text(encoding="utf-8"))

        def validate_with_fixture_clock(registry_payload: dict[str, object], **options):
            return validate_registry(
                registry_payload,
                now=dt.datetime(2026, 5, 17, 0, 30, tzinfo=dt.timezone.utc),
                **options,
            )

        with (
            patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage", return_value=payload),
            patch("linode_image_lab.firewall_sync.validate_registry", side_effect=validate_with_fixture_clock),
        ):
            manifest = firewall_sync_plan(
                firewall_id=12345,
                registry_endpoint_url="https://us-east-1.linodeobjects.com",
                registry_bucket="example-bucket",
                registry_object_key="registry.json",
                ports="22",
                client=client,
                environ={},
            )

        self.assertEqual(manifest["registry"]["cidr_count"], 4)
        self.assertEqual(manifest["diff"]["additions"]["ipv4"], ["198.51.100.0/24", "203.0.113.10/32"])
        self.assertEqual(manifest["diff"]["additions"]["ipv6"], ["2001:db8:100::/64", "2001:db8::10/128"])
        self.assertEqual(client.updates, [])

    def test_execute_requires_explicit_flag(self) -> None:
        client = FakeFirewallClient(firewall_rules())

        with patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage", return_value=registry_payload()):
            manifest = firewall_sync_plan(
                firewall_id=12345,
                registry_endpoint_url="https://us-east-1.linodeobjects.com",
                registry_bucket="example-bucket",
                registry_object_key="registry.json",
                ports="22",
                client=client,
                environ={},
            )

        self.assertEqual(manifest["execution_mode"], "dry-run")
        self.assertEqual(client.updates, [])

    def test_execute_updates_only_managed_rule_and_preserves_unrelated_rules(self) -> None:
        unrelated = {
            "label": "operator-ssh",
            "description": "operator-owned",
            "action": "ACCEPT",
            "protocol": "TCP",
            "ports": "2222",
            "addresses": {"ipv4": ["203.0.113.0/24"], "ipv6": []},
        }
        client = FakeFirewallClient(
            firewall_rules(inbound=[unrelated, managed_rule(ipv4=["198.51.100.1/32"])])
        )

        with patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage", return_value=registry_payload()):
            manifest = firewall_sync_plan(
                firewall_id=12345,
                registry_endpoint_url="https://us-east-1.linodeobjects.com",
                registry_bucket="example-bucket",
                registry_object_key="registry.json",
                ports="22",
                execute=True,
                client=client,
                environ={},
            )

        self.assertFalse(manifest["dry_run"])
        self.assertEqual(manifest["status"], "applied")
        self.assertEqual(len(client.updates), 1)
        updated_inbound = client.updates[0]["inbound"]
        self.assertEqual(updated_inbound[0], unrelated)
        self.assertEqual(updated_inbound[1]["label"], "tnr-allowlist")
        self.assertEqual(updated_inbound[1]["addresses"]["ipv4"], ["198.51.100.0/24"])
        self.assertEqual(client.updates[0]["outbound"], firewall_rules()["outbound"])

    def test_execute_skips_update_when_managed_rule_is_unchanged(self) -> None:
        client = FakeFirewallClient(
            firewall_rules(
                inbound=[
                    managed_rule(
                        ipv4=["198.51.100.0/24"],
                        ipv6=["2001:db8:100::/64"],
                    )
                ]
            )
        )

        with patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage", return_value=registry_payload()):
            manifest = firewall_sync_plan(
                firewall_id=12345,
                registry_endpoint_url="https://us-east-1.linodeobjects.com",
                registry_bucket="example-bucket",
                registry_object_key="registry.json",
                ports="22",
                execute=True,
                client=client,
                environ={},
            )

        self.assertEqual(manifest["status"], "unchanged")
        self.assertFalse(manifest["applied"])
        self.assertEqual(client.updates, [])

    def test_execute_fails_closed_when_firewall_changes_after_planning(self) -> None:
        initial = firewall_rules(inbound=[managed_rule(ipv4=["198.51.100.1/32"])])
        changed = firewall_rules(
            inbound=[
                {
                    "label": "operator-ssh",
                    "description": "operator-owned",
                    "action": "ACCEPT",
                    "protocol": "TCP",
                    "ports": "2222",
                    "addresses": {"ipv4": ["203.0.113.0/24"], "ipv6": []},
                },
                managed_rule(ipv4=["198.51.100.1/32"]),
            ]
        )
        client = FakeFirewallClient(initial)
        reads = [initial, changed]
        client.get_firewall_rules = lambda firewall_id: reads.pop(0)  # type: ignore[method-assign]

        with patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage", return_value=registry_payload()):
            with self.assertRaisesRegex(FirewallSyncError, "firewall rules changed after planning") as raised:
                firewall_sync_plan(
                    firewall_id=12345,
                    registry_endpoint_url="https://us-east-1.linodeobjects.com",
                    registry_bucket="example-bucket",
                    registry_object_key="registry.json",
                    ports="22",
                    execute=True,
                    client=client,
                    environ={},
                )

        self.assertIsNotNone(raised.exception.manifest)
        self.assertEqual(client.updates, [])

    def test_execute_preserves_plan_when_pre_write_rules_are_malformed(self) -> None:
        initial = firewall_rules(inbound=[managed_rule(ipv4=["198.51.100.1/32"])])
        malformed = {
            "outbound": [],
            "inbound_policy": "ACCEPT",
            "outbound_policy": "ACCEPT",
        }
        client = FakeFirewallClient(initial)
        reads = [initial, malformed]
        client.get_firewall_rules = lambda firewall_id: reads.pop(0)  # type: ignore[method-assign]

        with patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage", return_value=registry_payload()):
            with self.assertRaisesRegex(FirewallSyncError, "inbound rules response is invalid") as raised:
                firewall_sync_plan(
                    firewall_id=12345,
                    registry_endpoint_url="https://us-east-1.linodeobjects.com",
                    registry_bucket="example-bucket",
                    registry_object_key="registry.json",
                    ports="22",
                    execute=True,
                    client=client,
                    environ={},
                )

        self.assertIsNotNone(raised.exception.manifest)
        self.assertEqual(raised.exception.manifest["status"], "planned")
        self.assertEqual(client.updates, [])

    def test_cli_pre_write_rule_failure_emits_safe_unapplied_plan(self) -> None:
        initial = firewall_rules(inbound=[managed_rule(ipv4=["198.51.100.1/32"])])
        malformed = {
            "outbound": [],
            "inbound_policy": "ACCEPT",
            "outbound_policy": "ACCEPT",
        }
        client = FakeFirewallClient(initial)
        reads = [initial, malformed]
        client.get_firewall_rules = lambda firewall_id: reads.pop(0)  # type: ignore[method-assign]
        output = StringIO()
        error = StringIO()

        with (
            patch("linode_image_lab.firewall_sync.LinodeClient.from_env", return_value=client),
            patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage", return_value=registry_payload()),
            redirect_stdout(output),
            patch("sys.stderr", error),
        ):
            code = main(
                [
                    "firewall-sync",
                    "--firewall-id",
                    "12345",
                    "--registry-endpoint-url",
                    "https://us-east-1.linodeobjects.com",
                    "--registry-bucket",
                    "example-bucket",
                    "--registry-object-key",
                    "registry.json",
                    "--ports",
                    "22",
                    "--execute",
                ]
            )

        payload = json.loads(output.getvalue())
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "planned")
        self.assertNotIn("applied", payload)
        self.assertEqual(client.updates, [])
        self.assertIn("inbound rules response is invalid", error.getvalue())
        self.assertNotIn("usage:", error.getvalue())

    def test_cli_execute_unknown_update_failure_emits_uncertain_manifest(self) -> None:
        client = FakeFirewallClient(firewall_rules(), update_failure=True)
        output = StringIO()
        error = StringIO()

        with (
            patch("linode_image_lab.firewall_sync.LinodeClient.from_env", return_value=client),
            patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage", return_value=registry_payload()),
            redirect_stdout(output),
            patch("sys.stderr", error),
        ):
            code = main(
                [
                    "firewall-sync",
                    "--firewall-id",
                    "12345",
                    "--registry-endpoint-url",
                    "https://us-east-1.linodeobjects.com",
                    "--registry-bucket",
                    "example-bucket",
                    "--registry-object-key",
                    "registry.json",
                    "--ports",
                    "22",
                    "--execute",
                ]
            )

        payload_text = output.getvalue()
        payload = json.loads(payload_text)
        self.assertEqual(code, 1)
        self.assertEqual(client.update_attempts, 1)
        self.assertEqual(client.updates, [])
        self.assertEqual(payload["status"], "uncertain")
        self.assertIsNone(payload["safety"]["mutates"])
        self.assertNotIn("applied", payload)
        self.assertIn("read back the firewall rules before retrying", error.getvalue())
        self.assertNotIn("provider response included private details", payload_text)
        self.assertNotIn("provider response included private details", error.getvalue())

    def test_ambiguous_managed_label_fails_closed(self) -> None:
        client = FakeFirewallClient(
            firewall_rules(
                inbound=[
                    {
                        "label": "tnr-allowlist",
                        "description": "operator-owned",
                        "action": "ACCEPT",
                        "protocol": "TCP",
                        "ports": "22",
                        "addresses": {"ipv4": ["198.51.100.0/24"], "ipv6": []},
                    }
                ]
            )
        )

        with patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage", return_value=registry_payload()):
            with self.assertRaisesRegex(FirewallSyncError, "managed label"):
                firewall_sync_plan(
                    firewall_id=12345,
                    registry_endpoint_url="https://us-east-1.linodeobjects.com",
                    registry_bucket="example-bucket",
                    registry_object_key="registry.json",
                    ports="22",
                    execute=True,
                    client=client,
                    environ={},
                )

        self.assertEqual(client.updates, [])

    def test_cli_dry_run_uses_config_and_env_only_secrets(self) -> None:
        config_text = """
schema_version = 1

[firewall-sync]
firewall_id = 12345
registry_endpoint_url = "https://us-east-1.linodeobjects.com"
registry_bucket = "example-bucket"
registry_object_key = "registry.json"
ports = "22"
"""
        import tempfile

        with tempfile.NamedTemporaryFile("w", encoding="utf-8") as handle:
            handle.write(config_text)
            handle.flush()
            output = StringIO()
            client = FakeFirewallClient(firewall_rules())
            with (
                patch("linode_image_lab.firewall_sync.LinodeClient.from_env", return_value=client),
                patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage", return_value=registry_payload()),
                redirect_stdout(output),
            ):
                code = main(["--config", handle.name, "firewall-sync"])

        payload = json.loads(output.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(payload["command"], "firewall-sync")
        self.assertTrue(payload["dry_run"])
        self.assertEqual(client.updates, [])


class RoutineOutcomeTests(unittest.TestCase):
    ARGS = [
        "firewall-sync", "--firewall-id", "12345",
        "--registry-endpoint-url", "https://us-east-1.linodeobjects.com",
        "--registry-bucket", "example-bucket",
        "--registry-object-key", "registry.json",
        "--ports", "22", "--output-format", "summary",
    ]

    def run_summary(
        self,
        client: FakeFirewallClient | LinodeClient,
        registry: dict[str, object],
        *,
        execute: bool = False,
    ) -> tuple[int, dict[str, object], str]:
        output = StringIO()
        error = StringIO()
        with (
            patch("linode_image_lab.firewall_sync.LinodeClient.from_env", return_value=client),
            patch("linode_image_lab.firewall_sync.fetch_registry_from_object_storage", return_value=registry),
            redirect_stdout(output),
            patch("sys.stderr", error),
        ):
            code = main([*self.ARGS, *(["--execute"] if execute else [])])
        text = output.getvalue()
        for private_value in ("198.51.100.0/24", "2001:db8:100::/64", "12345", "example-bucket", "registry.json"):
            self.assertNotIn(private_value, text)
        return code, json.loads(text), error.getvalue()

    def test_dry_run_summary_is_machine_readable_and_does_not_update(self) -> None:
        client = FakeFirewallClient(firewall_rules())
        code, outcome, _ = self.run_summary(client, registry_payload())
        self.assertEqual(code, 0)
        self.assertEqual(outcome["status"], "planned")
        self.assertEqual(outcome["planned_action"], "add_managed_rule")
        self.assertEqual(outcome["change_counts"]["additions"], {"ipv4": 1, "ipv6": 1})
        self.assertFalse(outcome["applied"])
        self.assertEqual(client.updates, [])

    def test_execute_no_change_summary_does_not_update(self) -> None:
        client = FakeFirewallClient(firewall_rules(inbound=[managed_rule(
            ipv4=["198.51.100.0/24"], ipv6=["2001:db8:100::/64"]
        )]))
        code, outcome, _ = self.run_summary(client, registry_payload(), execute=True)
        self.assertEqual(code, 0)
        self.assertEqual(outcome["status"], "unchanged")
        self.assertFalse(outcome["applied"])
        self.assertEqual(client.updates, [])

    def test_execute_applied_summary_reports_success_without_manifest(self) -> None:
        client = FakeFirewallClient(firewall_rules())
        code, outcome, _ = self.run_summary(client, registry_payload(), execute=True)
        self.assertEqual(code, 0)
        self.assertEqual(outcome["status"], "applied")
        self.assertTrue(outcome["applied"])
        self.assertEqual(len(client.updates), 1)

    def test_execute_summary_reports_update_outcomes_without_retry(self) -> None:
        read_body = json.dumps(firewall_rules()).encode()
        invalid_policy = json.dumps({**firewall_rules(), "outbound_policy": []}).encode()
        private_detail = "synthetic-private-update-detail"
        error_body = json.dumps({"errors": [{"reason": private_detail}]}).encode()
        for name, status, body, expected in (
            ("acknowledged", 200, None, None),
            ("validation rejection", 400, error_body, "rejected"),
            ("authentication rejection", 401, error_body, "rejected"),
            ("permission rejection", 403, error_body, "rejected"),
            ("missing target", 404, error_body, "rejected"),
            ("request timeout response", 408, error_body, "uncertain"),
            ("rate limited response", 429, error_body, "uncertain"),
            ("unexpected client error", 418, error_body, "uncertain"),
            ("server error", 503, error_body, "uncertain"),
            ("lost acknowledgement", None, None, "uncertain"),
            ("unexpected success status", 202, read_body, "uncertain"),
            ("malformed acknowledgement", 200, private_detail.encode(), "uncertain"),
            ("wrong response shape", 200, error_body, "uncertain"),
            ("empty acknowledgement", 200, b"", "uncertain"),
            ("invalid policy type", 200, invalid_policy, "uncertain"),
        ):
            with self.subTest(name=name):
                def open_request(request, *, timeout):
                    if request.get_method() == "GET":
                        return nullcontext(Mock(**{"read.return_value": read_body}))
                    if status is None:
                        return nullcontext(Mock(**{"getcode.return_value": 200,
                                                   "read.side_effect": TimeoutError(private_detail)}))
                    if status >= 400:
                        raise HTTPError(request.full_url, status, private_detail, {}, BytesIO(body))
                    response_body = request.data if body is None else body
                    return nullcontext(Mock(**{"getcode.return_value": status, "read.return_value": response_body}))

                client = LinodeClient(token=None, api_base_url="https://api.example/v4")
                with patch("linode_image_lab.linode_api.urlopen", side_effect=open_request) as transport:
                    code, outcome, error = self.run_summary(client, registry_payload(), execute=True)

                self.assertEqual([call.args[0].get_method() for call in transport.call_args_list], ["GET", "GET", "PUT"])
                self.assertEqual(outcome["outcome_version"], 1)
                if expected is None:
                    self.assertEqual(code, 0)
                    self.assertEqual(outcome["status"], "applied")
                    self.assertTrue(outcome["applied"])
                    self.assertNotIn("update_outcome", outcome)
                else:
                    self.assertEqual(code, 1)
                    self.assertEqual(outcome["status"], "failed")
                    self.assertEqual(outcome["update_outcome"], expected)
                    self.assertNotIn("applied", outcome)
                    self.assertNotIn(private_detail, json.dumps(outcome))
                    self.assertNotIn(private_detail, error)
                    if expected == "uncertain":
                        self.assertIn("read back the firewall rules before retrying", error)
                    else:
                        self.assertIn("rejected by the Linode API", error)

    def test_stale_registry_summary_fails_without_update(self) -> None:
        client = FakeFirewallClient(firewall_rules())
        registry = registry_payload()
        registry["registry"]["valid_until"] = "2000-01-01T00:00:00Z"
        code, outcome, error = self.run_summary(client, registry)
        self.assertEqual(code, 1)
        self.assertEqual(outcome["status"], "failed")
        self.assertNotIn("update_outcome", outcome)
        self.assertNotIn("change_counts", outcome)
        self.assertEqual(error, "firewall-sync failed\n")
        self.assertEqual(client.updates, [])

    def test_discovery_expiry_blocks_preview_and_execute(self) -> None:
        payload = json.loads(PRODUCER_REGISTRY_FIXTURE.read_text(encoding="utf-8"))
        expires_at = dt.datetime(2026, 5, 17, 0, 45, tzinfo=dt.timezone.utc)
        for entry in payload["entries"]:
            if entry["kind"] == "discovered":
                entry["expires_at"] = expires_at.isoformat()
        fresh_at = expires_at - dt.timedelta(seconds=1)
        for execute, times in ((False, [expires_at]), (True, [fresh_at, expires_at])):
            readings = iter(times)
            client = FakeFirewallClient(firewall_rules())

            def validate_with_fixture_clock(registry_payload: dict[str, object], **options):
                return validate_registry(registry_payload, now=next(readings), **options)

            with self.subTest(execute=execute), patch(
                "linode_image_lab.firewall_sync.validate_registry", side_effect=validate_with_fixture_clock
            ):
                code, outcome, _ = self.run_summary(client, payload, execute=execute)
            self.assertNotEqual(code, 0)
            self.assertEqual(outcome["status"], "failed")
            self.assertEqual(client.update_attempts, 0)

    def test_execute_rejects_invalid_registry_window_without_update(self) -> None:
        client = FakeFirewallClient(firewall_rules())
        registry = registry_payload()
        registry["registry"]["generated_at"] = "2030-01-02T00:00:00Z"

        code, outcome, error = self.run_summary(client, registry, execute=True)

        self.assertEqual(code, 1)
        self.assertEqual(outcome["status"], "failed")
        self.assertNotIn("planned_action", outcome)
        self.assertNotIn("change_counts", outcome)
        self.assertNotIn("applied", outcome)
        self.assertEqual(error, "firewall-sync failed\n")
        self.assertEqual(client.update_attempts, 0)
        self.assertEqual(client.updates, [])

    def test_unsupported_registry_summary_fails_without_update(self) -> None:
        client = FakeFirewallClient(firewall_rules())
        registry = registry_payload()
        registry["schema_version"] = 2
        code, outcome, _ = self.run_summary(client, registry)
        self.assertEqual(code, 1)
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(client.updates, [])

    def test_missing_required_config_summary_is_machine_readable(self) -> None:
        output = StringIO()
        error = StringIO()
        with redirect_stdout(output), patch("sys.stderr", error):
            code = main(["firewall-sync", "--output-format", "summary"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output.getvalue())["status"], "failed")
        self.assertEqual(error.getvalue(), "firewall-sync failed\n")

    def test_pre_write_conflict_summary_fails_without_update(self) -> None:
        initial = firewall_rules()
        client = FakeFirewallClient(initial)
        reads = [initial, firewall_rules(inbound=[{"label": "operator-rule"}])]
        client.get_firewall_rules = lambda firewall_id: reads.pop(0)  # type: ignore[method-assign]
        code, outcome, error = self.run_summary(client, registry_payload(), execute=True)
        self.assertEqual(code, 1)
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(outcome["planned_action"], "add_managed_rule")
        self.assertNotIn("applied", outcome)
        self.assertIn("changed after planning", error)
        self.assertEqual(client.updates, [])


if __name__ == "__main__":
    unittest.main()
