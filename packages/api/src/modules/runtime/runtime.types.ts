// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { z } from 'zod';

import { GroupWorkflowParams } from '../workflows/workflows.types';

// What the workflow call routes take and answer. `POST /<workflow_id>` and
// `GET /status/<request_id>` keep the shape the workflow group's own endpoint answered with:
// an error is `{error: <message>, error_name: <code>}`.

export const CallParams = z.object({ workflow_id: z.string() });

/** The route of a workflow that serves several: its agent and method. */
export const CallQuery = z.object({
  agent: z.string().optional(),
  method: z.string().optional(),
});

export const StatusParams = z.object({ request_id: z.string() });

export const RequestAcceptedSchema = z.object({ request_id: z.string() });

export const CallErrorSchema = z.object({
  error: z.string(),
  error_name: z.string().optional(),
  /** The request the refused call was given, which /status then reports. */
  request_id: z.string().optional(),
});

/** One question a request waits on: its id (the asking call's), what it asks, the answer it
 * takes, and when it was asked and stops being waited for, in epoch milliseconds. */
export const QuestionSchema = z.object({
  id: z.string(),
  /** Its text, or what a review gate shows the reviewer: any JSON. */
  question: z.unknown(),
  input_schema: z.unknown(),
  asked_at: z.number().nullable(),
  expires_at: z.number().optional(),
  agent: z.string().optional(),
});

export const RequestStatusSchema = z.object({
  request_id: z.string(),
  status: z.enum(['pending', 'input_required', 'waiting_for_approval', 'done', 'error']),
  result: z.unknown().optional(),
  error: z.string().nullable().optional(),
  /** The oldest waiting question, as its agent asked it. */
  question: z.unknown().optional(),
  questions: z.array(QuestionSchema).optional(),
});

export const AnswerParams = GroupWorkflowParams.extend({
  request_id: z.string().min(1).max(255),
});

/** The question to answer; without it, the oldest one the request waits on. */
export const AnswerQuery = z.object({ question: z.string().min(1).optional() });

export const WaitingQuestionsSchema = z.object({
  questions: z.array(QuestionSchema.extend({ request_id: z.string() })),
});

export const WebhookParams = z.object({
  workflow_group_id: z.string().uuid(),
  workflow_id: z.string().uuid(),
  provider: z.string().min(1).max(64),
});

/** A webhook delivery taken without queueing a call: an event type the webhook does not take,
 * or an event already queued. */
export const WebhookSkippedSchema = z.object({
  status: z.enum(['ignored', 'already received']),
  event: z.string().optional(),
});

export type RequestStatus = z.infer<typeof RequestStatusSchema>;
export type Question = z.infer<typeof QuestionSchema>;
export type WaitingQuestions = z.infer<typeof WaitingQuestionsSchema>;
