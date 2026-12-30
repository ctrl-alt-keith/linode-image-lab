# Trusted registry to LKE control-plane ACL

`acl-sync` reads the [Trusted Network Registry v1 contract](https://github.com/ctrl-alt-keith/trusted-network-registry/blob/main/docs/registry-schema.md)
from Object Storage and targets one LKE control-plane ACL by cluster ID and
label. Use the registry reader's `LINODE_OBJ_ACCESS_KEY` and
`LINODE_OBJ_SECRET_KEY` and a `LINODE_TOKEN` with the required ACL access. Keep
full manifests, CIDRs, identifiers, and review proofs in protected operator
evidence. Use `--output-format summary` for routine logs.

## Provider writes

Linode's ACL PUT takes the enabled state and complete address lists. Establish
one writer because the API supplies no documented compare-and-swap. Confirm
enforcement by GET with both the expected policy and the new revision. Follow
the recovery procedure for the writer that made the request.
[Linode ACL operations](https://github.com/linode/linode-api-openapi/blob/main/openapi.json)

The plain CLI plans by default. It replaces both ACL lists with registry
entries, dropping any extra manual or recovery routes. Use the
[preservation preview](#previewing-route-preservation) to assess retained access.
For an approved plain write, use `--execute`. Add `--allow-enable` only for
approved first enablement. The command rechecks cluster, registry and ACL before
PUT and stops on drift or invalid, stale, empty, or universal-allow input. Each
discovered entry must satisfy `observed_at <= now < expires_at`.
The command reports HTTP 400, 401, 403 and 404 as `rejected`. Treat `submitted` as awaiting
readback. If the outcome is uncertain, inspect the ACL and confirm the previous
request settled before writing again.

```sh
linode-image-lab --config /protected/acl-sync.toml acl-sync --output-format summary
```

For optional failure detail, pass `--provider-error-file` with `--execute`.
Use a new path under a mode `0700` directory owned by the calling user. An unsafe
path stops before PUT. A write attempt creates a mode `0600` record that may
contain private data. Keep it private.

## Previewing route preservation

Use `--preserve-from-stdin` with a protected JSON baseline. Include
`schema_version: 1`, the exact `cluster_id` and `cluster_label`, and the full
enabled `acl` with both address lists and its enforced `revision-id`. List only
explicitly managed IPv4 host routes in `managed_ipv4` and set the approved
positive `max_managed_ipv4` cap. Use an empty managed list to retain the whole
baseline. Registry membership alone conveys no ownership.

The baseline must match the effective provider policy and revision. The preview
keeps all IPv6 and unmanaged IPv4 and proposes fresh registry IPv4 hosts outside
retained coverage, subject to the cap. A valid, current registry with no IPv4
hosts previews withdrawal of only the listed managed routes and requires at
least one retained IPv4 route. Use this mode without execute or first
enablement. For qualification add `--registry-version-file` with the
[protected selection format](trusted-registry-firewall-sync.md#dry-run-workflow).
Verify `version_proof` against the independently selected fresh version of the
exact configured key. A missing or mismatched version header stops the preview
without fallback. Currentness requires a separate check.

## WAN2 owned-route preview

For a local no-write comparison, run `python -m linode_image_lab.wan2_preview
--checkpoint <private-checkpoint> --current <fresh-private-readback>
--registry <qualified-private-registry> --output <new-private-plan>`. Omit
`--registry` to exercise observation loss. Supply an independently verified
full target snapshot in the checkpoint's `baseline`, the `registry_name`, the
`owned` route and its original `observed_at` and `expires_at` (or `null`), and
`last_observed_at` as the durable replay watermark (or `null`). Retain the
watermark after withdrawal. A plan proposes next ownership only for persistence
after independently verified enforcement.

Set checkpoint `target.kind` to `firewall`, `service`, or `lke`. A firewall
target pins `firewall_id`, `rule_label`, and `rule_description`. Check that the
label is exact before previewing: a fresh candidate can stage the pinned TCP 22
rule when the label is absent and no route is owned. Add the verified firewall
`id` to its private full rules readback.
The service target binds `namespace`, `name`, and `uid` to the full Service.
The LKE target binds `cluster_id` and the exact independent `recovery_ipv4` host
route to the full ACL response with independently verified `cluster_id`.

An eligible registry has exactly one WAN2 entry, UTC `Z` timestamps and a
registry deadline at or before entry expiry. Missing or ineligible input lets
the owned slot expire without replacing it. Keep temporary owner exceptions
outside this ownership checkpoint
until separately classified and approved for retirement. A firewall with the
last owned source drops the exact allow rule under default DROP. Stop if an
ingress ACL would become empty or LKE lacks its retained recovery host. A
blocked preview leaves live access unchanged and needs operator reconciliation
if an owned route has expired. Qualify provider enforcement, locking, and
deadlines before connecting any writer.

For staged integration, `reconcile_wan2` executes one tick against an initialized
private persistent journal with `checkpoint` and `pending` fields. Start with a
verified checkpoint and `pending: null`. It writes and syncs an intent before
the caller's guarded write. On restart it advances ownership only on exact
enforced readback of that intent. A different readback leaves the intent held
for operator reconciliation. A tick may replan after an adapter proves that no
write was submitted. The caller supplies target adapters, including full-policy
and revision matching, a guarded single write that rechecks the deadline at
submission, and a bounded registry read that returns no candidate on a missing
or unavailable object. A matching readback after expiry requires prompt cleanup.
Qualify the
shared filesystem lock across worker instances before using this journal from
multiple Pods.

Require a new observation to be at most five minutes old when it is first
accepted. An owned slot may last at most 20 minutes from the original
observation. Keep the expiry tick independent of the 15-minute observation
schedule and object delivery. Stage a one-minute tick with bounded reads and
write/readback duration so missed observations still cause prompt withdrawal. Qualify missed ticks, restart and delayed enforcement
in the isolated canary. A periodic tick cannot guarantee exact-deadline removal
during provider outage; observe the maximum expiry-to-enforcement delay before
allowing dynamic access. An empty ingress ACL still needs a documented
fail-closed provider configuration and an isolated deny canary. The upstream
[CCM firewall builder](https://github.com/linode/linode-cloud-controller-manager/blob/8ee4ad2d9240318c391f8b22fdc545909e091566/cloud/linode/services/firewalls.go#L304)
emits an ACCEPT rule even for an empty allow list. Qualify a user-managed
firewall with default DROP and no inbound rules on a disposable NodeBalancer
before considering the last-route transition.

`reconcile_ssh_firewall` binds the tick to one directly managed firewall. Pin
the ID and label independently of the private journal, provide a bounded client
and registry read, and serialize with every writer before using the adapter.
Initialize this adapter's checkpoint baseline with `ssh_firewall_baseline`
using the independently verified ID and complete rules API response.
It checks the complete rule set again before submission and verifies API
readback afterward. Qualify actual enforcement and alert on a held expiry
intent before using this adapter. The provider PUT replaces the full rule set
and has no CAS.
This adapter is for directly managed firewalls; use the separate Terraform
saved-plan authority for the Browser VM.

`reconcile_lke_wan2` uses the same journal with a separate LKE checkpoint and
the reviewed relay identity guard. It persists a new revision in the intent
before PUT and settles only on that revision and the complete enabled policy.
It preserves IPv6, recovery and every unowned route. Run staged ticks every
minute regardless of registry delivery. Independently sample
`python -m linode_image_lab.wan2_health <private-journal>` even when a tick
fails. Alert on `held_expired`, `expired_unwithdrawn`, `unavailable` or a missed
health sample, and reconcile exact provider state before clearing a held intent.
Qualify provider convergence, scheduling and lock behavior before admission.

Last-route ingress canary. With separate approval, bind an isolated disposable
NodeBalancer and synthetic listener to its own user-managed firewall. Verify
an explicit IPv4 and IPv6 allow control from known test sources. Remove only
those canary rules and verify the same enabled attachment, inbound DROP, zero
inbound rules and bidirectional-family denial while the backend remains
healthy. Use independent probes through the NodeBalancer frontend and record
expiry-to-deny time. If any ACL readback differs or either probe still reaches
the listener, leave production unchanged and reconcile or tear down only the
canary under its approved scope. This test does not use an empty CCM allowlist.

## Guarded IPv4 reconciliation

Use summary output for this guarded operation.

```sh
linode-image-lab --config /protected/acl-sync.toml acl-sync --output-format summary \
  --reconcile-from-stdin --registry-version-file /protected/selection.json \
  < /protected/reconciliation.json
```

Use the same schema version, target, and enabled ACL baseline as in the
[preservation preview](#previewing-route-preservation). In protected input
supply the following fields.

- `slots` maps two approved opaque identifiers to `wan1` and `wan2`.
  `observed` uses the same keys with one independently verified public `ipv4`
  host CIDR per entry. Fresh Meraki registry discovery must match both pairs.
- `registry_version_proof` and `source_observations_valid_until` bind the
  observation fields to the exact registry version and the earlier source
  expiry. Use a timezone-aware ISO 8601 deadline. Forward execution requires
  it. For Meraki device-report freshness, include the binder's separate
  `source_device_reported_at` field and retain the protected input for review.
- `retained` initially copies both baseline lists and `checkpoint` is
  `null`. Later, use the prior enforced receipt's `intent` and `outcome` as
  the checkpoint. Only its managed IPv4 routes may be retired. Preserve manual,
  recovery and unresolved routes and the literal IPv6 list. A WAN host already
  covered by retained access stays covered by that route.

Use `acl_reconcile.bind_wan_observations` with the independently approved
appliance/interface mapping and age limit. Registry v1 lacks appliance
identity. Supply verified per-uplink sample times when using that evidence.
For Meraki API evidence, pass the exact approved appliance's record from
[MX status](https://developer.cisco.com/meraki/api-v1/get-organization-appliance-uplink-statuses/)
as `meraki_device_status`. Build the two observations from the separate
[Meraki addresses GET](https://developer.cisco.com/meraki/api-v1/get-organization-devices-uplinks-addresses-by-device/)
with `observed_at=None`. Mixed freshness inputs stop the binder. It checks the
serial and both interface/public IPv4 pairs against the status record, then
corroborates them against the exact registry version. Use the binder's fields
with the same selection. The deadline is the device-level `lastReportedAt`
plus the approved age limit. Keep that timestamp distinct from per-uplink sample,
Dashboard retrieval, and registry publication times. Summary output labels
this basis `meraki_device_last_reported_at`. Use a synchronized runner clock.
On a stale, future, or mismatched device report, stop and recollect both GETs
before planning again.

For an in-memory guarded preview, use `acl_reconcile.reconcile_acl` with
`rollback=False`, `execute=False`, `receipt_dir=None` and the protected
selection. For an all-retained preview using a fresh Meraki addresses GET
without sample times, use `acl_reconcile.preview_dashboard_wans` with the
approved mapping, protected baseline and exact selection. Its
`dashboard_fetched_at` records retrieval time.

On approval, add `--execute --acl-receipt-dir` with the owner-only directory
shared by the writer and recovery operator. Execution checks that the version
is still current, records exclusive intent for the baseline revision, and
rechecks the full ACL and observation deadline before one PUT. The receipt's
second line records verified enforcement. Preserve an intent without that line
and reconcile it before another run, including after a restart.

For guarded recovery, stop scheduling and isolate writers. Use the first line
of the protected forward receipt with
`acl-sync --rollback-from-stdin --output-format summary` and the same exact
cluster ID and label. Preview before executing with the same receipt directory.
Proceed only when readback matches the complete forward policy and revision and
the IPv6 lists agree. Use the provider management API independently of Kubernetes
and the registry. Verify the prior policy with a new revision and use the
enforced recovery receipt as the next checkpoint. Check Kubernetes reachability
from a retained route independently.

## Guarded writer qualification

Keep the staged CronJob suspended. Start with all routes retained for the guarded
writer. Review source ownership and caps, then observe a real registry
transition in preview. Verify each proposed removal against the reviewed
managed set. Journal the baseline, planned policy and distinct forward
revision outside LKE before writing. Advance the checkpoint after verified
enforcement. Verify both WANs provide the intended access. Qualify off-cluster
provider recovery authority and custody. Rehearse on a synthetic or approved
target.

Before scheduling the guarded writer, review recurring removals and qualify the
deployment, scoped access and exclusive writer session. Hold writes on drift or
unresolved enforcement. Apply [scheduled monitoring](#scheduled-monitoring).

## Exact-set WAN preview

Use `acl_reconcile.preview_exact_wan_acl` in memory with the exact cluster ID
and label, an approved appliance/interface mapping, a fresh authorized Meraki
addresses GET, the protected registry reader and selection, and a provider
GET-only client. After the effective ACL read, verify the selected immutable
registry version is still current and unchanged. Require one fresh, distinct
public IPv4 host from each approved Meraki discovery slot and corroborate both
with the dashboard read. The registry supplies desired state. Linode supplies
effective state.

The proposal contains exactly those two IPv4 hosts. Count every extra live
route as a removal, including networks that cover a desired host. Exclude all
registry IPv6 and any IPv4 outside the approved discovery slots. Report
hypothetical live IPv6 removals separately and block cutover while live IPv6
entries exist. Use counts and fixed categories for routine review. Keep the
selection, key and `review_proof` in the protected session.

### Reviewed single cutover

Keep the CronJob suspended and exclude other writers. Confirm independent
provider-management recovery authority without Kubernetes or the registry.
Preview just after a confirmed publish. Compare the protected live ACL and
validated WAN set for that preview to approve the exact removals. Check that
the approved version is still current before invoking
`acl_reconcile.run_supervised_exact_wan_cutover` from the reviewed checkout.
Pass the protected selection and `review_proof` from that preview. A new
version or changed policy requires a fresh preview and approval before writing.

### Recurring reconciliation

Qualify the deployment and scoped credentials. Require non-overlapping runs
and no other writer.

```sh
linode-image-lab --config /protected/acl-sync.toml acl-reconcile-wans --execute-after-verified-cutover
```

The required flag attests to the operator's verification. The command cannot
establish that the supervised cutover occurred. Add the flag to the scheduled
invocation only after readback confirms the cutover revision and the exact two
validated WAN IPv4 hosts with no live IPv6 entries.

Use the existing `[acl-sync]` cluster and registry settings and the S3 and
Linode credentials above. Supply the approved appliance through
`MERAKI_ORGANIZATION_ID` and `MERAKI_DEVICE_SERIAL` and the existing read key
through `MERAKI_DASHBOARD_API_KEY`. Keep these inputs protected. The command
corroborates `wan1` and `wan2` across the Meraki status and addresses GETs for
that appliance and selects the current immutable S3 version in memory. Exit
zero means an enforced change or verified no-op. A failed, rejected or
uncertain attempt exits nonzero.

The exact set removes every extra IPv4 route, including manual recovery
routes. Suspend scheduling before manual recovery. Apply
[scheduled monitoring](#scheduled-monitoring).

### Optional provider-verified recovery source

CAK-429 adds one explicit, opt-in recovery host to the recurring exact-set
writer. Configure all four `[acl-sync]` values in the protected runtime config:
`recovery_instance_id`, `recovery_instance_label`,
`recovery_instance_region`, and `recovery_ipv4` (a single public IPv4 `/32`).
Add `--require-recovery-source` to the scheduled command after the new image
and protected config are staged under a verified CronJob suspension. The flag
and all four values must be present together;
missing or partial input fails before credential use or any ACL write. Keep the
original two-WAN command and config unchanged until that promotion.

The writer GETs the exact Linode instance and verifies its ID, label, region,
running state and sole public IPv4 against the pinned source before planning
and again before PUT. This requires the existing writer token to have a
reviewed `view_linode` read grant for that instance. It does not grant the
relay any provider authority. The proposed ACL consists of the two fresh WAN
hosts plus this one verified recovery host; an unclassified third route or a
changed recovery host stops the run. Provider identity is evidence of an
assigned address, so independently verify the VM's actual outbound source,
nonshared address, and private forwarding route before approval. On VM
replacement, update the pinned instance and address through reviewed config,
after the new source has been verified; never reuse the old pin automatically.

The scheduled writer remains the sole ACL writer. Stage the forwarding role
and validate its route first. Publish and review the new ACL image. The live
CronJob currently runs every 15 minutes, while its config ExternalSecret can
take six hours to refresh, so these changes are not atomic. Suspend the
CronJob through reviewed GitOps, verify suspension and no active Jobs, and
confirm the baseline through provider readback. Stage the protected config
and wait for a post-update healthy ESO refresh. Promote the exact image digest
and required flag while the CronJob remains suspended; verify the live spec
before a separate reviewed unsuspend. A stale config then fails the new flag
check before provider use. Observe the first scheduled run and confirm the
enforced three-host policy and revision independently. If
verification fails, suspend the schedule and inspect provider policy before
rollback; restore the prior reviewed image/config only after the recovery
route's disposition is explicit. Never install a manual timed ACL bridge.

The recurring command and supervised cutover read fresh Meraki and Linode data,
validate the current registry version, and block on live IPv6. A matching
policy sends no PUT. Otherwise reread the live ACL and start at most one PUT
within five minutes of receiving the Meraki addresses response. When using
Meraki device-report evidence, validate its age during planning and again
before PUT against the same write window. If either deadline expires during
preflight, stop before PUT and recollect both GETs. Read back the enforced
policy and revision.
Report rejected or uncertain writes and let the next run recompute from fresh
inputs. Never retry the previous payload.

### Scheduled monitoring

Monitor verified enforcement, drift, and failed or missed runs outside LKE.
Distinguish silence from planned suspension. Emit counts and fixed categories.
