# Changelog

Changes that matter to someone running the agent. What an existing deployment has
to do about them is in `UPGRADING.md`.

## Unreleased

### Changed

- **Network isolation is required unless it is turned off.** `BIOCHEF_REQUIRE_NETWORK_ISOLATION` is on when unset, and the agent and the page refuse to start with a runner that does not itself keep its steps off the network. That includes `subprocess`, the default runner, and `apptainer` with `--net --network none` removed from `BIOCHEF_APPTAINER_ARGS`. An agent installed before this change stops at start until its configuration chooses. Setting `BIOCHEF_REQUIRE_NETWORK_ISOLATION=false` is explicit, and is recorded in the audit trail at every start as `node.runner.isolation_not_required`. See `UPGRADING.md`.

- **`apptainer` needs `BIOCHEF_APPTAINER_BINARY`,** the absolute path of the binary, with no default. Snakemake runs whichever `apptainer` or `singularity` it finds first, so the agent names it, checks what it says it is, and refuses to start without it. See `UPGRADING.md`.

- **A node needs `BIOCHEF_RUN_ROOT`.** A node, which is an agent with `BIOCHEF_EGRESS_MODE` set, and its TES listener refuse to start unless `BIOCHEF_RUN_ROOT` is a directory that exists. An agent that is not a node starts without it, as before. See `UPGRADING.md`.

- **A node checks its database at start.** A node's API process refuses to start against a database that is not at the latest migration, as the page and the TES listener already do, and says to run `python -m store migrate`. This update brings migrations 0009 to 0019: the record of the directories a node makes (0009), member tokens (0010), acceptances and REMS applications (0011), whether LS Login refused the node's own client (0012), the tasks the coordinator delivers (0013), results waiting to be posted (0014), the message of each attempt of a result, kept when the attempt is lost (0015), the refusal code `key_not_listed` (0016), the refusal codes `token_invalid` and `access_revoked` (0017), the limits check at start (0018), and the refusal code `study_ended` (0019). See `UPGRADING.md`.

- **A node needs `BIOCHEF_MEMBER_TOKEN`.** A node refuses to start unless `BIOCHEF_MEMBER_TOKEN` is `none`, `request` or `own`, which says whether the node needs a member's LS Login token to read its data. It has no default. `none` needs `BIOCHEF_REMS_URL`, `request` and `own` need `BIOCHEF_LS_LOGIN_ISSUER`, and `own` needs the node's own LS Login client. An agent that is not a node starts without it, as before. See `UPGRADING.md`.

- **A node refuses a `request_id` outside the rule.** A delivered request whose `request_id` is not 1 to 128 ASCII letters, digits, `_` or `-` is refused as not a signed request, as an empty id already was.

- **A key a newer version no longer lists stops at once.** A newer study version signed with the proposer key the approved version lists decides who may sign, whatever its state: a request from a member whose signing key or result key it no longer lists is refused as `key_not_listed` (migration 0016, run `python -m store migrate`), and no result is sealed or posted to such a key, not even once the approved version is withdrawn. The approved version still decides what runs.

- **A study's end stops its requests.** A request under an approved study version whose `ends_at` has passed is refused as `study_ended`, the second half of check 3, also one that arrived before the end and was still waiting. A run accepted before the end is not touched, and its result leaves when the node's manager releases it, except that in `own` a run still fetching files from the archive fails, because the member's token is given back at `ends_at` (migration 0019, run `python -m store migrate`). The coordinator has to take the code first. See `UPGRADING.md`.

- **Whoever proposed a study can end it early.** The coordinator's poll can carry `study_ends`, each an end signed by whoever proposed the study, for the version it names and every older one. A node keeps an end whose signature verifies with the proposer key of the version it holds, and from that moment everything the end of a study does applies: requests under those versions are refused as `study_ended`, the member tokens the node keeps are given back, and a version still waiting can no longer be approved. A newer version brings its own date, and approving it opens the study again. The Studies screen says `Ended early by who proposed it`, and the audit trail records `node.study.ended_early` (migration 0020, run `python -m store migrate`).

- **Check 10 says why it refused.** A request refused over the member's access said `visa_missing` in every case. It now says `token_invalid` when the request's token could not be used, so the member sends the request again, and `access_revoked` when REMS shows access that was approved and then revoked. `visa_missing` stays for everything else (migration 0017, run `python -m store migrate`).

### Added

- **The audit events of a request's run name the request,** and the coordinator's task and attempt when a task brought it: every `run.state` event of that run carries `request_id`, `task_id` and `attempt`, so a run can be found from the exported trail. Runs of the plain API record the same fields as before.

- **A `tes` runner:** `BIOCHEF_RUNNER=tes` sends each step to a GA4GH TES server that already exists, such as Funnel, through the `tes-step` script. The image is only ever given by digest, the task holds no environment and no secret, and the files that come back are checked by SHA-256 before they are placed. `tes-step-root`, called through one sudo rule, gives the files of a server running as root back to the agent. Its network and filesystem guarantees are `attested` from `BIOCHEF_TES_ISOLATION`, so `BIOCHEF_REQUIRE_NETWORK_ISOLATION=false` is needed to use it. See the README. `BIOCHEF_TES_AUTH` is `bearer`, `basic` (a user and a password file) or `none`. Tested in CI against a stand-in and against Funnel v0.12.2, with and without its basic authentication, built from its tag's commit; Funnel mounts inputs read-only, so the step runs in a copy of the workspace.

- **What each runner guarantees:** for every step, network, filesystem and environment, each `enforced`, `attested` or `none`, shown on the Node screen.
- **A network check at start:** a runner whose network guarantee is `enforced` runs one step when the API process starts. The step must see no route or address besides loopback, and, with `BIOCHEF_NETWORK_PROBE=host:port`, must not reach a host the agent itself can. A failed check stops the agent. The result is audited as `node.runner.network_check` and, on a node, shown on the Node screen.
- **Migration 0006** adds the check's result to `node_status`.
- **A limits check at start:** a runner that limits every step, which is `podman`, runs one step when the API process and the TES listener start, and the step must have the limits asked for in its own cgroup: `pids.max` the process limit, `memory.max` the memory limit rounded down to the page, and no swap. With no limit, another value or a file it cannot read, the agent does not start. The result is audited as `node.runner.limits_check` and, on a node, shown on the Node screen beside the network check (migration 0018, run `python -m store migrate`). An agent that runs today without its limits stops at start, and the `podman` runner now needs cgroup v2. See `UPGRADING.md`.
- **A `singularity` runner** for SingularityCE, with the apptainer runner's flags and guarantees.
- **A TES API,** `python -m tesapi`: a listener of its own for the TRE's workflow engines, with a token on every route, only listed images, two lists of directories (`BIOCHEF_TESAPI_READ_DIRS` and `BIOCHEF_TESAPI_WRITE_DIRS`, which may share none), only `file://`, and a queue and slots apart from the agent's. Tasks are kept in the database (migrations 0007 and 0008, run `python -m store migrate`), and one that a restart interrupted is read back as `SYSTEM_ERROR`. A second listener on the same database refuses to start, by a lease in the database, instead of ending the first one's tasks. A task goes through the same runner and guarantees as a federated step, never touches the datasets bound to studies, and is audited with `"source": "tes"`. See the README.

### Fixed

- **`python -m store migrate` works on a node that has runs.** SQLite rebuilds a table to change it, and the foreign keys refused that while a run pointed at its request, or a message at its run, so migrations 0014 and 0016 stopped with `FOREIGN KEY constraint failed` and the node could not start. They are now checked as each migration ends, and one that would leave a row pointing at nothing is undone.

- **An accepted request whose run did not start no longer stays queued.** If the process stopped between the verdict and the start, or the start failed, the next tick ends the request as a run with `SYSTEM_ERROR`, so the coordinator hears `failed` with `system_error` and the member can send a new request (`node.request.run_not_started`).

- **A released result survives a lost attempt.** When the coordinator let go of the attempt a result was sealed for, by a lease it no longer held or a 404 on the post, the result ended `undelivered`; it now waits for the next attempt of the same request and is sealed for it, and only a cancel or no new attempt within the retention time ends it undelivered.
