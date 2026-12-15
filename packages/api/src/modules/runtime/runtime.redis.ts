// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import type { RedisClient } from 'bun';

import { request_locked_key } from './runtime.contract';

type RedisWrite = readonly [command: string, key: string, ...args: string[]];

const WRITE_UNLESS_LOCKED = `
if redis.call('EXISTS', KEYS[1]) == 1 then
    return 0
end

local offset = 1
for i = 2, #KEYS do
    local command = ARGV[offset]
    local count = tonumber(ARGV[offset + 1])
    redis.call(command, KEYS[i], unpack(ARGV, offset + 2, offset + 1 + count))
    offset = offset + 2 + count
end
return 1
`;

/** Like core's write_unless_locked, runs writes without letting cleanup interleave. */
export async function write_unless_locked(
  redis: RedisClient,
  request_id: string,
  ...writes: RedisWrite[]
): Promise<boolean> {
  const keys = [request_locked_key(request_id), ...writes.map(([, key]) => key)];
  const args = writes.flatMap(([command, , ...args]) => [command, String(args.length), ...args]);
  return (
    (await redis.send('EVAL', [WRITE_UNLESS_LOCKED, String(keys.length), ...keys, ...args])) === 1
  );
}
