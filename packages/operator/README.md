# canyonos-operator

The Kubernetes operator that runs CanyonOS projects in a customer's cluster. A
project is a `CanyonProject` (its Redis, Global Controller and endpoint) and one
`CanyonAgent` per agent (a StatefulSet behind a headless Service). The operator
writes each ready replica's record and the routing table into the project's Redis,
in the same format the Docker and EC2 deploys write, so the Python runtime reads
both alike.

Several projects share a namespace: every object a project gets is named after it
(`<project>-canyonos-redis`, `<project>-canyonos-endpoint`, `<project>-<agent>`, by
`internal/builders/names.go`), every selector carries its project's label, and its
NetworkPolicy `<project>-canyonos-pods` admits its pods to each other only. The names,
the NetworkPolicy contract a namespace's owner can rely on, and how a project from
before moves to its own names are in
[Operator](../../docs/architecture/OPERATOR.md#names).

## Layout

- `api/v1alpha1/`: the CRD types (`canyonos.canyoncode.ai/v1alpha1`): CanyonProject,
  CanyonAgent and CanyonBuild. Core renders the first two in Python.
- `cmd/`: the manager and its flags.
- `internal/controller/`: the reconcilers, and the CanyonOS API's list of projects.
- `internal/builders/`: the Kubernetes objects each resource becomes, as pure functions.
- `internal/redisstate/`: the Redis records and routing table the operator writes.
  Their format, and the env each pod gets, follow core's replica contract
  (`packages/core/canyonos_core/controller/replica_contract.json`), which the envtest
  suites check them against.
- `charts/canyonos-operator/`: the Helm chart. Its `files/` (the CRDs, which
  `templates/crds.yaml` renders so `helm upgrade` upgrades them, and the manager's RBAC
  role) are generated from the Go types and markers.

How it works: [Operator](../../docs/architecture/OPERATOR.md). How to use it:
[Kubernetes deployment](../../docs/guides/KUBERNETES.md).

## Development

Needs Go (see `go.mod`). Tools (controller-gen, envtest, golangci-lint) are
downloaded into `bin/` on first use.

```sh
make generate manifests   # deep-copy code, CRDs and RBAC after changing the types
make test                 # envtest integration suite
make lint
```

CI (`.github/workflows/operator.yml`) runs the same and fails when generated files
were not committed. The whole path on a real cluster (`scripts/kind/up.sh`, then
`scripts/kind/e2e.sh`) is in
[Kubernetes on kind](../../docs/contributing/DEVELOPMENT.md#kubernetes-on-kind).

## License

SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
