// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { Elysia, ParseError, ValidationError } from 'elysia';
import { z } from 'zod';

import { logger } from './logger';
import { current_request } from './request-context';

export const ApiErrorSchema = z.object({
  error: z.string(),
  message: z.string(),
  request_id: z.string().optional(),
  details: z
    .array(z.object({ path: z.string(), summary: z.string(), message: z.string() }))
    .optional(),
  findings: z.array(z.string()).optional(),
  warnings: z.array(z.string()).optional(),
});

export type ApiError = z.infer<typeof ApiErrorSchema>;

type AppErrorCode = 400 | 401 | 403 | 404 | 409 | 413 | 422 | 429 | 500 | 502 | 503 | 504;

/** What an error answer carries besides its code and message, such as the findings of a check. */
export interface AppErrorExtra {
  findings?: string[];
  warnings?: string[];
}

export interface AppErrorOptions {
  cause?: unknown;
  retryable?: boolean;
  meta?: Record<string, unknown>;
  extra?: AppErrorExtra;
}

export class AppError extends Error {
  readonly retryable: boolean;
  readonly meta?: Record<string, unknown>;
  readonly extra?: AppErrorExtra;
  constructor(
    readonly status: AppErrorCode,
    readonly code: string,
    message: string,
    options?: AppErrorOptions
  ) {
    super(message, { cause: options?.cause });
    this.name = 'AppError';
    this.retryable = options?.retryable ?? true;
    this.meta = options?.meta;
    this.extra = options?.extra;
  }
  toResponse() {
    return { error: this.code, message: this.message, ...this.extra };
  }
}

export const badRequest = (code: string, message: string, opts?: AppErrorOptions) =>
  new AppError(400, code, message, opts);
export const unauthorized = (code: string, message: string, opts?: AppErrorOptions) =>
  new AppError(401, code, message, opts);
export const forbidden = (code: string, message: string, opts?: AppErrorOptions) =>
  new AppError(403, code, message, opts);
export const notFound = (code: string, message: string, opts?: AppErrorOptions) =>
  new AppError(404, code, message, opts);
export const conflict = (code: string, message: string, opts?: AppErrorOptions) =>
  new AppError(409, code, message, opts);
export const payloadTooLarge = (code: string, message: string, opts?: AppErrorOptions) =>
  new AppError(413, code, message, opts);
export const unprocessable = (code: string, message: string, opts?: AppErrorOptions) =>
  new AppError(422, code, message, opts);
export const tooManyRequests = (code: string, message: string, opts?: AppErrorOptions) =>
  new AppError(429, code, message, opts);
export const internalError = (code: string, message: string, opts?: AppErrorOptions) =>
  new AppError(500, code, message, opts);
export const badGateway = (code: string, message: string, opts?: AppErrorOptions) =>
  new AppError(502, code, message, opts);
export const serviceUnavailable = (code: string, message: string, opts?: AppErrorOptions) =>
  new AppError(503, code, message, opts);
export const gatewayTimeout = (code: string, message: string, opts?: AppErrorOptions) =>
  new AppError(504, code, message, opts);

/** A 401 names the scheme it takes. */
function name_scheme(set: { status?: number | string; headers: Record<string, unknown> }) {
  if (set.status === 401) set.headers['www-authenticate'] = 'Bearer';
}

/** The answer to a request a request hook refuses with `error`. Elysia answers an error thrown
 * in `onRequest` with its `toResponse()` and status 200, past the error handler, so the hook
 * returns this instead. */
export function early_refusal(
  set: { status?: number | string; headers: Record<string, unknown> },
  error: AppError
) {
  set.status = error.status;
  name_scheme(set);
  return { ...error.toResponse(), request_id: current_request()?.request_id };
}

export const wrapError = (
  error: unknown,
  defaultCode = 'internal_error',
  defaultMessage = 'Unexpected error'
): AppError => {
  if (error instanceof AppError) return error;
  const message = error instanceof Error ? error.message : defaultMessage;
  return internalError(defaultCode, message);
};

export const isNonRetryableError = (error: unknown): error is AppError =>
  error instanceof AppError && !error.retryable;

/** The AppError an error a library throws answers as, or null when it does not know it. */
export type ErrorTranslation = (error: unknown) => AppError | null;

const translations: ErrorTranslation[] = [];

/** Has the error plugin answer each error `translation` knows as the AppError it gives; the
 * database module adds one for a lost connection. */
export function translate_errors(translation: ErrorTranslation): void {
  translations.push(translation);
}

const translated = (error: unknown): unknown => {
  if (error instanceof AppError) return error;
  for (const translation of translations) {
    const known = translation(error);
    if (known) return known;
  }
  return error;
};

/** The AppError the error plugin answers `error` with, or null when it knows none: what a
 * request hook, which answers past the error plugin, refuses with (`early_refusal`). */
export function known_app_error(error: unknown): AppError | null {
  const known = translated(error);
  return known instanceof AppError ? known : null;
}

const MAX_CAUSES = 4;

/** `error`, then each error it wraps as its `cause`, such as the database's own under the one
 * Drizzle throws. */
export function causes(error: unknown): Error[] {
  const found: Error[] = [];
  let cause = error;
  while (cause instanceof Error && found.length < MAX_CAUSES) {
    found.push(cause);
    cause = cause.cause;
  }
  return found;
}

let runs_the_api = (_request: Request): boolean => false;

/** Has the 500 for an error the API does not know name its cause to the callers `check` finds to
 * run this API; the auth module sets it. Any other caller gets its request ID only. */
export function show_causes_to(check: (request: Request) => boolean): void {
  runs_the_api = check;
}

/** What went wrong, for a person: the innermost cause, since the error around it can hold a
 * query's parameters. */
function cause_text(error: unknown): string {
  const cause = causes(error).at(-1);
  return cause ? `${cause.name}: ${cause.message}` : String(error);
}

/** What a 500 for an error the API does not know says: its `cause`, when the caller may see it,
 * its request ID, what to do next and, on the last line, the `canyonos feedback` command that
 * reports it. A caller can pick the request ID, so the command keeps only characters that are
 * safe inside its quotes. */
function unexpected_error_message(called: string, request_id: string, cause: string | null) {
  const report = `CanyonOS API error on ${called}, request ID ${request_id}`;
  const [what, logged] = cause === null ? ['. ', 'cause'] : [`: ${cause}\n`, 'full trace'];
  return (
    `The CanyonOS API hit an unexpected error (request ID ${request_id})${what}Try again. If it ` +
    `fails again, the API's log has the ${logged} under that ID, and this command reports it to ` +
    `Canyon Code:\n\ncanyonos feedback '${report.replace(/[^\w .,:/*-]/g, '')}'`
  );
}

export const errorPlugin = new Elysia({ name: 'plugin.error' })
  .guard({
    response: {
      400: ApiErrorSchema,
      401: ApiErrorSchema,
      403: ApiErrorSchema,
      404: ApiErrorSchema,
      409: ApiErrorSchema,
      413: ApiErrorSchema,
      422: ApiErrorSchema,
      429: ApiErrorSchema,
      500: ApiErrorSchema,
      502: ApiErrorSchema,
      503: ApiErrorSchema,
      504: ApiErrorSchema,
    },
  })
  .onError(({ code, error: thrown, status, set, request, route }) => {
    const request_id = current_request()?.request_id;
    if (code === 'NOT_FOUND') {
      return status(404, { error: 'not_found', message: 'Resource not found', request_id });
    }
    const error = translated(thrown);
    if (error instanceof AppError) {
      set.status = error.status;
      name_scheme(set);
      if (error.status !== 401) {
        const log = error.status >= 500 ? logger.error : logger.info;
        log('App error', {
          error,
          error_code: error.code,
          status: error.status,
          meta: error.meta,
        });
      }
      return status(error.status, { ...error.toResponse(), request_id });
    }
    if (error instanceof ValidationError) {
      const details = error.all.map((e) => ({
        summary: (e as { summary: string }).summary,
        message: (e as { message: string }).message,
        path: (e as { path: string }).path,
      }));
      logger.warn('Validation error', { details });
      return status(422, {
        error: 'validation_error',
        message: 'Validation failed',
        details,
        request_id,
      });
    }
    if (error instanceof ParseError) {
      logger.warn('Malformed request body', { error });
      return status(400, {
        error: 'bad_request',
        message: 'The request body is not valid JSON. Fix it and send it again.',
        request_id,
      });
    }
    logger.error('Unhandled error', { error });
    const called = `${request.method} ${route || 'before it reached a route'}`;
    const cause = runs_the_api(request) ? cause_text(error) : null;
    return status(500, {
      error: 'internal_error',
      message: unexpected_error_message(called, request_id ?? 'unknown', cause),
      request_id,
    });
  })
  .as('global');
