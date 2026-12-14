# Security

Linode Image Lab is designed to be public-safe by default. Dry-run behavior is
non-mutating; capture, deploy, and replication execution require explicit
opt-in.

## Token Handling

- `LINODE_TOKEN` may appear as an environment variable name.
- Secret values must never be committed.
- The CLI reads `LINODE_TOKEN` for `capture --execute`, `deploy --execute`,
  `capture-deploy --execute`, `capture-replicate-deploy --execute`,
  `replicate --execute`, `cleanup --discover`, `cleanup --execute`,
  `firewall-sync` dry-runs, and `firewall-sync --execute`.
- Credentialed requests to the Linode API and Linode Object Storage fail on
  HTTP redirects; the CLI does not forward credentials to a redirect target.
- Plain `cleanup` does not read token values or call Linode.
- Config files cannot provide `LINODE_TOKEN` or any token value. They only fill
  non-secret execution defaults after explicit `--config PATH`.
- `config validate` validates and reports effective defaults without reading
  token values, calling Linode, or mutating resources.
- Redaction utilities sanitize sensitive keys and token-like text before output.
- Normal stdout and stderr must not print tokens, authorization headers, root
  passwords, SSH keys, cloud-init secrets, or provider resource identifiers.

## Config Safety

Config files are parsed with the Python standard library TOML parser and must
declare `schema_version = 1`. Unknown keys fail, and secret-like keys fail even
when they appear in a table that is not used by the selected command.

Supported config values include region defaults, TTL, source image, existing
custom image id, Linode type, an existing firewall id for deploy instances,
explicit public SSH authorized keys for deploy instances, an explicit
`[deploy].user_data_file` path for deploy metadata user data, and an
artifact-facing image project tag value for captured custom images. The
`[firewall-sync]`, `[acl-sync]`, and `[service-acl-sync]` tables also accept
their command's target and Trusted Network Registry source settings. These
settings identify an existing firewall, LKE cluster, or Kubernetes Service;
they do not provide credentials. Config cannot set `--execute`, `--discover`,
preservation flags, run ids, lifecycle tag keys, image labels, tokens,
passwords, private SSH keys, root passwords, inline metadata, inline
cloud-init data, or inline user-data. Raw authorized key contents and raw or
Base64-encoded user data are not serialized in CLI output.

Config loading and validation happen before token lookup. Execute mode and
`cleanup --discover` still require `LINODE_TOKEN` from the environment or
approved environment injection.

The `config validate` report uses the same config safety checks and redacted
serialization as other CLI output. It shows precedence as CLI values, then the
selected command table, then `[defaults]`.

## Execute Permissions

`capture --execute`, `deploy --execute`, `capture-deploy --execute`,
`capture-replicate-deploy --execute`, `replicate --execute`,
`cleanup --discover`, and `cleanup --execute` need a personal access token or
equivalent OAuth access that can:

- read the current profile for preflight,
- read regions, Linode types, images, and configured firewalls for input
  preflight,
- create, read, shut down, and delete temporary Linodes,
- create, read, and explicitly replicate custom images,
- apply tags to created resources.

In Linode scope terms, this generally means `linodes:read_write` and
`images:read_write`, plus `firewall:read_only` when firewall preflight is
configured, and account permissions or grants that allow Linode creation and
tagging. Deploy execution from an existing image does not create a custom image,
and standalone cleanup does not create custom images. Standalone cleanup can
delete only discovered lab-owned images with the default project tag and a
complete expired cleanup tag set. If tags cannot be applied or later verified,
execution fails safely because cleanup depends on rediscoverable tags.
`firewall-sync` instead needs a `LINODE_TOKEN` that can read the target Cloud
Firewall for dry-run planning; `firewall-sync --execute` also needs permission
to update that firewall's rules document. Both modes require Object Storage
registry credentials from `LINODE_OBJ_ACCESS_KEY` and
`LINODE_OBJ_SECRET_KEY`.

## Public-Safety Scan

`make security-check` scans tracked text files and untracked non-ignored text
files for:

- tracked or non-ignored symbolic links anywhere on the scan surface,
- sensitive value assignments,
- email-like values,
- private network URLs,
- restricted workplace metadata,
- hidden Unicode bidirectional control characters,
- non-public fixture placement.

The scan is intentionally small and local. It is a guardrail, not a full data
loss prevention system.

## Mutation Safety

`plan` is dry-run only. `capture`, `deploy`, `capture-deploy`,
`capture-replicate-deploy`, `replicate`, `cleanup`, and `firewall-sync` are
dry-run unless `--execute` is provided. Plain `cleanup` is a local manifest
preview only; it does not read `LINODE_TOKEN` or call Linode. `cleanup
--discover` is the explicit read-only provider discovery path.

`capture --execute`, `deploy --execute`, `capture-deploy --execute`, and
`capture-replicate-deploy --execute` fail before mutation if required options or
`LINODE_TOKEN` are missing. They perform non-mutating token preflight and
read-only region, type, and image input preflight before creating resources.
When a firewall is configured, they also preflight the firewall before resource
creation and include `firewall_id` in the create payload only for deploy
instances. Explicit user-data files are loaded, checked as non-empty UTF-8 text,
Base64 encoded, and included as `metadata.user_data` only for deploy instance
creation. Partial-failure cleanup only targets resources whose required tags
exactly match the current run. Tag mismatches are represented as preserved
resources in manifests, not as deletion attempts.

`replicate --execute` fails before mutation if `--image-id`, one or more
regions, or `LINODE_TOKEN` are missing. It performs token preflight, reads the
custom image, requires provider-reported image availability, requires existing
image regions to be exposed, and preflights each requested region before
submitting one replication request. The submitted request preserves existing
provider-reported regions plus the requested regions, because the provider API
uses the request as the complete image region set. Replicate does not poll
replica convergence, delete replicas, or take ownership of regional placement.

`capture-deploy --execute` creates resources with `mode=capture-deploy` and a
component-specific tag: capture resources use `component=capture`, and deploy
resources use `component=deploy`. The custom image uses separate artifact tags;
operators can place deliverable images outside standalone cleanup ownership and
discovery with a non-default `image_project_tag`. Temporary Linodes are deleted
only when all required lifecycle tags match the current run.

Standalone `cleanup --execute` deletes only expired temporary Linodes and
lab-owned custom images with the complete managed tag set: `project`, `run_id`,
`mode`, `component`, and `ttl`. The `ttl` value is a project-internal cleanup
tag used by this tool; Linode does not enforce it as a provider-side expiration
policy. Cleanup ignores images outside the default lab-owned project tag and
preserves discovered untagged resources, resources with missing or mismatched
tags, resources with malformed or unexpired TTL values, and resources outside
an optional `--run-id` filter. Only discovered lab-owned images can appear as
deleted, preserved, or failed cleanup entries. Preserved entries use sanitized
reason strings and normal stdout redacts provider identifiers.

Transient Linode API retries are limited to read-only API calls, polling reads,
and managed resource discovery. Cleanup DELETE requests are single-attempt
after candidate re-fetch because public provider docs do not document safe
idempotent retry behavior after a lost DELETE response. Create-instance,
image-create, image-replicate, shutdown, and cleanup DELETE requests are not retried
automatically. HTTP 429 retries for retry-enabled reads honor Linode's
documented rate-limit headers before falling back to deterministic backoff.
Retry errors and metadata use public-safe operation names, status categories,
and delay sources rather than
tokens or provider identifiers.

Validation is limited to provider/API responses: input existence/access, image
available status, resource state, requested region, required tags, and disk
presence for capture. It does not perform SSH, cloud-init, service, or
application readiness checks.
