# canyonos-sdk

A typed TypeScript client for the CanyonOS REST API (`/v1`).

On Docker the CanyonOS API runs in the `canyonos-api` container that `canyonos deploy`
starts, on `http://127.0.0.1:8080` unless that port was taken. A request about a workflow
sends its workflow group's API key, the one in
`~/.canyonos/workflows/<workflow group>/api_key`, when it has one; the
`/v1/workflow-groups` routes the CLI deploys through take this machine's deploy key,
`~/.canyonos/stack/deploy_key`, or the workflow group's key.

```sh
npm install @canyoncode/canyonos-sdk
```

```ts
import { createClient } from '@canyoncode/canyonos-sdk';

const api = createClient('http://127.0.0.1:8080', { Authorization: 'Bearer <api key>' });
const { data, error } = await api.GET('/v1/workflow-groups/{workflow_group_id}', {
  params: { path: { workflow_group_id: '<workflow_group_id>' } },
});
```

`src/schema.ts` is generated from `packages/api/openapi.json`. After changing a `/v1`
route, run `bun run sdk:generate` from the repository root: it writes the spec, this
client's types and the CLI's types in `packages/cli/canyonos/sdk/models.py`.

## Versions

Each change to the API's shapes publishes a new `1.0.x`. A breaking change moves the API to `/v2` and the package to a new major version.
