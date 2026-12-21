# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Reads telemetry from a machine's Redis, stores it in the CanyonOS API's database and
forwards it to the collector for the external destinations.

Runs inside the Global Controller. ``send_telemetry`` stores what each poll reads, so the
CanyonOS API's data is live. ``deliver_completed_requests`` stores a request once more when it
completes and forwards it then, so an external destination gets each request once.
"""

import collections
import json
import logging
import uuid
from concurrent.futures import ThreadPoolExecutor

from canyonos_core.controller.utils import (
    otel_collector,
    postgres_writer,
    replica_output,
)
from canyonos_core.controller.utils.log_entry import (
    ENTRY_FIELD,
    LOGS_BYTES_FIELD,
    build_log_entry,
    log_stream_key,
    sequence,
)
from canyonos_core.llm_gateway import pricing


logger = logging.getLogger(__name__)

DELIVERED_MARKER_TTL_SECONDS = 24 * 3600
# The futures whose records deliver_completed_requests reads from a Redis in one round
# trip. Redis holds a pipeline's replies in memory, counted toward its limit, until they
# are read, so a backlog is read in steps of this size (as redis_memory._BATCH).
_FUTURES_PER_READ = 200
# How many of its own log rows the Global Controller keeps while the CanyonOS API's
# database does not answer.
MAX_KEPT_ROWS = 10_000
# Cost lookups can fail on every row of every poll, so each kind is reported once.
_cost_failures_logged = set()


def _log_cost_failure(kind, exc):
    """Report the first failure of each cost-lookup kind; suppress the rest."""
    if kind in _cost_failures_logged:
        return
    _cost_failures_logged.add(kind)
    logger.warning(
        "%s lookup failed; affected rows are recorded with a cost of 0. Further "
        "%s failures are suppressed for the life of this process: %s",
        kind,
        kind,
        exc,
        exc_info=True,
    )


def _normalize_json_text(value):
    """Return JSON text, encoding scalar strings that are not valid JSON."""
    if value is None:
        return None
    try:
        json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return json.dumps(value)
    return value


def _span_row(raw, hourly_costs, workflow_group_id):
    """One finished future row from Redis as a span row with typed values and its costs,
    or None when it lacks a future or request id. `hourly_costs` holds each replica's
    hourly cost (_hourly_costs)."""
    fid = raw.get("future_id")
    session_id = raw.get("request_id")
    if not fid or not session_id:
        missing = ", ".join(
            field
            for field, present in (
                ("future_id", fid),
                ("request_id", session_id),
            )
            if not present
        )
        logger.warning(
            "Dropping future row missing %s; it will never be exported "
            "(future_id=%r, request_id=%r)",
            missing,
            fid,
            session_id,
        )
        return None
    replica_id = raw.get("agent")
    workflow_id = raw.get("workflow_id")
    started_at = int(raw.get("created_at") or 0)
    finished_at = int(raw["finished_at"])
    execution_time_ms = round((finished_at - started_at) / 1e6) if started_at else None
    input_token_count = int(float(raw.get("gen_ai.usage.input_tokens") or 0))
    output_token_count = int(float(raw.get("gen_ai.usage.output_tokens") or 0))
    token_count = int(float(raw.get("token_count") or 0))
    cached_tokens = int(float(raw.get("gen_ai.usage.cache_read.input_tokens") or 0))
    cache_write_tokens = int(float(raw.get("input_cache_write_tokens") or 0))
    service = raw.get("service")
    method = raw.get("method")
    name = raw.get("name") or ".".join(part for part in (service, method) if part)
    result = raw.get("result")

    # Cost lookups can fail independently of the telemetry itself (e.g.
    # a malformed llm_prices.json) -- don't let that drop the whole row,
    # just cost it at 0.
    try:
        token_cost = pricing.compute_token_cost(
            raw.get("gen_ai.request.model"),
            input_token_count,
            output_token_count,
            cached_tokens,
            cache_write_tokens,
            prefix=raw.get("price_prefix"),
        )
    except Exception as e:
        _log_cost_failure("Token cost", e)
        token_cost = 0.0
    try:
        hourly_cost = hourly_costs.get(replica_id)
        server_cost = float(hourly_cost or 0) * (finished_at - started_at) / 3600e9
    except Exception as e:
        _log_cost_failure("Server cost", e)
        server_cost = 0.0

    row = {
        "span_id": fid,
        "parent_span_id": raw.get("parent") or None,
        "trace_id": session_id,
        "canyonos.workflow_group.id": workflow_group_id,
        "canyonos.workflow.id": workflow_id,
        # The agent's id: one per agent name in its workflow, whatever replica ran.
        "gen_ai.agent.id": str(uuid.uuid5(uuid.UUID(workflow_id), service))
        if workflow_id and service
        else None,
        "canyonos.replica.id": replica_id,
        "canyonos.uses": json.loads(raw["uses"]) if raw.get("uses") else None,
        "waits": {
            key.removeprefix("waited:"): int(value)
            for key, value in raw.items()
            if key.startswith("waited:")
        },
        "gen_ai.request.model": raw.get("gen_ai.request.model"),
        "gen_ai.provider.name": raw.get("gen_ai.provider.name"),
        "prompt_name": raw.get("prompt_name"),
        "prompt_version": raw.get("prompt_version"),
        "cpu": float(raw.get("cpu_resource") or 0),
        "gpu": float(raw.get("gpu_resource") or 0),
        "start_time_unix_nano": started_at,
        "end_time_unix_nano": finished_at,
        "execution_time_ms": execution_time_ms,
        "queue_time_ms": (
            round(float(raw["queue_time"]) * 1000) if raw.get("queue_time") else None
        ),
        "gen_ai.usage.input_tokens": input_token_count,
        "gen_ai.usage.output_tokens": output_token_count,
        "token_count": token_count,
        "error_count": int(raw.get("error_count") or 0),
        "status_code": "ERROR" if int(raw.get("failed") or 0) else "UNSET",
        "server_cost": server_cost,
        "token_cost": token_cost,
        "gen_ai.usage.cost": server_cost + token_cost,
        "gen_ai.usage.cache_read.input_tokens": cached_tokens,
        "cache_hit_ratio": cached_tokens / token_count if token_count else 0.0,
        "exception.type": raw.get("error_name"),
        "status_message": raw.get("error"),
        "name": name or replica_id or "unknown_agent",
        "gen_ai.prompt": _normalize_json_text(raw.get("args")),
        "gen_ai.completion": _normalize_json_text(result),
        # What the Global Controller removed from the call's record to free memory in
        # Redis (redis_memory.py), so a span without its input says why.
        "canyonos.redis.dropped.input_bytes": (
            int(raw.get("args_bytes") or 0) if raw.get("args_dropped") else None
        ),
        "canyonos.redis.dropped.log_lines": int(raw.get("logs_dropped") or 0) or None,
    }
    return row


def _text(value):
    """A Redis reply as text."""
    return value.decode("utf-8") if isinstance(value, bytes) else value


def _stream_entries(redis_client, rows, log_cursors=None):
    """The entries of each call's log stream, oldest first, as `{future_id: [(log_id,
    entry), ...]}`, and the id of the last entry read of each, as `{future_id: stream
    id}`. With `log_cursors`, only the entries after the one it holds for the call. The
    caller moves `log_cursors` on only once the entries are stored.

    Only calls with a `logs_bytes` field are read, since every call with a stream has
    one, and all streams in one round trip. `log_id` is `{future_id}:{stream id}`, so an
    entry read again yields the same id."""
    future_ids = [
        row["future_id"]
        for row in rows
        if row.get("future_id") and row.get(LOGS_BYTES_FIELD) is not None
    ]
    if not future_ids:
        return {}, {}
    pipe = redis_client.client.pipeline(transaction=False)
    for future_id in future_ids:
        after = log_cursors.get(future_id) if log_cursors is not None else None
        pipe.xrange(log_stream_key(future_id), f"({after}" if after else "-", "+")
    entries_by_future, read_to = {}, {}
    for future_id, stream in zip(future_ids, pipe.execute()):
        entries = []
        for stream_id, fields in stream:
            stream_id = _text(stream_id)
            read_to[future_id] = stream_id
            text = fields.get(ENTRY_FIELD.encode()) or fields.get(ENTRY_FIELD)
            try:
                entry = json.loads(_text(text))
            except (json.JSONDecodeError, TypeError):
                logger.warning(
                    "Dropping an unreadable log entry of future %s", future_id
                )
                continue
            entries.append((f"{future_id}:{stream_id}", entry))
        entries_by_future[future_id] = entries
    return entries_by_future, read_to


def _field_entries(raw):
    """The entries of a call's `logs` field, written before logs were a stream, as
    (log_id, entry). `log_id` is `{future_id}:{sequence}` (log_entry.sequence)."""
    fid = raw.get("future_id")
    try:
        entries = json.loads(raw.get("logs") or "[]")
    except (json.JSONDecodeError, TypeError):
        logger.warning("Dropping unparseable logs field for future %s", fid)
        return []
    if not isinstance(entries, list):
        return []
    return [
        (f"{fid}:{sequence(entry, index)}", entry)
        for index, entry in enumerate(entries)
    ]


def _log_rows(rows, workflow_group_id, stream_entries):
    """One log row per log entry of each future row: those in its log stream, given as
    `stream_entries` (_stream_entries), and those in its `logs` field from before logs
    were a stream."""
    log_rows = []
    for raw in rows:
        fid = raw.get("future_id")
        if not fid:
            continue
        entries = _field_entries(raw) + stream_entries.get(fid, [])
        for log_id, entry in entries:
            if not isinstance(entry, dict):
                continue
            log_rows.append(
                _log_params(
                    entry,
                    log_id,
                    fid,
                    raw.get("request_id"),
                    workflow_group_id,
                    raw.get("workflow_id"),
                    raw.get("agent"),
                )
            )
    return log_rows


def _log_params(
    entry, log_id, future_id, session_id, workflow_group_id, workflow_id, replica_id
):
    """One OTel-shaped log entry as a log row."""
    return {
        "log_id": log_id,
        "span_id": future_id,
        "trace_id": session_id,
        "workflow_group_id": workflow_group_id,
        "workflow_id": workflow_id,
        "replica_id": replica_id,
        "observed_at": entry.get("ObservedTimestamp") or entry.get("Timestamp"),
        "severity_number": entry.get("SeverityNumber"),
        "severity_text": entry.get("SeverityText"),
        "body": entry.get("Body"),
        "attributes": entry.get("Attributes") or {},
    }


class ProcessLogHandler(logging.Handler):
    """Collects every INFO-and-above record of this process as log rows under one source.

    For the Global Controller, which runs no futures: its logs reach the CanyonOS API under
    `source_name` instead of a future's `logs` field. Taking WARNING and above here cannot
    double-record a failure, since `build_failure_entry` only ever writes to futures.
    """

    def __init__(self, source_name, workflow_group_id=None):
        super().__init__(level=logging.INFO)
        self._source_name = source_name
        self._workflow_group_id = workflow_group_id
        self._rows = collections.deque()

    def emit(self, record):
        """Keep the record as a log row; a failure is reported, never raised."""
        try:
            entry = build_log_entry(record, agent_name=self._source_name)
            self._rows.append(
                _log_params(
                    entry,
                    uuid.uuid4().hex,
                    None,
                    None,
                    self._workflow_group_id,
                    None,
                    self._source_name,
                )
            )
        except Exception:
            self.handleError(record)

    def store(self):
        """Store the collected rows in the CanyonOS API's database and forward them to the
        external destinations. While the database does not answer, the newest
        MAX_KEPT_ROWS rows are kept for the next call."""
        rows = [self._rows.popleft() for _ in range(len(self._rows))]
        records = [postgres_writer.log_record(row) for row in rows]
        if not postgres_writer.write_logs(records):
            self._rows.extendleft(reversed(rows[-MAX_KEPT_ROWS:]))
            return
        otel_collector.send_logs(records)


# Replica output lines read from one stream at a time, at most.
MAX_OUTPUT_LINES_PER_READ = 2000
# The attribute that marks a log row as a replica's output, not a call's log.
OUTPUT_SOURCE = "replica_output"


def _output_record(replica_id, entry_id, raw, workflow_group_id, workflow_ids):
    """One line of a replica's output stream as an `otel_logs` record; None when it is
    not one."""
    try:
        line = json.loads(raw)
        observed_at = float(line["t"])
    except (TypeError, ValueError, KeyError):
        return None
    # A replica's ID is `<agent>-<8 hex>`, and an agent is named `<workflow>.<agent>`.
    agent_name = replica_id.rpartition("-")[0]
    record = postgres_writer.log_record(
        {
            "log_id": f"{replica_id}:{entry_id}",
            "span_id": None,
            "trace_id": None,
            "workflow_group_id": workflow_group_id,
            "workflow_id": workflow_ids.get(agent_name.partition(".")[0]),
            "replica_id": replica_id,
            "observed_at": observed_at,
            "severity_number": None,
            "severity_text": None,
            "body": line.get("b"),
            "attributes": {
                "canyonos.log.source": OUTPUT_SOURCE,
                "log.iostream": line.get("s"),
            },
        }
    )
    record["resource_attributes"]["canyonos.agent.name"] = agent_name
    return record


def store_replica_output(redis_client, workflow_group_id, workflow_ids):
    """Move the lines of every replica output stream in this Redis
    (replica_output.KEY_PATTERN) to the CanyonOS API's database, and forward them to
    the external destinations. Lines leave Redis only once the database took them; a
    line stored twice keeps one row (its log_id). Returns how many lines it stored."""
    stored = 0
    for key in redis_client.scan_keys(replica_output.KEY_PATTERN):
        replica_id = replica_output.replica_of(key)
        entries = redis_client.client.xrange(
            key, "-", "+", count=MAX_OUTPUT_LINES_PER_READ
        )
        if not entries:
            continue
        records = []
        for entry_id, fields in entries:
            raw = fields.get(replica_output.ENTRY_FIELD.encode()) or fields.get(
                replica_output.ENTRY_FIELD
            )
            record = _output_record(
                replica_id,
                _text(entry_id),
                _text(raw),
                workflow_group_id,
                workflow_ids,
            )
            if record is not None:
                records.append(record)
        if records and not postgres_writer.write_logs(records):
            return stored
        redis_client.client.xdel(key, *(entry_id for entry_id, _ in entries))
        otel_collector.send_logs(records)
        stored += len(records)
    return stored


def _pull_telemetry(redis_client, finished=None):
    """Scan a machine's Redis for per-execution future rows; each future's identity and
    execution metrics both live at future:{future_id}.

    `finished`, when given, is the set of futures already stored with `finished_at`
    from this Redis: they are not read again, and the set is kept to what is still in
    Redis. `finished_at` is written together with a call's outcome, success or failure.
    """
    rows = []
    present = set()
    for key in redis_client.scan_keys("future:*"):
        if key.count(":") != 1:
            # Not a call's record: its `:children`, `:consumers`, `:logs` or `:model`.
            continue
        future_id = key.split(":")[1]
        # A Redis scan can return the same key twice.
        if future_id in present:
            continue
        present.add(future_id)
        if finished is not None and future_id in finished:
            continue
        data = redis_client.hgetall(key)
        if data:
            data["future_id"] = data.get("id") or future_id
            rows.append(data)
    if finished is not None:
        finished &= present
    return rows


def _read_futures(redis_client, future_ids):
    """Rows for exactly these futures, from one Redis (missing ones skipped), in one
    round trip."""
    future_ids = list(future_ids)
    hashes = redis_client.hashes(f"future:{future_id}" for future_id in future_ids)
    rows = []
    for future_id, data in zip(future_ids, hashes):
        if data:
            data["future_id"] = data.get("id") or future_id
            rows.append(data)
    return rows


def _hourly_costs(redis_client, replica_ids):
    """Each replica's hourly cost in `redis_client`, by replica ID, in one round trip.
    Empty when it can't be read, so their spans cost no server time."""
    replica_ids = [replica_id for replica_id in set(replica_ids) if replica_id]
    if not replica_ids:
        return {}
    try:
        costs = redis_client.mget(
            [f"agent:{replica_id}:hourly_cost" for replica_id in replica_ids]
        )
    except Exception as e:
        _log_cost_failure("Server cost", e)
        return {}
    return dict(zip(replica_ids, costs))


def _records(rows, redis_client, workflow_group_id, workflow_ids, log_cursors=None):
    """The span and log records of these future rows, in the shape of the CanyonOS API's
    tables, and the log cursors past the logs read (_stream_entries): a span for each
    finished future, and every log, or with `log_cursors` only the logs not read before.
    Each gets its agent's workflow_id from `workflow_ids`, by workflow name, and its
    replica's hourly cost from `redis_client`, the Redis the rows were read from."""
    for row in rows:
        # A future's service is its agent, named `<workflow>.<agent>`.
        row["workflow_id"] = workflow_ids.get(row.get("service", "").partition(".")[0])
    finished = [raw for raw in rows if raw.get("finished_at")]
    hourly_costs = _hourly_costs(redis_client, (raw.get("agent") for raw in finished))
    spans = [
        postgres_writer.span_record(span)
        for raw in finished
        if (span := _span_row(raw, hourly_costs, workflow_group_id))
    ]
    stream_entries, read_to = _stream_entries(redis_client, rows, log_cursors)
    logs = [
        postgres_writer.log_record(row)
        for row in _log_rows(rows, workflow_group_id, stream_entries)
    ]
    return spans, logs, read_to


def store_metrics(samples):
    """Store machine and replica samples, as the Global Controller reads them from Redis,
    in the CanyonOS API's database and forward them to the external destinations."""
    records = postgres_writer.metric_records(samples)
    postgres_writer.write_metrics(records)
    otel_collector.send_metrics(records)


def send_telemetry(
    redis_client, workflow_group_id, workflow_ids, finished=None, log_cursors=None
):
    """Pull per-execution future rows from Redis and store their spans and logs. The GC
    calls this once per poll for each machine's Redis, keeping `finished` (see
    _pull_telemetry) and `log_cursors` (see _stream_entries) between polls, so a poll
    reads only the log entries written since the last one. Returns the rows it read.
    """
    rows = _pull_telemetry(redis_client, finished)
    spans, logs, read_to = _records(
        rows, redis_client, workflow_group_id, workflow_ids, log_cursors
    )
    stored = postgres_writer.write_spans(spans)
    stored = postgres_writer.write_logs(logs) and stored
    # Only calls whose spans and logs the database took count as finished, and only
    # stored log entries move a cursor: the next poll sends the others again, and the
    # memory guard drops only what is stored.
    if not stored:
        return rows
    if finished is not None:
        finished.update(row["future_id"] for row in rows if row.get("finished_at"))
    if log_cursors is not None:
        log_cursors.update(read_to)
        # A finished call is not read again, and a cleaned up one is gone.
        running = {row["future_id"] for row in rows if not row.get("finished_at")}
        for future_id in list(log_cursors):
            if future_id not in running:
                del log_cursors[future_id]
    return rows


def _on_each_machine(redis_clients, step):
    """`step(redis_client)` on every machine's Redis at once, each in its own thread, so
    a slow Redis does not hold up the others. Returns the results in `redis_clients`'
    order; once every step has ended, raises the first error in that order."""
    with ThreadPoolExecutor(max_workers=len(redis_clients)) as executor:
        return list(executor.map(step, redis_clients))


def deliver_completed_requests(
    redis_clients, request_ids, workflow_group_id, workflow_ids
):
    """Store a final all-machine snapshot, forward each newly delivered request to the
    external destinations, and mark the requests safe to clean up.

    Completion is authoritative in ``request:completed``. The expected future set is
    the union across every machine, while terminal rows are collected from every machine. A
    marker is written to every machine only after the snapshot was stored and forwarded.
    While the CanyonOS API's database does not answer, no request is marked, so cleanup
    keeps every record in Redis until it is stored.

    Each step reads or writes every machine's Redis at once, in a few round trips per
    machine however many requests there are; a backlog of more than _FUTURES_PER_READ
    futures takes a few more per _FUTURES_PER_READ.

    Returns ``(delivered, gone, stored)``: ``delivered`` requests have every expected
    future terminal and are now marked; ``gone`` requests have no futures left on any
    machine -- already cleaned up -- so they can leave ``request:completed``; ``stored``
    requests are those not yet marked whose calls have all finished and whose records
    this call stored in the CanyonOS API's database (none while it does not answer).
    """
    request_ids = set(request_ids)
    if not request_ids:
        return set(), set(), set()

    def futures_of(requests):
        requests = list(requests)
        names = [f"request:{request_id}:futures" for request_id in requests]
        expected = {request_id: set() for request_id in requests}
        futures_by_machine = _on_each_machine(
            redis_clients, lambda client: client.sets(names)
        )
        for futures in futures_by_machine:
            for request_id, future_ids in zip(requests, futures):
                expected[request_id] |= future_ids
        return expected

    # Marked on any machine by an earlier cycle: delivered already, nothing to re-read;
    # only whether its futures are gone yet matters.
    ordered_request_ids = list(request_ids)
    markers = [
        f"telemetry:delivered:{request_id}" for request_id in ordered_request_ids
    ]
    marked = set()
    for values in _on_each_machine(redis_clients, lambda client: client.mget(markers)):
        marked.update(
            request_id
            for request_id, value in zip(ordered_request_ids, values)
            if value
        )
    pending = request_ids - marked

    # Only these requests' futures are read (not every future in Redis), from every
    # machine, and written before anything is judged.
    wanted = list(set().union(*futures_of(pending).values())) if pending else []
    terminal_by_request = {request_id: set() for request_id in request_ids}
    spans, logs = {}, {}

    def read(redis_client):
        """This Redis's rows of the wanted futures and their span and log records,
        _FUTURES_PER_READ futures per round trip."""
        rows, client_spans, client_logs = [], [], []
        for start in range(0, len(wanted), _FUTURES_PER_READ):
            batch_rows = _read_futures(
                redis_client, wanted[start : start + _FUTURES_PER_READ]
            )
            batch_spans, batch_logs, _ = _records(
                batch_rows, redis_client, workflow_group_id, workflow_ids
            )
            rows += batch_rows
            client_spans += batch_spans
            client_logs += batch_logs
        return rows, client_spans, client_logs

    for rows, client_spans, client_logs in _on_each_machine(redis_clients, read):
        spans.update((record["span_id"], record) for record in client_spans)
        logs.update((record["log_id"], record) for record in client_logs)
        for row in rows:
            request_id = row.get("request_id")
            if request_id in pending and row.get("finished_at"):
                terminal_by_request[request_id].add(row["future_id"])
    # A request is marked delivered only once its records are in the CanyonOS API's
    # database. While it does not answer, they stay in Redis and are read again.
    stored = postgres_writer.write_spans(list(spans.values()))
    stored = postgres_writer.write_logs(list(logs.values())) and stored
    # Read again after writing, so a future added meanwhile, unread, is still expected
    # and holds its request back.
    expected_by_request = futures_of(request_ids)

    gone = {
        request_id for request_id in request_ids if not expected_by_request[request_id]
    }
    delivered = {
        request_id
        for request_id in request_ids - gone
        if request_id in marked
        or expected_by_request[request_id] <= terminal_by_request[request_id]
    }
    newly_delivered = delivered - marked
    if not stored:
        delivered -= newly_delivered
        newly_delivered = set()
    sent = otel_collector.send_spans(
        [span for span in spans.values() if span["trace_id"] in newly_delivered]
    ) and otel_collector.send_logs(
        [log for log in logs.values() if log["trace_id"] in newly_delivered]
    )
    if not sent:
        # Left unmarked, so the next cycle reads and forwards them again.
        delivered -= newly_delivered

    def mark(redis_client):
        pipe = redis_client.client.pipeline(transaction=False)
        for request_id in delivered:
            pipe.set(
                f"telemetry:delivered:{request_id}",
                "1",
                ex=DELIVERED_MARKER_TTL_SECONDS,
            )
        pipe.execute()

    if delivered:
        _on_each_machine(redis_clients, mark)
    # Only a request whose calls have all finished counts as stored: one with a call
    # still running has records to come.
    complete = {
        request_id
        for request_id in pending - gone
        if expected_by_request[request_id] <= terminal_by_request[request_id]
    }
    return delivered, gone, complete if stored else set()
