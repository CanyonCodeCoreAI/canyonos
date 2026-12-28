# Operator

The operator runs CanyonOS workflow groups on Kubernetes. It is a Go controller manager
(kubebuilder, controller-runtime) that does there what the [Reconciler](RECONCILER.md)
does on Docker and EC2.

A deploy renders a CanyonProject and one CanyonAgent per agent. The operator turns them
into the workflow group's Redis and Global Controller, and each agent's pods, and keeps
every agent at its replica count with rolling updates and an ordered teardown. It also
writes the replica records and the routing table to the workflow group's Redis, so the
controllers read the same keys they read on Docker.

The Global Controller still decides how many replicas run. It patches each CanyonAgent's
`/scale` subresource.

## How it fits

```mermaid
flowchart TB
    CLI["canyonos deploy"] -->|"creates, uploads"| B["CanyonBuild"]
    B -->|"build Job: apply-project"| P["CanyonProject"]
    B -->|"build Job: apply-project"| A["CanyonAgent"]
    P --> O["Operator"]
    A --> O
    O --> W["Redis, Global Controller,<br/>agent StatefulSets"]
    O -->|"replica records, routing"| R["Workflow group Redis"]
    G["Global Controller"] -->|"patches /scale"| A
```

## Resources

All three are in `canyonos.canyoncode.ai/v1alpha1`.

| Resource      | Short name | One per                               | Becomes                                                                   |
| ------------- | ---------- | ------------------------------------- | ------------------------------------------------------------------------- |
| CanyonProject | `cproj`    | workflow group; several per namespace | Redis and Global Controller                                               |
| CanyonAgent   | `cagent`   | agent of a workflow group             | a StatefulSet and headless Service                                        |
| CanyonBuild   | `cbuild`   | in-cluster build of a workflow group  | a Job that receives the upload, builds images, applies the workflow group |

A CanyonProject reports the conditions `Ready`, `RedisReady` and `ControllerReady`. Its
`spec.endpoint.routes` lists the agent methods its workflows are called at. The operator
ignores `spec.endpoint.resources`.

A CanyonAgent's `metadata.name` must be its project's name, a hyphen, and the agent's
name lowercased with anything but letters, digits and hyphens turned into hyphens
(`HelloAgent` of project `acme` becomes `acme-helloagent`), by the rule
[Names](#names) gives. Core, the CLI and the Global Controller use the same rule. Any
other name is not run and reports `NameMismatch`, except the agent's name alone
(`helloagent`), which a project made before projects shared a namespace keeps until it
is deployed again; once a CanyonAgent of the new name runs the agent, the old one
reports `Superseded` and runs nothing.

## Names

Several projects share a namespace, so every object a project gets is named after it:
`<project>-<the name it had when a namespace ran one project>`. The rule is
`builders.ObjectName` (`internal/builders/names.go`), mirrored in
`canyonos_core/kubernetes/names.py`. The cases in
`internal/builders/testdata/object_names.json` are checked by the operator's Go tests
and, for the Python copy, by `bun run kubernetes-names:check`.

| Object                                                           | Name                         | `app.kubernetes.io/name` |
| ---------------------------------------------------------------- | ---------------------------- | ------------------------ |
| Redis: StatefulSet, Service, NetworkPolicy, password Secret      | `<project>-canyonos-redis`   | `canyonos-redis`         |
| The Global Controller: Deployment, ServiceAccount, Role, binding | `<project>-canyonos-gc`      | `canyonos-gc`            |
| The API key hash's Secret                                        | `<project>-canyonos-api-key` | `canyonos-api-key`       |
| The NetworkPolicy for the project's pods                         | `<project>-canyonos-pods`    | `canyonos-pods`          |
| An agent's CanyonAgent, StatefulSet and headless Service         | `<project>-<agent>`          | the CanyonAgent's name   |

A name longer than 52 characters (a StatefulSet's pods carry
`controller-revision-hash: <name>-<10 characters>`, at most 63), or one that is not a
Service name (a project name starting with a digit or holding a dot), becomes
`<project, shortened>-<hash>-<suffix>`: the hash is the first 8 hex characters of the
sha256 of `<project>/<suffix>`, so two projects never shorten to one name, and an `x`
comes first when the project's name does not start with a letter. A suffix too long to
keep is shortened with the rest, `<project>-<suffix>` cut, then `-<hash>`. Examples:
`acme-canyonos-endpoint`; `checkout-workflows-for-th-4860afd5-canyonos-endpoint` for
`checkout-workflows-for-the-production-org`; `x1st-b107436b-endpoint` for `1st`.

Callers call each workflow through the CanyonOS API, at `/<workflow_id>`. The API sends
the call over gRPC to a pod of the route's agent. The operator deletes the endpoint's
HTTP Service and Ingress, `<project>-canyonos-endpoint`, that an earlier release made.

Every object carries `canyonos.canyoncode.ai/project: <project>`, and every selector
(Services, StatefulSets, the Deployment, NetworkPolicies) includes it, so no selector
of one project matches another's pods. Agents' pods also carry
`canyonos.canyoncode.ai/agent: <CanyonAgent name>`. A name is not proof against
another project: `acme-stage` with agent `x` and `acme` with agent `stage-x` would both
name a CanyonAgent `acme-stage-x`. The operator never adopts or changes an object it
does not control (`... is not managed by CanyonOS`), and `apply-project` refuses to
apply over an object labelled with another project.

## Network policies

Each project gets two NetworkPolicies, for ingress only:

- `<project>-canyonos-redis` admits, to its Redis on 6379, the project's own pods
  (`canyonos.canyoncode.ai/project: <project>`), the operator's namespace, and the
  cluster's CanyonOS API pod (`app.kubernetes.io/name: canyonos-api` in the API's
  namespace), when the operator runs with `--api-namespace`.
- `<project>-canyonos-pods` admits, on any port, the same three to every pod of the
  project: `podSelector` `canyonos.canyoncode.ai/project: <project>`.

An agent's pod takes calls from the CanyonOS API on its gRPC port, 50051. The API sends
each workflow call straight to a replica of the route's agent, and each answer to the
replica that asked the question. See [Request lifecycle](CONTROLLER.md#request-lifecycle)
and [Answering a question](CONTROLLER.md#answering-a-question).

A project made before calls went straight to agents ran an endpoint: a StatefulSet and
headless Service `<project>-endpoint` and a certificate Secret
`<project>-canyonos-tls-endpoint`. The operator removes it. It deletes the endpoint's
replica and routing entry in Redis first, so the API stops sending calls to it. Then it
deletes the objects. It removes only objects the project made.

NetworkPolicies add up: a pod any of them selects takes what any of them admits. The
contract for a namespace several projects share: whoever owns the namespace (the
CanyonOS platform, say) adds no policy admitting every pod of the namespace
(`podSelector: {}` in `from`). Then each project's pods take traffic only from their
own project, the operator, the CanyonOS API, and what another policy admits. The
kubelet's probes are not subject to NetworkPolicy.

## Moving a project to its own names

A project made when a namespace ran one project moves on the first reconcile by an
operator of this release; its pods restart once.

- Its objects of the old names (`canyonos-endpoint`, `endpoint`, `canyonos-redis`,
  `canyonos-gc`, `canyonos-api-key`) that it controls are deleted, and objects of its
  own names made. Another project's objects are never touched: the project does not
  control them.
- Its Redis's old StatefulSet is deleted orphaning its disk, and its pod deleted; once
  that pod is gone, its Redis of the new name mounts the old disk,
  `data-canyonos-redis-0`, which the project then owns, so the data (queued calls,
  results, questions) carries over and the disk goes with the project.
- Its CanyonAgents keep their old names, and their StatefulSets, until the workflow
  group is deployed again: `apply-project` then applies CanyonAgents of the new names
  and deletes the old ones, carrying over an autoscaled count. The old one unroutes
  nothing the new one has taken over.
- The Global Controller scales `<project>-<agent>`, falling back to the agent's old name.

## How it works

1. A CanyonProject creates Redis first. The Global Controller starts once Redis is
   ready.
2. A CanyonAgent starts once the CanyonProject's `RedisReady` condition is true.
3. Each pod's readiness probe is the Local Controller's `/readyz`. Pod changes requeue
   the agent, and the operator writes what is ready to Redis.
4. A pod that is deleted leaves routing at once. A `preStop` pause keeps it taking calls
   while routing reloads, then the Local Controller drains on SIGTERM (see
   [Teardown](RECONCILER.md#teardown)).
5. Updates are a surge update the operator runs itself: one extra replica from the new
   revision, then old pods replaced one at a time once the new ones are ready.
6. A pod still stopping a minute after its grace period ends counts as lost and is
   force-deleted so the StatefulSet can replace it.
7. A pod whose container cannot start (an image it cannot pull, a crash loop) makes its
   CanyonAgent `Ready=False` with reason `CannotStart`, which fails a deploy at once. The
   deploy gives the error the agent failed to load with, read from its pod's log, or else
   the pod's reason.
8. The operator's `/healthz` fails once one reconcile has run for 15 minutes, so its
   liveness probe restarts it, as the Global Controller restarts a stalled Reconciler.

`spec.auth.apiKeyHash` says who may call the workflow group's workflows: the sha256 of
its API key, as 64 lowercase hex characters (see [API key](../guides/AUTHORIZATION.md)).
The flow:

1. The CLI sends the API key's hash to the CanyonOS API, which writes
   `{"apiKeyHash": "<hash>"}` into the CanyonBuild's `spec.auth`, or leaves `spec.auth`
   out when the workflow group has no key.
2. The build pod gets it as `CANYONOS_API_KEY_HASH`, and its `apply-project` writes it into
   the CanyonProject's `spec.auth.apiKeyHash`.
3. The operator keeps it in the project's Secret `<project>-canyonos-api-key` (key `hash`, empty
   for none), and the Global Controller reads `CANYONOS_API_KEY_HASH` from that Secret,
   never from its pod spec. The Secret's version on the pod template
   (`canyonos.canyoncode.ai/api-key`) restarts the Global Controller on a new key.

The key itself never reaches the cluster. A CanyonProject without `spec.auth` gets an
empty hash, so the CanyonOS API lets anyone who reaches it call its workflows.

The operator never adopts an object it did not create. Pods that sign in to Redis carry
the ID of the passwords they use (`canyonos.canyoncode.ai/redis-login`), so new
passwords restart them. On an external Redis that ID is the password Secret's version.
How a rotation runs is in
[Redis users and passwords](../guides/KUBERNETES.md#redis-users-and-passwords).

The operator also keeps each project's CA and signs every part's certificate, so Redis,
gRPC between replicas and the CanyonOS API's reads are mutual TLS; a project on an external
Redis gets none. See [Internal TLS](CONTROLLER.md#on-kubernetes).

## The Redis contract

On Kubernetes there is no Reconciler, so the operator writes the keys the Reconciler
writes on Docker, from what Kubernetes reports. The operator and the Reconciler must
write the same formats, since the Global Controller and the Local Controllers read them without
knowing which one wrote them.

| Key                              | Holds                                                             |
| -------------------------------- | ----------------------------------------------------------------- |
| `agent_instance:<replica_id>`    | One record per pod that is ready and not terminating              |
| `agent:<Agent>:instances`        | The agent's replica IDs                                           |
| `agent:<Agent>:desired_replicas` | Mirrored from the CanyonAgent's `spec.replicas`                   |
| `routing_table:*`                | `agents`, `addresses`, `stateful`, `up`, `replicas`               |
| `operator:<Agent>:addresses`     | The operator's own list of addresses whose status keys may remain |

The replica ID is the agent's name and the first 8 hex digits of its pod's UID
(`HelloAgent-3f2a9c1e`), so a replaced pod gets a new ID, as on Docker. The records and each pod's env follow core's replica contract,
`packages/core/canyonos_core/controller/replica_contract.json`, which the envtest suites
and the kind E2E check. Both reconcilers write through one function, so neither drops
the other's agents, and the operator rewrites everything at least once a minute in case
Redis lost it. For the full schema, see
[Redis schema](RECONCILER.md#redis-schema).

## The CanyonOS API, deletion and install

- **Project list:** with `--api-namespace`, which the chart always passes, the operator
  keeps one Secret there, `canyonos-api-projects`, listing each workflow whose Redis is
  ready and how to sign in to it, the project's client certificate included when the
  operator runs that Redis. Each workflow's Redis admits the CanyonOS API's pod from
  that namespace, and each Global Controller sends it telemetry
  (`CANYONOS_API_OTLP_ENDPOINT`). Until v0.2.6 the operator also takes the flag as
  `--dashboard-namespace` and sets `CANYONOS_DASHBOARD_OTLP_ENDPOINT` too, their names
  before 0.2.5.
- **The CanyonOS API:** the chart, not the operator, installs it in its own namespace,
  `canyonos` (`api.namespace`), with its database, whether or not `dashboard.enabled`
  adds the dashboard. The CLI reaches it through a port-forward, which every signed-in
  user may open (the Role `canyonos-api-forward`). It checks each caller's token with a
  TokenReview and a SubjectAccessReview on CanyonProjects, then acts as its own
  ServiceAccount `canyonos-api` (ClusterRole `canyonos-api`, cluster-wide even with
  `watchNamespaces`): it applies each workflow's `.env` Secrets and its CanyonBuild,
  sends the build pod the upload, and reads, annotates and deletes the CanyonProject the
  build applies. Its pod's `core` container, from the core image, runs the
  `canyonos_core.cli` commands it needs (unpacking a workflow, the deploy's plan, the
  build's upload) and gets no Kubernetes token. See
  [The CanyonOS API](../guides/KUBERNETES.md#the-canyonos-api).
- **API key:** there is no chart-wide one. The API reads each CanyonProject's
  `spec.auth.apiKeyHash` when it starts, and a workflow group's routes take only that
  workflow group's key. Of two CanyonProjects claiming one workflow group id,
  the older is the workflow group's; a later one, made by hand in another namespace,
  sets no key.
- **Deletion:** the finalizer `canyonos.canyoncode.ai/teardown` holds a CanyonAgent or
  CanyonProject until it is taken down in order. An agent is unrouted, then its
  StatefulSet is deleted and its pods drain. A CanyonProject deletes its agents, and an
  endpoint it still has, waits for their pods, then cleans its keys from Redis. An unreachable Redis is
  skipped after five minutes.
- **Install:** the Helm chart installs the operator as a Deployment, with leader
  election. Its flags and options are in `charts/canyonos-operator/values.yaml`.
- **Generated files:** `make manifests` generates the CRDs and the manager's RBAC into
  the chart from the Go types and `+kubebuilder:rbac` markers. CI fails if they are not
  committed.

## Code

Paths are relative to `packages/operator`.

| Path                        | What it holds                                                                                |
| --------------------------- | -------------------------------------------------------------------------------------------- |
| `api/v1alpha1/`             | The CRD types                                                                                |
| `cmd/main.go`               | The manager, its flags and caches                                                            |
| `internal/controller/`      | The reconcilers, rollout, teardown and the CanyonOS API's project list                       |
| `internal/builders/`        | The Kubernetes objects each resource becomes, including the agent's environment (`agent.go`) |
| `internal/redisstate/`      | The replica records and routing table written to Redis                                       |
| `charts/canyonos-operator/` | The Helm chart; `crds/` and `files/role.yaml` are generated                                  |

## Changing it

From `packages/operator`, `make manifests generate fmt vet test lint` runs everything
CI runs: envtest for the controllers in `internal/controller/`. For the whole path on a
real cluster, see [Kubernetes on kind](../contributing/DEVELOPMENT.md#kubernetes-on-kind).

- A CRD type change: run `make generate manifests`, and update the Python renderer in
  core with it.
- A Redis key change: change core's side first, then the operator's writer
  (`internal/redisstate/writer.go`).

The user guide is [Kubernetes workflow group](../guides/KUBERNETES.md).
