"""One journaled WAN2 tick for a directly managed Linode SSH firewall."""

from collections.abc import Callable
from datetime import datetime
from http.client import HTTPException
from pathlib import Path

from .firewall_sync import FirewallRulesClientProtocol, normalize_firewall_rules
from .wan2_preview import PreviewError, read_document
from .wan2_reconcile import Document, WriteNotSubmitted, reconcile_wan2


def _canonical_rules(raw: Document) -> Document:
    rules = normalize_firewall_rules(raw)
    for rule in (*rules["inbound"], *rules["outbound"]):
        addresses = rule.get("addresses")
        if not isinstance(addresses, dict) or set(addresses) - {"ipv4", "ipv6"}:
            raise PreviewError("unexpected firewall address shape")
        rule["addresses"] = {family: sorted(addresses.get(family, [])) for family in ("ipv4", "ipv6")}
    return rules


def ssh_firewall_baseline(firewall_id: int, verified_rules: Document) -> Document:
    """Project a complete, independently verified rules response for journal setup."""
    return {"id": firewall_id, **_canonical_rules(verified_rules)}


def reconcile_ssh_firewall(path: Path, *, client: FirewallRulesClientProtocol, firewall_id: int,
                           expected_label: str, read_registry: Callable[[], Document | None],
                           now: Callable[[], datetime]) -> str:
    """Run one tick for an independently pinned direct firewall and private journal.

    The caller must bound SDK retries and registry reads and serialize with
    other firewall writers. The rules update endpoint has no conditional write.
    """
    if type(firewall_id) is not int or firewall_id <= 0 or not expected_label:
        raise PreviewError("an exact firewall pin is required")
    target = read_document(path)["checkpoint"]["target"]
    if target["kind"] != "firewall" or target["firewall_id"] != firewall_id:
        raise PreviewError("firewall journal target differs from independently configured pin")

    def read_policy():
        firewall = client.get_firewall(firewall_id)
        if (firewall.get("id"), firewall.get("label"), firewall.get("status")) != (firewall_id, expected_label, "enabled"):
            raise PreviewError("firewall identity or status differs from pin")
        return ssh_firewall_baseline(firewall_id, client.get_firewall_rules(firewall_id))

    def current_registry():
        try:
            return read_registry()
        except (OSError, ValueError, RecursionError, HTTPException):
            return None

    def apply_policy(before, desired, deadline):
        try:
            if read_policy() != before or (deadline is not None and now() >= deadline):
                raise WriteNotSubmitted("firewall pre-write guard stopped before submission")
        except (OSError, ValueError, TypeError, RecursionError, HTTPException) as error:
            raise WriteNotSubmitted("firewall pre-write read failed") from error
        client.update_firewall_rules(firewall_id, _canonical_rules(desired))

    def matches_enforced(observed, desired):
        return observed == ssh_firewall_baseline(firewall_id, desired)

    return reconcile_wan2(path, read_policy=read_policy, read_registry=current_registry,
                          apply_policy=apply_policy, matches_enforced=matches_enforced, now=now)
