# Kubernetes workflow group

This guide runs a workflow on a Kubernetes cluster, either a local one to try it or your
own. It is for the cluster admin who installs CanyonOS once, and for developers who
deploy workflows there.

The CanyonOS operator, installed once per cluster, runs each workflow's Redis, Global
Controller, endpoint and agents in the workflow's namespace. Its chart also installs the
CanyonOS API, which `canyonos deploy` uploads the workflow to and which takes every call
to a workflow; the cluster then builds the agents' images, pushes them to your registry
and starts them. Nothing else on the cluster changes. How the operator works is in
[Operator](../architecture/OPERATOR.md).

A workflow group is laid out as for a [Docker deploy](LOCAL.md): `canyonos deploy` takes
the workflow folders to deploy, and keeps the workflow group's `workflow_group.yaml` in
its record, `~/.canyonos/workflows/<workflow group>/`. The whole workflow group is one
CanyonProject. With `deploy_mode: toy`, each workflow's agents build into one image and
run as one CanyonAgent.

## What you need

- The CanyonOS CLI, [installed](../INSTALLATION.md), and
  [`kubectl`](https://kubernetes.io/docs/tasks/tools/).
- A cluster with the CanyonOS operator of the CLI's release on it. To try CanyonOS on
  your own machine, `canyonos provision local` makes one. On your own cluster, the admin
  installs the operator with [Helm](https://helm.sh/docs/intro/install/) 3.
- A container registry that the cluster's builder can push to and its nodes can pull
  from. A local cluster comes with one on `localhost:5001`.

Each person needs this access to the cluster:

| Who                   | Needs                                                                                                                                            |
| --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| Installs the operator | Cluster admin: the chart installs CRDs, cluster roles and namespaces                                                                             |
| Deploys a workflow    | The edit role in the workflow's namespace. For `canyonos deploy` to create the namespace, also permission to create namespaces; else ask for one |
| Opens the dashboard   | Permission to port-forward to `svc/canyonos-dashboard` in the `canyonos` namespace, and a workflow group's API key                               |

Every signed-in user may port-forward to the CanyonOS API, as `canyonos deploy` does; the
API then checks with Kubernetes what each one may do. See
[Permissions and Pod Security](#permissions-and-pod-security).

## Set up the cluster

<div class="tabs" markdown>

<div class="tab" data-label="Local cluster" markdown>

`canyonos provision local` makes a Kubernetes cluster on this machine, with CanyonOS on it.
It needs Docker with 4 CPUs and 8 GB of memory or more,
[`kind`](https://kind.sigs.k8s.io/docs/user/quick-start/#installation) and `kubectl`:

```bash
brew install kind kubectl                            # macOS
winget install Kubernetes.kind Kubernetes.kubectl    # Windows
```

Then make the cluster:

```bash
canyonos provision local    # about 10 minutes the first time
```

It makes:

1. A registry on `localhost:5001`.
2. A kind cluster named `canyonos`, with one control plane and one worker
   (`--workers 3` for more, when the cluster is made). It has Calico, so NetworkPolicy
   is enforced, metrics-server, and Pod Security `restricted` in every namespace.
3. CanyonOS of the CLI's release, with the builder and the dashboard. The dashboard
   opens each workflow group with that workflow group's own API key.

`kubectl` then points at the new cluster. After you upgrade the CLI, run
`canyonos provision local` again to bring the cluster to the same release.

To use [k3d](https://k3d.io/stable/#installation) instead of kind
(`brew install k3d`), run `canyonos provision local --k3d`. It makes a lighter cluster, the
same one the CanyonOS platform's local stack makes, so the two share it: k3d's
`canyonos`, one node, with its registry `k3d-canyonos-registry` on `localhost:5001`. k3s
enforces NetworkPolicy and ships metrics-server itself; it has no Traefik, no servicelb
and no Pod Security `restricted`. It leaves kubectl's current context as it is: deploy
to it after `kubectl config use-context k3d-canyonos`. A workflow group deployed with
`canyonos deploy --target kubernetes` and no `kubernetes:` block goes to the namespace
`canyonos-local-dev`. `canyonos provision teardown local` deletes the cluster whichever made it; only
one of the two can exist at a time.

To develop CanyonOS itself on a local cluster, see
[Kubernetes on kind](../contributing/DEVELOPMENT.md#kubernetes-on-kind).

</div>

<div class="tab" data-label="Existing cluster" markdown>

A cluster admin installs the operator once, with Helm, from the chart each release
publishes:

```bash
helm install canyonos oci://ghcr.io/canyoncodecoreai/charts/canyonos-operator \
  --version <version> --namespace canyonos-system --create-namespace
```

`<version>` is the CLI's, as `canyonos --version` prints it.

The chart always installs the [CanyonOS API](#the-canyonos-api) too. Unless
`database.url` names a Postgres of yours, it runs the API's Postgres on a 1Gi
PersistentVolumeClaim, so the cluster needs a default StorageClass, or set
`database.storageClassName`. The API takes no chart-wide API key: each workflow group's
routes take the key its deploy set (see [Dashboard](#dashboard)). The in-cluster image
builder and the optional [dashboard](#dashboard) come with it.
Add any of the [operator settings](#operator-settings) below.

Where your cluster's policy forbids privileged namespaces or pods (Pod Security enforced
cluster-wide, a Kyverno or Gatekeeper rule), this install fails, or the builder never
starts: install with `--set builder.enabled=false`. Deploys then can't build images in
the cluster. See [Permissions and Pod Security](#permissions-and-pod-security).
OpenShift 4.20 or later takes the install as it is, builder included: see
[OpenShift](#openshift).

</div>

</div>

The CLI and the operator must be the same release, because every CanyonOS image the
cluster runs comes from the operator's release. A deploy from a CLI of another release
stops before it uploads anything, and says whether to upgrade the operator or use the
matching CLI. See [Upgrading the operator](#upgrading-the-operator).

### Operator settings

Set these with `--set` on `helm install`:

| Setting                            | Default                           | What it does                                                                                                                                                                                                                                                                                                                |
| ---------------------------------- | --------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `builder.enabled`                  | `true`                            | Installs the in-cluster image builder (rootless BuildKit in `canyonos-build`). Every deploy builds with it. Turn it off only where policy forbids its privileged namespace.                                                                                                                                                 |
| `builder.registryAliases`          | `{}`                              | A registry the builder reaches by another name than the nodes pull it by. kind: `{"localhost:5001": "kind-registry:5000"}`.                                                                                                                                                                                                 |
| `builder.insecureRegistries`       | `[]`                              | Registries the builder may push to over plain HTTP. Use it for a local kind registry only.                                                                                                                                                                                                                                  |
| `dashboard.enabled`                | `true`                            | The dashboard, an optional web app for every workflow on the cluster. The CanyonOS API is installed either way. See [Dashboard](#dashboard).                                                                                                                                                                               |
| `watchNamespaces`                  | `[]`                              | Empty: workflows may run in any namespace, and the operator has cluster-wide permissions. A list: only those namespaces, with the operator's permissions granted in them alone.                                                                                                                                             |
| `userRoles.enabled`                | `true`                            | Whoever may administer, edit or view a namespace may do the same with its CanyonProjects, CanyonAgents and CanyonBuilds. This is what makes a namespace's edit role enough to deploy.                                                                                                                                       |
| `imageRegistry`                    | `ghcr.io/canyoncodecoreai`        | Where CanyonOS's own images come from. Each image setting left empty is `<imageRegistry>/canyonos-<name>:<version>`. Point it at a registry mirror that holds them under the same names.                                                                                                                                    |
| `controllerImage`                  | this release's `canyonos-core`    | The image that every workflow's Global Controller and endpoint, the in-cluster build, and the CanyonOS API's `core` container run.                                                                                                                                                                                          |
| `image.repository`, `image.digest` | this release's operator           | The operator's own image. Prefer a digest.                                                                                                                                                                                                                                                                                  |
| `maxDrainSeconds`                  | `0`                               | The longest a stopping agent replica may take, in seconds from its pod's deletion. It fails its unfinished calls and stops before then. `0`: the pod's grace period (180 s). On spot machines, set it below the cloud's notice, for example `90` on AWS.                                                                    |
| `agentTmpSize`                     | `1Gi`                             | The most each agent replica may write to `/tmp`, the only place it may write: its root, `/app` included, is read-only. Kubernetes evicts a pod that writes more. See [Where agents write](#where-agents-write).                                                                                                             |
| `redisImage`                       | the operator's default            | The image of each workflow's Redis, for a mirror.                                                                                                                                                                                                                                                                           |
| `metrics.enabled`                  | `true`                            | Serves the operator's Prometheus metrics on `8443` over HTTPS. Callers need the `canyonos-metrics-reader` role.                                                                                                                                                                                                             |
| `openshift`                        | detected                          | Whether the cluster is OpenShift. Unset, the chart checks for OpenShift's `security.openshift.io` API. Set it when the chart is rendered without the cluster's API versions (`helm template` without `--api-versions`). See [OpenShift](#openshift).                                                                        |
| `fixedUsers`                       | `false` on OpenShift, else `true` | Runs every CanyonOS pod (workflows, builds, the CanyonOS API and dashboard) as the user IDs its image expects. `false` leaves them to the platform, which only OpenShift does: elsewhere the core and Redis images would start as root, which the pods refuse. Replaces `dashboard.fixedUsers`, whose `false` still counts. |
| `database.url`                     | none                              | The CanyonOS API's database: the URL of a Postgres of yours, `postgresql://user:password@host:5432/dbname`, which the chart keeps in a Secret and the API reads as `DATABASE_URL`. Set, the chart runs no Postgres: no pod, Service or disk. Unset, it runs one; see [CanyonOS API settings](#canyonos-api-settings).      |

The CanyonOS API's, its database's and the dashboard's own settings are under
[CanyonOS API settings](#canyonos-api-settings).

### Permissions and Pod Security

What CanyonOS asks of your cluster:

- The operator reads only the Secrets it needs, by name: the Redis passwords and each
  project's CA and certificates, which it makes itself (see
  [Internal TLS](../architecture/CONTROLLER.md#on-kubernetes)). It never lists Secrets.
- It never changes an object it did not create.
- Every pod it creates meets the `restricted` Pod Security profile. Agents get no
  Kubernetes API token, and run with a read-only root; see
  [Where agents write](#where-agents-write).
- The builder's namespace, `canyonos-build`, is the one exception: it is `privileged`,
  because BuildKit's user namespaces need seccomp and AppArmor unconfined. Nothing else
  runs there, and only build pods may reach it.
- The CanyonOS API acts for each caller only as far as Kubernetes lets that caller: it
  checks the caller's kubectl token (a TokenReview), then asks whether they may `get`
  (to read) or `update` (to change) CanyonProjects in the workflow's namespace (a
  SubjectAccessReview). Its own ServiceAccount, `canyonos-api` in `canyonos`,
  has the ClusterRole `canyonos-api`: it may create and patch Secrets (each workflow's
  `.env`), delete labeled Secrets and ConfigMaps, read pods and their logs, manage
  CanyonBuilds, and list, patch and delete CanyonProjects and list CanyonAgents. The
  build pod, not the API, applies the CanyonProject and its CanyonAgents.
- That ClusterRole is cluster-wide even with `watchNamespaces`: the API finds every
  workflow's CanyonProject after a restart, and deploys into any namespace its caller
  may change.
- Every signed-in user may port-forward into `canyonos` (the Role
  `canyonos-api-forward`, bound to `system:authenticated`), because the CLI reaches the
  API that way. A port-forward can't be limited to one pod, so it reaches the dashboard
  and Postgres too: Postgres still needs its password, and the API's routes each
  workflow group's own key.
- The API's pod gets its Kubernetes token in its `api` container only, not in `core`.

## Point a workflow at the cluster

Put `target: kubernetes` at the top of the workflow group's `workflow_group.yaml`, in
its record, and a `kubernetes:` block under it, as [Configuration](#configuration)
shows. Before the first deploy, put them in a `workflow_group.yaml` in the folder you
deploy from: the first deploy copies it into the record.

## Deploy and run

```bash
canyonos deploy .    # build in the cluster, start, wait until ready
canyonos status      # where it answers and any part that is unhealthy (--json for scripts)
canyonos query "hi"   # send one query to the deployed workflow and show the result
canyonos logs        # the Global Controller's logs (or an agent's, or one replica's by its ID)
```

`canyonos deploy --api-key <key>` sets the workflow group's API key, as on Docker (see
[API key](AUTHORIZATION.md)); later deploys reuse it. Without a key, anyone who
reaches the CanyonOS API can call the workflow. The deploy prints the workflow's URL and
the `curl` commands to call it. Every command uses the workflow's `target`.

**Estimated time:** on a cluster that already runs CanyonOS, pointing a workflow at it
is two keys in `workflow_group.yaml` and the deploy is one command; the cluster then
builds each agent's image. A local cluster from `canyonos provision local` takes about 10
minutes the first time.

### What a deploy does

The CLI needs no Docker for this. `canyonos deploy` uploads `workflow_group.yaml`, its
`.env` and each workflow folder to the [CanyonOS API](#the-canyonos-api), through a
port-forward, signed in with your kubectl login. `.git`, `.venv`, `node_modules` and
`__pycache__` are never uploaded. Then:

1. Creates the namespace if it's missing, labeled as made by CanyonOS.
2. The API turns the workflow group's `.env` into a Secret for the Global Controller,
   and each workflow's `.env`, on top of the workflow group's, into a Secret for that
   workflow's agents, unless `env_secret` names your own.
3. The API asks the operator for a build (a CanyonBuild), with the sha256 of the
   workflow group's API key in `spec.auth.apiKeyHash` (never the key itself), and uploads the
   workflow group to the build's pod. `.env` and every other `.env*` file never reach it.
4. The build builds each agent's image on the cluster's builder, pushes it by digest,
   and applies the workflow group's objects from its config, its CanyonProject carrying
   that hash in `spec.auth.apiKeyHash`. The operator hands it to the Global Controller
   from the Secret `<project>-canyonos-api-key`. A redeploy of unchanged code restarts nothing.
5. The API waits until the operator reports the workflow and every agent ready; the CLI
   then opens the dashboard.

The first deploy writes a `workflow_group_id` into the record's `workflow_group.yaml`,
and later deploys keep it, so telemetry stays under one workflow across deploys and
targets. A `workflow_group.yaml` with a `workflow_group_id` that a new record starts
from keeps that ID. The workflow's CanyonProject is named after its workflow group's
name, its folder's name without that ID (`helloworld`), so a second workflow group of
that name is refused in a namespace where one runs.

### Several workflow groups in one namespace

A namespace can run several workflow groups side by side. Each one's objects are named
after its CanyonProject, `<project>-canyonos-redis`, `<project>-endpoint`,
`<project>-<agent>` and so on, and labelled `canyonos.canyoncode.ai/project:
<project>`, so they share nothing: not Redis, not the endpoint, not an agent of the
same name. A NetworkPolicy per workflow group, `<project>-canyonos-pods`, admits its
pods to each other but not to another workflow group's. A deploy is refused only where
another workflow group already runs under the same CanyonProject name. The names, the
policies, and how a workflow group from an earlier release moves to them are in
[Operator](../architecture/OPERATOR.md#names).

### The build's identity

Every build in a namespace runs as the ServiceAccount `canyonos-build`, so a role
binding can name it before any build runs: on OpenShift, the `system:image-builder` role
it pushes to the built-in registry with (see [OpenShift](#openshift)). The build's pod
runs `buildx` and applies the workflow group's objects; each image's build steps run in
the BuildKit pod, as its own `buildkitd` ServiceAccount, with no Kubernetes token, so
nothing granted to `canyonos-build` reaches them. The build never pushes with cloud
credentials (EKS Pod Identity, IRSA, GKE Workload Identity): for a cloud registry, give
the workflow group an `image_pull_secret`.

Without a `canyonos-build` in the namespace, the operator creates one and deletes it
with the last build, along with anything you added to it, such as annotations. To keep
your own, create it before the first deploy, without the
`app.kubernetes.io/managed-by: canyonos-operator` label: builds then use it as it is,
and the operator never changes or deletes it. Each build gets a Role of its own, bound
to `canyonos-build` while it runs, allowing only what applying its workflow group needs.

### Call a workflow

Every workflow on the cluster is called through the cluster's CanyonOS API, at
`/<workflow_id>`, with its workflow group's API key, as on Docker (see
[API key](AUTHORIZATION.md#send-the-key)).

| From                | Where the workflow is                                                                                                                                     |
| ------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| This machine        | `http://127.0.0.1:8080/<workflow_id>`, through the port-forward to `svc/canyonos-api` the CLI holds, or the next free port when `8080` is taken           |
| Outside the cluster | `https://<host>/<workflow_id>`, once the admin turns on `api.ingress` (see [CanyonOS API settings](#canyonos-api-settings))                               |

Without the Ingress, the API's NetworkPolicy admits only the dashboard and each Global
Controller; a port-forward is not subject to it. With the Ingress, it
admits requests from anywhere, and each workflow still takes only its workflow group's
key.

A background `canyonos` process holds the forward open, starts it again when the API's
pod is replaced, and runs until `canyonos stop`. Every workflow group deployed from this
machine shares it.

### Differences from Docker

The commands take the same options as on Docker, with these differences:

- `query` never deploys. It queries the workflow as deployed, once it's ready, through
  the port-forward to the CanyonOS API.
- `logs <agent>` keeps following until Ctrl-C, as `logs` does. `--no-follow` prints
  and exits.
- `deploy -v` has no effect.
- `canyonos sync`, and changes saved in `canyonos config`, don't reach the cluster. Run
  `canyonos deploy` again after any change.
- `deploy --api-key` and `--no-api-key` set the workflow group's key: for its workflows
  and its routes that read and change them on the cluster's CanyonOS API. The API reads
  each CanyonProject's `spec.auth.apiKeyHash` back when it starts.
- An agent may write only to `/tmp`; see [Where agents write](#where-agents-write).

### Where agents write

An agent's container has a read-only root, `/app` (its copy of the workflow folder) and
its installed packages included. It writes only to `/tmp`, an `emptyDir` that holds up
to the operator's `agentTmpSize`, 1 GiB unless set, and starts empty in each new pod.
`HOME` is `/tmp` too, so what libraries cache under `~` lands there.

A write anywhere else fails with `OSError: [Errno 30] Read-only file system`, a write to
a relative path included, since an agent runs in `/app`. Write scratch files under
`/tmp`, as Python's `tempfile` does, and keep what must last in a store outside the
replica. `canyonos validate` warns about such writes; see
[What `canyonos validate` checks](IMAGES_AND_DEPENDENCIES.md#what-canyonos-validate-checks).

A pod that writes more than `agentTmpSize` to `/tmp` is evicted, and the calls it was
running fail. Raise it with `--set agentTmpSize=4Gi` on `helm upgrade`.

## Configuration

The block, with its two required settings, is:

```yaml
target: kubernetes
kubernetes:
  namespace: acme # created on deploy if missing and you may create it
  registry: registry.example.com/acme # where images are pushed, and nodes pull from
```

`${VAR}` in the block is filled in from the workflow group's `.env`, which also holds the only
values the build and the Global Controller see. A `${VAR}` in a workflow's config is
filled in from that file too, not from the workflow's own `.env`.

Optional settings:

| Setting                 | Default                 | What it does                                                                                                                                                                                                                                         |
| ----------------------- | ----------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `platform`              | the nodes' own          | `linux/amd64` or `linux/arm64`. Left out, the build targets the architecture of the node it runs on, so an ARM cluster (Graviton, kind on Apple silicon) gets ARM images. On a mixed cluster, set it and a `node_selector` for `kubernetes.io/arch`. |
| `image_pull_secret`     | none                    | A `docker-registry` Secret in the namespace, for a private registry. The build pushes with it, and every pod pulls with it.                                                                                                                          |
| `service_account`       | the namespace's default | The ServiceAccount agents run as, for IRSA or workload identity. Agents get no Kubernetes API token either way.                                                                                                                                      |
| `env_secret`            | made from `.env`        | An existing Secret to give every pod as its environment, instead of the one `canyonos deploy` makes from `.env`.                                                                                                                                     |
| `node_selector`         | none                    | The node labels the workflow's pods must match.                                                                                                                                                                                                      |
| `shutdown_grace_seconds` | `180`                  | How long a stopping agent replica may finish the calls it took before it is killed, from 20 to 3600 seconds. A replica stops when it is replaced by a deploy or a restart, or scaled down. Calls still running at the end fail, or run again when the workflow sets `max_reruns`. The operator's `maxDrainSeconds` still caps it. |
| `redis.storage`         | `1Gi`                   | The disk of the Redis the operator runs.                                                                                                                                                                                                             |
| `redis.storage_class`   | the cluster's default   | The storage class of that disk.                                                                                                                                                                                                                      |
| `redis.host`            | none                    | Your own Redis (for example, ElastiCache) instead of one the operator runs. `redis.storage` and `redis.storage_class` then don't apply.                                                                                                              |
| `redis.port`            | `6379`                  | The port of your own Redis. Needs `redis.host`.                                                                                                                                                                                                      |
| `redis.tls`             | `false`                 | Connect to your own Redis over TLS. Needs `redis.host`.                                                                                                                                                                                              |
| `redis.password_secret` | none                    | A Secret with `password`, and optionally `username`, for your own Redis. Needs `redis.host`.                                                                                                                                                         |

Each agent's `resources` become its pods' limits: `cpu` cores, `memory` in MB, and `gpu`
as `nvidia.com/gpu`. Each pod requests 100m of CPU and all of its memory.

An `endpoint:` block in `kubernetes:` is refused: workflows are called through the
CanyonOS API, which the admin exposes with `api.ingress`.

On Kubernetes, `provider` and the `ec2-pool:` and `ec2-assign:` sections have no effect.
An `otel` destination on the local CanyonOS API or on `host.docker.internal` is skipped.
Every other
key is described in [Workflow config](WORKFLOW_CONFIG.md).

## Scaling

The Global Controller scales each agent through its CanyonAgent's `/scale`, the same way
an HPA would, within the bounds of `scaling.yaml` (see [Autoscaling](SCALING.md)). A
redeploy keeps the live count of autoscaled agents and keeps stopped agents at 0.

Don't add a HorizontalPodAutoscaler or a KEDA ScaledObject for a CanyonAgent: two
scalers undo each other's counts. The operator reports one as the agent's
`ScalingConflict` condition, and `canyonos status` and `canyonos deploy` show it. The
operator never changes your HPA.

Starting points for alerts:

- An agent's CPU above 70% of its limit for five minutes.
- The endpoint, which always runs one replica, above one core.
- p95 time to a result above 2 s.
- A CanyonAgent with `Ready=False` and reason `Unschedulable` or `CannotStart`.

## The CanyonOS API

Every install has one CanyonOS API, in the `canyonos` namespace, and every `canyonos`
command for a workflow on the cluster goes through it, from a port-forward to
`svc/canyonos-api`. The [dashboard](#dashboard) is one of its clients, as your own app
or script can be. Its pod, `canyonos-api`, under the `restricted` Pod Security profile,
runs:

- `api`, the API itself, from the `canyonos-api` image;
- `core`, from the `canyonos-core` image (`controllerImage`): the `canyonos_core.cli`
  commands the API hands it, such as checking and unpacking an uploaded workflow and
  packing the workflow group for its build. It has no Kubernetes token and no port.

They share the folder `/workspace`, where the uploaded workflow groups are kept while
the pod runs (`api.workspaceSize`, 4Gi). The CanyonOS API's database keeps each
workflow group's record and its telemetry: the chart's Postgres, `canyonos-db`, on a 1Gi
PersistentVolumeClaim, `data-canyonos-db-0`, or yours with `database.url`. When the pod
is replaced, the API finds the workflows running on the cluster again from their
CanyonProjects and keeps them running; the next `canyonos deploy` of each uploads its
files again.

- **How it reaches workflows:** the operator lists every workflow whose Redis is ready,
  with how to reach it, in the Secret `canyonos-api-projects`, so the API needs no
  access to any workflow's Secrets. Each workflow's Redis admits the API's pod and
  nothing else from that namespace, and each Global Controller sends its telemetry to
  the API.

To read its logs:

```bash
kubectl -n canyonos logs deploy/canyonos-api -c api    # or -c core
```

### CanyonOS API settings

| Setting                                                      | Default                                          | What it does                                                                                                                                                                                                                                                                         |
| ------------------------------------------------------------ | ------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `api.namespace`                                              | `canyonos`                                       | The namespace of the CanyonOS API, its database and the dashboard. Kept on uninstall, with the database's disk.                                                                                                                                                                      |
| `api.image`, `dashboard.image`                               | this release's `canyonos-api` and `canyonos-web` | The CanyonOS API's and the dashboard's images, for a mirror. The API's `core` container runs `controllerImage`.                                                                                                                                                                      |
| `api.existingSecret`                                         | none                                             | Your own Secret with `db-password` and a `redis-password-key` of 32 characters or more. Without it, the chart makes `canyonos-api` on install and keeps it. Set it when the chart is rendered without the cluster (`helm template`, Argo CD), which can't keep a generated password. |
| `api.workspaceSize`                                          | `4Gi`                                            | The CanyonOS API's `/workspace`, which holds every uploaded workflow group while its pod runs.                                                                                                                                                                                       |
| `api.metricsRawRetentionDays`                                | `3`                                              | Days to keep raw five-second metric ticks, which ranges of 30 minutes or less read.                                                                                                                                                                                                  |
| `api.metricsRollupRetentionDays`                             | `120`                                            | Days to keep five-minute rollups, which longer ranges read.                                                                                                                                                                                                                          |
| `api.ingress.enabled`                                        | `false`                                          | An Ingress for the CanyonOS API, so callers outside the cluster reach each workflow at `/<workflow_id>` on its host. Off, the API is reached inside the cluster and by port-forward only. On OpenShift, the router serves it as a Route.                                             |
| `api.ingress.host`                                           | none                                             | The host callers use, which the cluster's DNS and ingress controller serve. Required when the Ingress is on.                                                                                                                                                                         |
| `api.ingress.className`                                      | the cluster's default                            | The Ingress's ingress class.                                                                                                                                                                                                                                                         |
| `api.ingress.tls`                                            | `false`                                          | Serve the host over HTTPS with the ingress controller's own certificate: the Ingress gets one empty `tls` entry, which OpenShift's router makes an edge Route. Use it only with a controller whose default certificate callers trust.                                                |
| `api.ingress.tlsSecretName`                                  | none                                             | A Secret in `canyonos` with the host's certificate. The host is then served over HTTPS.                                                                                                                                                                                              |
| `api.ingress.annotations`                                    | `{}`                                             | Annotations for the ingress controller in use. On OpenShift, `haproxy.router.openshift.io/timeout` allows calls longer than the router's 30 seconds.                                                                                                                                 |
| `database.image`                                             | `postgres:16-alpine`                             | The database's image.                                                                                                                                                                                                                                                                |
| `database.storage`                                           | `1Gi`                                            | The database's disk, a PersistentVolumeClaim made unless `database.url` is set.                                                                                                                                                                                                      |
| `database.storageClassName`                                  | the cluster's default                            | The storage class of that disk.                                                                                                                                                                                                                                                      |
| `api.resources`, `database.resources`, `dashboard.resources` | see `values.yaml`                                | The CPU and memory of each. `values.yaml` also has each one's pull policy, node placement and priority under `api`.                                                                                                                                                                  |

### Settings renamed in 0.2.5

Up to 0.2.4 these settings were under `dashboard`. The chart reads the old keys until
v0.2.6, where the new key holds its default, and `helm upgrade` lists each old key you
set.

| Up to 0.2.4                                                                                  | From 0.2.5                                                        |
| -------------------------------------------------------------------------------------------- | ----------------------------------------------------------------- |
| `dashboard.namespace`, `dashboard.createNamespace`                                           | `api.namespace`, `api.createNamespace`                            |
| `dashboard.apiImage`, `dashboard.pullPolicy`                                                 | `api.image`, `api.pullPolicy`                                     |
| `dashboard.existingSecret`, `dashboard.workspaceSize`                                        | `api.existingSecret`, `api.workspaceSize`                         |
| `dashboard.metricsRawRetentionDays`, `dashboard.metricsRollupRetentionDays`                  | `api.metricsRawRetentionDays`, `api.metricsRollupRetentionDays`   |
| `dashboard.resources.api`, `dashboard.resources.core`                                        | `api.resources.api`, `api.resources.core`                         |
| `dashboard.api.ingress.*`                                                                    | `api.ingress.*`                                                   |
| `dashboard.nodeSelector`, `tolerations`, `affinity`, `imagePullSecrets`, `priorityClassName` | `api.nodeSelector` and the others under `api`                     |
| `databaseUrl`                                                                                | `database.url`                                                    |
| `dashboard.dbImage`, `dashboard.storage`, `dashboard.storageClassName`                       | `database.image`, `database.storage`, `database.storageClassName` |
| `dashboard.resources.db`                                                                     | `database.resources`                                              |
| `dashboard.webImage`, `dashboard.resources.web`                                              | `dashboard.image`, `dashboard.resources`                          |

## Dashboard

One dashboard serves every workflow on the cluster. It is an optional web app on the
[CanyonOS API](#the-canyonos-api), installed with the operator unless you pass
`--set dashboard.enabled=false`; `canyonos provision local` installs it too. It runs in the
`canyonos` namespace, under the `restricted` Pod Security profile.

```bash
canyonos serve    # http://127.0.0.1:8081, until canyonos stop
```

- **Opening it:** `canyonos deploy` opens it unless you pass `--serve false`, and says
  so and carries on when the cluster has none; `canyonos serve` opens it on its own. It
  is a port-forward held open in the background, like the CanyonOS API's, on `8081` or
  the next free port; a `dashboard_port` you set is never moved. `canyonos stop` closes
  it with the last workflow forwarded from this machine.
- **Who can open it:** someone allowed to port-forward to `svc/canyonos-dashboard` in
  `canyonos`, with a workflow group's API key; the dashboard is never exposed outside
  the cluster. As the local dashboard does, it asks for the key (see
  [API key](AUTHORIZATION.md#send-the-key)).
- **Which key it takes:** each workflow group's own, the one its `canyonos deploy
--api-key` set, whose sha256 its CanyonProject holds in `spec.auth.apiKeyHash`. A
  key shows the workflows of the workflow groups it opens and of the open ones, never
  another workflow group's. A redeploy with a new key holds from the next request; the
  API is not restarted. A CanyonProject made by hand in another namespace with a
  running workflow group's id sets no key: the API keeps the older one's.

## Stop and clean up

| Command                 | What it removes                                                                                                                                                                     | What stays                                                           |
| ----------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------- |
| `canyonos stop`         | The workflow's CanyonProject, and with it the endpoint, agents, Global Controller and Redis with its disk. The port-forwards to the CanyonOS API and the dashboard on this machine. | The namespace, the workflow group's ConfigMap and its `.env` Secrets |
| `canyonos clean`        | What `stop` removes, then the ConfigMap and the `.env` Secrets                                                                                                                      | The namespace, and everything on this machine but the port-forwards  |
| `canyonos provision teardown local` | The local kind cluster, and the port-forwards to it                                                                                                                                 | The registry and the images in it, unless you pass `--all`           |

- **Order:** `stop` takes the endpoint down first, so no new request arrives, then each
  agent, taken out of routing before its pods stop, and Redis and the Global Controller
  last; see [Operator](../architecture/OPERATOR.md#the-canyonos-api-deletion-and-install). It
  closes the port-forwards even when the cluster can't be reached. A workflow on your
  own Redis leaves none of CanyonOS's keys in it.
- **The namespace:** `clean` never deletes it, since it may hold more than the
  workflow. When `canyonos deploy` created it, `clean` prints the command to delete it.
- **`--all`:** `stop --all` and `clean --all` act on this machine only, so run
  `stop` or `clean` in each workflow's folder, or name the workflow group from any
  folder: `canyonos stop <workflow group>`.

## Upgrading the operator

Helm installs the CRDs once and never upgrades them, so apply a release's new CRDs
yourself before you `helm upgrade` to it, or its new fields are dropped.
`--force-conflicts` takes them over from Helm:

```bash
helm show crds oci://ghcr.io/canyoncodecoreai/charts/canyonos-operator --version <version> \
  | kubectl apply --server-side --force-conflicts -f -
helm upgrade canyonos oci://ghcr.io/canyoncodecoreai/charts/canyonos-operator \
  --version <version> --namespace canyonos-system --reuse-values
```

`--reuse-values` keeps every setting from the install. An image left to the chart
follows the new release; one you set by hand (`image.digest`, `controllerImage`,
`api.image`, `dashboard.image`) stays as it was, so pass its new value with `--set`. A
`dashboard.apiKeyHash` an older install set is no longer read: each workflow group's
routes take its own key. An upgrade from 0.2.4 also moves the CanyonOS API; see
[Upgrading from 0.2.4](#upgrading-from-024).

The build pushes each agent's image as `canyonos-<group>-<workflow>.<agent>` in
`registry`, each run of `.`, `_` and `-` written as one `.`, and none at the end.
Releases before OpenShift support pushed `canyonos-<group>-<workflow>--<agent>`, which
OpenShift's registry refuses, so the first deploy after an upgrade from one pushes to
new repositories, and every agent restarts on its new image name. Where a repository
must exist before a push, as on ECR, create the new ones first. Two agents whose images
would get one name, such as `x` and `_x`, are refused at deploy.

`--reuse-values` also keeps the builder and the dashboard as the install had them. An
install from 0.2.x, where both were off unless set, keeps them off: to turn
them on, add `--set builder.enabled=true --set dashboard.enabled=true`. A `helm upgrade`
without `--reuse-values` takes the new defaults instead, and turns both on, the builder's
privileged `canyonos-build` namespace included.

An upgrade from a release without internal TLS on Kubernetes turns it on for every
running workflow group (see [Internal TLS](../architecture/CONTROLLER.md#on-kubernetes)).
Redis takes only TLS from the moment it restarts, and the CanyonOS API reaches it again
once its mounted copy of `canyonos-api-projects` has the client certificate, so
requests fail for about a minute. Don't roll the operator back past this release: the
older operator keeps the TLS-only `redis.conf` but doesn't mount Redis's certificate,
so Redis can't start.

An upgrade from a release whose Redis has no memory limit gives every workflow group's
Redis a limit of 300 MB, 60% of its pod's 512 MiB, and lets the Global Controller run
`INFO` to watch it (see [Redis memory](../architecture/CONTROLLER.md#redis-memory)).
The operator writes the new `redis.conf` to the Secret `<project>-canyonos-redis`,
with the same passwords, and Redis restarts once to read it. Its data stays on its
disk. Calls running at that moment wait out the restart, as for any Redis restart.
Later, any change to Redis's settings or permissions restarts it once the same way.
A password rotation restarts nothing.

An upgrade from a release with `type: database` agents leaves each one running as it was:
the operator no longer runs databases, so it leaves the agent's StatefulSet, Service and
disk alone, and its CanyonAgent reports `DatabaseAgentRemoved`. Move the data to a
database of your own, point the agents at it through the workflow's `.env`, and deploy
without the agent, since a deploy with one is refused. That deploy deletes its
StatefulSet and Service. Its disk, the PersistentVolumeClaim `data-<project>-<agent>-0`,
stays until you delete it.

An upgrade from a release whose agents could write anywhere replaces every agent's pods
once, a spare replica first as for a code change, to give them a read-only root and
`/tmp` (see [Where agents write](#where-agents-write)). An agent that writes elsewhere
fails from then on: run `canyonos validate` on each workflow first.

Never delete a CRD: Kubernetes then deletes every resource of that kind in the cluster.
Deleting the CanyonProject CRD takes down every workflow on it.

## Upgrading from 0.2.4

0.2.5 gives the CanyonOS API, its database and the dashboard names of their own, in a
new namespace:

| Up to 0.2.4                                                                         | From 0.2.5                                       |
| ----------------------------------------------------------------------------------- | ------------------------------------------------ |
| Namespace `canyonos-dashboard`                                                      | `canyonos`                                       |
| Deployment and Service `canyonos-dashboard-api`                                     | `canyonos-api`                                   |
| StatefulSet and Service `canyonos-dashboard-db`, PVC `data-canyonos-dashboard-db-0` | `canyonos-db`, PVC `data-canyonos-db-0`          |
| Secret `canyonos-dashboard`                                                         | `canyonos-api`                                   |
| Secret `canyonos-dashboard-projects`                                                | `canyonos-api-projects`                          |
| Deployment and Service `canyonos-dashboard-web`                                     | `canyonos-dashboard`                             |
| Operator flag `--dashboard-namespace`                                               | `--api-namespace`, the old one read until v0.2.6 |

The chart's settings moved too; see [Settings renamed in 0.2.5](#settings-renamed-in-025).

The upgrade:

- keeps the namespace `canyonos-dashboard` (`helm.sh/resource-policy: keep`), with the
  old database's disk `data-canyonos-dashboard-db-0` and the Secrets
  `canyonos-dashboard` and `canyonos-dashboard-projects`;
- deletes the old database's StatefulSet and Service, so no old Postgres runs after it,
  and the old API and dashboard with their Roles, NetworkPolicies and Ingress;
- makes the Secret `canyonos-api` with the old Secret's `db-password` and
  `redis-password-key`, so the Redis passwords the API stored stay readable;
- starts the API on a new, empty database. The data stays on the old disk until you
  move it, with the steps below.

With `database.url`, a Postgres of yours, nothing moves: the API keeps using it and
`redis-password-key` carries over. Run step 4 alone.

`helm template` and Argo CD can't read the cluster, so they can't keep the old namespace
or carry the Secret over. Before you sync 0.2.5, keep the namespace, copy the Secret
into `canyonos`, and set `api.existingSecret=canyonos-api`:

```bash
kubectl annotate namespace canyonos-dashboard helm.sh/resource-policy=keep \
  argocd.argoproj.io/sync-options=Prune=false
kubectl create namespace canyonos
kubectl -n canyonos create secret generic canyonos-api \
  --from-literal=db-password="$(kubectl -n canyonos-dashboard get secret canyonos-dashboard -o jsonpath='{.data.db-password}' | base64 -d)" \
  --from-literal=redis-password-key="$(kubectl -n canyonos-dashboard get secret canyonos-dashboard -o jsonpath='{.data.redis-password-key}' | base64 -d)"
```

### Move the data

You run these steps, as a cluster admin, with a terminal in a folder where the files
they write can stay. From step 1 to step 8 the API is down: workflows can't be called,
and telemetry sent meanwhile is not stored. `<operator namespace>` is the namespace the
operator is installed in, such as `canyonos-system`.

**1. Stop the old API,** so nothing writes to the old database:

```bash
kubectl -n canyonos-dashboard scale deploy/canyonos-dashboard-api --replicas=0
```

**2. Count the rows** of every table in the old database:

```bash
COUNTS="SELECT table_schema||'.'||table_name, (xpath('/row/c/text()', query_to_xml(format('SELECT count(*) AS c FROM %I.%I', table_schema, table_name), false, true, '')))[1]::text FROM information_schema.tables WHERE table_type = 'BASE TABLE' AND table_schema NOT IN ('pg_catalog', 'information_schema') ORDER BY 1"
kubectl -n canyonos-dashboard exec canyonos-dashboard-db-0 -- \
  psql -U canyonos -d canyonos -Atc "$COUNTS" > counts-before.txt
```

**3. Dump the old database.** Keep this file until the move is checked:

```bash
kubectl -n canyonos-dashboard exec canyonos-dashboard-db-0 -- \
  pg_dump -U canyonos -d canyonos -Fc > canyonos-0.2.4.dump
```

**4. Upgrade the chart.** `--reset-then-reuse-values` keeps the settings you set and
takes 0.2.5's defaults for the rest, so the API moves to `canyonos`; it also turns on the
builder and the dashboard where an earlier install left them off by default (see
[Upgrading the operator](#upgrading-the-operator)). Then check that the new Secret holds
the old keys: both lines must say `same`.

```bash
helm upgrade canyonos oci://ghcr.io/canyoncodecoreai/charts/canyonos-operator \
  --version 0.2.5 --namespace <operator namespace> --reset-then-reuse-values
for key in db-password redis-password-key; do
  [ "$(kubectl -n canyonos get secret canyonos-api -o jsonpath="{.data.${key}}")" = \
    "$(kubectl -n canyonos-dashboard get secret canyonos-dashboard -o jsonpath="{.data.${key}}")" ] \
    && echo "${key}: same" || echo "${key}: DIFFERENT"
done
```

**5. Stop the new API,** and wait for the new database:

```bash
kubectl -n canyonos scale deploy/canyonos-api --replicas=0
kubectl -n canyonos wait --for=condition=Ready pod/canyonos-db-0 --timeout=5m
```

**6. Replace the new, empty database** with the dump:

```bash
kubectl -n canyonos exec canyonos-db-0 -- psql -U canyonos -d postgres \
  -c 'DROP DATABASE canyonos WITH (FORCE)' -c 'CREATE DATABASE canyonos OWNER canyonos'
kubectl -n canyonos exec -i canyonos-db-0 -- \
  pg_restore -U canyonos -d canyonos --no-owner < canyonos-0.2.4.dump
```

**7. Count again.** `diff` prints nothing when every table has the same rows:

```bash
kubectl -n canyonos exec canyonos-db-0 -- \
  psql -U canyonos -d canyonos -Atc "$COUNTS" > counts-after.txt
diff counts-before.txt counts-after.txt
```

**8. Start the API,** then check that `canyonos status` in a workflow's folder, or the
dashboard, shows your workflow groups and their history:

```bash
kubectl -n canyonos scale deploy/canyonos-api --replicas=1
kubectl -n canyonos rollout status deploy/canyonos-api
```

**9. Only then delete the old namespace,** with the old disk and Secrets in it:

```bash
kubectl delete namespace canyonos-dashboard
```

With `--reuse-values` instead, or a `dashboard.namespace` you set, the API stays in
`canyonos-dashboard`, under its new names, on a new disk `data-canyonos-db-0` beside the
old one. Run the same steps with `-n canyonos-dashboard` where they say `-n canyonos`.
Never delete that namespace in step 9: the API runs there. Delete only what the old
release left:

```bash
kubectl -n canyonos-dashboard delete pvc/data-canyonos-dashboard-db-0 \
  secret/canyonos-dashboard secret/canyonos-dashboard-projects
```

In that case the Secret check in step 4 compares `canyonos-api` and `canyonos-dashboard`,
both in `canyonos-dashboard`.

### If you upgraded before dumping

The old Postgres no longer runs, but its disk is kept. Dump it from a pod of its own on
that disk, with the old database's image and user, then delete the pod. On OpenShift,
leave out `runAsUser`, `runAsGroup` and `fsGroup`.

```bash
kubectl -n canyonos-dashboard run old-db --image=postgres:16-alpine --restart=Never \
  --overrides='{"spec":{"securityContext":{"runAsNonRoot":true,"runAsUser":70,"runAsGroup":70,"fsGroup":70,"seccompProfile":{"type":"RuntimeDefault"}},"containers":[{"name":"old-db","image":"postgres:16-alpine","env":[{"name":"PGDATA","value":"/var/lib/postgresql/data/pgdata"},{"name":"POSTGRES_PASSWORD","value":"unused"}],"securityContext":{"allowPrivilegeEscalation":false,"capabilities":{"drop":["ALL"]}},"volumeMounts":[{"name":"data","mountPath":"/var/lib/postgresql/data"}]}],"volumes":[{"name":"data","persistentVolumeClaim":{"claimName":"data-canyonos-dashboard-db-0"}}]}}'
kubectl -n canyonos-dashboard wait --for=condition=Ready pod/old-db --timeout=5m
kubectl -n canyonos-dashboard exec old-db -- pg_isready -U canyonos   # until it accepts connections
kubectl -n canyonos-dashboard exec old-db -- \
  psql -U canyonos -d canyonos -Atc "$COUNTS" > counts-before.txt
kubectl -n canyonos-dashboard exec old-db -- \
  pg_dump -U canyonos -d canyonos -Fc > canyonos-0.2.4.dump
kubectl -n canyonos-dashboard delete pod old-db
```

Then go on from step 5.

## Redis users and passwords

A workflow group's Redis has one user for each kind of client, each with its own
password in the Secret `<project>-canyonos-redis`:

| User         | Used by                     | Can                                                                                                                                                                        |
| ------------ | --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `controller` | The Global Controller       | Read and write every key; run `INFO` to watch Redis's memory                                                                                                               |
| `agent`      | The agents and the endpoint | Write only requests' keys and replicas' status and metrics; read only those and the configuration agents act on; call the `canyonos` functions but run no script |
| `dashboard`  | The CanyonOS API            | Read and write every key                                                                                                                                                   |
| `operator`   | The operator                | Read and write every key; check and change passwords; close connections                                                                                                             |

So the `agent` user, the one your code runs as, can't change routing, governance,
workflow budgets or scaling. It can still write the keys of any request in the
workflow group, including a request's max cost, and any replica's status. So your code
can get around a request's max cost and a pausing spend rule: they are a safety net, not
a hard limit. It can't read API key hashes, webhook secrets or replica
records. It can't run `EVAL`, `SCRIPT LOAD` or `FUNCTION LOAD`, so your code can't
block Redis with a script that never ends. It writes through the functions of the
`canyonos` library, which the Global Controller loads, and these refuse a value over
64 MB. The keys it reads and writes are listed in
[The agent user](../architecture/CONTROLLER.md#the-agent-user). Apart from the
operator's `ACL SETUSER`, `ACL GETUSER` and `CLIENT KILL`, and the Global Controller's `INFO`, no user
can run admin or dangerous commands such as `CONFIG`, `KEYS` or `FLUSHALL`. The
`default` user is off. Each pod gets its user and password in `CANYONOS_REDIS_USERNAME`
and `CANYONOS_REDIS_PASSWORD`.

The operator rewrites the Redis config when these rules change, so an existing project
gets them too.

To give every user a new password:

```bash
canyonos config rotate-redis-password
```

Redis doesn't restart and no request fails:

1. Redis accepts each user's new password beside the old one.
2. The Global Controller, the endpoint and the agents restart on the new passwords,
   rolling as they do for an update.
3. Once no pod uses an old password, and at least 3 minutes have passed so the
   dashboard has its new one, Redis stops accepting the old passwords and closes every connection opened
   before the rotation started, and every dashboard connection. Should Redis restart
   before its pod sees the new passwords, the operator removes the old ones again.

The command follows the rotation until it ends; `canyonos status` shows it too. A
rotation is `stalled` while a pod has no node to run on, and `failed`, with the error,
when a step fails. The operator retries both, and the workflow group keeps running on
the passwords Redis accepts. A new rotation can't start until the running one ends.

Without the CLI, set the annotation `canyonos.canyoncode.ai/rotate-redis-password` on
the CanyonProject to any new value, and read `status.redisPasswordRotation`:

```bash
kubectl -n <namespace> annotate cproj <project> --overwrite \
  canyonos.canyoncode.ai/rotate-redis-password="$(date +%s)"
kubectl -n <namespace> get cproj <project> -o jsonpath='{.status.redisPasswordRotation}'
```

A project on an external Redis is refused: change that password in its own Secret.

Deleting `<project>-canyonos-redis` also gives every user a new password, but Redis
restarts with only the new ones, and requests fail until every pod has restarted on
them.

On Docker and EC2, see
[Redis users and passwords](../architecture/CONTROLLER.md#redis-users-and-passwords).

## OpenShift

CanyonOS runs on OpenShift 4.20 or later, ROSA included, under OpenShift's default
`restricted-v2` SCC; on an older cluster, `helm install` stops and says so. The chart
sees OpenShift by its `security.openshift.io` API and:

- runs every CanyonOS pod but BuildKit as the user IDs OpenShift assigns the namespace
  (`fixedUsers`);
- lets BuildKit run under OpenShift's `nested-container` SCC (from 4.20), made for
  container engines in pods: its SELinux type allows the mounts each build step
  needs, and the pod gets a user namespace of its own;
- makes BuildKit trust the cluster's service CA, so it can push to the built-in
  registry.

Installing the chart needs cluster-admin (on ROSA: `rosa grant user cluster-admin`).
Then, for each namespace a workflow group runs in, the namespace's admin:

```bash
oc new-project acme
oc policy add-role-to-user system:image-builder -z canyonos-build -n acme
```

```yaml
target: kubernetes
kubernetes:
  namespace: acme
  registry: image-registry.openshift-image-registry.svc:5000/acme
```

To call workflows from outside the cluster, the admin exposes the CanyonOS API once,
with these chart values (`helm upgrade ... --reuse-values -f values.yaml`):

```yaml
api:
  ingress:
    enabled: true
    host: canyonos.apps.<cluster domain>
    tls: true
    annotations:
      haproxy.router.openshift.io/timeout: 5m
```

The router serves the API's Ingress as a Route under the cluster's apps domain, over
https with the router's certificate. Leave `image_pull_secret` out with the
built-in registry: pods would pull with it instead of the namespace's own credentials
for the registry. The build would still push as `canyonos-build`, unless the Secret
has credentials for the built-in registry itself.

## Known limits

- A replica that stops, on a scale-down, an update or `canyonos stop`, leaves routing,
  then finishes the calls it holds. It has 180 seconds from when it starts stopping; a
  call still running after that fails.
- The CanyonOS API's namespace holds the `dashboard` user's Redis password for every
  workflow, in `canyonos-api-projects`. That user reads and writes every key.
  Let only cluster admins read Secrets there.
- The builder admits any pod labeled as a CanyonOS build, and the CanyonOS API takes
  telemetry from any pod labeled as a workflow's Global Controller. Labels are not proof
  of identity.
- The CLI can't write a workflow's Kubernetes objects to a file for GitOps: the
  in-cluster build applies them.

## Troubleshooting

Start with `canyonos status`. It checks that the cluster's CanyonOS API answers and is on
this CLI's release, then the deployed workflow group's Global Controller, Redis and agents,
and gives a fix for each failure. [Troubleshooting](TROUBLESHOOTING.md#kubernetes) has more for a local
cluster.

| Problem                                                  | What to do                                                                                                                                                                                                                                    |
| -------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| "The CanyonOS operator is not installed on this cluster" | [Set up the cluster](#set-up-the-cluster), or point `kubectl` at the right one: `kubectl config use-context <name>`.                                                                                                                          |
| "they must be the same release"                          | [Upgrade the operator](#upgrading-the-operator) to the CLI's release, or deploy with the CLI of the operator's release.                                                                                                                       |
| The namespace "does not exist and could not be created"  | Ask a cluster admin for the namespace, or set one you have as `namespace` in the `kubernetes:` block.                                                                                                                                         |
| "The image build failed"                                 | The error names the build's log: `kubectl -n <namespace> logs job/<build> -c build`. A failed CanyonBuild is kept so you can look at it.                                                                                                      |
| The deploy waits with "no node to run on"                | The message gives the scheduler's reason: too little CPU or memory (see [Configuration](#configuration) for what each pod requests), a taint, or a `node_selector` that no node matches. On a local cluster, give Docker more CPU and memory. |
| An agent fails the deploy at once                        | The operator can never start it as configured, or its image cannot be pulled or its container keeps crashing. The error gives the operator's reason.                                                                                          |
| An agent fails with `Read-only file system`              | It wrote outside `/tmp`, such as to a relative path, which lands in `/app`. Write under `/tmp`; see [Where agents write](#where-agents-write). `canyonos validate` names such writes.                                                         |
| An agent's pod is evicted for its `tmp` volume           | Kubernetes says `Usage of EmptyDir volume "tmp" exceeds the limit`: the agent wrote more than `agentTmpSize` to `/tmp`. Write less there, or raise `agentTmpSize`.                                                                            |
| "Not ready after 10 minutes"                             | Look at `kubectl -n <namespace> get pods` and `kubectl -n <namespace> describe canyonagents`.                                                                                                                                                 |
| The operator itself misbehaves                           | Read its logs: `kubectl -n canyonos-system logs deploy/canyonos-controller-manager`.                                                                                                                                                          |
| `canyonos-db-0` stays `Pending`                          | Its PersistentVolumeClaim has no StorageClass to bind to: set `database.storageClassName`, or give the cluster a default one.                                                                                                                 |
| A deploy fails inside the CanyonOS API                   | Read both of its containers' logs: `kubectl -n canyonos logs deploy/canyonos-api -c api`, then `-c core`.                                                                                                                                     |
