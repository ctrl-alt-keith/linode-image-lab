from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, PropertyMock, patch

from linode_image_lab.trusted_registry import RegistryFetchError
from linode_image_lab.wan2_firewall import reconcile_ssh_firewall, ssh_firewall_baseline
from linode_image_lab.wan2_preview import PreviewError
from test_wan2_preview import EXPIRY, OWNED, RECOVERY, V6, checkpoint, firewall


class WAN2FirewallTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name, "journal.json")
        baseline = firewall([OWNED, RECOVERY], [V6])
        self.rules = {key: value for key, value in baseline.items() if key != "id"}
        self.rules["inbound"][0]["addresses"]["ipv4"].reverse()
        target = {"kind": "firewall", "firewall_id": 1, "rule_label": "owner", "rule_description": "approved"}
        canonical = ssh_firewall_baseline(1, self.rules)
        self.path.write_text(json.dumps({"checkpoint": checkpoint(target, canonical), "pending": None}))
        self.client = Mock()
        self.client.get_firewall.return_value = {"id": 1, "label": "legacy-test", "status": "enabled"}
        self.client.get_firewall_rules.side_effect = lambda _id: deepcopy(self.rules)
        self.client.update_firewall_rules.side_effect = self.apply
        public = patch("ipaddress.IPv4Address.is_global", new_callable=PropertyMock, return_value=True)
        public.start()
        self.addCleanup(public.stop)

    def apply(self, target_id, rules):
        self.assertEqual(target_id, 1)
        self.assertIsNotNone(json.loads(self.path.read_text())["pending"])
        self.rules = deepcopy(rules)

    def tick(self, failure=None):
        registry = Mock(side_effect=failure or RegistryFetchError("synthetic missing object"))
        return reconcile_ssh_firewall(self.path, client=self.client, firewall_id=1,
                                      expected_label="legacy-test", read_registry=registry, now=lambda: EXPIRY)

    def test_registry_fetch_failure_still_withdraws_exact_owned_source(self):
        self.assertEqual(self.tick(), "settled")
        self.assertEqual(self.rules["inbound"][0]["addresses"], {"ipv4": [RECOVERY], "ipv6": [V6]})
        self.assertEqual(self.rules["inbound_policy"], "DROP")
        self.client.update_firewall_rules.assert_called_once()

    def test_malformed_registry_still_withdraws_exact_owned_source(self):
        self.assertEqual(self.tick(ValueError("invalid registry data")), "settled")
        self.assertEqual(self.rules["inbound"][0]["addresses"]["ipv4"], [RECOVERY])

    def test_timed_out_registry_still_withdraws_exact_owned_source(self):
        self.assertEqual(self.tick(TimeoutError()), "settled")
        self.client.update_firewall_rules.assert_called_once()

    def test_drift_between_plan_and_submit_sends_no_write(self):
        changed = {**self.rules, "outbound_policy": "DROP"}
        self.client.get_firewall_rules.side_effect = [deepcopy(self.rules), changed]
        self.assertEqual(self.tick(), "not_submitted")
        self.client.update_firewall_rules.assert_not_called()

    def test_wrong_firewall_identity_sends_no_write(self):
        self.client.get_firewall.return_value["label"] = "unexpected"
        with self.assertRaises(PreviewError):
            self.tick()
        self.client.update_firewall_rules.assert_not_called()
