"""One journaled WAN2 tick for a pinned LKE control-plane ACL."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from uuid import uuid4

from .acl_reconcile import RecoverySource, host_route, read_acl, verified_recovery_route
from .acl_sync import ACLClientProtocol, expected_cluster
from .wan2_preview import PreviewError, read_document
from .wan2_reconcile import Document, WriteNotSubmitted, optional_registry, reconcile_wan2


def reconcile_lke_wan2(path: Path, *, client: ACLClientProtocol, cluster_id: int,
                      cluster_label: str, recovery: RecoverySource,
                      read_registry: Callable[[], Document | None], now: Callable[[], datetime],
                      writer_session: AbstractContextManager[None]) -> str:
    """Use the existing qualified LKE client and exclusive writer session.

    The caller must independently qualify relay reachability, bound client calls,
    serialize all writers and alert on an unsettled withdrawal. Revision IDs
    correlate enforcement readback; they do not provide conditional writes.
    """
    target = read_document(path)["checkpoint"]["target"]
    recovery_route = host_route(recovery.ipv4)
    if (type(cluster_id) is not int or cluster_id <= 0 or not cluster_label
            or target != {"kind": "lke", "cluster_id": cluster_id, "recovery_ipv4": recovery_route}):
        raise PreviewError("LKE journal target differs from configured recovery pin")

    def read_policy():
        expected_cluster(client, cluster_id, cluster_label)
        return {"cluster_id": cluster_id, "acl": read_acl(client, cluster_id)}

    def stage_policy(desired):
        return {**desired, "acl": {**desired["acl"], "revision-id": uuid4().hex}}

    def apply_policy(before, desired, deadline):
        try:
            if (verified_recovery_route(client, recovery) != recovery_route or read_policy() != before
                    or (deadline is not None and now() >= deadline)):
                raise WriteNotSubmitted("LKE final guard stopped before submission")
        except (OSError, ValueError, TypeError, KeyError, AttributeError, HTTPException) as error:
            raise WriteNotSubmitted("LKE pre-write verification failed") from error
        client.update_lke_control_plane_acl(cluster_id, desired["acl"])

    def matches_enforced(actual, desired):
        observed_acl, intended_acl = actual["acl"], desired["acl"]
        return (actual["cluster_id"] == desired["cluster_id"]
                and observed_acl["enabled"] == intended_acl["enabled"]
                and observed_acl["revision-id"] == intended_acl["revision-id"]
                and all(set(observed_acl["addresses"][family]) == set(intended_acl["addresses"][family])
                        for family in ("ipv4", "ipv6")))

    with writer_session:
        return reconcile_wan2(path, read_policy=read_policy, read_registry=lambda: optional_registry(read_registry),
                              apply_policy=apply_policy, matches_enforced=matches_enforced,
                              now=now, stage_policy=stage_policy)
