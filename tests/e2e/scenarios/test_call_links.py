# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The spans of one call-links request record how its calls depended on each other:
which calls' results each call used, and when the Workflow first waited on each call."""

import pytest

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    canyonos,
    deployed_endpoint,
    finished,
    poll,
    spans_of,
    stage,
    stop_workflow_group,
    submit,
    workflow_dir,
)
from ..workflows import load_workflow

REQUEST_TIMEOUT = 120
SPANS_TIMEOUT = 60


@pytest.fixture(scope="module")
def linked(recorder, images, tmp_path_factory):
    """call-links deployed and run once: its root span, then its four HelloAgent spans
    in the order they were sent."""
    workflow = load_workflow("call-links")
    directory = stage(recorder, workflow, tmp_path_factory.mktemp("call-links"), {})
    try:
        canyonos(
            recorder,
            ["deploy", str(workflow_dir(directory)), "--serve", "false"],
            cwd=directory,
            timeout=DEPLOY_TIMEOUT,
        )
        endpoint = deployed_endpoint(recorder, directory)
        request_id = submit(recorder, endpoint, workflow.query)
        status = finished(recorder, endpoint, request_id, timeout=REQUEST_TIMEOUT)
        assert status["status"] == "done", status

        def all_spans():
            spans = spans_of(recorder, request_id)
            return spans if len(spans) == 5 else None

        spans = poll(all_spans, timeout=SPANS_TIMEOUT, what="the request's 5 spans")
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]
    [root] = [span for span in spans if span["parent_span_id"] is None]
    children = sorted(
        (span for span in spans if span["parent_span_id"] == root["span_id"]),
        key=lambda span: span["start_time_unix_nano"],
    )
    return root, *children


def test_a_call_lists_the_calls_whose_results_it_used(linked):
    root, first, second, third, fourth = linked
    assert second["attributes"]["canyonos.uses"] == [first["span_id"]]
    for span in (first, third, fourth):
        assert "canyonos.uses" not in span["attributes"]


def test_a_parent_records_when_it_first_waited_on_each_child(linked):
    root, first, second, third, fourth = linked
    waits = [event for event in root["events"] if event["name"] == "canyonos.wait"]
    # The root also waits on `second` as it returns it, to put its result in the reply.
    waited_on = (third, fourth, second)
    assert [event["attributes"]["canyonos.future.id"] for event in waits] == [
        child["span_id"] for child in waited_on
    ]
    for wait, child in zip(waits, waited_on):
        assert child["start_time_unix_nano"] <= int(wait["time_unix_nano"])
        assert int(wait["time_unix_nano"]) <= root["end_time_unix_nano"]
