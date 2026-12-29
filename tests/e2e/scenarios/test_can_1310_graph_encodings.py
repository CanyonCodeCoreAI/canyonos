# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A workflow file Python can run is read whole into the workflow's graph, whatever its
encoding: an upload whose files start with a byte-order mark, or are latin-1 and say so
on their first line, passes the check and gets the same graph as the UTF-8 files."""

import codecs
import shutil
import sys
import tarfile

import pytest

from ..harness import cli_env, run, workflow_dir, workflow_root


def _with_mark(source):
    return codecs.BOM_UTF8 + source


def _as_latin_1(source):
    """`source` in latin-1, its first line, a comment, replaced by one naming the
    encoding, so every line keeps its number."""
    first, rest = source.decode("utf-8").split("\n", 1)
    assert first.startswith("#"), first
    text = f"# -*- coding: latin-1 -*- caf\u00e9\n{rest}"
    encoded = text.encode("latin-1", errors="replace")
    with pytest.raises(UnicodeDecodeError):
        encoded.decode("utf-8")
    return encoded


def _uploaded_graph(recorder, settings, root, folder):
    """The graph of the workflow at `root`, uploaded with the command the CanyonOS API
    runs into a new workspace in `folder`, whose workflow group has `settings`."""
    workspace = folder / "workspace"
    workspace.mkdir(parents=True)
    shutil.copy(settings, workspace)
    archive = folder / "portfolio.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for entry in sorted(root.iterdir()):
            tar.add(entry, entry.name)
    call = run(
        recorder,
        [
            sys.executable,
            "-m",
            "canyonos_core.cli",
            "put-workflow",
            "portfolio",
            "--archive",
            str(archive),
        ],
        cwd=workspace,
        env=cli_env(),
    )
    graph = call.json()["graph"]
    assert graph is not None, call.output
    return graph


@pytest.mark.parametrize(
    "encode",
    [
        pytest.param(_with_mark, id="byte-order-mark"),
        pytest.param(_as_latin_1, id="latin-1"),
    ],
)
def test_the_graph_keeps_every_call_whatever_the_encoding(
    recorder, staged, tmp_path, encode
):
    group = staged("portfolio")
    settings = group / "workflow_group.yaml"
    root = workflow_root(workflow_dir(group))
    encoded = tmp_path / "encoded"
    shutil.copytree(root, encoded)
    sources = sorted(encoded.rglob("*.py"))
    assert sources
    for source in sources:
        source.write_bytes(encode(source.read_bytes()))

    expected = _uploaded_graph(recorder, settings, root, tmp_path / "plain-upload")
    assert expected["calls"] and not expected["notes"], expected
    graph = _uploaded_graph(recorder, settings, encoded, tmp_path / "encoded-upload")

    assert graph["notes"] == [], graph["notes"]
    calls = [
        [
            (call["source"], call["target"], call["method"], call["path"], call["line"])
            for call in read["calls"]
        ]
        for read in (graph, expected)
    ]
    assert calls[0] == calls[1]
    assert graph["edges"] == expected["edges"]
