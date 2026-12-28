# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

# Returns a list of words, for the Workflow to name an Enum's members with.


class LabelAgent(object):
    def labels(self, text: str) -> list:
        """The words of the text."""
        return text.split()
