# Upgrading

What an agent that is already installed has to change when it is updated, and
why. The changes themselves are in `CHANGELOG.md`.

## Network isolation is now required unless it is turned off

### What you will see

After the update, the agent, and the page if it runs, stop at start with:

```
BIOCHEF_REQUIRE_NETWORK_ISOLATION, on unless set to false, refuses BIOCHEF_RUNNER=subprocess: the agent does not itself keep its steps off the network (network isolation is none), ...
```

This happens when the runner is `subprocess`, which is the default when `BIOCHEF_RUNNER` is unset, or `apptainer` with `--net --network none` removed from `BIOCHEF_APPTAINER_ARGS`. An agent whose runner already isolates the network starts as before.

### Why

A step that can reach the network can send the data it read anywhere, and keeping data in is the reason a TRE exists. Before this change an agent ran such steps unless someone asked otherwise. Now it refuses unless someone says, in its configuration, that it should.

### What to do

Choose one:

1. **Use a runner that isolates the network.**
   - `apptainer` or `singularity`, with the default `BIOCHEF_APPTAINER_ARGS` and `BIOCHEF_APPTAINER_BINARY` (next section).
   - `podman`, rootless or rootful.

   See "Running it" and "What each runner guarantees" in the README.
2. **Turn the rule off, deliberately,** with `BIOCHEF_REQUIRE_NETWORK_ISOLATION=false`: for development, or for a host with no container runtime where steps may run with the network. The agent then starts as before. At every start, the API process records `node.runner.isolation_not_required` in the audit trail, with the runner it let in, so the choice stays visible.

### Also at start

- A runner whose network isolation is enforced now runs one step when the API process starts, to show that the step has no network. If the step finds a route or an address besides loopback, or cannot read its routes, the agent does not start, and the audit trail says why (`node.runner.network_check`). With `BIOCHEF_NETWORK_PROBE=host:port`, the step also tries to reach a host the agent itself can reach.
- On a node, run `python -m store migrate` after updating, for migration 0006, and for 0007 and 0008 if you run the TES API (`python -m tesapi` stops at start against a database without it).

## Apptainer needs the path of its binary

### What you will see

An agent with `BIOCHEF_RUNNER=apptainer` stops at start with:

```
BIOCHEF_APPTAINER_BINARY='': BIOCHEF_RUNNER=apptainer needs the absolute path of the apptainer binary, and it has no default
```

### Why

Snakemake has no setting for the binary. It runs `apptainer` if one is on `PATH`, and `singularity` otherwise. Apptainer's packages also install a `singularity` that is apptainer. So which program ran each step depended on `PATH`. The agent now names the binary, checks what it says it is, and puts a link to it first on Snakemake's `PATH`.

### What to do

Set `BIOCHEF_APPTAINER_BINARY` to the absolute path of the binary, for example the output of `command -v apptainer`. The agent refuses to start if the binary does not say `apptainer version`. For SingularityCE, use `BIOCHEF_RUNNER=singularity`, whose binary must say `singularity-ce version`.

## A node needs `BIOCHEF_RUN_ROOT`

### What you will see

After the update, a node whose `BIOCHEF_RUN_ROOT` is unset, or is not a directory that exists, stops at start with:

```
BIOCHEF_RUN_ROOT='' is not a directory that exists, and a node does not start without one: ...
```

`python -m tesapi` stops the same way and names the same variable. An agent that is not a node, one with no `BIOCHEF_EGRESS_MODE`, is not affected.

### Why

Without it, the directory of a run, and of a TES task, is made in the system's shared temporary directory. Nothing looks there for what a restart leaves behind, so files made from a study's data could stay on disk for good.

### What to do

Create a directory of the agent's own and set `BIOCHEF_RUN_ROOT` to it, for the API process and for the TES listener if you run it. The agent does not create the directory. A node under rootful podman already has it set, because that runner does not start without it.

## A node checks its database at start

### What you will see

After the update, a node whose database has not been migrated stops at start with:

```
the database schema is not current; run: python -m store migrate ...
```

The page and `python -m tesapi` already stopped this way. Now the API process does too, before it writes anything.

### Why

Before this change the API process started against an older database and failed later, with an error from the database that did not say what to do.

### What to do

Run `python -m store migrate` after updating, before starting the agent. This update brings migrations 0009 to 0017: the record of the directories a node makes (0009), member tokens (0010), acceptances and REMS applications (0011), whether LS Login refused the node's own client (0012), the tasks the coordinator delivers (0013), results waiting to be posted (0014), the message of each attempt of a result, kept when the attempt is lost (0015), the refusal code `key_not_listed` (0016), and the refusal codes `token_invalid` and `access_revoked` (0017).

## A node needs `BIOCHEF_MEMBER_TOKEN`

### What you will see

After the update, a node whose `BIOCHEF_MEMBER_TOKEN` is unset stops at start with:

```
BIOCHEF_MEMBER_TOKEN must be none, request or own ...
```

`python -m node.keys export` stops the same way. An agent that is not a node, one with no `BIOCHEF_EGRESS_MODE`, is not affected.

### Why

Where a node's data is decides whether the node needs a member's LS Login token to read it, and only the node knows that. A default would be wrong for some nodes, so there is none, and the node says which it is.

### What to do

Set `BIOCHEF_MEMBER_TOKEN` to one of:

1. `none`, when the data is inside the TRE. REMS decides whether a member may read, so `BIOCHEF_REMS_URL` must be set, and the node cannot have an `sda` binding.
2. `request`, when the data is in an archive that needs the member's token and is read as soon as a request arrives. The node reads the member's Passport from LS Login, so `BIOCHEF_LS_LOGIN_ISSUER` and `BIOCHEF_EDITOR_CLIENT_ID` must be set, with `BIOCHEF_PASSPORT_REQUIRE_VISA`, `BIOCHEF_PASSPORT_VISA_ISSUERS` and `BIOCHEF_PASSPORT_VISA_MAX_AGE`.
3. `own`, for the same archive when queues or reads last longer than the member's token. The node needs what `request` needs, and its own LS Login client, in `BIOCHEF_LS_LOGIN_CLIENT_ID` and `BIOCHEF_LS_LOGIN_CLIENT_SECRET_FILE`.

A node that has one of these wrong for its mode stops at start and names the setting. See "Member tokens" in the README.

## The export needs the node's certificate

### What you will see

`python -m node.keys export` stops with:

```
BIOCHEF_COORDINATOR_CLIENT_CERT is not set. Create the certificate with: python -m node.keys certificate --out <dir>
```

The agent and the page are not affected, and a node that already has a certificate keeps it.

### Why

The file is what a node sends to enter the site list, and the coordinator finds a node by the certificate in that list. A file without one would be refused.

### What to do

1. Run `python -m node.keys certificate --out <dir>` and point `BIOCHEF_COORDINATOR_CLIENT_CERT` and `BIOCHEF_COORDINATOR_CLIENT_KEY` at the two files.
2. Give each dataset that should be listed a `title` in `BIOCHEF_DATASET_BINDINGS_FILE`. The others stay out of the file.

## The certificate's key is its owner's only

### What you will see

A node with `BIOCHEF_COORDINATOR_URL` stops at start with:

```
the key in BIOCHEF_COORDINATOR_CLIENT_KEY at /etc/biochef/keys/node-certificate-key.pem has mode 0644; it must be readable by its owner only (chmod 600)
```

A key that `python -m node.keys certificate` made already has the right mode.

### Why

Whoever reads this key can fetch the node's tasks and answer for it at the coordinator.

### What to do

Give the file to the user the agent runs as, and run `chmod 600` on it.
