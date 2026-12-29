from copy import deepcopy
from contextlib import nullcontext
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, PropertyMock, patch

from linode_image_lab.acl_reconcile import RecoverySource
from linode_image_lab.wan2_health import journal_health
from linode_image_lab.wan2_lke import reconcile_lke_wan2
from test_wan2_preview import EXPIRY, OWNED, RECOVERY, TEMPORARY, V6, checkpoint


class WAN2LKETests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name, "journal.json")
        self.acl = {"enabled": True, "revision-id": "previous",
                    "addresses": {"ipv4": [TEMPORARY, OWNED, RECOVERY], "ipv6": [V6]}}
        target = {"kind": "lke", "cluster_id": 1, "recovery_ipv4": RECOVERY}
        baseline = {"cluster_id": 1, "acl": deepcopy(self.acl)}
        self.path.write_text(json.dumps({"checkpoint": checkpoint(target, baseline), "pending": None}))
        self.client = Mock()
        self.client.get_lke_cluster.return_value = {"id": 1, "label": "fixture"}
        self.client.get_lke_control_plane_acl.side_effect = lambda _: {"acl": deepcopy(self.acl)}
        self.client.get_instance_network_identity.return_value = {
            "id": 2, "label": "relay", "region": "test", "status": "running", "ipv4": [RECOVERY.split("/")[0]],
        }
        self.client.update_lke_control_plane_acl.side_effect = self.send
        public = patch("ipaddress.IPv4Address.is_global", new_callable=PropertyMock, return_value=True)
        public.start()
        self.addCleanup(public.stop)

    def send(self, cluster, acl):
        intent = json.loads(self.path.read_text())["pending"]["desired_preview"]
        self.assertEqual(intent, {"cluster_id": cluster, "acl": acl})
        self.assertNotEqual(acl["revision-id"], "previous")
        self.acl = deepcopy(acl)

    def tick(self):
        return reconcile_lke_wan2(self.path, client=self.client, cluster_id=1, cluster_label="fixture",
                                 recovery=RecoverySource(2, "relay", "test", RECOVERY),
                                 read_registry=Mock(side_effect=TimeoutError()), now=lambda: EXPIRY,
                                 writer_session=nullcontext())

    def test_expiry_preserves_recovery_unknown_and_ipv6(self):
        self.assertEqual(self.tick(), "settled")
        self.assertEqual(self.acl["addresses"], {"ipv4": [TEMPORARY, RECOVERY], "ipv6": [V6]})
        self.assertEqual(self.tick(), "settled")
        self.client.update_lke_control_plane_acl.assert_called_once()

    def test_expiry_accepts_reordered_readback_and_stores_literal_baseline(self):
        def reordered(cluster, acl):
            self.send(cluster, acl)
            self.acl["addresses"]["ipv4"].reverse()

        self.client.update_lke_control_plane_acl.side_effect = reordered
        self.assertEqual(self.tick(), "settled")
        self.assertEqual(self.acl["addresses"]["ipv4"], [RECOVERY, TEMPORARY])
        self.assertEqual(self.tick(), "settled")
        self.client.update_lke_control_plane_acl.assert_called_once()

    def test_reply_loss_requires_exact_revision_before_ownership_advances(self):
        def lose_reply(cluster, acl):
            self.send(cluster, acl)
            raise TimeoutError()

        self.client.update_lke_control_plane_acl.side_effect = lose_reply
        with self.assertRaises(TimeoutError):
            self.tick()
        self.assertEqual(journal_health(self.path, EXPIRY), "held_expired")
        actual_revision = self.acl["revision-id"]
        self.acl["revision-id"] = "previous"
        self.assertEqual(self.tick(), "pending_readback")
        self.acl["revision-id"] = actual_revision
        self.assertEqual(self.tick(), "settled")
        self.assertEqual(journal_health(self.path, EXPIRY), "current")
        self.client.update_lke_control_plane_acl.assert_called_once()

    def test_relay_drift_blocks_before_submission(self):
        self.client.get_instance_network_identity.return_value["status"] = "offline"
        self.assertEqual(self.tick(), "not_submitted")
        self.client.update_lke_control_plane_acl.assert_not_called()
        self.assertEqual(journal_health(self.path, EXPIRY), "expired_unwithdrawn")
