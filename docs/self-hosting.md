# Running the agent locally

Two ways to run the agent on one machine:

- **This repository's stack:** a registry, the agent and its page, with one command. Use it to work on the agent itself.
- **The whole platform:** `make up` in [biochef-infra](https://github.com/ieeta-pt/biochef-infra) runs BioChef with simulated silos, each with an agent of its own, from the same image. Its docs are in biochef-infra's `docs/local-build.md`.

Both are development setups, for invented data only.

## How the agent talks

Nothing connects to a node's agent from outside its silo. The agent opens every connection: it polls the coordinator for studies and requests, posts decisions and results back, and fetches tools from a registry.

The agent page is a second process (`python -m ui`), where a node's data manager approves studies and workflows, follows runs and releases outputs. It is reachable only from inside the silo, through whatever login the TRE puts in front of it. It is not the editor, which researchers use.

## This repository's stack

You need Docker with Compose v2. From the root of the repository:

```
docker compose -f infra/docker/compose.yaml up --build
```

| | |
|---|---|
| the agent | <http://localhost:8000/docs> |
| the agent page | <http://localhost:8081> |
| the registry | <http://localhost:5000/v2/> |

`./ci/stack_smoke.sh` checks that each one answers; CI runs the same script.

**The agent** here is not a node: it has no coordinator and no members, and you call it directly.

**The page** is what `./run-ui.sh --dev` starts: invented studies and runs, and a fixed user, marked in red on every page. It shows the screens, not what the agent beside it runs. To approve a study, tick that the data access committee granted access. A forwarder in front of it makes every visitor look local to the page, so what keeps others out is its port, open on this machine only, and a network of its own; a node's page goes behind the TRE's login instead, with `BIOCHEF_UI_IDENTITY=header`.

**The registry** starts empty, so a workflow that names a tool fails at the pull until the tool is published there. Publish with [biochef-hub](https://github.com/ieeta-pt/biochef-hub), pointed at `REGISTRY_URL=localhost:5000` and `REGISTRY_INSECURE=true`. Because this registry has no signed catalogue, the compose file sets `BIOCHEF_TOOL_CATALOG=off`.

## Calling the agent

Open <http://localhost:8000/docs>, or post a workflow and its inputs:

```
curl -F "biochef_workflow=<workflow.json" -F files=@input.fasta \
     http://localhost:8000/convert -o results.json
```

Use `<` (the workflow is a form field) and keep the quotes, or the agent answers 422. Each output comes back in the JSON, base64 encoded.

## What `subprocess` does not isolate

This stack, and the silos of `make up`, run steps with the `subprocess` runner, in the agent's own container. A step can reach what the agent can:

- every address the agent's network allows;
- the agent's own API;
- the agent's files. On a node that includes its signing key and its database.

The agent refuses this runner unless `BIOCHEF_REQUIRE_NETWORK_ISOLATION=false`, and records that choice in its audit trail at every start. Use it only with invented data and keys made for this machine.

A node with real data leaves that setting on and runs steps with Podman or Apptainer, where each step gets no network, only its own workspace, and a clean environment. The README says what each runner guarantees.

## The image

`infra/docker/dockerfile/agent.Dockerfile` builds one image for every process of a node:

| Process | Command |
|---|---|
| API (the default) | `uvicorn main:app --host 0.0.0.0 --port 8000` |
| page | `python -m ui` |
| keys, once | `python -m node.keys init --out <dir>` |
| database, at each update | `python -m store migrate` |

It runs as an unprivileged user (uid 10001) that cannot change the code in `/app`. Everything it keeps goes under `/data`, so mount a volume there.

With the `subprocess` runner the tools run in this image, so it has what they ask for. They are built on Ubuntu 24.04, and a third of them do not start on Debian 12, whose glibc is older, so the image is Debian 13. It also has libcurl, for samtools.

## Settings a node needs

`.env.example` lists every setting. These are the ones a node in a silo cannot do without:

| | |
|---|---|
| Name | `BIOCHEF_NODE_NAME`, the same for the API and the page. The page refuses to start without it |
| Signing key | `BIOCHEF_NODE_SIGNING_KEY=/data/keys/node-signing.pem`. `python -m node.keys init --out /data/keys` makes both keys, and the API and the page refuse to start without them |
| Encryption key | `BIOCHEF_NODE_ENCRYPTION_KEY=/data/keys/node-encryption.pem` |
| Database | `BIOCHEF_DB_URL=sqlite:////data/agent.db`, the same for the API and the page. The default is in `/var/lib/biochef`, which this image does not have |
| Audit trail | `BIOCHEF_AUDIT_LOG=/data/audit.jsonl`, the same for the API and the page. The page refuses to start without it |
| Tools | `REGISTRY_URL` names the global registry, or a registry inside the silo that holds a copy of it. The signed catalogue names the registry it was published for, and the agent refuses it from any other name, so a copy has to answer to the same name inside the silo |
| Credentials | `REGISTRY_USERNAME` and `REGISTRY_PASSWORD` are placeholders for a registry without authentication. Leave them set: defined but empty, the registry client asks for a user name, and the first tool the agent fetches fails |
| Data | `BIOCHEF_DATA_SOURCES` includes `localpath`, and `BIOCHEF_LOCAL_ROOT` is the directory with the datasets |
| Runs | `BIOCHEF_RUN_ROOT` is a directory that exists and that the agent owns |
| Results | `BIOCHEF_EGRESS_MODE` is `manual` or `airlock`. Setting it is what makes the agent a node |
| Visas | `BIOCHEF_PASSPORT_VISA_ISSUERS`, `BIOCHEF_PASSPORT_REQUIRE_VISA` and `BIOCHEF_PASSPORT_VISA_MAX_AGE` |
| Page | `BIOCHEF_UI_IDENTITY=header`, and who may set that header |

## Changing this stack

Every command below starts with `docker compose -f infra/docker/compose.yaml`.

| What you want | How |
|---|---|
| other ports | `AGENT_PORT=8100` before the command, also `REGISTRY_PORT` and `PAGE_PORT` |
| agent logs | `logs -f agent` |
| a shell in the agent | `exec agent sh` |
| your agent changes | `up --build` |
| start over | `down -v`, which also empties the registry and the page's data |

Every port binds to `127.0.0.1`. `BIND_HOST=0.0.0.0` makes the agent and the registry reachable from your network, where anyone can call the agent and push to the registry, so use it only on a network you trust. The page stays on this machine.
