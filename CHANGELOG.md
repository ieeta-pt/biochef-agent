# Changelog

Changes that matter to someone running the agent. What an existing deployment has
to do about them is in `UPGRADING.md`.

## Unreleased

### Changed

- **Network isolation is required unless it is turned off.** `BIOCHEF_REQUIRE_NETWORK_ISOLATION` is on when unset, and the agent and the page refuse to start with a runner that does not itself keep its steps off the network. That includes `subprocess`, the default runner, and `apptainer` with `--net --network none` removed from `BIOCHEF_APPTAINER_ARGS`. An agent installed before this change stops at start until its configuration chooses. Setting `BIOCHEF_REQUIRE_NETWORK_ISOLATION=false` is explicit, and is recorded in the audit trail at every start as `node.runner.isolation_not_required`. See `UPGRADING.md`.

- **`apptainer` needs `BIOCHEF_APPTAINER_BINARY`,** the absolute path of the binary, with no default. Snakemake runs whichever `apptainer` or `singularity` it finds first, so the agent names it, checks what it says it is, and refuses to start without it. See `UPGRADING.md`.

- **A node needs `BIOCHEF_RUN_ROOT`.** A node, which is an agent with `BIOCHEF_EGRESS_MODE` set, and its TES listener refuse to start unless `BIOCHEF_RUN_ROOT` is a directory that exists. An agent that is not a node starts without it, as before. See `UPGRADING.md`.

- **A node checks its database at start.** A node's API process refuses to start against a database that is not at the latest migration, as the page and the TES listener already do, and says to run `python -m store migrate`. This update brings migrations 0009 to 0017: the record of the directories a node makes (0009), member tokens (0010), acceptances and REMS applications (0011), whether LS Login refused the node's own client (0012), the tasks the coordinator delivers (0013), results waiting to be posted (0014), the message of each attempt of a result, kept when the attempt is lost (0015), the refusal code `key_not_listed` (0016), and the refusal codes `token_invalid` and `access_revoked` (0017). See `UPGRADING.md`.

- **A node needs `BIOCHEF_MEMBER_TOKEN`.** A node refuses to start unless `BIOCHEF_MEMBER_TOKEN` is `none`, `request` or `own`, which says whether the node needs a member's LS Login token to read its data. It has no default. `none` needs `BIOCHEF_REMS_URL`, `request` and `own` need `BIOCHEF_LS_LOGIN_ISSUER`, and `own` needs the node's own LS Login client. An agent that is not a node starts without it, as before. See `UPGRADING.md`.

- **`python -m node.keys export` writes the file for the site list.** It now also holds the SHA-256 of the node's certificate and the datasets that have a public `title`, so it needs `BIOCHEF_COORDINATOR_CLIENT_CERT` and refuses without it. See `UPGRADING.md`.

- **The key of the node's certificate must be readable by its owner only,** and outside this repository, as the node's other two keys. With `BIOCHEF_COORDINATOR_URL`, a node whose `BIOCHEF_COORDINATOR_CLIENT_KEY` others can read refuses to start. See `UPGRADING.md`.

- **`BIOCHEF_COORDINATOR_CA` is optional.** Without it the coordinator's certificate must come from a public authority this machine trusts. A node that sets it is not affected.

- **A node refuses a `request_id` outside the rule.** A delivered request whose `request_id` is not 1 to 128 ASCII letters, digits, `_` or `-` is refused as not a signed request, as an empty id already was.

- **A key a newer version no longer lists stops at once.** A newer study version signed with the proposer key the approved version lists decides who may sign, whatever its state: a request from a member whose signing key or result key it no longer lists is refused as `key_not_listed` (migration 0016, run `python -m store migrate`), and no result is sealed or posted to such a key, not even once the approved version is withdrawn. The approved version still decides what runs.

- **Check 10 says why it refused.** A request refused over the member's access said `visa_missing` in every case. It now says `token_invalid` when the request's token could not be used, so the member sends the request again, and `access_revoked` when REMS shows access that was approved and then revoked. `visa_missing` stays for everything else (migration 0017, run `python -m store migrate`).

### Added

- **The audit events of a request's run name the request,** and the coordinator's task and attempt when a task brought it: every `run.state` event of that run carries `request_id`, `task_id` and `attempt`, so a run can be found from the exported trail. Runs of the plain API record the same fields as before.

- **`python -m node.keys certificate --out <dir>`** makes the node's certificate for the coordinator and its key. No authority signs it: the site list holds its SHA-256. The Node screen shows the fingerprint and the last day it is valid.

- **`python -m node.keys renew`** makes the next certificate and prints the file for the site list with it. The node goes on with the current one, and changes to the next by itself once the coordinator takes it, with no setting changed and no restart. The Node screen asks for it from 30 days before the last day. See the README.

- **`title` and `description` in `BIOCHEF_DATASET_BINDINGS_FILE`,** optional: what the export says in public about a dataset. One without a title is left out of the export.

- **`data_type`, `references`, `use_conditions` and `size` in `BIOCHEF_DATASET_BINDINGS_FILE`,** optional, exported with the title. A value outside the site list's rules stops the start. `python -m node.datasets detect <id>` suggests the `data_type` from the first MiB of each file, and the Datasets page says when the one written is not what the local files look like. See the README.

- **A `tes` runner:** `BIOCHEF_RUNNER=tes` sends each step to a GA4GH TES server that already exists, such as Funnel, through the `tes-step` script. The image is only ever given by digest, the task holds no environment and no secret, and the files that come back are checked by SHA-256 before they are placed. `tes-step-root`, called through one sudo rule, gives the files of a server running as root back to the agent. Its network and filesystem guarantees are `attested` from `BIOCHEF_TES_ISOLATION`, so `BIOCHEF_REQUIRE_NETWORK_ISOLATION=false` is needed to use it. See the README. `BIOCHEF_TES_AUTH` is `bearer`, `basic` (a user and a password file) or `none`. Tested in CI against a stand-in and against Funnel v0.12.2, with and without its basic authentication, built from its tag's commit; Funnel mounts inputs read-only, so the step runs in a copy of the workspace.

- **What each runner guarantees:** for every step, network, filesystem and environment, each `enforced`, `attested` or `none`, shown on the Node screen.
- **A network check at start:** a runner whose network guarantee is `enforced` runs one step when the API process starts. The step must see no route or address besides loopback, and, with `BIOCHEF_NETWORK_PROBE=host:port`, must not reach a host the agent itself can. A failed check stops the agent. The result is audited as `node.runner.network_check` and, on a node, shown on the Node screen.
- **Migration 0006** adds the check's result to `node_status`.
- **A `singularity` runner** for SingularityCE, with the apptainer runner's flags and guarantees.
- **A TES API,** `python -m tesapi`: a listener of its own for the TRE's workflow engines, with a token on every route, only listed images, two lists of directories (`BIOCHEF_TESAPI_READ_DIRS` and `BIOCHEF_TESAPI_WRITE_DIRS`, which may share none), only `file://`, and a queue and slots apart from the agent's. Tasks are kept in the database (migrations 0007 and 0008, run `python -m store migrate`), and one that a restart interrupted is read back as `SYSTEM_ERROR`. A second listener on the same database refuses to start, by a lease in the database, instead of ending the first one's tasks. A task goes through the same runner and guarantees as a federated step, never touches the datasets bound to studies, and is audited with `"source": "tes"`. See the README.

### Fixed

- **`python -m store migrate` works on a node that has runs.** SQLite rebuilds a table to change it, and the foreign keys refused that while a run pointed at its request, or a message at its run, so migrations 0014 and 0016 stopped with `FOREIGN KEY constraint failed` and the node could not start. They are now checked as each migration ends, and one that would leave a row pointing at nothing is undone.

- **An accepted request whose run did not start no longer stays queued.** If the process stopped between the verdict and the start, or the start failed, the next tick ends the request as a run with `SYSTEM_ERROR`, so the coordinator hears `failed` with `system_error` and the member can send a new request (`node.request.run_not_started`).

- **A released result survives a lost attempt.** When the coordinator let go of the attempt a result was sealed for, by a lease it no longer held or a 404 on the post, the result ended `undelivered`; it now waits for the next attempt of the same request and is sealed for it, and only a cancel or no new attempt within the retention time ends it undelivered.
