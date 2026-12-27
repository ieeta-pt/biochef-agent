# biochef-agent

An execution endpoint that takes a BioChef workflow — or individual steps of one
— to where the data and the compute already are: a Trusted Research Environment,
an HPC cluster, an institutional server.

The editor builds a workflow as a graph of tool invocations, and much of it runs
as WebAssembly in the page. That works while the data is something the browser
may hold. Often it is not. Controlled-access data cannot leave the environment
that governs it, a cohort can be too large to ship, and some steps need
resources no tab has. In each case the answer is the same: send the computation
to the data rather than the data to the computation.

This service is the far end of that dispatch. It takes the same workflow
description the editor produces, fetches the tools from the registry, generates
a [Snakemake](https://snakemake.github.io/) workflow, runs it where it is
deployed, and returns the results.

The direction of travel is federated, towards GA4GH interoperability and then
towards silo mode, where an agent runs against data that never leaves its site,
under a policy declaring what is eligible and what privacy budget an analysis
may spend.

Much of that is built. The agent exposes a GA4GH WES surface, reads Passport
visas to decide what a caller may run, can send heavy steps to an institutional
TES and offers a TES API of its own, and as a node takes signed requests from a
coordinator and reads only the datasets its data manager bound, including an
archive reached through an `sda` binding. Resolving DRS identifiers (#21) and
streaming htsget slices (#20) are not built, and neither are the policy and the
privacy budget of silo mode. The synchronous endpoint below is where it started.

## The contract

`openapi.json` is generated from the service (`python ci/export_openapi.py`)
and checked by the suite, so the committed contract cannot drift.

Two ways to run the same workflow.

**Synchronously.** `POST /convert`, `multipart/form-data`, two fields. The
connection is held for the whole run — up to `BIOCHEF_RUN_TIMEOUT`, fifteen
minutes by default — and the outputs come back in the response. This is the
route for a caller that waits for the result.

**Asynchronously.** `POST /runs` takes the same two fields and answers `202`
immediately with a `run_id`. `GET /runs/{run_id}` reports the state, and carries
the outputs once it is `COMPLETE`. States use the eight WES-style names in issue #5 —
`QUEUED`, `INITIALIZING`, `RUNNING`, `COMPLETE`, `EXECUTOR_ERROR`,
`SYSTEM_ERROR`, `CANCELING`, `CANCELED`. A complete WES API is separate work.

`GET /runs/{run_id}` carries `steps` while the run is happening — one of
`PENDING`, `RUNNING`, `COMPLETE`, `FAILED` per node, which an editor can use to
colour nodes. Snakemake announces each job as it starts and finishes, and the
agent publishes those changes before the run ends for clients polling this
endpoint. A node nobody has mentioned is `PENDING`, which is
what snakemake implies by saying nothing about a job until it starts it.
These are the last states announced by the engine. Cancellation can leave a
step marked `RUNNING`; the run's terminal state takes precedence in the UI.

`GET /runs/{run_id}/outputs/{node}/{handle}` streams one output as raw bytes —
no base64, and never assembled in memory. This is how a file larger than memory
comes back: the encoded response above costs a second copy plus a third again
for the encoding, so a 4 GiB output would need roughly 14.7 GiB resident. A
client names a node and a handle, never a path.

Outputs stay fetchable for `BIOCHEF_KEEP_OUTPUTS` seconds and for the most
recent `BIOCHEF_MAX_RETAINED_RUNS` runs, whichever runs out first; after that the
endpoint answers `410 Gone` rather than pretending the run never existed.
Retention is bounded in both directions because "stop deleting" is how a service
fills a disk.

`GET /runs/{run_id}/manifest` returns how the run was produced: the workflow by
digest, each tool by the digests the registry stated for it, each input as
received, outputs by content, the runner and image, and the exit code. If a run
changes an input, `inputs_after` records that input's final digest (or `null` if
it was removed or could not be read); the field is omitted when inputs are
unchanged. It is also written into the run's own directory as `run.json`, beside
the outputs it describes.

The vocabulary is the hub's. It publishes `biochef.build-evidence.v1` alongside
each bundle and signs artifacts as in-toto statements, so a run manifest carries
that evidence forward by reference rather than restating the same facts in
different words. A bundle built before that work still produces a manifest —
provenance should not be a reason not to run something.

A run that **failed** gets one too, with its real exit code and every declared
output recorded by its final identity, including `null` for outputs that are
missing — that is the run whose exit code matters most. A run that has
nowhere to put a manifest gets none: `/convert` deletes its workspace on the way
out and has no run id to attach one to, and building it costs a second full read
of every input and output.

It records what was fixed. It does **not** promise reproducibility: a tool that
reads the clock, the network, or a file the manifest cannot name will not
reproduce, and that is a property of the tool rather than of this document.

`GET /runs/{run_id}/logs` returns Snakemake's run-wide `stdout` and `stderr`,
plus `node_logs`: separate stdout and stderr captured for each rule that ran.
A failing tool's own stderr is in its node's entry. Stdout that a recipe directs
to a scientific output file stays in that output and is not copied into logs.
`failed_steps` indexes Snakemake-style error headings in the run-wide stderr
(called `steps` in #67). It is a diagnostic hint, not proof of step identity; use `node_logs`
for what each rule printed. Rules share a workspace, so these files are
diagnostic records rather than tamper-proof audit evidence.

**Run-wide output is live; per-rule logs are not.** `stdout` and `stderr` are
read as they arrive and handed to the run twice a second, so a run that is still
going can be read as it goes. A tool that prints once and then works silently is
still visible: the flush is on a timer, because checking
the clock only when a line arrives would show nothing for as long as the tool
said nothing. The per-rule `node_logs` are different — they are read from each
rule's own file when the workflow process exits, so a mid-run poll carries
run-wide output and no node logs yet.

What a poll returns mid-run is therefore a **partial** log. The runner, live
buffer and run store each retain at most `BIOCHEF_MAX_LOG_BYTES` of text per
stream, plus a truncation marker. Oldest output is dropped first. The final
record is written when the process exits, from the runner's retained tails;
output already discarded by the runner is not recovered.

`failed_steps` is only derived once the run has an exit code, and only for a
failed one: a successful tool can print something that looks like a
snakemake error heading, so a live flush deliberately reports an exit code of
zero and lets nothing be parsed out of a run still in progress.

`/convert` keeps its existing shell command and failure response; per-rule
capture applies to asynchronous `/runs` only.

`POST /runs/{run_id}/cancel` stops one. A run still waiting for a slot has
executed nothing, so it settles `CANCELED` without ever starting; a run that is
executing has its process group ended — the tool and children that remain in
that group, using the same lever as the timeout. The reply is normally
`CANCELING` while the worker tidies up, but may already be `CANCELED` if it
finishes before the response. A cancelled run returns no outputs even if the
work finished anyway.

Runs are held in memory: nothing survives a restart, and nothing is shared
between replicas. `BIOCHEF_MAX_RUNS` bounds how many are remembered; finished
runs are evicted first, while a full set of active runs refuses new work with
HTTP 503. A rejected request has no `run_id`; the caller can retry later.
`/convert` and `/runs` share the same execution slots, though `/convert` still
holds its HTTP connection open. Queued `/runs` jobs still hold their uploaded
inputs in memory; the request-size limit is not an aggregate memory limit.

**Budget for that.** At the defaults the two retained run-wide stream tails can
reach 512 MiB — `BIOCHEF_MAX_RUNS` × `BIOCHEF_MAX_LOG_BYTES` × two streams.
The per-node stdout and stderr tails share another two-stream budget per run,
adding up to another 512 MiB at the defaults. A run also holds diagnostic
error blocks and base64-encoded outputs. The runner still reads a complete line
before trimming its tail, and per-rule log files can grow on disk
until the run ends. This setting is a retention bound, not a peak resource
limit. Logs may contain sensitive tool output; this prototype has no local
log-release policy for TRE use.

### A workflow you got wrong is your error, not the agent's

A `biochef_workflow` this service cannot read is a `400` naming what was wrong:
not valid JSON, no `nodes`, a node without an `id`, a tool node whose
`data.repo` is not a string, an edge that is a number. On `/runs` the same
mistakes settle the run as `EXECUTOR_ERROR`, which is WES's word for the
submission or its tools, rather than `SYSTEM_ERROR`, which is this service
saying it broke.

Both used to be the other way round. `/convert` answered `500` to nine of ten
malformed documents and `/runs` recorded five of six as `SYSTEM_ERROR`, in both
cases carrying the Python exception's own text — so a caller was told `'id'`, or
`'int' object is not subscriptable`. A hub triaging a federated run would have
gone looking for a fault here.

The document is checked **before** a run directory exists, so a refused
submission leaves nothing behind.

The check is on shape only, and it is explicit rather than a `try/except`
around the parse. Catching `KeyError` and `TypeError` there would cover every
field for free and would also turn a genuine bug in our own parsing into a tidy
`400`, telling a caller their workflow was wrong when it was not. The cost is
that the check knows which fields the parser reads; a test drives a matrix of
malformed documents through both routes and asserts none of them reaches a
`500`, and another asserts that an internal fault still does.

Whether a repo exists, whether a tool has the operation named, whether an
edge's handles match — those need the registry, so they are answered once the
bundle has been pulled. They are refusals too: naming an input or output
handle the tool does not declare is a `400` listing what it does declare,
rather than the `500` it used to be. A parameter the recipe does not declare is
ignored. An enabled parameter with no value is a `400`, unless the recipe makes
it required, in which case its default is used.

Both take the same fields:

| field | what it is |
|---|---|
| `biochef_workflow` | the editor's workflow JSON, as a string: `{"nodes": [...], "edges": [...]}` |
| `files` | the input files, one part each |

Inputs go through a `DataSource`. Request uploads use `spooled` for `/convert`
and `handedover` for `/runs`; `upload` remains available for inputs already held
as bytes. `localpath` reads a file already on the agent's host, under
`BIOCHEF_LOCAL_ROOT`; no route of the API lets a caller name such a file. On a
node, a binding of type `localpath` names a folder under the same root, and a
request's run reads that folder's files through the request's own source (see
`BIOCHEF_DATA_SOURCES` below). A provider writes into the run's workspace rather
than returning bytes, so a large input is streamed rather than held whole.

**Uploaded files must be named for the edge that carries them.** The converter
names every intermediate file `{source_node_id}-{source_handle}`, so a file
feeding the `out` handle of node `input-1` must be uploaded as `input-1-out`.
A file whose name does not match an input the workflow expects is not an error —
it is simply never read, and the run fails later looking for something that is
not there.

The response is a JSON object keyed by node id, then by output handle, with each
value base64-encoded:

```json
{
  "tn93.distance-1": {
    "out": "MC4wMSAwLjAyCg=="
  }
}
```

### What the workflow JSON has to contain

Only three things are read from each node:

- `id` — used for the Snakemake rule name and for naming intermediate files
- `data.repo` — the registry path the tool bundle is pulled from
- `data.paramValues` — `{name: {enabled: bool, value: any}}`; a parameter is
  emitted only when `enabled` is exactly `true`

Everything else about the tool — its binary, its inputs and outputs, its
parameter flags — comes from the bundle fetched from the registry, not from the
request.

### Is it up, and is it free

Two questions, two endpoints, because they have different audiences.

`GET /health` (and `HEAD /health`) answers `{"status": "ok"}` and **is the one
route exempt from authentication**, whatever `BIOCHEF_AUTH` is set to. What probes it is an orchestrator,
not a person, and it has no credentials to offer; a liveness check that demanded
a token would turn a mistyped token into a healthy service that looks dead and
gets restarted forever. That is also why it says nothing else — it answers to
whatever can reach the port, so anything beyond "up" would be published to it.
The exemption is matched on the exact method and path, so nothing beneath
`/health` is reachable without credentials, and `POST /health` is still a `401`.
Behind a proxy that sets `root_path` the path will not match and liveness will
ask for a token, which is the direction to fail in.

`GET /capacity` answers the other question and **is authenticated like every
other route**, because every field in it describes this deployment rather than
merely whether it is up. (Under the default `BIOCHEF_AUTH=none` that means
anybody, the same as everything else here — the point is that `/capacity` is
not separately exempt the way liveness is.)

```json
{
  "version": null,
  "authentication": "bearer",
  "runner": "subprocess",
  "slots": {"total": 4, "busy": 2, "free": 2},
  "runs": {"in_flight": 1, "queued": 2, "accepting": true,
           "by_state": {"RUNNING": 1, "QUEUED": 2, "COMPLETE": 7}},
  "retained": {"runs": 10, "cap": 256},
  "datasets": null
}
```

**`slots` is what a hub routes on.** `busy` is read from the slot semaphore
itself, not derived from run states, because `/convert` holds a slot for a whole
synchronous conversion without ever creating a run record — an agent with every
slot busy converting would otherwise report itself entirely free.

`runs.in_flight` is the asynchronous subset of that: the runs whose worker holds
a slot right now, as the worker records it, so the gap between it and
`slots.busy` is exactly the `/convert` calls in progress. It is not read from
the states. A run cancelled while `QUEUED` is `CANCELING` until its turn comes,
and holds no slot meanwhile. A `QUEUED` run is admitted and waiting rather than
executing, so it is reported separately and is not counted as busy. `by_state`
is walked from the run store rather than kept as a tally, so it cannot drift
from what the store holds.

**`runs.accepting` is a separate question from free slots, and free slots do not
answer it.** `BIOCHEF_MAX_RUNS` bounds how many run records are retained, and a
full set of non-terminal ones refuses new work with `503` *even with every
execution slot idle* — reachable with `MAX_RUNS` runs admitted and queued and
nothing executing. An agent can therefore report `free: 4` and refuse
everything, and a hub told only about slots would route work there and get the
refusal. The field answers the admission question directly rather than leaving
a hub to re-derive it from the retention counts.

`version` is whatever `BIOCHEF_AGENT_VERSION` was set to, and `null` when it was
not — a deployment that does not say which commit it is built from reports
nothing rather than something invented. `datasets` is `null` for the same
reason: the plain API has no catalogue of what a site holds, a node's datasets
are its bindings and those are for its data manager's page, not for this route,
and `[]` would read as "this site holds none".

Before this, the only way to discover a saturated agent was to submit work and
be refused with `503`, which is finding out after sending it to the wrong site.

## Running it

```
./run.sh
```

which creates a virtualenv, installs `requirements.txt`, and starts the service
on the FastAPI default port. `snakemake` is one of the pinned requirements, so
nothing else needs installing. It needs Python 3.11, 3.12, 3.13 or 3.14, the
versions CI tests, and refuses to start on any other. On 3.14, `immutables`
0.21 has no wheel, so pip builds it from source and needs a C compiler (gcc or
clang).

Configuration is by environment variable, and `example.env` lists them:

| variable | default | what it does |
|---|---|---|
| `REGISTRY_URL` | `registry.biochef.app` | where tool bundles are pulled from |
| `REGISTRY_USERNAME` | | registry credentials |
| `REGISTRY_PASSWORD` | | |
| `REGISTRY_INSECURE` | `false` | allow a plain-HTTP registry |
| `ORAS_AUTH_BACKEND` | `token` | ORAS authentication backend |
| `BIOCHEF_TOOL_CACHE` | `tool-cache` | where pulled tool bundles are kept between runs |
| `BIOCHEF_DATA_SOURCES` | `upload,spooled,handedover` | permitted input providers; add `localpath` to allow reads under `BIOCHEF_LOCAL_ROOT` |
| `BIOCHEF_LOCAL_ROOT` | | the only directory `localpath` may read from |
| `BIOCHEF_RUN_ROOT` | the system temp directory | where a run's private directory, and a TES task's, is created. A node, and its TES listener, do not start without it, and it has to be a directory that already exists. Set it to a directory of the agent's own: only there are the directories a restart of the agent or of the TES listener left behind found and removed |
| `BIOCHEF_RUN_TIMEOUT` | `900` | seconds before a run's whole process group is killed |
| `BIOCHEF_PROFILE` | *(unset)* | a named starting point: `dev`, `server` or `tre` |
| `BIOCHEF_AUDIT_LOG` | *(unset)* | path to an append-only JSONL audit trail; unset writes none. Required by the [UI](#the-page-for-a-nodes-data-manager) |
| `BIOCHEF_DB_URL` | `sqlite:////var/lib/biochef/agent.db` | the node's database, see [The node's store](#the-nodes-store) |
| `BIOCHEF_NODE_SIGNING_KEY` | | path of the node's Ed25519 private key, see [The node's keys](#the-nodes-keys) |
| `BIOCHEF_NODE_ENCRYPTION_KEY` | | path of the node's X25519 private key |
| `BIOCHEF_NODE_NAME` | | this node's name, required by the UI |
| `BIOCHEF_FEDERATION_KEY` | | path of the PEM public key that signs the site list |
| `BIOCHEF_COORDINATOR_URL` | *(unset)* | the coordinator's agent API (https), polled over mTLS; with it the node fetches studies, acceptances, workflows and tasks and posts its decisions |
| `BIOCHEF_COORDINATOR_CLIENT_CERT`, `BIOCHEF_COORDINATOR_CLIENT_KEY` | | the node's certificate and its key, required with `BIOCHEF_COORDINATOR_URL`, see [The node's certificate](#the-nodes-certificate) |
| `BIOCHEF_COORDINATOR_CA` | the public authorities this machine trusts | PEM file of the authority that checks the coordinator's certificate, in place of them |
| `BIOCHEF_COORDINATOR_POLL_SECONDS` | `30` | how often the coordinator is polled, in seconds, at least 1; the coordinator may ask for a longer wait, up to 300; three intervals with no success shows it as offline |
| `BIOCHEF_EGRESS_MODE` | | `airlock` or `manual`, required by the UI, and what makes an agent a node, see [Egress](#egress) |
| `BIOCHEF_DATASET_BINDINGS_FILE` | | YAML file of dataset bindings, locked on the page |
| `BIOCHEF_DATASET_BINDINGS_FROM_UI` | `false` | allow bindings to be made on the page |
| `BIOCHEF_MEMBER_TOKEN` | | `none`, `request` or `own`, required on a node and in `python -m node.keys export`: whether the node needs a member's LS Login token, and keeps one of its own, see [Member tokens](#member-tokens) |
| `BIOCHEF_LS_LOGIN_ISSUER` | | LS Login issuer URL, for checking members' ID tokens and reading a member's Passport with the token in their request |
| `BIOCHEF_EDITOR_CLIENT_ID` | | the editor's LS Login client id, the audience of those ID tokens |
| `BIOCHEF_LS_LOGIN_CLIENT_ID` | | the node's own LS Login client, for exchanging a member's token for one the node keeps (`own` mode) |
| `BIOCHEF_LS_LOGIN_CLIENT_SECRET_FILE` | | file holding that client's secret, readable by its owner only; never the secret itself in the environment |
| `BIOCHEF_TOKEN_RENEW_EVERY` | `2160000` (25 days) | `own` only: renew the node's own LS Login token for a member when it is older than this, in seconds; below LS Login's 31 days |
| `BIOCHEF_COORDINATOR_OUTBOX_DIR` | *(unset)* | until the coordinator client exists: a folder where released results are written, one JSON file per request (tre-simulation); documents come in with `python -m node.deliver` |
| `BIOCHEF_REMS_URL` | *(unset)* | REMS base URL (https). With it, the node applies in each member's name, once per study version, and reads the DAC's decision there, and the page takes `dac_confirmed` from the proposer's application instead of a tick. A rejected or closed application is final for that version: the way back is a new version |
| `BIOCHEF_REMS_API_KEY_FILE` | | file (owner-only) holding the node's REMS API key. Its bot user has the user-owner role, to create each member's REMS user, so it can also change users; its allow list covers applying, reading and creating users, never approving or closing. Required with `BIOCHEF_REMS_URL`, never in the environment |
| `BIOCHEF_REMS_BOT_USER` | | the REMS user that key belongs to; required with `BIOCHEF_REMS_URL` |
| `BIOCHEF_REMS_ACCEPT_LICENSES` | `false` | `true` accepts every REMS license of an application in the member's name, **for test setups only**: nobody showed the member those terms. Off, an application with licenses stays a draft that the member finishes in REMS |
| `BIOCHEF_SDA_URL` | | the GDI starter kit archive's download service, for `sda` dataset bindings; https |
| `BIOCHEF_SDA_INSECURE_HTTP` | `false` | `true` allows an http `BIOCHEF_SDA_URL`, only for a private network such as tre-simulation's; the member's token travels in the clear |
| `BIOCHEF_UI_HOST` | `127.0.0.1` | interface the UI binds to |
| `BIOCHEF_UI_PORT` | `8081` | UI port |
| `BIOCHEF_UI_IDENTITY` | | `header` or `dev`, no default, see [The page for a node's data manager](#the-page-for-a-nodes-data-manager) |
| `BIOCHEF_UI_IDENTITY_HEADER` | | header carrying the user name, required with `header` |
| `BIOCHEF_UI_TRUSTED_PROXIES` | | comma separated CIDRs allowed to set that header, required with `header` unless `BIOCHEF_UI_SOCKET` is set |
| `BIOCHEF_UI_SOCKET` | | unix socket the UI listens on instead of `BIOCHEF_UI_HOST` and `BIOCHEF_UI_PORT`, `header` only; whoever can open it is the proxy |
| `BIOCHEF_UI_DEV_USER` | | fixed user, required with `dev` |
| `BIOCHEF_POLICY_ENGINE_URL` | | where "Open Policy Engine" points; unset hides the link |
| `BIOCHEF_KEEP_WORKSPACE` | `false` | leave a run's directory behind, for debugging |
| `BIOCHEF_MAX_UPLOAD_BYTES` | `536870912` | largest request body accepted, in bytes |
| `BIOCHEF_MAX_RUNS` | `256` | maximum run records retained for polling |
| `BIOCHEF_MAX_LOG_BYTES` | `1048576` | retained bytes per run-wide stream and shared budget per node-log stream, tail first |
| `BIOCHEF_KEEP_OUTPUTS` | `3600` | seconds a finished run's outputs stay fetchable; `0` deletes them at once |
| `BIOCHEF_MAX_RETAINED_RUNS` | `32` | how many finished runs may keep outputs on disk |
| `BIOCHEF_MAX_CONCURRENT_RUNS` | `4` | execution slots shared by `/runs` and `/convert`; admitted `/runs` jobs wait in `QUEUED` |
| `BIOCHEF_AGENT_VERSION` | *(unset)* | what this deployment reports as its version at `/capacity`; `null` when unset |
| `BIOCHEF_AUTH` | `none` | who may call it: `none` or `bearer` |
| `BIOCHEF_AUTH_TOKEN` | | the shared token, required when `BIOCHEF_AUTH=bearer` |
| `BIOCHEF_CORS_ORIGINS` | *(unset)* | browser origins allowed to call the agent, comma separated; unset sends no CORS headers |
| `BIOCHEF_PASSPORT_ISSUER` | *(unset)* | the issuer whose passports are accepted, when `BIOCHEF_AUTH=passport` |
| `BIOCHEF_PASSPORT_AUDIENCE` | *(required)* | the audience a passport must name; `any` to accept tokens minted for other services |
| `BIOCHEF_PASSPORT_JWKS_URL` | *(discovered)* | override the issuer's published key set URL |
| `BIOCHEF_PASSPORT_USERINFO_URL` | *(discovered)* | override the issuer's published UserInfo endpoint |
| `BIOCHEF_PASSPORT_VISA_ISSUERS` | *(unset)* | comma-separated issuers whose visas count |
| `BIOCHEF_PASSPORT_VISA_JWKS` | *(unset)* | `issuer=url,…`: where an issuer without OIDC discovery keeps its keys, such as REMS at `/api/jwk`; tried before discovery. A visa's own `jku` is never used |
| `BIOCHEF_PASSPORT_REQUIRE_VISA` | *(unset)* | a visa type a caller must hold to be let in |
| `BIOCHEF_PASSPORT_REQUIRE_VISA_VALUE` | *(unset)* | the exact value that visa must carry |
| `BIOCHEF_PASSPORT_VISA_MAX_AGE` | *(unset)* | on a node in `request` or `own`, the oldest visa accepted for a request, in seconds from its `asserted` time; required there, no default |
| `BIOCHEF_RUNNER` | `subprocess` | how a workflow executes: `subprocess`, `apptainer`, `singularity`, `podman` or `tes` |
| `BIOCHEF_REQUIRE_NETWORK_ISOLATION` | `true` | refuses to start with a runner the agent does not itself keep off the network; `false` turns that off and is audited at start, see [What each runner guarantees](#what-each-runner-guarantees) |
| `BIOCHEF_NETWORK_PROBE` | *(unset)* | `host:port` the agent can reach and a step must not, tried by the network check at start |
| `BIOCHEF_PODMAN_MODE` | | `rootless` or `rootful`, required with `podman`, see [Running it](#running-it) |
| `BIOCHEF_PODMAN_SELINUX` | | `disable` or `keep`, required with rootless `podman` |
| `BIOCHEF_STEP_PIDS` | | the most processes a step may have, required with rootless `podman` |
| `BIOCHEF_STEP_MEMORY` | | the most memory a step may use, such as `4g`, with no swap past it, required with rootless `podman` |
| `BIOCHEF_PODMAN_HELPER` | | the absolute path of the installed `podman-step-root`, required with rootful `podman` |
| `BIOCHEF_TES_URL` | | base URL of the TES server, required with `tes`: https, or http to this host only |
| `BIOCHEF_TES_IMAGE` | | the image every step runs in, by digest (`repository@sha256:<64 hex>`), required with `tes` |
| `BIOCHEF_TES_AUTH` | | `bearer`, `basic` or `none`, required with `tes` |
| `BIOCHEF_TES_TOKEN_FILE` | | the absolute path of a file (mode 0600) holding the bearer token, required with `bearer` and refused with the others |
| `BIOCHEF_TES_USER` | | the user of the server's basic authentication, required with `basic`: letters, digits and `. _ @ -`, no colon |
| `BIOCHEF_TES_PASSWORD_FILE` | | the absolute path of a file (mode 0600) holding that user's password, required with `basic` |
| `BIOCHEF_TES_CA` | | the absolute path of a CA bundle for the server's certificate, optional |
| `BIOCHEF_TES_STAGING` | | a directory of the agent's, which the server can read and write, required with `tes` |
| `BIOCHEF_TES_HELPER` | | the absolute path of the installed `tes-step-root`, required with `tes` |
| `BIOCHEF_TES_ISOLATION` | | `attested` or `none`, required with `tes`: the operator's statement about the server, see [The TES runner](#the-tes-runner) |
| `BIOCHEF_TESAPI_TOKENS` | | the absolute path of a file (mode 0600) of `name sha256:<hex>` lines, one per caller of the TES API; required by `python -m tesapi` |
| `BIOCHEF_TESAPI_IMAGES` | | comma-separated images by digest a TES task may name; required by `python -m tesapi` |
| `BIOCHEF_TESAPI_READ_DIRS` | | comma-separated absolute directories a TES task may read its inputs from, through `file://`; required by `python -m tesapi` |
| `BIOCHEF_TESAPI_WRITE_DIRS` | | comma-separated absolute directories a TES task may write its outputs to; required, and may share no directory with `BIOCHEF_TESAPI_READ_DIRS`, or the listener does not start |
| `BIOCHEF_TESAPI_DIRS` | | removed. If set, `python -m tesapi` refuses to start and says to use the two above |
| `BIOCHEF_TESAPI_HOST` | `127.0.0.1` | the interface the TES API listens on; anything else needs TLS |
| `BIOCHEF_TESAPI_PORT` | `8082` | the TES API's port |
| `BIOCHEF_TESAPI_TLS_CERT`, `BIOCHEF_TESAPI_TLS_KEY` | | certificate and key files, both or neither, required off this host |
| `BIOCHEF_TESAPI_MAX_CONCURRENT` | `1` | how many TES tasks run at once, apart from the agent's own runs |
| `BIOCHEF_TESAPI_MAX_QUEUED` | `16` | how many wait for a slot; another gets 503 |
| `BIOCHEF_TESAPI_MAX_BYTES` | `1073741824` | the most a task may copy in and out together |
| `BIOCHEF_TESAPI_TIMEOUT` | `900` | seconds a task may run |
| `BIOCHEF_CONTAINER_IMAGE` | `docker://debian:stable-slim` | image each step runs in, under the `apptainer` runner |
| `BIOCHEF_APPTAINER_BINARY` | | the absolute path of the apptainer or SingularityCE binary, required with `apptainer` and `singularity` |
| `BIOCHEF_APPTAINER_CACHE` | `apptainer-cache` | where pulled container images are kept between runs |
| `BIOCHEF_APPTAINER_ARGS` | `--contain --cleanenv --net --network none` | extra flags for apptainer itself |
| `BIOCHEF_TOOL_CATALOG` | `required` | `required` or `off`: whether every tool is resolved through the signed catalog |
| `BIOCHEF_CATALOG_PUBLIC_JWK` | *(the web app's key)* | the catalog's EC P-256 public key, as JSON, for a registry with its own catalog key |
| `BIOCHEF_CATALOG_PACKAGE` | `biochef-plugins-index` | the repository the catalog is published under |
| `BIOCHEF_SIGNING_MODE` | `off` | `off`, `warn`, or `strict` — whether a bundle must be signed to run |
| `BIOCHEF_SIGNING_POLICY` | *(unset)* | path to the Hub's `biochef.signing-policy.v1` document |
| `BIOCHEF_COSIGN` | `cosign` | the cosign executable to verify with |
| `BIOCHEF_SLSA_VERIFIER` | `slsa-verifier` | the SLSA Verifier executable to verify official provenance with |

`BIOCHEF_AUTH` defaults to `none`, which means **any caller that can open a
socket to this service can make it execute tool binaries**. That is a reasonable
default on a laptop and the wrong one anywhere else. `bearer` requires
`Authorization: Bearer <token>` matching `BIOCHEF_AUTH_TOKEN`; a shared secret is
not identity -- every holder is the same caller -- but it is the difference
between an open endpoint and a closed one. Selecting `bearer` without a token
stops the service from starting rather than letting it run with a token nobody
has to guess.

`BIOCHEF_CORS_ORIGINS` lets a page on another origin — the editor — read the
agent's responses. It is unset by default, which sends no CORS headers. Name
each origin exactly as a browser sends it, `scheme://host[:port]` with no path
or trailing slash; `*` and anything else that is not an origin stop the service
from starting. Without it, a browser calling `/convert` still sends the request
and the agent still runs the workflow — only the response is withheld from the
page. CORS is not access control: a request from an unlisted origin is still
served, the browser only hides the reply. Who may run anything is decided by
`BIOCHEF_AUTH`.
Set `BIOCHEF_CORS_ORIGINS` only for the standalone stack, where the editor
calls a local agent itself. A node in a TRE leaves it empty: there the editor
talks only to the coordinator, never to an agent.

**The audit trail records a caller only when the provider says its return names
one.** Every provider has to declare that, and one that does not stops the
service from starting — alongside the empty token and the unknown provider
name. There is deliberately no default: `bearer` returns a marker every holder
of the secret presents, and writing that into the trail's `caller` field would
read as a name to whoever opens the log years later; but a provider added later
that *does* carry identity and merely forgot to declare would have its callers
silently dropped instead, which is the worse of the two and the one nothing
would notice. So "we do not know who" stays a recorded fact about the
deployment rather than a gap in the log.

`BIOCHEF_DATA_SOURCES` decides which input providers are enabled. It defaults to
`upload,spooled,handedover`: direct bytes, the synchronous route's request spool,
and the asynchronous route's Agent-owned temporary copy. Adding `localpath`
enables a source that reads a file already on the agent's host, under
`BIOCHEF_LOCAL_ROOT`, which is the ordinary case inside a TRE where the data is
already on the machine; no route of the API lets a caller name such a file. On a
node, a binding of type `localpath` names a folder under the same root, and a
request's run reads that folder's files through the request's own source.
Existing `upload`-only configurations need `spooled` and `handedover` to use
these HTTP routes.
With an `upload`-only configuration, a submitted `/runs` workflow reaches `EXECUTOR_ERROR` because `handedover` is disabled, and an output download returns HTTP 409. Check `GET /runs/{run_id}` for the underlying error.

Raw output downloads from `/runs/{run_id}/outputs/{node_id}/{handle}` are
available only after the run reaches `COMPLETE`; other states return HTTP 409.
Status responses still include base64 outputs.

**`localpath` requires `BIOCHEF_LOCAL_ROOT` to be an existing directory,** and
refuses to start without it.
The client chooses the path, so a source that could read anywhere would be an
arbitrary-file-read with a workflow engine attached: a workflow naming
`/etc/shadow` as an input would have it copied into a workspace and returned as a
tool's output. Paths are resolved before being checked against the root, so a
symlink inside it pointing outward is refused too.

The root and its parent directories must not be modifiable by untrusted users
or tools: validation and opening are separate operations. This provider does
not enforce filesystem permissions or prevent changes between those operations.

## Profiles

There are more settings here than anyone configures correctly from scratch, and
the two that decide how exposed a run is both default to the unguarded option.
`BIOCHEF_PROFILE` names a starting point:

| profile | for | authentication | tools run | tool signatures |
|---|---|---|---|---|
| `dev` | a laptop | none | on the host | not checked (the default) |
| `server` | somewhere other people can reach | bearer token | in a container, with `BIOCHEF_APPTAINER_ARGS` at its default | `strict` |
| `tre` | a trusted research environment | bearer token | in a container, with `BIOCHEF_APPTAINER_ARGS` at its default | `strict` |

A profile sets **defaults**. Anything already in the environment — including
anything in `.env` — wins, because a configuration system that silently discards
what an operator explicitly set is worse than one that makes them set more.

A profile covers the agent's API process only. The data manager's page
(`python -m ui`) reads its own settings and ignores `BIOCHEF_PROFILE`.

That means a profile can be undone by a stray variable, so startup prints what
actually took effect and names every setting the profile did not get to decide:

```
Profile 'tre':
  BIOCHEF_KEEP_WORKSPACE=false
  BIOCHEF_RUNNER=apptainer
  BIOCHEF_SIGNING_MODE=strict
  REGISTRY_INSECURE=false
  BIOCHEF_AUTH=none   (profile asks for bearer; the environment already set this and wins)
  which means:
    - this service will answer anybody who can reach it
  egress is expected to be restricted to, from the settings that took effect:
    - the OCI registry registry.biochef.app, for tool bundles and the signed catalog
    - Sigstore, which cosign and slsa-verifier may reach for its trust root and transparency log when they check a keyless signature
  which this service states and does NOT enforce.
```

Selecting `tre` and having authentication off is something you might genuinely
want and something you might do by accident. Those are indistinguishable unless
startup says so.

The **which means** lines are the point. `BIOCHEF_AUTH=none` only repeats the
value you already typed; what you need to know is that it means this service
answers anybody. Those lines are read from what actually took effect, not from
what the profile asked for — so the example above says the service is open even
though it says `tre` two lines earlier, which is exactly the situation worth
seeing.

`strict` signing fails closed: without cosign, slsa-verifier or a policy that
loads, every tool is refused. So startup says what is missing before the first
run finds out:

```
  BIOCHEF_SIGNING_MODE=strict is missing what it needs, so every tool will be refused:
    - cosign cannot be found (BIOCHEF_COSIGN)
    - slsa-verifier cannot be found (BIOCHEF_SLSA_VERIFIER)
    - BIOCHEF_SIGNING_POLICY is not set, and verification cannot be done without the identities to verify against
```

### `server` and `tre` are currently identical

Not an oversight. Both run only bundles with a signature the policy accepts, and
with the settings this service has today there is nothing further to tighten for
a TRE; what distinguishes it is the egress statement below, which nothing here
enforces. A test asserts `tre` is never *weaker* than
`server`, because the tempting way to differentiate them later is to relax
something in `server`.

An unrecognised profile name refuses to start rather than falling back to a
default nobody chose.

### What `tre` does not do

`tre` states the egress it expects and **does not enforce it**. The list is read
from the settings that took effect and names only what this build contacts:

- the registry named by `REGISTRY_URL`, for tool bundles and the signed catalog;
- with `BIOCHEF_AUTH=passport`, the passport issuer (and `BIOCHEF_PASSPORT_JWKS_URL`
  or `BIOCHEF_PASSPORT_USERINFO_URL` if set) and each issuer in
  `BIOCHEF_PASSPORT_VISA_ISSUERS`;
- on a node, each that is set: the coordinator (`BIOCHEF_COORDINATOR_URL`), LS Login
  (`BIOCHEF_LS_LOGIN_ISSUER`), REMS (`BIOCHEF_REMS_URL`) and the archive
  (`BIOCHEF_SDA_URL`);
- while signatures are checked (`strict` or `warn`), Sigstore: as cosign is called
  today, checking a keyless signature may reach its trust root and transparency
  log, so a TRE that blocks Sigstore has every tool refused under `strict`.

Enforcement at this stage is an external proxy, a systemd unit or a network policy. The
profile exists so whatever does enforce it has a written list to be checked
against; a Python dictionary does not constrain outbound traffic, and
documentation implying otherwise would be the dangerous kind.

## The settings that decide isolation

Three more decide how isolated a run is, and are worth reading twice before
changing.

`BIOCHEF_RUNNER` defaults to `subprocess`, which runs every step **on the host,
as the user this service runs as**. `apptainer` runs each step in a container
instead. The container is the boundary between an untrusted tool binary and the
machine, so on any deployment holding data that matters, `apptainer` is the
setting you want.

`BIOCHEF_TOOL_CATALOG` defaults to `required`: a workflow names a package, and
the Hub's signed catalog decides which manifest that is. The catalog is fetched
from the registry, its ES256 signature checked against the same key the web app
pins, and every reference resolved to the catalog's digest before anything is
fetched. A bare package name, `latest` or the catalog's version all resolve to
it. Any other tag, a digest the catalog does not list, or a package it does not
contain is refused. The exception is `strict` signing: an exact digest of a
package the catalog lists runs if its own signature, SBOM and provenance verify,
so that a workflow pinned to an older version survives a republish. A version
dropped from the catalog stays runnable that way while its signature is valid.
A catalog older than one this service has already accepted is refused too, and
the newest sequence is recorded next to the tool cache. A tag is a name anyone who
can write to the registry can move; the catalog is not. `off` sends references
to the registry as written, for a development registry that has no catalog.

`BIOCHEF_SIGNING_MODE` defaults to `off`, which is what this service did before
it could verify anything and is named so that it reads as a decision. The Hub
signs and attests every bundle it publishes; `strict` makes a bundle that does
not carry a signature this policy accepts refuse to run, which is what a TRE
needs. `warn` verifies and reports but runs anyway, which is how you find out
what your catalogue actually looks like before switching it on.

`strict` fails closed in every direction: no cosign on `PATH`, no policy, an
unreadable policy, a reference outside the policy's own registry prefix, or a
manifest whose digest could not be established are all refusals. A verification
step that passes when it could not run is worse than none, because it is
believed.

In `strict`, the reference must be an immutable digest. The catalog supplies
it; with the catalog `off`, the caller must. The Agent also
checks the CycloneDX and SLSA evidence against the files it executes.
Cosign and SLSA Verifier must be installed in the Agent's environment; the Agent
does not download them at runtime. `warn` reports failed checks and
continues, while `off` preserves the previous local-development behaviour.

`BIOCHEF_CONTAINER_IMAGE` must carry a scheme — `docker://`, `oras://`,
`library://`, `shub://`, `http://`, `https://` — or be an absolute path to a
`.sif`. A value without one is not a registry reference to snakemake; it is a
local image *file*, resolved against the run's own directory. The service
refuses to start rather than let a typo mean that. The image also has to contain
`bash`, because snakemake runs each rule as `bash -c` inside it.

**Pin it by digest on anything long-lived.** The default is a moving tag, and
snakemake caches a pulled image under the md5 of the *reference string* and
skips the pull whenever that file already exists. So `docker://debian:stable-slim`
is fetched once and then never revalidated: the tag moves, the cached image does
not, and base-image security updates never arrive. A digest —
`docker://debian@sha256:…` — makes the reference change when the image does,
which is the only way that cache invalidates. Deleting `apptainer-cache/` forces
a re-pull in the meantime.

`BIOCHEF_RUNNER=podman` runs each step with podman instead, through the `podman-step` script, which Snakemake uses as the shell for its rules. It needs a `docker://` image. Its steps have `--network=none`, a fixed choice with no setting, no capabilities, `no-new-privileges`, a read-only root filesystem with a fresh `/tmp`, limits on processes and memory with no swap past the memory limit, and only the run's workspace mounted. A container that a killed run leaves behind is removed afterwards. The agent refuses to start as root with this runner.

`BIOCHEF_PODMAN_MODE` must be set, with no default:

- `rootless` runs podman as the agent's user, and each step keeps that user. `BIOCHEF_PODMAN_SELINUX`, `BIOCHEF_STEP_PIDS` and `BIOCHEF_STEP_MEMORY` are required.
- `rootful` is for a host where podman runs as root, such as Debian 11's podman 3.0.1. Under root, `--userns=keep-id` does not keep the agent's user: it becomes the host's user namespace with uid 0, so a step would run as root on the host. The agent still does not run as root. It calls `podman-step-root` through one sudo rule, and each step runs as a dedicated user, never root and never the agent's own.

For `rootful`:

1. Make a group for the steps and put the agent's user in it, and pick a user id for the steps that is neither root nor the agent's. It needs no account.
2. Install `podman-step-root` owned by root, in a directory owned by root, neither writable by anyone else:
   `install -o root -g root -m 0755 podman-step-root /usr/local/libexec/biochef-agent/podman-step-root`
3. Write `/etc/biochef-agent/podman-step.conf`, owned by root and writable only by root, in a directory that is too. The path is fixed in the script. Every key is required, and an unknown or repeated one stops it:

   ```
   RUN_ROOT=/var/lib/biochef/runs
   STEP_UID=1601
   STEP_GID=1600
   IMAGE=docker://debian:stable-slim
   PIDS=256
   MEMORY=4g
   SELINUX=disable
   ```

   `RUN_ROOT` must be the agent's `BIOCHEF_RUN_ROOT`, a directory the agent owns, and `IMAGE` its `BIOCHEF_CONTAINER_IMAGE`. Under rootful podman this file decides the user, the image, the limits and SELinux. The agent reads it to check that its own settings agree and refuses to start if they do not, so leave `BIOCHEF_PODMAN_SELINUX`, `BIOCHEF_STEP_PIDS` and `BIOCHEF_STEP_MEMORY` unset or equal to it.
4. Allow the agent's user exactly that script, and nothing else, in sudoers, then set `BIOCHEF_PODMAN_HELPER` to the same path:
   `biochef ALL=(root) NOPASSWD: /usr/local/libexec/biochef-agent/podman-step-root`
5. Install `catatonit` if the distribution has it only as a recommendation of podman, as Debian 11 does: the steps run with `--init`.

The script runs a workspace only if it is a directory directly under `RUN_ROOT`, named by no symlink, owned by the agent's user and in the steps' group. Before a run, the agent puts the workspace in that group and gives the group the owner's permissions. Snakemake and the steps then run with umask `007`, so what they write stays readable by the agent and by nobody else. After a run, the script removes the run's containers and gives everything in the workspace back to the agent's user, whatever modes a step left, so the agent can delete it. CI sets this up in a Debian 11 container with its podman 3.0.1 and checks it for real: the sudo rule, the script's refusals, and from inside a step the user, the read-only root, the limits, a memory overrun, the network and another run's directory (`ci/podman-rootful.sh`).

`BIOCHEF_PODMAN_SELINUX`, or `SELINUX` under rootful, must be set, because the right value depends on the host:

- `disable` runs each step with `--security-opt=label=disable`: no SELinux separation for the container, and the workspace mount works without relabelling anything. The other confinements stay: no network, no capabilities, `no-new-privileges`, the read-only root, the limits, the step's user and only the run's workspace mounted.
- `keep` leaves podman's SELinux labelling on, so a step runs confined as `container_t`. The workspace is not relabelled, so on a host with SELinux enforcing, the directory runs are made in (`BIOCHEF_RUN_ROOT`) has to carry a label containers may use, such as `container_file_t`, or every step fails with permission denied. On a host without SELinux it changes nothing.

### The TES API

`python -m tesapi` is a listener of its own that lets the TRE's workflow engines send the node a GA4GH TES task: one command in one image, with files in and out. It is not part of the agent's API. The agent's API serves federations and editors, this serves the TRE's own tools, and the two share no credential, queue, slot or port. It keeps its tasks, and its place as the one listener of the database, in two tables of the node's database and opens no other. It is for a TRE that already has a workflow engine speaking TES, such as Nextflow's TES executor, and wants the node to run what it sends under the node's own guarantees.

It refuses first:

- **Every route needs a token, service-info included.** `Authorization: Bearer <token>`, compared against the SHA-256 in `BIOCHEF_TESAPI_TOKENS`, so a copy of that file is not a way in. `python -m tesapi token <name>` makes a token, shows it once, and prints the line to add. There is no setting that turns authentication off, and `/docs` and `/openapi.json` do not exist. The listener starts without `BIOCHEF_AUDIT_LOG` or any list below set: none has a default. Listening on anything but this host needs `BIOCHEF_TESAPI_TLS_CERT` and `BIOCHEF_TESAPI_TLS_KEY`.
- **Only listed images.** A task runs only an image in `BIOCHEF_TESAPI_IMAGES`, each `repository@sha256:<digest>`. A tag, another digest, or a second executor is refused. The runner has to be able to run them: rootful podman runs only the image in its configuration file, and `subprocess` runs none, so the listener does not start with them.
- **Only listed directories, and only through `file://`.** Inputs are read from `BIOCHEF_TESAPI_READ_DIRS` and outputs written to `BIOCHEF_TESAPI_WRITE_DIRS`, two lists that may share no directory: the same place, or one inside the other, and the listener does not start. So nothing a task wrote can be read back as an input, and nothing it read can be overwritten. Any other URL scheme is refused. A path is accepted only if it is already what it says: normal, absolute, behind no symlink. Do not list a directory that anyone the operator does not trust can write to, because a path can be swapped between the check and the copy.
- **Never the node's own data.** The listener does not start if a listed directory contains, or lies inside, `BIOCHEF_LOCAL_ROOT` (where studies' datasets are bound), `BIOCHEF_RUN_ROOT`, the audit log, the database file, the node's keys, `BIOCHEF_TES_STAGING`, the token and TLS files, or the apptainer cache. Each task is checked against the same list again. A task has no way to name a dataset binding, because the listener never reads them.
- **Nothing of the caller's goes into the step.** `env`, `stdin`, `stdout`, `stderr`, `volumes` and `resources` are refused, not ignored, as is anything the listener does not understand. The command is a list of arguments, written into the step as one quoted command.

Then it runs the task like any other step. The task becomes a Snakefile with one rule and goes through `BIOCHEF_RUNNER`, the same runner and image mechanism as a federated step, so its network, filesystem and environment guarantees are that runner's, and `BIOCHEF_REQUIRE_NETWORK_ISOLATION` is applied to the listener too. At start it records `node.runner.isolation_not_required` if that rule is off, and runs the same network check as the agent. The task runs in a workspace of its own, which is removed. Paths in a task are `/work/<file>`: the command runs in the workspace, so `/work/x` and `x` are the same file, and an argument that starts with `/work` is written as the workspace's path. A path inside a shell script in an argument is not.

Its queue and slots are its own: `BIOCHEF_TESAPI_MAX_CONCURRENT` run at once, `BIOCHEF_TESAPI_MAX_QUEUED` wait, and the next gets 503 with `Retry-After`. They are separate from the agent's `BIOCHEF_MAX_CONCURRENT_RUNS` and from the requests the coordinator sends, though not from the machine's CPU and memory.

What TES asks for and this does not do: `exit_code` is Snakemake's, not the tool's, so any failure is 1 and the tool's own message is in `stderr`; logs arrive when the task ends; a caller sees only its own tasks; the newest 1000 are kept in the database (`tes_task`, migration 0007, and `tes_listener`, migration 0008, so run `python -m store migrate` first or the listener refuses to start), with the URLs and not the inline content of their inputs, and one that was queued or running when the listener stopped is read back as `SYSTEM_ERROR` with the reason in `system_logs` and an audit event, because nothing of it is left to finish; one listener holds a database at a time: a second one started against it refuses to start and says which pid on which host holds it, because starting would end the first one's running tasks. The first renews a lease in `tes_listener` every 10 seconds and gives it up when it stops cleanly; one that was killed is replaced after 30 seconds without a renewal, and the replacement records `tes.lock.acquired` with whom it replaced. A listener that finds its place taken, or cannot reach the database for most of the lease, stops taking tasks, cancels the ones it has and records `tes.lock.lost`. Listeners on different machines that share a database need clocks that agree to a few seconds; a `DIRECTORY` output is merged into the destination, replacing plain files and refusing anything else.

The audit trail gets, with `"source": "tes"`: `tes.start`, `tes.task.created` (the image, the URLs and a SHA-256 of the command, never the arguments, which can hold secrets), `tes.task.state` at every state, `tes.task.refused` and `tes.auth.refused`. The last is written at most once a second, with the count of those it did not write. If the trail cannot be written the task is refused with 503.

### What each runner guarantees

Each runner says, for every step, whether the agent keeps it off the network, whether it sees only its workspace and image, and whether it inherits the agent's environment. Each is `enforced` (the agent applies it to every step, and a step it cannot apply it to fails), `attested` (the operator says the backend applies it, and the agent cannot check) or `none`. The Node screen shows the three.

| Runner | Network | Filesystem | Environment |
|---|---|---|---|
| `subprocess` | none | none, the host's | none, inherited |
| `apptainer`, `singularity` | enforced with `--net --network none` in `BIOCHEF_APPTAINER_ARGS`, the default | enforced with `--contain` or `--containall` | enforced with `--cleanenv` or `--containall` |
| `podman` | enforced | enforced | enforced |
| `tes` | attested, if the operator says so | attested, if the operator says so | enforced |

`BIOCHEF_REQUIRE_NETWORK_ISOLATION` is on unless set to `false`. On, the agent and the page refuse to start with a runner whose network guarantee is not `enforced`: `subprocess`, `apptainer` with the isolation flags removed, and any runner that only attests it. An attested isolation does not count, because the rule is for the case where nobody checks. So the default runner, `subprocess`, needs `BIOCHEF_REQUIRE_NETWORK_ISOLATION=false`, for development or a host with no container runtime. That choice is explicit, and the API process records it at every start as `node.runner.isolation_not_required` in the audit trail, with the runner it let in.

At start, the API process runs one step through a runner whose network guarantee is `enforced`, the way every step runs. The step counts the IPv4 routes and IPv6 addresses on anything but loopback, read from its own network namespace, which must be none. With `BIOCHEF_NETWORK_PROBE=host:port`, the agent first connects to it itself, and the step then tries to as well, which must fail. Without the probe, only the interfaces are checked. The result goes to the audit trail as `node.runner.network_check` and, on a node, to the Node screen. If the step finds the network, the agent does not start. This catches a host where the isolation flag is accepted and has no effect.

`BIOCHEF_RUNNER=singularity` is the same runner with SingularityCE, for a host that has it and not apptainer. The flags and `BIOCHEF_APPTAINER_ARGS` are the same. Both runners need `BIOCHEF_APPTAINER_BINARY`, the absolute path of the binary, with no default. Snakemake has no setting for it: it runs `apptainer` if one is on `PATH` and `singularity` otherwise, and apptainer's packages install a `singularity` that is apptainer. So the agent checks what the binary says it is (`apptainer version` or `singularity-ce version`) and refuses to start on a mismatch. It then puts a link to it, named `apptainer`, first on Snakemake's `PATH`, in a directory of its own.

With `--net --network none`, SingularityCE makes the network namespace and sets nothing up in it. A user who is not root may always ask for that network, and no other one unless `singularity.conf` allows it. The `.deb` installs a setuid starter. With `allow setuid = no` in `singularity.conf`, SingularityCE uses unprivileged user namespaces instead, which on Ubuntu 24.04 its AppArmor profile allows. CI runs the parity workflow and the network check through it both ways, as a user that is not root.

`BIOCHEF_APPTAINER_ARGS` defaults to `--contain --cleanenv --net --network none`. The last two give each step a network namespace with only loopback in it, so a tool cannot send data anywhere. On a host where apptainer refuses them the run fails, because carrying on with the network would be the worse outcome. Without `--contain`, apptainer binds the host's `/tmp` into the container, and that is where a run's directory lives unless `BIOCHEF_RUN_ROOT` says otherwise. Without it, a containerised tool is walled off from `/usr` and `/etc` while still able to read **every other run's data**. Without `--cleanenv`, the tool process also inherits the Agent's environment. Emptying this variable turns both protections off deliberately.

### The TES runner

`BIOCHEF_RUNNER=tes` sends each step to a GA4GH Task Execution Service that already exists, such as Funnel, as one task. Snakemake stays on the host and uses the `tes-step` script as the shell its rules run under, as `podman-step` is for podman. The agent keeps what it can check for itself:

- **The image is only ever given by digest.** `BIOCHEF_TES_IMAGE` must be `repository@sha256:<64 hex digits>`, with no scheme. A tag can point to another image tomorrow, and the agent refuses one. The image needs `bash`, `find`, `sha256sum`, `sort`, `comm` and `cp`, which the Debian image used in CI has.
- **The task holds nothing of the agent's.** It is built from the step's command and the image alone: no `env`, no credential, no stdin. The server's credential is in a file only the agent's user can read, `BIOCHEF_TES_TOKEN_FILE` for a bearer token, or `BIOCHEF_TES_USER` and `BIOCHEF_TES_PASSWORD_FILE` for basic authentication, and travels only in the `Authorization` header. A redirect is not followed, and the agent's proxy settings are not used, so the credential goes to the configured server and nowhere else. Neither the token nor the password is ever in the task, and the step is given the path of the file, not what is in it. The URL must be https, or http to this host.
- **The server is shown a copy.** Each step gets a directory of its own, `BIOCHEF_TES_STAGING/<run>/<step>/in`, with a copy of the run's workspace except `Snakefile` and `.snakemake`. A link or a special file in the workspace stops the step, because a server running as root would follow it. The task sees the copy at `/in`, read-only because Funnel mounts every input so, copies it to a scratch directory of its own, runs the step there, and writes what the step changed to `/out`, the one directory it may write. On the server, allow `file://` for that directory only.
- **What comes back is checked before it is placed.** The task hashes the workspace before and after the step and returns only the files that are new or changed, with a manifest of their SHA-256. The agent checks that every file is a plain file, that the manifest and the files agree exactly, and that no path leaves the workspace or names the agent's `Snakefile` or `.snakemake`. If one check fails, nothing from that step is placed. The manifest is written by the same task as the files, so it proves that nothing changed on the way back, not that the step was honest. A step that deletes a file does not delete it in the workspace. The step's output arrives when the task ends, not as it is written.
- **The files come back owned by whoever the server runs as.** A server running as root returns files the agent can read and cannot delete. `tes-step-root` is called through one sudo rule and gives the step's directory back to the agent's user, as `podman-step-root` does for rootful podman:
  1. Install it owned by root, in a directory owned by root, neither writable by anyone else:
     `install -o root -g root -m 0755 tes-step-root /usr/local/libexec/biochef-agent/tes-step-root`
  2. Write `/etc/biochef-agent/tes-step.conf`, owned by root and writable only by root, in a directory that is too. The path is fixed in the script. It has one line, `STAGING_ROOT=`, and that must be the agent's `BIOCHEF_TES_STAGING`, a directory the agent owns that others cannot enter, named by no symlink.
  3. Allow the agent's user exactly that script in sudoers, and set `BIOCHEF_TES_HELPER` to the same path:
     `biochef ALL=(root) NOPASSWD: /usr/local/libexec/biochef-agent/tes-step-root`

  The script has one command, `finish <directory>`. It runs only on a directory two levels under `STAGING_ROOT`, named by no symlink and owned by the caller, and it only changes who owns the files. The agent refuses to start as root with this runner, and unless the file, the script and the sudo rule are as above.
- **A killed run does not leave its task running.** The group kill reaches `tes-step` and not the server. When a run ends, the agent lists the server's tasks named `biochef-<run>-`, cancels those that have not finished, waits for them, and clears the run's staging. A `SIGTERM` to `tes-step` cancels its task too.

The agent asks the server `GET /v1/service-info` at start and refuses to start on anything that does not answer as a TES service.

`BIOCHEF_TES_ISOLATION` has no default, because it is the operator's statement and nobody else can make it. `attested` says the server gives every task no network and only its input directory. The agent cannot check that, so the network and filesystem guarantees are `attested`, and the environment guarantee is `enforced`, because the task is built here without it. `BIOCHEF_REQUIRE_NETWORK_ISOLATION` does not accept an attested isolation, so the runner starts only when that rule is turned off with an explicit `false`, which is audited at every start with the runner. `none` says the server gives no such thing, and both guarantees are then `none`.

CI runs the runner against two TES servers, each running as root and starting its tasks in a docker container with no network, with the same check (`ci/tes_check.py`). It checks the image the steps ran in, that another run's directory and the agent's environment are not there, that the files came back owned by root and were the agent's after the helper, that a run that times out has its task cancelled through the server and listed there as `CANCELED` by `name_prefix`, and that no container is left.

- **A stand-in** (`tests/tes_support.py`) speaks the part of TES the agent uses and is what the unit tests run against too.
- **Funnel v0.12.2**, built in the job from the commit its tag names (`d5f0655`; the tag has no release, binary or public image), configured from its own default config as an operator who attests network isolation would (`ci/funnel_config.py`). The job runs twice, with Funnel's authentication off and with its basic authentication on (`BIOCHEF_TES_AUTH=basic`, a user and a password in a file). With it on, the check also shows that Funnel refuses a request with no credentials and one with the wrong password. Funnel's OIDC mode is not exercised, and the bearer path is proven only against the stand-in.

One thing only the real Funnel could show, and the runner follows it: it mounts every input read-only, which is why the step runs in a copy. The agent checks paths itself and does not rely on the TES server's directory checks.

## The audit trail

`BIOCHEF_AUDIT_LOG` names a file that records every state a run reaches — who
asked, which run, which state, when, and the error if one ended it. One JSON
object per line, appended and never rewritten. Unset writes nothing, which is
the existing behaviour and stays the default.

```json
{"schema":"biochef.audit-event.v1","event":"run.state","at":"2026-08-28T10:11:12+00:00","authenticated_by":"bearer","caller":null,"error":null,"run_id":"9f3c…","state":"COMPLETE"}
{"schema":"biochef.audit-event.v1","event":"run.state","at":"2026-12-15T09:30:00+00:00","attempt":1,"authenticated_by":"node","caller":null,"error":null,"request_id":"req_8f21","run_id":"4b7e…","state":"RUNNING","task_id":"t-1"}
```

The run of a request also carries `request_id` in every one of its `run.state` events and, when the request came from the coordinator, the `task_id` and `attempt` of the attempt that brought it when the run started.

The record is written at the single point where a run's state changes, not at
each call site, because a hook per call site is one a new transition forgets —
and a gap in an audit trail is invisible from inside the thing that should have
written it.

Three things it deliberately does not claim:

- **It is append-only, not immutable.** Anything that can write the file can
  truncate it. Immutability is the filesystem's job: ship the file somewhere
  append-only, or set the append-only attribute. Claiming otherwise would be the
  dangerous kind of assurance.
- **`caller` is whatever the authentication provider knew**, which for `bearer`
  is nothing — a shared secret is not an identity and every holder is the same
  caller. The event records which provider authorised the request, so "we do not
  know who" reads as a fact about the deployment rather than a hole in the log.
  A provider that carries identity lights this field up without the format
  changing.
- **There is no endpoint that serves it.** An audit trail reachable over the
  same API it audits is a thing an attacker reads to find out what you noticed.
  Export it from the filesystem.

If the trail cannot be written, the run fails rather than proceeding unrecorded.
A deployment that believes it is auditing and is not is in a worse position than
one that knows it is not.

## Passports

`BIOCHEF_AUTH=passport` accepts a GA4GH Passport instead of a shared secret, and
names the caller `<issuer>#<subject>` — with the issuer, because two brokers can
each have a subject `12345` and recording only the second half would merge two
people into one caller.

It is the first provider that genuinely names anyone, so it is the first to
declare that what it returns is a name and not a marker every caller shares.
That declaration is what puts the caller in the audit trail; `none` and `bearer`
decline it, and a provider that says nothing at all refuses to start.

**The visas do not come from the access token.** The GA4GH AAI profile is
explicit that "access tokens MUST NOT contain GA4GH Claims directly": the token
is the credential this service presents to the broker's UserInfo endpoint to
fetch the passport. LS AAI works exactly this way, handing a passport-scoped
access token to a downstream service which calls back to obtain the visas.

**A visa is signed separately from the passport carrying it**, usually by
somebody else: a broker authenticates you, and a data controller independently
asserts what you may see. So verifying the access token tells you *nothing*
about its visas. Each one is verified on its own, against its own issuer's keys,
and only from issuers named in `BIOCHEF_PASSPORT_VISA_ISSUERS`.

Without that list the feature would be worse than absent — anyone could stand up
an issuer, mint themselves the very visa being required, and be admitted by a
service that believes it is checking credentials. Setting
`BIOCHEF_PASSPORT_REQUIRE_VISA` without it **refuses to start**.

A visa here is a condition of being let in, not an authorisation model. What a
named caller may then do is still undecided, deliberately: returning roles
nobody consults would be worse than the gap.

Visas from issuers not on the list are **ignored, not fatal** — a passport
legitimately carries visas about institutions this service knows nothing about,
and refusing the request because of one would make a caller's unrelated
affiliations break their access here.

A passport carrying more than 128 visas is refused outright rather than having
the first 128 examined, because a legitimate passport whose relevant visa sat
past a silent cut would be denied for a reason nobody could see.

Both the key set and the UserInfo endpoint are required to be on the **issuer's
own host**. They are read from a document and then trusted completely, and a
`jwks_uri` pointing elsewhere is a full authentication bypass, since keys fetched
from there validate tokens. A `userinfo_endpoint` pointing elsewhere sends every
caller's access token to whoever is listening. LS AAI serves both from its own
host; a deployment that genuinely splits them sets the endpoint explicitly.

Refusals do not say which check failed. Whether it was the signature, the
issuer, the audience or the expiry is a fact about this deployment's
configuration, and telling an unauthenticated caller is telling them how to aim.

## The GA4GH WES surface

The same runs, at the standard path, so third parties do not have to learn this
service's own API:

```
GET  /ga4gh/wes/v1/service-info
GET  /ga4gh/wes/v1/runs
POST /ga4gh/wes/v1/runs
GET  /ga4gh/wes/v1/runs/{run_id}
GET  /ga4gh/wes/v1/runs/{run_id}/status
POST /ga4gh/wes/v1/runs/{run_id}/cancel
```

It is a mapping, not a second implementation: every endpoint reads the same run
store the bespoke API reads, and a run submitted through either is the same run.
That is why the run states are WES's `RunState` vocabulary and why cancel was
already at WES's path. The bespoke endpoints stay for the callers that use them.

**The declared workflow type is `BIOCHEF`, not `CWL`.** This service runs
BioChef workflow documents converted to Snakemake; it cannot run CWL, and saying
otherwise would make every conformant client discover this server, upload its
data, and then fail. `service-info` exists so a client can find that out before
it commits, so a submission naming another type is refused by name with a
message saying what would have been accepted.

`service-info` also lists, under `tags.not_implemented`, where the standard
surface stops: `workflow_url` may only name an attachment (a remote URL is not
fetched, which would mean executing a document from wherever a caller pointed
this service), run listing is not paginated, and `task_logs` carries one entry
per workflow step without per-task commands.

Tool parameters stay in the frontend's workflow JSON. `workflow_params` accepts
only an empty object (`{}`); malformed or non-empty values return HTTP 400.
Submission tags are not retained. WES submissions use the same admission limit
and HTTP 503 capacity refusal as `/runs`.

## How a request is served

1. A private directory is created for this run, and uploaded files are written
   into it — only those the workflow declares as inputs.
2. The workflow JSON is parsed, and each node's bundle is pulled from the
   registry and its binary copied in.
3. A `Snakefile` is generated: one rule per node, with the node's inputs,
   outputs and command line.
4. The configured runner executes it, bounded by `BIOCHEF_RUN_TIMEOUT`, and the
   whole process group is killed if it overruns.
5. Each declared output is read back and base64-encoded into the response.
6. The run's directory is removed, whether it succeeded or not.

## The node's store

What a node has decided lives in a database, because an approval has to outlast the process that made it. `store/` holds the tables of [the agent UI specification](docs/agent-ui/SPEC.md), section 6.1, and all access goes through `store/repo.py`.

```sh
export BIOCHEF_DB_URL=sqlite:////var/lib/biochef/agent.db
python -m store migrate                  # create or upgrade the tables
python -m store downgrade base           # remove them
python -m store.seed --fixture mock      # invented data, for development only
```

SQLite only, in WAL mode, because two processes open the file. Any other `BIOCHEF_DB_URL` is refused at start: concurrent approvals rely on SQLite's write lock, and no other database has been tested. The seed refuses a database that already holds data, and signs its decisions with a key it generates and throws away.

## The node's keys

A node has two keys: Ed25519 signs its decisions and results, and X25519 decrypts the payloads of requests. Create them outside this repository:

```sh
python -m node.keys init --out /etc/biochef/keys
```

It prints both public fingerprints, for registering the node, and refuses to replace a key that exists. The files must stay readable by their owner only. Point `BIOCHEF_NODE_SIGNING_KEY` and `BIOCHEF_NODE_ENCRYPTION_KEY` at them; a key that is missing, exposed, inside the repository or of the wrong type is refused.

### The node's certificate

```sh
python -m node.keys certificate --out /etc/biochef/keys
```

This makes the certificate the node shows the coordinator (`node-certificate.pem`) and its key, prints the certificate's SHA-256, and replaces neither if they exist. No authority signs it: the site list holds its SHA-256, and the coordinator finds the node by that. Point `BIOCHEF_COORDINATOR_CLIENT_CERT` and `BIOCHEF_COORDINATOR_CLIENT_KEY` at the two files. The key must stay readable by its owner only, as the other two. The certificate lasts two years, or `--days`, and the coordinator refuses an expired one. The Node page shows its last day, and asks for the next one from 30 days before.

To renew it, as the user the agent runs as:

```sh
python -m node.keys renew > biochef-node.json
```

1. This makes the next certificate, which waits beside the current one with `.next` after its name, and prints the [file for the site list](#entering-the-site-list) with it. Run again, it prints the same file and makes nothing.
2. Send the file, as when the node entered the list. The node goes on with the current certificate.
3. Once a site list with the next certificate is out, the coordinator refuses the current one. The node then shows the next, and puts it in the place of the current one. No setting changes and nothing restarts. The audit trail has `node.coordinator.certificate_renewed`.

The steps are the same for a certificate that has already expired, but the node is offline until that list is out. Jobs for it wait at the coordinator until their own time limit, and results wait at the node.

### Entering the site list

```sh
python -m node.keys export > biochef-node.json
```

This prints the file a node sends to enter the site list (`biochef.node.v1`), from the node's settings. Nothing in it is private:

| Field | What it is |
|---|---|
| `node` | `BIOCHEF_NODE_NAME` |
| `signing_key`, `encryption_key`, `encryption_key_fingerprint` | the node's two public keys |
| `certificate` | the SHA-256 of its certificate |
| `member_token`, `member_token_scope` | its [member token](#member-tokens) mode, and outside `none` the scope the token needs. The editor seals a member's token to the node only where this asks for it |
| `datasets` | each dataset of `BIOCHEF_DATASET_BINDINGS_FILE` that has a `title`: its `id`, `title`, `description`, `data_type`, `references`, `use_conditions` and `size` |

A dataset without a `title` is left out, with a line on stderr that says so. One without a `data_type` is in the file, with a line on stderr. Its location and visa value are never in the file. Export again after a key or a title changes, and send the new file. While a next certificate waits, print the file with `renew` instead: the export has the current one.

#### Member tokens

Where a node's data is decides whether it needs the member's LS Login token, so the node chooses with `BIOCHEF_MEMBER_TOKEN`, which has no default (SPEC 6.8):

| Mode | For data | The node |
|---|---|---|
| `none` | inside the TRE | receives no member token and keeps none; REMS decides, so it needs `BIOCHEF_REMS_URL`, and an `sda` binding is refused at start |
| `request` | in an archive that needs the member's token, read as soon as the request arrives | uses the access token sealed into each request for that run, then drops it |
| `own` | in such an archive, with queues or reads longer than the token lasts | exchanges the request's token for a refresh token of its own LS Login client (`BIOCHEF_LS_LOGIN_CLIENT_ID` and its secret file), and keeps that |

No refresh token travels with a request or an acceptance: only the member's short-lived access token, in the request, sealed to this node.

## The page for a node's data manager

A second process, on its own port, for the people who run a node inside a TRE. It shares the database and the audit trail with the API and nothing else: it never mounts the API's routes, and the API never serves it. So far it has the Inbox, Studies and the workflow screens, where study and workflow versions are approved, refused, withdrawn and undone. Requests, Datasets and Node are still empty.

```sh
./run-ui.sh          # uses the settings in the environment or .env
./run-ui.sh --dev    # a seeded database and a fixed user on 127.0.0.1, marked in red on every page
```

`--dev` keeps its database, keys and audit trail in `~/.cache/biochef-agent-dev`. Its seed is invented data, and its Policy Engine is a fake that the page labels as one. Delete that directory for a fresh seed.

It needs Python 3.11 to 3.14, like `run.sh`, and refuses to start on any other.

The agent has no accounts. The TRE decides who may open the page, and `BIOCHEF_UI_IDENTITY` says how the agent hears about it:

- `header`: a reverse proxy passes the user name in `BIOCHEF_UI_IDENTITY_HEADER`. The header counts only from an address in `BIOCHEF_UI_TRUSTED_PROXIES`. Anything else is a 401, static files included.
- `dev`: `BIOCHEF_UI_DEV_USER`, from a loopback address only. It refuses to start on any other `BIOCHEF_UI_HOST`.

In `header` mode:

- The proxy has to set the header itself, replacing any value the browser sent. If it passes one through or appends to it, the browser names the user.
- Every process that can connect from a trusted address can name any user. If you trust `127.0.0.1`, that includes every local process and every workflow step: `subprocess` runs steps on this host, and `apptainer` with the default `BIOCHEF_APPTAINER_ARGS` shares its network. Prefer a proxy on its own address, or a unix socket.
- With `BIOCHEF_UI_SOCKET=/run/biochef-ui/ui.sock`, the page listens on that socket instead of a port, and whoever can open it is the proxy. Leave `BIOCHEF_UI_TRUSTED_PROXIES`, `BIOCHEF_UI_HOST` and `BIOCHEF_UI_PORT` unset; the page refuses to start with any of them. uvicorn makes the socket writable by every user, so its directory is what keeps them out: make it `0750`, owned by the user the page runs as, with the proxy's group. The page refuses to start if every user can enter it, if its group can write to it, or if another user owns it. In nginx, `proxy_pass http://unix:/run/biochef-ui/ui.sock;`. This keeps out other users, and steps that cannot see the directory. `subprocess` steps run as the agent's user, so to keep them out as well, run the page as a user of its own.
- The browser has to reach the proxy over https. The CSRF cookie is `__Host-` and `Secure`, so over plain http the browser drops it, and every change on the page is refused with 403. Only `localhost` is exempt.
- Publish the page at the root of its own host, for example `https://agent.tre.example/`, not under a path such as `/agent/`. The pages link to `/ui/...`, and the cookie needs `Path=/`.

The page refuses to start without `BIOCHEF_AUDIT_LOG`, because every decision made there has to reach the trail, and without the node's signing key or a migrated database. `run-ui.sh` starts `python -m ui`, which keeps uvicorn's proxy headers off, and it is the only way to start the page. There is no `ui.app:app` for `uvicorn` to import, because uvicorn started that way takes the client address from `X-Forwarded-For` for any connection from 127.0.0.1, and then any local process could pose as a trusted proxy and name any user.

Everything the page loads is served by the agent: htmx, the fonts and the stylesheet are in `ui/static/`, and `ui/static.sha256` records the vendored files. `ui/static/app.css` is built and committed, so nothing else is needed at runtime. After changing a template or `ui/tailwind/input.css`, run `make css`, which downloads the pinned Tailwind CLI, checks it against `ui/tailwind/SHA256SUMS` and rebuilds the file. CI fails if the committed file differs.

## The site list

`node/federation.py` keeps the site list, the list of nodes in the federation, only with a valid signature from `BIOCHEF_FEDERATION_KEY`, and refuses a version older than the newest one held, because going backwards is how a removed node comes back. A list carries an expiry, and one already past it is refused. While the list held has expired, a request delivered to the node is kept unchecked, audited as `node.request.held`, and checked on the first delivery after a current list arrives, and the Node screen shows "Expired since" in place of "Up to date". Otherwise a node that stopped receiving lists would keep trusting the last one, including a node removed or a key replaced since. The coordinator client fetches a newer list when a poll names one, with its signature in the `BioChef-Signature` header. The format is an assumption until the coordinator defines it, and the module says which one.

## The Node screen

The Node screen shows the keys' fingerprints, the site list, the coordinator, the runner and the settings, all read only, and the newest 50 events of the audit trail. "Export" downloads the whole trail. The page process reads the file itself, and the API still has no route to it.

A decision's audit event is written before its transaction commits, so a commit that fails leaves an event for a decision that does not exist. The screen crosses the trail with the `decision` table and lists any such event. Nothing repairs the trail. An event is matched on its decision id, subject, action and user, and one followed by an undo is accounted for.

## Egress

A node sets `BIOCHEF_EGRESS_MODE` to `airlock` or `manual`. That also turns on the mirror: the API process copies each run into `run_summary`, carries out cancellations asked for on the page, and rebuilds retained workspaces after a restart, because the database is the only channel between the two processes. A plain agent leaves it unset and needs no database.

Output rules judge every file first, and a file held back never leaves in either mode. Then the TRE's airlock decides, or a data manager releases or withholds on the Run screen with a signed decision. A released run is encrypted for the member who submitted the request (`result_recipients: submitter`, the only value for now), signed with the node key and posted. A withheld one gets a signed notice with no files, made when it is withheld and kept until the coordinator can be told.

A released result is sealed in the worker's transaction and posted outside it: the ciphertext is uploaded, then the signed statement committed, and the run is `sent` only once the coordinator has both. Until then the ciphertext waits beside the signed statement, and it is dropped once sent. A post the coordinator cannot take now is tried again on the next tick. One that cannot arrive, because the coordinator canceled the task or refused it for good (409, 422), is given up: nothing more is tried, the ciphertext is dropped, the result ends `undelivered`, and the Run screen and the audit trail (`node.egress.not_delivered`) say why. Nothing is sealed to a key that the version deciding who may sign (see Requests) no longer lists for the member, not even once the approved version is withdrawn: the result is withheld, the member gets the notice with no files, and `node.egress.not_sealed` gives the reason. The same is checked once more before a sealed result is posted. A released result whose attempt the coordinator no longer holds, for a lease it let go or a 404 on the post, waits for the next attempt of the same request and is sealed for it; only a cancel, or a wait longer than the retention time, gives it as not delivered, with `node.egress.not_delivered`. The wait is recorded as `node.egress.held_for_attempt`. A withheld notice whose task the coordinator let go, canceled or refused is given up as before, and the run stays `withheld`.

The retention clock of `BIOCHEF_KEEP_OUTPUTS` starts at `sent`, `withheld` or `undelivered`, not when the run ends. A run waiting for egress is never evicted, and when such runs fill `BIOCHEF_MAX_RETAINED_RUNS` a new run gets 503.

The Policy Engine, the airlock and the coordinator's result endpoint are protocols in `node/` with fakes. Until the Policy Engine is connected, the agent checks `types` and `max_bytes` itself, from each file's name and size, and marks `min_count` and `aggregates_only` as not verified on every file that passes. A data manager releasing such a run ticks an explicit confirmation, and the signed decision names the rules that were not verified; in airlock mode the airlock receives the same marking. Without an airlock, an airlock node's runs wait: nothing skips that stage.

## Requests

A request is checked in the eleven steps of the specification (section 6.3), and the first failure stops the rest. Every verdict writes an audit event, and a refusal is also a signed decision. A repeat is the same `request_id`, which the member signs: delivered again, it joins the run of an accepted request and gets the same refusal as a refused one, and only a count is kept. A new `request_id` is a new request even with the same payload, and the same `request_id` on a different signed request is refused as `replay`. A `request_id` has 1 to 128 characters, only ASCII letters, digits, `_` and `-`; a delivery with another id is not a signed request and is refused as such. Check 6 comes first, so a request_id is held to this until its `not_after`. Check 1 has a second half. The approved version decides what runs, but who may sign follows the newest version the node holds whose proposer is the approved version's proposer, listing the same signing key, whatever its state. A request under the approved version from a member whose signing key or result key that version no longer lists is refused as `key_not_listed`, the other members keep running, and a newer version signed with any other key takes nobody out until it is approved. Every dataset a request names has to be in its study version (check 5): a member of two studies holds visas for the datasets of both, and a request under one study must not read the other's. On a node in `request` or `own` (see [Member tokens](#member-tokens)), visas are checked on every request (check 10), so the node needs all three of these: `BIOCHEF_PASSPORT_REQUIRE_VISA` names the visa type required for each dataset, `BIOCHEF_PASSPORT_VISA_ISSUERS` the issuers trusted to sign one, and `BIOCHEF_PASSPORT_VISA_MAX_AGE` the oldest visa accepted, in seconds from its `asserted` time, with no default because the age is the data access committee's to set. The visa's value must be exactly the `visa_value` of the dataset's binding, and the visa must belong to the member: its subject is the member's LS AAI id, or a LinkedIdentities visa of the member, from a trusted issuer and within the age, names its subject and issuer. A binding with no `visa_value` matches no visa. The UI refuses to start without `BIOCHEF_PASSPORT_REQUIRE_VISA`.

Check 10 follows the node's member token mode, and the visas in the payload count for nothing. In `none` REMS alone decides: the member's own application for this study version is approved, and REMS, asked as the member, entitles them to each dataset. In `request` the request has the member's access token sealed beside it: it must open with this node's key and be the one whose `token_digest` the member signed, LS Login's UserInfo must name the member as its `sub`, and the Passport it returns must pass the visa rules above; then REMS, as in `none`, when `BIOCHEF_REMS_URL` is set. REMS entitles per dataset, so another version's approval would count otherwise. In `own` the same token is exchanged, the first time, for one the node keeps, and the node's token is used from then on. A token that fails any of this refuses the request as `token_invalid`, and REMS is not asked. Access that REMS shows as revoked, or as approved while it no longer entitles the member to a dataset, refuses it as `access_revoked`, and everything else as `visa_missing`. LS Login, REMS or the archive out of reach leaves it for the next tick. Once checked, the sealed token is cleared from the request, whatever the verdict. An accepted request then runs in the API process. An accepted request whose run did not start, because the process stopped between the verdict and the start or because the start failed, is given as `failed` with `system_error` on the next tick, with the event `node.request.run_not_started`, and the member sends a new request. Until the payload maps its inputs, a provisional convention applies: each input node takes the one dataset file named after it (`reads` takes `reads` or `reads.fastq`). The files are listed before the checks, and a workflow whose inputs they do not give is refused at check 11 (`dataset_not_bound`), never guessed. Folder bindings are read under `BIOCHEF_LOCAL_ROOT`, and `type: sda` bindings from the archive with the member's access token (in `request` the request's, held in memory for the run; in `own` the node's), which never reaches the environment, the workspace or a log. A node in `none` refuses `sda` bindings at start, since it never has the token. An archive that refuses the token or cannot be reached while a run stages its files fails that run, with the reason: the member sends a new request, with a new token.

The payload is decrypted with `pyrage`, and an accepted payload is kept in memory only.

The coordinator's agent API does not exist yet, so `node/verify.py` lists three details of the format that are assumptions until it does.

## The coordinator

With `BIOCHEF_COORDINATOR_URL`, `node/coordinator.py` polls the coordinator's agent API from the worker's tick, over https with the node's client certificate, never following a redirect. Each poll lists every task the node holds, which renews its lease: from delivery, through its checks and its run, until its result or withheld notice has left (`barrier_1` while it waits for review or the airlock). A run that ends with an error or is canceled is reported at once, as `failed` with its reason or `canceled`.

What a poll names is fetched and stored through the same checks as a delivered file: a study version or workflow only if its digest is the one the poll named, an acceptance only within the coordinator's limits, and a task's request through `requests.receive`, with its sealed token beside it. Other bytes under a request id held here are a replay, refused for that task alone, or, if the member did not sign them, let go unanswered. Decisions are claimed before they are posted, in order, and one the coordinator refuses for good (404 or 409) is not sent again. A lease said not valid, a `cancel`, or a task the coordinator no longer knows makes the node let go of that attempt and cancel its run, unless another attempt still holds it. Whatever the coordinator sends, the rest of the tick goes on: each step is caught and logged on its own.

## Dataset bindings

A study names datasets by id, and a binding says which folder under `BIOCHEF_LOCAL_ROOT` holds one. Both ways of binding need `localpath` in `BIOCHEF_DATA_SOURCES` and an existing `BIOCHEF_LOCAL_ROOT`.

```yaml
# BIOCHEF_DATASET_BINDINGS_FILE
EGAD00001009912:
  type: localpath
  location: cardio/2019_2024/
  visa_value: https://dac.example.org/datasets/EGAD00001009912
  title: Cardiology cohort, 2019 to 2024
  description: Whole genomes of consenting patients, as FASTQ.
  data_type: FASTQ
  references: [GRCh38]
  use_conditions:
    - {label: Health or medical research, code: DUO:0000006}
  size: {unit: people, from: 100, to: 1000}
```

`title`, `description`, `data_type`, `references`, `use_conditions` and `size` are optional and public: they are what `python -m node.keys export` says about the dataset, see [Entering the site list](#entering-the-site-list). The page does not show them. `data_type` is a type of the BioChef list, written as it is there (`VCF`, not `vcf`), and is named so because `type` already says where the files are. `references` are up to 8 names of up to 64 characters, and `use_conditions` up to 8, each a `label` of up to 300 characters and an optional `code` of up to 64. `size` is a range, never an exact number: its `unit` is `people`, `samples`, `records` or `files`, and `from` and `to` are powers of ten, `from` may be 0 and `to` is at least 10. A value outside these rules stops the page at start, naming the dataset and the field.

```sh
python -m node.datasets detect EGAD00001009912
```

suggests the `data_type`. It reads the first MiB of each of the dataset's files, on the node, says what type each looks like, and when they all agree prints the line to add. It never prints a line of a file. A dataset of type `sda` is read only with a member's token, so for one its manager chooses the type from the list. At start the page compares each `data_type` with what the first 20 of its local files look like, and when they differ says so in the log and on the Datasets page, and changes nothing. A file it cannot read is only named in the log.

`visa_value` is the exact value the data access committee issues in a visa for this dataset, usually a URL. A request is compared with it and with nothing else, so a dataset with no `visa_value` refuses every request as `visa_missing`, and the Datasets page says so.

The file is read when the page starts. Its bindings are locked on the page, and it wins over anything bound there: a page binding it replaces gets a signed `unbind`, and the page reports it. With `BIOCHEF_DATASET_BINDINGS_FROM_UI=true` a data manager can bind, edit and remove the others, each as a signed decision. Anything that resolves outside the root is refused, with the same check `localpath` applies to a run's inputs. Changes made by the file are signed and audited as the page's are, under "config file": a binding it adds, changes or takes over is a `bind`, one that left it an `unbind`, and one it did not change writes nothing. Each checked request records in its `node.request.checked` event the hash of the binding it was checked against.

A binding names a folder and a run reads files: `node/datasets.file_in_binding` turns a file named relative to the dataset into a `localpath` path, and refuses anything that leaves the dataset's own folder.

## Member identity

A study version lists each member's keys next to an LS Login ID token. `node/identity.py` checks the token: signed by LS Login, through the keys at `BIOCHEF_LS_LOGIN_ISSUER`, made for `BIOCHEF_EDITOR_CLIENT_ID` (its `aud`, and its `azp` when it has one or names several audiences), unexpired, and with a `sub` equal to the member's `ls_aai_id`. A member's name comes only from the `name` claim of a token that passed; the editor asks for the scope `openid profile` so that the token carries it. The binding token lasts about an hour, and a study version is approved only once every member who runs jobs is verified.

In `own` mode the node gives its own token for a member back to LS Login at the study's `ends_at`, when a newer one replaces it, and when its study version can no longer run here: refused, withdrawn or superseded by a decision that has left the node. Until that decision leaves, an undo finds the tokens as they were. A token LS Login refuses (revoked, or a copy renewed elsewhere) is marked rejected, and the member's next request is exchanged again.

The token's nonce ties it to the member's keys. The agent builds the object `{"v": "biochef.member-keys.v1", "result_key": ..., "signing_key": ...}` from the keys the study version lists, serializes it with RFC 8785, and the nonce must be exactly the SHA-256 of those bytes in base64url without padding. `signing_key` is the public JWK with only `crv`, `kty`, `x` and `y`, the coordinates as 43 characters of base64url with their leading zeros, and `result_key` is the age recipient in lowercase. Keys in any other form are refused, not normalised. A member whose nonce does not match counts as not verified, with that reason shown on the page, and leaves no name. The test vector is in `tests/test_node_identity.py`.

## Upgrading

`UPGRADING.md` says what an existing deployment has to change, and why, and `CHANGELOG.md` lists the changes. Read both before updating an agent that is already installed: since `BIOCHEF_REQUIRE_NETWORK_ISOLATION` became on by default, an agent that runs `subprocess` stops at start until its configuration says what it wants.

## Before deploying this

**It is not ready to be exposed.** Several open issues describe defects reachable
by anyone who can reach the port. The most significant are tracked in the issue
tracker; read them before putting this anywhere a stranger can send it a request.

Authentication now exists but is **off by default**. `BIOCHEF_AUTH=none` is the
default, and it means what it says: any caller that can open a socket can make
this service execute tool binaries. Setting `BIOCHEF_AUTH=bearer` closes that,
and a deployment that does not is choosing to leave it open.

Even set, a shared token is not identity — every holder is the same caller, and
nothing yet decides what a given caller may run or read. That is F3 (Passports),
and it does not exist.

That matters more here than the sentence usually implies. The environments this
is aimed at are the ones where it would do the most damage: an agent inside a
TRE sits next to data that is there precisely because it may not leave.

Development is organised as numbered workstreams (A–G) in the issues: the
converter and its intermediate model, asynchronous runs, authentication and
execution hygiene, data sources, supply chain, GA4GH interoperability, and
federation. Each issue states what to verify first, what to deliver, and how to
know it is done.

The conventions those issues set, which any change here should follow:

- one PR implements one interface or one provider, never both
- the first commit of a PR is the verification step, and the description says
  what was found before anything was changed
- a PR touching a contract updates the contract file in the same PR
- new functionality lands behind a feature flag
- every PR adds or updates tests for what it touches

## Related repositories

| repository | what it holds |
|---|---|
| `Biochef` | the editor, which produces the workflow JSON this service consumes |
| `biochef-recipes` | one `biochef.yaml` per tool, declaring its operations and IO |
| `biochef-hub` | validates recipes, builds them, and publishes bundles to the registry |

### Converter intermediate document

`BIOCHEF_WRITE_INTERMEDIATE` defaults to `false`. When enabled, the Agent
writes and validates `intermediate.json` inside each run workspace before
generating its Snakefile. Workspace retention follows `BIOCHEF_KEEP_WORKSPACE`.
The document carries tool provenance and effective parameter values, which may
be sensitive; it has the same local access boundary as the run workspace.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

Apache License 2.0; see [LICENSE](LICENSE) and [NOTICE](NOTICE).
