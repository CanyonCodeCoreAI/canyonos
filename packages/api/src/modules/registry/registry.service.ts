// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import type { RedisClient } from 'bun';

import { config } from '@core/env';
import { LOG_DOMAINS, logger } from '@core/logger';

import { publish_spend, PUBLISH_SPEND_FAILED } from '../governance/governance.publisher';
import { reconcile_live_prompts, RECONCILE_PROMPTS_FAILED } from '../prompts/prompts.service';
import { running_workflows } from './registry.redis';
import { registry_repo } from './registry.repo';
import { registry_source } from './registry.source';
import type { OpenedWorkflowGroups } from '../auth/auth.plugin';
import type { MayTake, WorkflowGroupRegistration } from './registry.repo';
import type { RegisteredWorkflow } from './registry.types';

// What the registry does beyond its source (registry.source.ts): takes the registrations
// `canyonos deploy` sends on Docker, and runs the background jobs on every registered workflow
// that runs.

const jobs_logger = logger.child({ domain: LOG_DOMAINS.WORKER });

/** Registers the workflows `canyonos deploy` sends for a Docker workflow group, with the
 * group's Redis, before its Global Controller starts: nothing connects to that Redis here. A
 * workflow of another workflow group moves in only when the caller opens that one (`opened`). */
export async function register_workflow_group(
  workflow_group_id: string,
  registration: Omit<WorkflowGroupRegistration, 'workflow_group_id'>,
  opened: OpenedWorkflowGroups
): Promise<RegisteredWorkflow[]> {
  const may_take: MayTake = (held_by) => opened === 'every' || opened.ids.includes(held_by);
  return registry_repo.save_registration({ workflow_group_id, ...registration }, may_take);
}

/** What a background job does with one running workflow, on its workflow group's Redis:
 * `workflow` is its name, as the running controller has it. */
export type RegisteredWorkflowJob = (
  redis: RedisClient,
  workflow_id: string,
  workflow: string
) => Promise<void>;

/** A job the tick runs on every running workflow, and how a workflow's failure is logged. */
export interface RegisteredWorkflowsJob {
  readonly job: RegisteredWorkflowJob;
  readonly failure_message: string;
}

/** What the tick runs: the governed spend the LLM gateway enforces, and the prompts made live
 * through the API, which a redeployed controller does not have. */
const REGISTERED_WORKFLOW_JOBS: readonly RegisteredWorkflowsJob[] = [
  { job: publish_spend, failure_message: PUBLISH_SPEND_FAILED },
  { job: reconcile_live_prompts, failure_message: RECONCILE_PROMPTS_FAILED },
];

/** Runs job on workflow_id's Redis while the controller there runs it, and until its workflow
 * group stops or leaves the registry's source. */
async function run_on_running_workflow(
  workflow_id: string,
  job: RegisteredWorkflowJob
): Promise<void> {
  const source = registry_source();
  if (!(await source.runs(workflow_id))) return;
  await source.with_redis(workflow_id, async (redis) => {
    const workflow = (await running_workflows(redis))[workflow_id];
    if (workflow !== undefined) await job(redis, workflow_id, workflow);
  });
}

/** Runs job on every registered workflow that runs: the workflow groups at once, the workflows
 * of one group one after the other, since they share its Redis keys. A workflow whose job fails
 * is logged with failure_message and skips only that workflow. */
export async function for_each_registered_workflow(
  job: RegisteredWorkflowJob,
  failure_message: string
): Promise<void> {
  const groups = new Map<string, string[]>();
  for (const { workflow_id, workflow_group_id } of await registry_repo.list_registrations()) {
    const group = workflow_group_id ?? workflow_id;
    groups.set(group, [...(groups.get(group) ?? []), workflow_id]);
  }
  await Promise.all(
    [...groups.values()].map(async (workflow_ids) => {
      for (const workflow_id of workflow_ids) {
        await run_on_running_workflow(workflow_id, job).catch((error: unknown) =>
          jobs_logger.warn(failure_message, { workflow_id, error })
        );
      }
    })
  );
}

/** Runs the registered-workflow jobs on every running workflow at once, then every
 * `interval_ms`, one job after the other, re-arming after each round ends so a slow round never
 * overlaps the next. The first round is not left for an interval: until it runs, a controller
 * that started from prompts.yaml serves those prompts instead of the ones made live through the
 * API. */
export function start_registered_workflows_tick(
  interval_ms: number = config.registry.tickIntervalMs,
  jobs: readonly RegisteredWorkflowsJob[] = REGISTERED_WORKFLOW_JOBS
): { stop(): void } {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let stopped = false;

  const round = async () => {
    for (const { job, failure_message } of jobs) {
      await for_each_registered_workflow(job, failure_message);
    }
  };
  const run = () => {
    round()
      .catch((error: unknown) =>
        jobs_logger.warn('Could not list the registered workflows', { error })
      )
      .finally(arm);
  };
  const arm = () => {
    if (stopped) return;
    timer = setTimeout(run, interval_ms);
    timer.unref();
  };
  run();

  return {
    stop() {
      stopped = true;
      clearTimeout(timer);
    },
  };
}
