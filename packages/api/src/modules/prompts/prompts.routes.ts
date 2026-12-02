// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { Elysia } from 'elysia';
import { z } from 'zod';

import { databasePlugin } from '@api/db/database';

import { resolve_group_workflow_access } from '../workflows/workflows.access';
import { GroupWorkflowParams } from '../workflows/workflows.types';
import { create_system_prompt, get_prompt, list_prompts, set_live } from './prompts.service';
import {
  PromptListItemSchema,
  PromptLiveSchema,
  PromptSchema,
  SystemPromptCreateSchema,
  SystemPromptSchema,
} from './prompts.types';

const doc = { tags: ['Prompts'], security: [{ bearerAuth: [] }] };
const PromptParams = GroupWorkflowParams.extend({ name: z.string().min(1) });

export const promptsRoutes = new Elysia({ name: 'prompts.routes' })
  .use(databasePlugin)
  .resolve(resolve_group_workflow_access)
  .get(
    '/:workflow_group_id/workflows/:workflow_id/prompts',
    ({ params }) => list_prompts(params.workflow_id),
    {
      params: GroupWorkflowParams,
      response: { 200: z.array(PromptListItemSchema) },
      detail: {
        ...doc,
        summary: 'List prompts',
        description:
          'Returns the prompts of the running workflow. Each prompt includes the live system ' +
          'prompt that agents receive.',
      },
    }
  )
  .get(
    '/:workflow_group_id/workflows/:workflow_id/prompts/:name',
    ({ params }) => get_prompt(params.workflow_id, params.name),
    {
      params: PromptParams,
      response: { 200: PromptSchema },
      detail: {
        ...doc,
        summary: 'Get a prompt',
        description: 'Returns one prompt with all its stored system prompt versions.',
      },
    }
  )
  .post(
    '/:workflow_group_id/workflows/:workflow_id/prompts/:name/versions',
    async ({ params, body, set }) => {
      const created = await create_system_prompt(params.workflow_id, params.name, body);
      set.status = 201;
      return created;
    },
    {
      params: PromptParams,
      body: SystemPromptCreateSchema,
      response: { 201: SystemPromptSchema },
      detail: {
        ...doc,
        summary: 'Add a system prompt version',
        description:
          'Stores a new system prompt version. The new version does not go live. Call `PUT ' +
          '.../prompts/{name}/live` to make it live.',
      },
    }
  )
  .put(
    '/:workflow_group_id/workflows/:workflow_id/prompts/:name/live',
    ({ params, body }) => set_live(params.workflow_id, params.name, body),
    {
      params: PromptParams,
      body: PromptLiveSchema,
      response: { 200: PromptListItemSchema },
      detail: {
        ...doc,
        summary: 'Set the live system prompt',
        description:
          'Makes one stored system prompt version live. Agents receive the live version.',
      },
    }
  );
