from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, PropertyMock, patch

from linode_image_lab.wan2_reconcile import WriteNotSubmitted, reconcile_wan2
from test_wan2_preview import EXPIRY, OWNED, RECOVERY, START, TEMPORARY, V6, checkpoint, firewall, registry


class WAN2ReconcileTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name, "journal.json")
        self.policy = firewall([RECOVERY, TEMPORARY], [V6])
        target = {"kind": "firewall", "firewall_id": 1, "rule_label": "owner", "rule_description": "approved"}
        self.path.write_text(json.dumps({"checkpoint": checkpoint(target, self.policy, owned=False), "pending": None}))
        public = patch("ipaddress.IPv4Address.is_global", new_callable=PropertyMock, return_value=True)
        public.start()
        self.addCleanup(public.stop)
        self.now = START
        self.input = registry(START)
        self.send = Mock(side_effect=self.apply)

    def apply(self, before, after, deadline):
        self.assertEqual(self.policy, before)
        self.assertIsNotNone(json.loads(self.path.read_text())["pending"])
        if deadline is not None:
            self.assertLess(self.now, deadline)
        self.policy = {**after, "version": before["version"] + 1}

    def tick(self):
        def matches_enforced(actual, desired):
            return actual == {**desired, "version": desired["version"] + 1}

        return reconcile_wan2(self.path, read_policy=lambda: self.policy, read_registry=lambda: self.input,
                              apply_policy=self.send, matches_enforced=matches_enforced, now=lambda: self.now)

    def assert_routes(self, routes):
        self.assertEqual(self.policy, {**firewall(routes, [V6]), "version": self.policy["version"]})

    def test_restarted_tick_with_missing_empty_or_stale_input_retires_only_owned_route(self):
        for fallback in (None, {**registry(EXPIRY), "entries": []}, registry(START)):
            with self.subTest(fallback=fallback is None):
                self.now += timedelta(minutes=5)
                self.input = registry(self.now)
                self.assertEqual(self.tick(), "settled")
                self.assert_routes([RECOVERY, TEMPORARY, OWNED])
                self.now += timedelta(minutes=5)
                self.input = fallback
                self.assertEqual(self.tick(), "settled")
                self.assert_routes([RECOVERY, TEMPORARY])
                self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_lost_reply_recovers_ownership_from_exact_readback_then_expires(self):
        def lose_reply(before, after, deadline):
            self.apply(before, after, deadline)
            raise TimeoutError()

        self.send.side_effect = lose_reply
        with self.assertRaises(TimeoutError):
            self.tick()
        self.assertEqual(self.tick(), "settled")
        self.assertEqual(self.send.call_count, 1)
        self.send.side_effect = self.apply
        self.now, self.input = EXPIRY, None
        self.assertEqual(self.tick(), "settled")
        self.assert_routes([RECOVERY, TEMPORARY])

    def test_definitely_unsent_withdrawal_can_be_replanned(self):
        self.assertEqual(self.tick(), "settled")
        self.now, self.input = EXPIRY, None
        self.send.side_effect = WriteNotSubmitted
        self.assertEqual(self.tick(), "not_submitted")
        self.send.side_effect = self.apply
        self.assertEqual(self.tick(), "settled")
        self.assert_routes([RECOVERY, TEMPORARY])

    def test_write_accepted_after_deadline_signals_cleanup(self):
        def accept_late(before, after, deadline):
            self.apply(before, after, deadline)
            self.now = deadline

        self.send.side_effect = accept_late
        self.assertEqual(self.tick(), "settled_expired")
        self.send.side_effect = self.apply
        self.input = None
        self.assertEqual(self.tick(), "settled")
        self.assert_routes([RECOVERY, TEMPORARY])

    def test_unresolved_write_never_resubmits_or_adopts_drift(self):
        self.send.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.tick()
        self.now, self.input = EXPIRY, None
        self.assertEqual(self.tick(), "pending_readback")
        self.policy = firewall([RECOVERY, "192.0.2.3/32"], [V6])
        self.assertEqual(self.tick(), "pending_readback")
        self.send.assert_called_once()

