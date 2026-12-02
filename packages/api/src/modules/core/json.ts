// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

/** The value `raw` holds as JSON, or undefined when it is absent or not JSON, so the caller's
 * schema decides what an unusable value means. `exact` reads it as parse_json_exact does. */
export function parse_json(
  raw: string | null | undefined,
  { exact = false }: { exact?: boolean } = {}
): unknown {
  if (raw == null) return undefined;
  try {
    return exact ? parse_json_exact(raw) : JSON.parse(raw);
  } catch {
    return undefined;
  }
}

/** JSON's source text access, which Bun has and TypeScript's lib does not type yet. */
const json_source = JSON as JSON & {
  rawJSON(text: string): unknown;
  isRawJSON(value: unknown): boolean;
};

const INTEGER_LITERAL = /^-?\d+$/;

function keep_exact_integer(_key: string, value: unknown, context?: { source?: string }): unknown {
  if (typeof value !== 'number' || Number.isSafeInteger(value)) return value;
  const source = context?.source;
  return source !== undefined && INTEGER_LITERAL.test(source) ? json_source.rawJSON(source) : value;
}

/** The value JSON `text` holds, as JSON.parse reads it but for an integer past
 * Number.MAX_SAFE_INTEGER, kept as its digits: JSON.stringify writes it back as sent, as a Python
 * runtime reads it. Throws on text that is not JSON. */
export function parse_json_exact(text: string): unknown {
  return JSON.parse(text, keep_exact_integer);
}

/** Whether `value` is such an integer: an object to JavaScript, a number to JSON. */
export const is_exact_integer = (value: unknown): boolean => json_source.isRawJSON(value);
