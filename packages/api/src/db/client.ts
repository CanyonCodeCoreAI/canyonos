// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { rmSync } from 'node:fs';
import { join } from 'node:path';

import { PGlite } from '@electric-sql/pglite';
import { PGLiteSocketServer } from '@electric-sql/pglite-socket';
import { drizzle } from 'drizzle-orm/postgres-js';
import { migrate } from 'drizzle-orm/postgres-js/migrator';
import postgres from 'postgres';

import { config } from '@core/env';

// postgres.js connects on the first query; a database that does not answer within this many
// seconds fails the query, which the API then answers 503 `database.unavailable`.
const CONNECT_TIMEOUT_S = 5;
// This API's one connection, plus one for each workflow group's Global Controller.
const PGLITE_MAX_CONNECTIONS = 100;
// The extended-query messages after which a query stays open until its connection's Sync:
// Parse, Bind, Describe, Execute, Close and Flush.
const OPEN_QUERY_MESSAGES = new Set(
  ['P', 'B', 'D', 'E', 'C', 'H'].map((type) => type.charCodeAt(0))
);

/** `db`, whose isInTransaction() is also true while a connection's extended query waits for its
 * Sync. PGLiteSocketServer runs every connection's messages on PGlite's one session, one message
 * at a time, and switches to another connection only while isInTransaction() is false. Between a
 * Parse and its Sync, another connection's simple query or Parse would drop or replace the
 * session's unnamed statement, and the Bind after it would fail. */
function holding_open_queries(db: PGlite): PGlite {
  const exec_message = db.execProtocolRawStream.bind(db);
  const in_transaction_block = db.isInTransaction.bind(db);
  let query_open = false;
  db.execProtocolRawStream = (message, options) => {
    query_open = OPEN_QUERY_MESSAGES.has(message[0] ?? 0);
    return exec_message(message, options);
  };
  db.isInTransaction = () => query_open || in_transaction_block();
  return db;
}

// A folder DATABASE_URL is PGlite, served on a Unix socket in it to venv Global Controllers too.
const pglite_socket = /^postgres(ql)?:/.test(config.database.url)
  ? null
  : join(config.database.url, '.s.PGSQL.5432');
let pglite_server: PGLiteSocketServer | null = null;
if (pglite_socket) {
  // A process that was killed leaves its socket file behind.
  rmSync(pglite_socket, { force: true });
  pglite_server = new PGLiteSocketServer({
    db: holding_open_queries(
      await PGlite.create(config.database.url, {
        // PGlite holds this whole buffer from its start: 128 MB by default.
        startParams: [...PGlite.defaultStartParams, '-c', 'shared_buffers=8MB'],
      })
    ),
    path: pglite_socket,
    maxConnections: PGLITE_MAX_CONNECTIONS,
  });
  await pglite_server.start();
}

export const sql = pglite_socket
  ? postgres({ path: pglite_socket, max: 1, connect_timeout: CONNECT_TIMEOUT_S })
  : postgres(config.database.url, { connect_timeout: CONNECT_TIMEOUT_S });

export const db = drizzle(sql);

/** The transaction `db.transaction` hands its callback. */
export type Tx = Parameters<Parameters<typeof db.transaction>[0]>[0];

export async function run_migrations(): Promise<void> {
  await migrate(db, { migrationsFolder: new URL('./migrations', import.meta.url).pathname });
}

// How long close_db lets running queries finish before it closes their connections.
const CLOSE_TIMEOUT_S = 2;

export async function close_db(): Promise<void> {
  await sql.end({ timeout: CLOSE_TIMEOUT_S });
  await pglite_server?.stop();
  await pglite_server?.db.close();
}
