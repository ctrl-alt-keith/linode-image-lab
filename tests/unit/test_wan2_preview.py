from copy import deepcopy
from datetime import datetime, timedelta, timezone
from ipaddress import IPv4Address
import json
import unittest
from unittest.mock import PropertyMock, patch

from linode_image_lab.service_acl_sync import ACL_ANNOTATION
from linode_image_lab.wan2_preview import PreviewError, plan_wan2, timestamp


START = datetime(2026, 1, 1, tzinfo=timezone.utc)
EXPIRY = START + timedelta(minutes=5)
OWNED = "192.0.2.2/32"
RECOVERY = "198.51.100.1/32"
TEMPORARY = "203.0.113.1/32"
V6 = "2001:db8::1/128"


def registry(start, cidr=OWNED):
    return {"schema_version": 1, "registry": {"name": "example", "generated_at": timestamp(start),
            "valid_until": timestamp(start + timedelta(minutes=5)), "publisher_version": "example"},
            "entries": [{"id": "unifi-wan2", "kind": "discovered", "source_type": "unifi_wan_assignment",
                         "source_ref": "wan2", "status": "active", "address_family": "ipv4", "cidr": cidr,
                         "observed_at": timestamp(start), "expires_at": timestamp(start + timedelta(minutes=5))}]}


def firewall(ipv4, ipv6):
    return {"id": 1, "version": 5, "inbound_policy": "DROP", "outbound_policy": "ACCEPT", "outbound": [],
            "inbound": [{"label": "owner", "description": "approved", "action": "ACCEPT", "protocol": "TCP",
                         "ports": "22", "addresses": {"ipv4": ipv4, "ipv6": ipv6}}]}


def checkpoint(target, baseline, owned=True):
    return {"target": target, "baseline": deepcopy(baseline), "registry_name": "example",
            "owned": {"cidr": OWNED, "observed_at": timestamp(START), "expires_at": timestamp(EXPIRY)}
            if owned else None, "last_observed_at": timestamp(START) if owned else None}


class WAN2PreviewTests(unittest.TestCase):
    def setUp(self):
        self.public = patch.object(IPv4Address, "is_global", new_callable=PropertyMock, return_value=True)
        self.public.start()
        self.addCleanup(self.public.stop)
        self.firewall = {"kind": "firewall", "firewall_id": 1, "rule_label": "owner", "rule_description": "approved"}

    def test_firewall_expiry_without_registry_removes_only_owned_route(self):
        current = firewall([RECOVERY, OWNED, TEMPORARY], [V6])
        baseline = checkpoint(self.firewall, current)
        self.assertEqual(plan_wan2(baseline, current, None, now=START)["desired_preview"], current)
        for latest in (None, registry(START), {**registry(EXPIRY), "entries": []}):
            plan = plan_wan2(baseline, current, latest, now=EXPIRY)
            self.assertEqual(plan["desired_preview"], firewall([RECOVERY, TEMPORARY], [V6]))
            self.assertIsNone(plan["next_ownership_after_verified_enforcement"]["owned"])
            self.assertEqual(plan["next_ownership_after_verified_enforcement"]["last_observed_at"], timestamp(START))

    def test_firewall_last_owned_route_removes_rule_under_default_drop(self):
        current = firewall([OWNED], [])
        del current["inbound"][0]["addresses"]["ipv6"]
        plan = plan_wan2(checkpoint(self.firewall, current), current, None, now=EXPIRY)
        self.assertEqual(plan["desired_preview"], {**current, "inbound": []})

    def test_unowned_empty_firewall_rule_is_unchanged(self):
        current = firewall([], [])
        baseline = checkpoint(self.firewall, current, owned=False)
        self.assertEqual(plan_wan2(baseline, current, None, now=START)["desired_preview"], current)

    def test_fresh_slot_installs_with_registry_deadline_and_replay_cannot_reopen(self):
        current = firewall([RECOVERY, TEMPORARY], [V6])
        baseline = checkpoint(self.firewall, current, owned=False)
        latest = registry(START)
        latest["registry"]["valid_until"] = timestamp(START + timedelta(minutes=3))
        plan = plan_wan2(baseline, current, latest, now=START)
        self.assertEqual(plan["desired_preview"], firewall([RECOVERY, TEMPORARY, OWNED], [V6]))
        state = plan["next_ownership_after_verified_enforcement"]
        self.assertEqual(state["owned"]["expires_at"], latest["registry"]["valid_until"])
        consumed = {**baseline, "last_observed_at": timestamp(START)}
        self.assertEqual(plan_wan2(consumed, current, latest, now=START)["desired_preview"], current)

    def test_wan2_observation_age_and_access_deadline_are_separate(self):
        current = firewall([RECOVERY, TEMPORARY], [V6])
        baseline = checkpoint(self.firewall, current, owned=False)
        fresh = registry(START)
        deadline = timestamp(START + timedelta(minutes=20))
        fresh["registry"]["valid_until"] = deadline
        fresh["entries"][0]["expires_at"] = deadline

        planned = plan_wan2(baseline, current, fresh, now=START + timedelta(minutes=5))
        installed = planned["desired_preview"]
        owned = {**baseline, "baseline": installed, **planned["next_ownership_after_verified_enforcement"]}
        self.assertEqual(owned["owned"]["expires_at"], deadline)
        self.assertEqual(plan_wan2(owned, installed, None,
                                   now=START + timedelta(minutes=19))["desired_preview"], installed)
        self.assertEqual(plan_wan2(owned, installed, fresh,
                                   now=START + timedelta(minutes=20))["desired_preview"], current)

        # A fresh publication timestamp cannot turn an old observation into a new one.
        fresh["registry"]["generated_at"] = timestamp(START + timedelta(minutes=6))
        self.assertEqual(plan_wan2(baseline, current, fresh,
                                   now=START + timedelta(minutes=6))["desired_preview"], current)
        late = timestamp(START + timedelta(minutes=20, seconds=1))
        fresh["registry"].update(generated_at=timestamp(START), valid_until=late)
        fresh["entries"][0]["expires_at"] = late
        self.assertEqual(plan_wan2(baseline, current, fresh, now=START)["desired_preview"], current)

    def test_lke_withdrawal_requires_exact_independent_recovery_route(self):
        target = {"kind": "lke", "cluster_id": 1, "recovery_ipv4": RECOVERY}
        current = {"cluster_id": 1, "acl": {"enabled": True, "revision-id": "fixture",
                   "addresses": {"ipv4": [RECOVERY, OWNED], "ipv6": [V6]}}}
        plan = plan_wan2(checkpoint(target, current), current, None, now=EXPIRY)
        self.assertEqual(plan["desired_preview"]["acl"]["addresses"], {"ipv4": [RECOVERY], "ipv6": [V6]})
        with self.assertRaisesRegex(PreviewError, "recovery route"):
            plan_wan2(checkpoint({**target, "recovery_ipv4": TEMPORARY}, current), current, None, now=EXPIRY)

    def test_ingress_withdrawal_preserves_nonempty_annotation_and_refuses_empty(self):
        target = {"kind": "service", "namespace": "example", "name": "example", "uid": "fixture"}
        for routes in ([OWNED, RECOVERY], [OWNED]):
            current = {"metadata": {"namespace": "example", "name": "example", "uid": "fixture", "resourceVersion": "6",
                                   "annotations": {ACL_ANNOTATION: json.dumps({"allowList": {"ipv4": routes, "ipv6": []}})}},
                       "spec": {"type": "LoadBalancer", "ports": [{"port": 443}]}}
            if len(routes) == 1:
                with self.assertRaisesRegex(PreviewError, "deny-all"):
                    plan_wan2(checkpoint(target, current), current, None, now=EXPIRY)
                continue
            plan = plan_wan2(checkpoint(target, current), current, None, now=EXPIRY)
            observed = json.loads(plan["desired_preview"]["metadata"]["annotations"][ACL_ANNOTATION])
            self.assertEqual(observed, {"allowList": {"ipv4": [RECOVERY], "ipv6": []}})

    def test_baseline_drift_blocks_and_shared_ipv4_cannot_enter(self):
        current = firewall([RECOVERY], [])
        baseline = checkpoint(self.firewall, current, owned=False)
        with self.assertRaises(PreviewError):
            plan_wan2(baseline, {**current, "version": 6}, None, now=START)
        self.public.stop()
        self.assertEqual(plan_wan2(baseline, current, registry(START, "100.64.0.1/32"), now=START)["desired_preview"],
                         current)
