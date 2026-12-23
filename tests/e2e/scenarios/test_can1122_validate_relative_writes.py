# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""On Kubernetes a replica's root filesystem, `/app` included, is
read-only and only `/tmp` is writable, so `canyonos validate` warns about agent
code that writes to a relative path, pointing at the line that does it. A write
to an absolute path under `/tmp`, or a read of a relative path, is not one."""

from ..harness import canyonos, workflow_dir

# Paths in findings are relative to the workflow root, the `.canyon` port.
AGENT_FILE = "agents/price_agent.py"


def _entries_at(node, path, line):
    """Every object anywhere in the `--json` reply that points at `path:line`."""
    found = []
    if isinstance(node, dict):
        if node.get("path") == path and node.get("line") == line:
            found.append(node)
        for value in node.values():
            found += _entries_at(value, path, line)
    elif isinstance(node, list):
        for value in node:
            found += _entries_at(value, path, line)
    return found


def _append(source, code):
    """Append `code` to the file `source`; return the 1-based line, in the file as
    written, of each line of `code` that holds `open(`."""
    before = source.read_text()
    source.write_text(before.rstrip("\n") + "\n\n\n" + code)
    wanted = [text for text in code.splitlines() if "open(" in text]
    lines = source.read_text().splitlines()
    return [lines.index(text) + 1 for text in wanted]


def test_validate_warns_about_a_write_to_a_relative_path(recorder, staged):
    portfolio = workflow_dir(staged("portfolio"))
    relative_write, tmp_write, relative_read = _append(
        portfolio / ".canyon" / AGENT_FILE,
        "def _save_report(report):\n"
        '    with open("reports/latest.txt", "w") as out:\n'
        "        out.write(report)\n"
        "\n"
        "\n"
        "def _save_scratch(report):\n"
        '    with open("/tmp/latest.txt", "w") as out:\n'
        "        out.write(report)\n"
        "\n"
        "\n"
        "def _load_report():\n"
        '    with open("reports/seed.txt") as seed:\n'
        "        return seed.read()\n",
    )

    call = canyonos(recorder, ["validate", "--json"], cwd=portfolio, check=False)
    assert call.code != 2, call.output
    body = call.json()
    warned = _entries_at(body, AGENT_FILE, relative_write)
    assert warned, (
        f"no warning at {AGENT_FILE}:{relative_write} for a relative write: {body}"
    )

    assert not _entries_at(body, AGENT_FILE, tmp_write), body
    assert not _entries_at(body, AGENT_FILE, relative_read), body

    text = canyonos(recorder, ["validate"], cwd=portfolio, check=False)
    assert f"{AGENT_FILE}:{relative_write}" in text.output, text.output
