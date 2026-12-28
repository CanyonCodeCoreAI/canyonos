# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A workflow module that imports an agent is rewritten, yet the classes it makes
with `namedtuple` and the functional `Enum` still name that module, not CanyonOS's:
their values pickle and cross a process pool, and an Enum named from an agent call's
result gets the result."""

import pytest

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    canyonos,
    deployed_endpoint,
    result_of,
    stage,
    stop_workflow_group,
    workflow_dir,
)
from ..workflows import load_workflow

WORKFLOW = "lazy-values-can-1186"


@pytest.fixture(scope="module")
def answer(recorder, images, tmp_path_factory):
    """The workflow deployed and run once on its query: the query and the result."""
    workflow = load_workflow(WORKFLOW)
    directory = stage(recorder, workflow, tmp_path_factory.mktemp(WORKFLOW), {})
    try:
        canyonos(
            recorder,
            ["deploy", str(workflow_dir(directory)), "--serve", "false"],
            cwd=directory,
            timeout=DEPLOY_TIMEOUT,
        )
        endpoint = deployed_endpoint(recorder, directory)
        _, result = result_of(
            recorder, endpoint, workflow.query, timeout=workflow.timeout
        )
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]
    assert isinstance(result, dict), result
    module = result["module"]
    assert module and module != "canyonos_lazy", result
    return workflow.query, result


def test_a_namedtuple_names_the_workflow_module_and_crosses_a_process_pool(answer):
    query, result = answer
    row = result["row"]
    assert row["module"] == result["module"], result
    assert row["round_trips"] is True, result
    assert row["scores"] == [len(word) for word in query.split()], result


def test_a_functional_enum_names_the_workflow_module_and_pickles(answer):
    _, result = answer
    color = result["color"]
    assert color["module"] == result["module"], result
    assert color["round_trips"] is True, result


def test_an_enum_named_from_an_agent_result_gets_the_result_and_pickles(answer):
    query, result = answer
    labels = result["labels"]
    assert labels.get("names") == query.split(), result
    assert labels.get("module") == result["module"], result
    assert labels.get("round_trips") is True, result
