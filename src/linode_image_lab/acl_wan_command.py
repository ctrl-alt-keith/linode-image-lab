"""Supply protected runtime inputs for one exact WAN reconciliation."""

from __future__ import annotations

from http.client import HTTPException
import json
import os
import re
import secrets
from urllib.parse import quote, urlencode
from urllib.request import Request

from .acl_reconcile import (
    ACLReconcileError, MerakiWanEvidence, RecoverySource, WanObservation, WanSource, host_route,
    reconcile_exact_wan_acl,
)
from .config import load_config, normalize_firewall_id
from .http_transport import open_without_redirect
from .linode_api import LinodeClient, LinodeTokenError
from .registry_version_selection import RegistryVersionSelection
from .trusted_registry import read_current_registry_version

COMMAND = "acl-reconcile-wans"
EXECUTE_FLAG = "--execute-after-verified-cutover"
MAX_WAN_RESPONSE = 64 * 1024
WAN_INTERFACES = ("wan1", "wan2")


def reconcile_configured_wans(config_path: str | None, *, require_recovery_source: bool = False) -> dict:
    try:
        config = load_config(config_path)["acl-sync"]
        cluster_id = normalize_firewall_id(config["cluster_id"], "cluster_id")
        cluster_label = config["cluster_label"]
        registry_args = dict(endpoint_url=config["registry_endpoint_url"], bucket=config["registry_bucket"],
                             object_key=config["registry_object_key"], region=config.get("registry_region"))
    except (OSError, KeyError, ValueError):
        raise ACLReconcileError("invalid_wan_acl_config") from None

    recovery_keys = {"recovery_instance_id", "recovery_instance_label", "recovery_instance_region", "recovery_ipv4"}
    if bool(recovery_keys & config.keys()) != require_recovery_source or (
        require_recovery_source and not recovery_keys <= config.keys()
    ):
        raise ACLReconcileError("recovery_source_flag_or_config_missing")
    try:
        recovery = (RecoverySource(
            normalize_firewall_id(config["recovery_instance_id"], "recovery_instance_id"),
            config["recovery_instance_label"], config["recovery_instance_region"],
            config["recovery_ipv4"],
        ) if require_recovery_source else None)
    except (KeyError, TypeError, ValueError):
        raise ACLReconcileError("invalid_recovery_source") from None

    organization = os.environ.get("MERAKI_ORGANIZATION_ID", "")
    serial = os.environ.get("MERAKI_DEVICE_SERIAL", "")
    api_key = os.environ.get("MERAKI_DASHBOARD_API_KEY", "")
    if not re.fullmatch(r"[0-9]{1,64}", organization) or not re.fullmatch(r"[A-Za-z0-9-]{1,64}", serial):
        raise ACLReconcileError("missing_or_invalid_meraki_selector")
    if not api_key or any(ord(char) < 33 or ord(char) > 126 for char in api_key):
        raise ACLReconcileError("missing_or_invalid_meraki_credential")
    try:
        client = LinodeClient.from_env(command=COMMAND, option=EXECUTE_FLAG)
    except LinodeTokenError:
        raise ACLReconcileError("missing_linode_credential") from None

    try:
        version = read_current_registry_version(**registry_args)
    except ValueError:
        raise ACLReconcileError("registry_version_unavailable") from None
    return reconcile_exact_wan_acl(
        approved_slots={interface: WanSource(serial, interface) for interface in WAN_INTERFACES},
        read_dashboard=lambda: _read_dashboard_wan_evidence(organization, serial, api_key),
        cluster_id=cluster_id, cluster_label=cluster_label, registry_args=registry_args,
        selection=RegistryVersionSelection(version, secrets.token_bytes(32)), client=client,
        recovery_source=recovery,
    )


def _read_dashboard_wan_evidence(organization: str, serial: str, api_key: str) -> MerakiWanEvidence:
    status = _read_meraki_device(organization, serial, api_key, "/appliance/uplink/statuses")
    return MerakiWanEvidence(_read_dashboard_wans(organization, serial, api_key), status)


def _read_meraki_device(organization: str, serial: str, api_key: str, path: str) -> dict:
    query = urlencode({"serials[]": serial})
    url = (f"https://api.meraki.com/api/v1/organizations/{quote(organization, safe='')}"
           f"{path}?{query}")
    request = Request(url, method="GET", headers={"Accept": "application/json", "Authorization": f"Bearer {api_key}"})
    try:
        with open_without_redirect(request, timeout=30) as response:
            links = response.headers.get_all("Link", [])
            if any(re.search(r'\brel\s*=\s*(?:"[^"]*\bnext\b[^"]*"|next\b)', link, re.I) for link in links):
                raise ACLReconcileError("meraki_response_incomplete")
            raw = response.read(MAX_WAN_RESPONSE + 1)
            if len(raw) > MAX_WAN_RESPONSE:
                raise ACLReconcileError("meraki_response_incomplete")
            devices = json.loads(raw)
    except ACLReconcileError:
        raise
    except (OSError, HTTPException, ValueError, RecursionError):
        raise ACLReconcileError("meraki_read_failed") from None

    try:
        if not isinstance(devices, list) or len(devices) != 1 or devices[0]["serial"] != serial:
            raise ValueError
        return devices[0]
    except (KeyError, TypeError, ValueError):
        raise ACLReconcileError("invalid_meraki_wan_observation") from None


def _read_dashboard_wans(organization: str, serial: str, api_key: str) -> list[WanObservation]:
    device = _read_meraki_device(organization, serial, api_key, "/devices/uplinks/addresses/byDevice")
    try:
        uplinks = device["uplinks"]
        if not isinstance(uplinks, list):
            raise ValueError
        observations = []
        for uplink in uplinks:
            interface = uplink["interface"]
            if interface not in WAN_INTERFACES:
                continue
            addresses = uplink["addresses"]
            if not isinstance(addresses, list):
                raise ValueError
            ipv4 = [address for address in addresses if address["protocol"] == "ipv4"]
            if len(ipv4) != 1:
                raise ValueError
            route = host_route(f'{ipv4[0]["public"]["address"]}/32')
            observations.append(WanObservation(WanSource(serial, interface), route, observed_at=None))
        return observations
    except (KeyError, TypeError, ValueError):
        raise ACLReconcileError("invalid_meraki_wan_observation") from None
