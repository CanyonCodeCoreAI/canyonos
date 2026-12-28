// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { z } from 'zod';

import { RedisClientTlsSchema, WorkflowGroupRegistrationSchema } from '../registry/registry.types';

// What /v1/workflow-groups takes and answers, the same on Docker and on Kubernetes; the CLI's
// models (packages/cli/canyonos/sdk/models.py) are generated from these.

export const WorkflowGroupParams = z.object({ workflow_group_id: z.string().uuid() });

// An agent's ID, or one of its replicas' ID; a replica's reaches the controller as one argument,
// never a shell.
export const AgentParams = WorkflowGroupParams.extend({ agent_id: z.string().min(1).max(200) });

export const TailQuery = z.object({
  tail: z
    .string()
    .regex(/^(\d+|all)$/, 'tail must be a number of lines or `all`')
    .default('all'),
});

export const LogsQuery = TailQuery.extend({
  follow: z
    .union([z.boolean(), z.enum(['true', 'false']).transform((flag) => flag === 'true')])
    .default(false),
});

export const WorkflowGroupBody = z.object({
  name: z.string(),
  // `workflow_group.yaml`'s text.
  config: z.string(),
  // The `.env` beside it, null for none.
  env: z.string().nullable(),
  // Every workflow of the workflow group, by workflow_id; the uploaded ones it leaves out are
  // removed.
  workflows: z.array(z.string().uuid()).nullable().optional(),
  // The SHA-256 of the workflow group's API key in lowercase hex, "" for none; a change restarts
  // the deploy.
  api_key_hash: z
    .string()
    .regex(
      /^(?:[0-9a-f]{64})?$/,
      'api_key_hash must be 64 lowercase hex characters, or "" for none'
    )
    .nullable()
    .optional(),
});

export const WorkflowGroupSchema = z.object({
  workflow_group_id: z.string(),
  // What the workflow group's PUT last sent, empty before one.
  name: z.string(),
});

export const WorkflowGroupsSchema = z.object({ workflow_groups: z.array(WorkflowGroupSchema) });

export const GenerationSchema = z.object({ generation: z.number().int() });

// `warnings` name problems in the upload that don't stop the deploy.
export const UploadedSchema = GenerationSchema.extend({ warnings: z.array(z.string()) });

export const SlowestStepSchema = z.object({ name: z.string(), seconds: z.number() });

// What `GET /v1/workflow-groups/<id>` reports a running workflow group serves through this API.
export const EndpointRouteSchema = z.object({
  workflow: z.string(),
  workflow_id: z.string(),
  agent: z.string(),
  method: z.string(),
  arguments: z.array(z.string()),
  // `POST` the method's arguments here: `<API_URL>/<workflow_id>`, with `?agent=&method=` when
  // the workflow serves several routes.
  url: z.string(),
});

export const EndpointWebhookSchema = z.object({
  workflow: z.string(),
  workflow_id: z.string(),
  provider: z.string(),
  agent: z.string(),
  method: z.string(),
  // The address the provider is given.
  url: z.string(),
});

export const EndpointSchema = z.object({
  routes: z.array(EndpointRouteSchema),
  webhooks: z.array(EndpointWebhookSchema),
  // `GET <status_url>/<request_id>` reports a call's status.
  status_url: z.string(),
});

export const ReplicaFailureSchema = z.object({
  at: z.string(),
  replica_id: z.string().nullable(),
  reason: z.string(),
});

export const AgentStatusSchema = z.object({
  // One per agent name in its workflow; null when the deploy publishes no workflow of that name.
  agent_id: z.string().nullable(),
  name: z.string(),
  desired_replicas: z.number().int(),
  running_replicas: z.number().int(),
  launch_error: z.string().nullable(),
  // How many of its replicas failed in the last hour: gave up, or stopped reporting.
  failures_last_hour: z.number().int(),
  last_failure: ReplicaFailureSchema.nullable(),
  // Its replicas keep failing: CRASHLOOP_FAILURES or more in the last hour.
  crashlooping: z.boolean(),
});

export const APPLY_ACTIONS = ['none', 'start', 'restart', 'reload', 'stop'] as const;
export const APPLY_FAILURES = [
  'config_invalid',
  'reload_failed',
  'reload_timeout',
  'stop_timeout',
  'stop_failed',
  'start_failed',
] as const;

// What the apply loop last did to bring the deploy in line with `generation`.
export const LastApplySchema = z.object({
  generation: z.number().int(),
  action: z.enum(APPLY_ACTIONS),
  ok: z.boolean(),
  error: z.string().nullable(),
  code: z.enum(APPLY_FAILURES).nullable(),
});

export const ROTATION_STATES = ['rotating', 'stalled', 'rotated', 'refused', 'failed'] as const;
// The states of a rotation that still runs: the API takes no other until it ends.
export const RUNNING_ROTATION_STATES: readonly (typeof ROTATION_STATES)[number][] = [
  'rotating',
  'stalled',
  'failed',
];

// The last Redis password rotation asked for: `requested` names the request, and `state` says
// how far the operator (on Docker, the reconciler) got with it: `rotating` while the containers
// move to the new passwords; `stalled` while one that would move cannot start (on Kubernetes, a
// pod has no node to run on; on Docker, an agent's last launch failed); `rotated` once the old
// passwords no longer work; `refused` when the operator does not rotate this Redis; `failed`
// while a step that failed is tried again. `message` says more, null when there is nothing to
// add.
export const RedisPasswordRotationSchema = z.object({
  requested: z.string(),
  state: z.enum(ROTATION_STATES),
  message: z.string().nullable(),
});

/** Whether the workflow group finishes its open requests and takes no new ones, and since when
 * (ISO 8601), null when it takes new ones. */
export const FinishingSchema = z.object({
  finishing: z.boolean(),
  since: z.string().nullable(),
});

export const FinishingBody = z.object({ finishing: z.boolean() });

export const DEPLOY_PHASES = ['starting', 'up', 'failed', 'stopped'] as const;
export const DEPLOY_ERRORS = [
  'deploy_failed',
  'deploy_incomplete',
  'deploy_stopped_early',
  'deploy_timeout',
  'controller_exited',
  // The deploy still runs, on the code from before the rebuild.
  'rebuild_failed',
] as const;

// `name` and `config` are what the workflow group's PUT last sent, without the `.env`; `running`
// is whether the deploy runs (on Docker its Global Controller container; on Kubernetes from its
// start until it is stopped), so a failed deploy can still be running while it stops itself.
// `version` is the core version the deploy runs (on Kubernetes, the API's core sidecar's), null
// before it reported one.
export const WorkflowGroupStatusSchema = z.object({
  version: z.string().nullable(),
  name: z.string(),
  config: z.string().nullable(),
  running: z.boolean(),
  phase: z.enum(DEPLOY_PHASES).nullable(),
  message: z.string().nullable(),
  steps: z.array(z.string()),
  slowest_step: SlowestStepSchema.nullable(),
  idle_seconds: z.number().nullable(),
  error: z.string().nullable(),
  error_code: z.enum(DEPLOY_ERRORS).nullable(),
  root_cause: z.string().nullable(),
  endpoint: EndpointSchema.nullable(),
  agents: z.array(AgentStatusSchema).nullable(),
  machine_errors: z.record(z.string()).nullable(),
  redis_password_rotation: RedisPasswordRotationSchema.nullable(),
  generation: z.number().int(),
  applied_generation: z.number().int(),
  applying: z.enum(['start', 'restart', 'reload', 'stop']).nullable(),
  last_apply: LastApplySchema.nullable(),
  errors: z.array(z.string()),
});

export const HealthCheckSchema = z.object({
  name: z.string(),
  ok: z.boolean(),
  detail: z.string(),
  fix: z.string().nullable(),
});

export const HealthSchema = z.object({ ok: z.boolean(), checks: z.array(HealthCheckSchema) });

/** The last lines of each running replica, by replica ID, as a target reads them. */
export const RunningReplicaLogsSchema = z.object({ logs: z.record(z.array(z.string())) });

/** `logs`, and in `name` the agent or replica the stored output of the replicas is kept under:
 * for an agent of a toy bundle, the bundle, whose replica runs all of its workflow's agents.
 * Core's `agent-logs` answers it on Docker and venv; Kubernetes, and an older core, leave `name`
 * out, and the stored output is then kept under the name asked for. */
export const TargetReplicaLogsSchema = RunningReplicaLogsSchema.extend({
  name: z.string().optional(),
});

/** `logs`, and in `stopped` the stored last lines of the replicas that stopped in the last
 * STOPPED_REPLICA_HOURS, newest first: a crashed replica's output is there after its container
 * and its machine are gone. */
export const ReplicaLogsSchema = RunningReplicaLogsSchema.extend({
  stopped: z.record(z.array(z.string())),
});

// Digests over a workflow's uploaded files: `config` over its `config/` files and `.env`, which a
// reload applies, and `code` over the rest.
export const FingerprintsSchema = z.object({ code: z.string(), config: z.string() });

// `test_query` is its `config/test_query.txt`, null when it has none.
export const WorkflowSchema = z.object({
  workflow_id: z.string(),
  name: z.string(),
  fingerprints: FingerprintsSchema,
  test_query: z.string().nullable(),
});

export const WorkflowsSchema = z.object({ workflows: z.array(WorkflowSchema) });

// Which agents each agent of a workflow can call, read from its code without running it when it
// was uploaded (canyonos_core/graph.py). `version` changes when a field changes meaning.
export const WorkflowGraphRouteSchema = z.object({
  agent: z.string(),
  method: z.string().nullable(),
});

// Where an agent's code asks a person and waits for the answer: `input()`, LangGraph's
// `interrupt()`, `ask_human()`, or a tool that needs approval.
export const WorkflowGraphAskSchema = z.object({
  via: z.enum(['input', 'interrupt', 'ask_human', 'approval']),
  path: z.string(),
  line: z.number().int(),
});

// `read` is false for an agent whose entrypoint is not in the workflow. `asks` is absent
// from graphs read before the API looked for it.
export const WorkflowGraphAgentSchema = z.object({
  name: z.string(),
  entrypoint: z.string().nullable(),
  functions: z.array(z.string()),
  endpoint: z.boolean(),
  read: z.boolean(),
  asks: z.array(WorkflowGraphAskSchema).optional(),
});

// One agent can call another, with the methods it calls on it.
export const WorkflowGraphEdgeSchema = z.object({
  source: z.string(),
  target: z.string(),
  methods: z.array(z.string()),
});

// One call in the code from an agent to another, and the earlier calls it can't start before:
// those whose results it takes (`waits_on`), and those its caller waited on first (`after`).
// `declared` is whether the method is among the target's `functions:`.
export const WorkflowGraphCallSchema = z.object({
  id: z.string(),
  source: z.string(),
  target: z.string(),
  method: z.string(),
  declared: z.boolean(),
  path: z.string(),
  line: z.number().int(),
  waits_on: z.array(z.string()),
  after: z.array(z.string()),
  // Under an `if`, a loop, an `except`, `and`/`or`, a conditional expression or a `match`
  // case, so a run can skip it. Absent from graphs read before the API looked.
  conditional: z.boolean().optional(),
});

// What reading the code can't tell, such as a module loaded by name.
export const WorkflowGraphNoteSchema = z.object({
  agent: z.string(),
  path: z.string(),
  line: z.number().int(),
  note: z.string(),
});

export const WorkflowGraphSchema = z.object({
  version: z.number().int(),
  workflow: z.string(),
  routes: z.array(WorkflowGraphRouteSchema),
  agents: z.array(WorkflowGraphAgentSchema),
  edges: z.array(WorkflowGraphEdgeSchema),
  calls: z.array(WorkflowGraphCallSchema),
  notes: z.array(WorkflowGraphNoteSchema),
});

// What a registration answers: each workflow the API now knows of the workflow group, by its
// workflow_id, with its name.
export const RegisteredWorkflowSchema = z.object({ workflow_id: z.string(), name: z.string() });

export const RegisteredWorkflowsSchema = z.object({
  workflows: z.array(RegisteredWorkflowSchema),
});

export const WORKFLOW_GROUP_ERRORS = [
  'auth.missing_key',
  'auth.invalid_key',
  'auth.unauthenticated',
  'auth.forbidden',
  'workflow_groups.bad_archive',
  'workflow_groups.workflow_invalid',
  'workflow_groups.upload_too_large',
  'workflow_groups.unknown_workflow_group',
  'workflow_groups.unknown_workflow',
  'workflow_groups.graph_unavailable',
  'workflow_groups.unknown_agent',
  'workflow_groups.not_running',
  'workflow_groups.replicas_unreadable',
  'workflow_groups.stop_timeout',
  'workflow_groups.stop_failed',
  'workflow_groups.controller_missing',
  'workflow_groups.controller_failed',
  'workflow_groups.reupload_needed',
  'workflow_groups.registration_required',
  'workflow_groups.rotation_unsupported',
  'workflow_groups.rotation_running',
  'registry.registration_failed',
  'registry.workflow_taken',
  'runtime.redis_full',
  'runtime.redis_disk_failed',
  'database.unavailable',
  'kubernetes.error',
  'docker.disabled',
  'docker.unavailable',
  'docker.timeout',
  'docker.error',
  'docker.not_found',
  'docker.conflict',
  'bad_request',
  'validation_error',
  'internal_error',
  'not_found',
] as const;

// Every error answer; `findings` and `warnings` only come with `workflow_groups.workflow_invalid`,
// `details` only with `validation_error`.
export const WorkflowGroupErrorSchema = z.object({
  error: z.enum(WORKFLOW_GROUP_ERRORS),
  message: z.string(),
  request_id: z.string().optional(),
  findings: z.array(z.string()).optional(),
  warnings: z.array(z.string()).optional(),
  details: z
    .array(z.object({ path: z.string(), summary: z.string(), message: z.string() }))
    .optional(),
});

// The Python models' names, so both servers' specs read alike; no dots, which the Python client's
// generator would take for modules. A model nested in another is a reference to its own.
export const WORKFLOW_GROUP_MODELS = {
  WorkflowGroupBody,
  WorkflowGroup: WorkflowGroupSchema,
  WorkflowGroups: WorkflowGroupsSchema,
  Generation: GenerationSchema,
  Uploaded: UploadedSchema,
  SlowestStep: SlowestStepSchema,
  EndpointRoute: EndpointRouteSchema,
  EndpointWebhook: EndpointWebhookSchema,
  Endpoint: EndpointSchema,
  AgentStatus: AgentStatusSchema,
  LastApply: LastApplySchema,
  RedisPasswordRotation: RedisPasswordRotationSchema,
  Finishing: FinishingSchema,
  FinishingBody,
  WorkflowGroupStatus: WorkflowGroupStatusSchema,
  HealthCheck: HealthCheckSchema,
  Health: HealthSchema,
  ReplicaLogs: ReplicaLogsSchema,
  Fingerprints: FingerprintsSchema,
  Workflow: WorkflowSchema,
  Workflows: WorkflowsSchema,
  WorkflowGraphRoute: WorkflowGraphRouteSchema,
  WorkflowGraphAsk: WorkflowGraphAskSchema,
  WorkflowGraphAgent: WorkflowGraphAgentSchema,
  WorkflowGraphEdge: WorkflowGraphEdgeSchema,
  WorkflowGraphCall: WorkflowGraphCallSchema,
  WorkflowGraphNote: WorkflowGraphNoteSchema,
  WorkflowGraph: WorkflowGraphSchema,
  RedisClientTls: RedisClientTlsSchema,
  WorkflowGroupRegistration: WorkflowGroupRegistrationSchema,
  RegisteredWorkflow: RegisteredWorkflowSchema,
  RegisteredWorkflows: RegisteredWorkflowsSchema,
  WorkflowGroupError: WorkflowGroupErrorSchema,
};

export type WorkflowGroupBodyInput = z.infer<typeof WorkflowGroupBody>;
export type WorkflowGroup = z.infer<typeof WorkflowGroupSchema>;
export type WorkflowGroups = z.infer<typeof WorkflowGroupsSchema>;
export type Generation = z.infer<typeof GenerationSchema>;
export type Uploaded = z.infer<typeof UploadedSchema>;
export type SlowestStep = z.infer<typeof SlowestStepSchema>;
export type Endpoint = z.infer<typeof EndpointSchema>;
export type AgentStatus = z.infer<typeof AgentStatusSchema>;
export type ReplicaFailure = z.infer<typeof ReplicaFailureSchema>;
export type ApplyAction = (typeof APPLY_ACTIONS)[number];
export type ApplyFailureCode = (typeof APPLY_FAILURES)[number];
export type LastApply = z.infer<typeof LastApplySchema>;
export type DeployPhase = (typeof DEPLOY_PHASES)[number];
export type WorkflowGroupStatus = z.infer<typeof WorkflowGroupStatusSchema>;
export type RedisPasswordRotation = z.infer<typeof RedisPasswordRotationSchema>;
export type Finishing = z.infer<typeof FinishingSchema>;
export type HealthCheck = z.infer<typeof HealthCheckSchema>;
export type Health = z.infer<typeof HealthSchema>;
export type ReplicaLogs = z.infer<typeof ReplicaLogsSchema>;
export type TargetReplicaLogs = z.infer<typeof TargetReplicaLogsSchema>;
export type Fingerprints = z.infer<typeof FingerprintsSchema>;
export type Workflow = z.infer<typeof WorkflowSchema>;
export type Workflows = z.infer<typeof WorkflowsSchema>;
export type WorkflowGraph = z.infer<typeof WorkflowGraphSchema>;
export type RegisteredWorkflows = z.infer<typeof RegisteredWorkflowsSchema>;
export type WorkflowGroupError = z.infer<typeof WorkflowGroupErrorSchema>;
