"""Local WAN2 ownership and expiry previews for exact consumer targets."""

from __future__ import annotations

import argparse
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from ipaddress import IPv4Network
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .acl_sync import normalize_acl
from .firewall_sync import MAX_FIREWALL_RULE_ADDRESSES, normalize_firewall_rules
from .service_acl_sync import ACL_ANNOTATION, _acl_sources, _service_state
from .trusted_registry import TrustedRegistryError, validate_registry

MAX_DOCUMENT_BYTES = 1024 * 1024


class PreviewError(ValueError):
    """The inputs cannot prove an exact, safe WAN2 preview."""


def utc(value: Any) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise PreviewError("expected UTC timestamp")
    return datetime.fromisoformat(value)


@dataclass(frozen=True, repr=False)
class Slot:
    cidr: str
    observed: datetime
    expires: datetime

    @classmethod
    def from_values(cls, cidr: str, observed: str, expires: str) -> Slot:
        network = IPv4Network(cidr)
        address = network.network_address
        if (str(network) != cidr or network.prefixlen != 32 or not address.is_global
            or address.is_multicast or address.is_reserved):
            raise PreviewError("owned slot requires one public IPv4 host")
        start, end = utc(observed), utc(expires)
        if not start < end <= start + timedelta(minutes=20):
            raise PreviewError("invalid owned slot deadline")
        return cls(cidr, start, end)

    def record(self) -> dict[str, str]:
        return {"cidr": self.cidr, "observed_at": timestamp(self.observed), "expires_at": timestamp(self.expires)}


def timestamp(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise PreviewError("duplicate fields")
    return result


def read_document(path: Path) -> dict[str, Any]:
    with path.open("rb") as stream:
        data = stream.read(MAX_DOCUMENT_BYTES + 1)
    if len(data) > MAX_DOCUMENT_BYTES:
        raise PreviewError("preview input exceeds its size limit")
    result = json.loads(data, object_pairs_hook=unique_fields)
    if not isinstance(result, dict):
        raise PreviewError("preview input must be an object")
    return result


def candidate(registry: dict[str, Any] | None, name: str, now: datetime) -> Slot | None:
    if registry is None:
        return None
    try:
        verified = validate_registry(registry, now=now, require_fresh_discovery=True)
        if verified.name != name or len(registry["entries"]) != 1:
            return None
        (entry,) = registry["entries"]
        if (entry.get("id"), entry.get("kind"), entry.get("source_type"), entry.get("source_ref")) != (
            "unifi-wan2", "discovered", "unifi_wan_assignment", "wan2",
        ):
            return None
        slot = Slot.from_values(entry["cidr"], entry["observed_at"], entry["expires_at"])
        deadline = utc(verified.valid_until)
        if not slot.observed <= utc(verified.generated_at) <= now < deadline <= slot.expires:
            return None
        if now - slot.observed > timedelta(minutes=5):
            return None
        return Slot(slot.cidr, slot.observed, deadline)
    except (TrustedRegistryError, AttributeError, TypeError, ValueError, KeyError):
        return None


def _sources(addresses: dict[str, Any]) -> tuple[list[str], list[str]]:
    ipv4, ipv6 = addresses["ipv4"], addresses["ipv6"]
    # Apply the same canonical and no-universal-route checks as the CCM consumer.
    if ipv4 or ipv6:
        _acl_sources(json.dumps({"allowList": addresses}))
    if not isinstance(ipv4, list) or not isinstance(ipv6, list):
        raise PreviewError("invalid current route lists")
    if len(set(ipv4)) != len(ipv4) or len(set(ipv6)) != len(ipv6):
        raise PreviewError("ambiguous current route ownership")
    return ipv4, ipv6


def _project(current: dict[str, Any], target: dict[str, Any], old: Slot | None,
             next_slot: Slot | None) -> tuple[dict[str, Any], Slot | None]:
    kind = target["kind"]
    desired = deepcopy(current)
    if kind == "firewall":
        rules = normalize_firewall_rules(current)
        if (rules["inbound_policy"] != "DROP" or type(target["firewall_id"]) is not int
            or target["firewall_id"] <= 0 or target["firewall_id"] != current.get("id")
            or not all(isinstance(target[k], str) and target[k].strip() for k in ("rule_label", "rule_description"))):
            raise PreviewError("firewall identity or default policy mismatch")
        matches = [i for i, rule in enumerate(rules["inbound"]) if rule.get("label") == target["rule_label"]]
        if len(matches) > 1 or (not matches and old is not None):
            raise PreviewError("exact existing TCP 22 rule required")
        index = matches[0] if matches else None
        rule = desired["inbound"][index] if index is not None else {
            "label": target["rule_label"], "description": target["rule_description"],
            "action": "ACCEPT", "protocol": "TCP", "ports": "22", "addresses": {"ipv4": [], "ipv6": []},
        }
        if (rule.get("description"), rule.get("action"), rule.get("protocol"), str(rule.get("ports"))) != (
            target["rule_description"], "ACCEPT", "TCP", "22",
        ):
            raise PreviewError("managed TCP 22 rule differs from the pin")
        addresses = {family: rule["addresses"].get(family, []) for family in ("ipv4", "ipv6")}
    elif kind == "service":
        _, raw = _service_state(current, target["namespace"], target["name"], target["uid"])
        addresses = json.loads(raw, object_pairs_hook=unique_fields)["allowList"]
    elif kind == "lke":
        acl = normalize_acl(current)
        if (type(target["cluster_id"]) is not int or target["cluster_id"] <= 0
            or current.get("cluster_id") != target["cluster_id"] or not acl["enabled"] or not acl["revision-id"]):
            raise PreviewError("LKE target identity or recovery policy mismatch")
        addresses = current["acl"]["addresses"]
    else:
        raise PreviewError("unsupported WAN2 target")

    ipv4, ipv6 = _sources(addresses)
    if old is not None and old.cidr not in ipv4:
        raise PreviewError("the checkpoint's owned route is missing")
    retained = [route for route in ipv4 if old is None or route != old.cidr]
    if next_slot is not None and any(
        IPv4Network(next_slot.cidr).subnet_of(IPv4Network(route)) for route in retained
    ):
        # The existing policy owns this access. Do not acquire or later retire it.
        next_slot = None
    selected = retained + ([next_slot.cidr] if next_slot is not None else [])
    if old is not None and next_slot is not None and old.cidr == next_slot.cidr:
        selected = ipv4
    updated = {"ipv4": selected, "ipv6": ipv6}
    if kind == "firewall":
        if len(selected) + len(ipv6) > MAX_FIREWALL_RULE_ADDRESSES:
            raise PreviewError("managed rule address limit exceeded")
        if old is not None and not selected and not ipv6 and index is not None:
            # An empty ACCEPT rule has no qualified provider semantics.
            desired["inbound"].pop(index)
        elif selected != ipv4:
            rule["addresses"] = updated
            if index is None:
                desired["inbound"].append(rule)
    elif kind == "service":
        if not selected and not ipv6:
            raise PreviewError("ingress deny-all is not qualified")
        if selected != ipv4:
            desired["metadata"]["annotations"][ACL_ANNOTATION] = json.dumps({"allowList": updated}, separators=(",", ":"))
    else:
        if target["recovery_ipv4"] not in retained or IPv4Network(target["recovery_ipv4"]).prefixlen != 32:
            raise PreviewError("LKE requires an independently retained IPv4 recovery route")
        desired["acl"]["addresses"] = updated
    return desired, next_slot


def plan_wan2(checkpoint: dict[str, Any], current: dict[str, Any], registry: dict[str, Any] | None,
              *, now: datetime) -> dict[str, Any]:
    """Plan from an independently verified target snapshot and durable ownership checkpoint."""
    if (set(checkpoint) != {"target", "baseline", "owned", "last_observed_at", "registry_name"}
        or now.utcoffset() != timedelta(0) or checkpoint["baseline"] != current):
        raise PreviewError("current full target differs from checkpoint")
    watermark = utc(checkpoint["last_observed_at"]) if checkpoint["last_observed_at"] else None
    record = checkpoint["owned"]
    old = Slot.from_values(record["cidr"], record["observed_at"], record["expires_at"]) if record is not None else None
    if (watermark is not None and watermark > now) or (old is not None and old.observed != watermark):
        raise PreviewError("invalid ownership watermark")

    fresh = candidate(registry, checkpoint["registry_name"], now)
    next_slot = old if old is not None and now < old.expires else None
    if fresh is not None and (watermark is None or fresh.observed > watermark):
        next_slot, watermark = fresh, fresh.observed
    desired, next_slot = _project(current, checkpoint["target"], old, next_slot)
    return {"desired_preview": desired, "next_ownership_after_verified_enforcement": {
        "owned": next_slot.record() if next_slot is not None else None,
        "last_observed_at": timestamp(watermark) if watermark is not None else None,
    }}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--current", type=Path, required=True)
    parser.add_argument("--registry", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        checkpoint = read_document(args.checkpoint)
        current = read_document(args.current)
        registry = None
        if args.registry is not None:
            try:
                registry = read_document(args.registry)
            except (OSError, ValueError, RecursionError):
                pass
        plan = plan_wan2(checkpoint, current, registry, now=datetime.now(timezone.utc))
        with TemporaryDirectory(dir=args.output.parent) as directory:
            staged = Path(directory, "plan.json")
            with open(staged, "x", opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
                json.dump(plan, stream)
            os.link(staged, args.output)
    except (ValueError, TypeError, KeyError, AttributeError, OSError, RecursionError):
        print(json.dumps({"status": "preview_blocked"}))
        return 1
    print(json.dumps({"status": "local_preview"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
