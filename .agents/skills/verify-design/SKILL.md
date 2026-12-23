---
name: verify-design
description: "Check a change's design before and after coding: name its owner and what it reuses, then have a fresh reader look for duplicates and decisions made in several places. Use for any change to behavior under packages/; not for docs, tests, renames, version bumps or a fix inside one function."
---

# Verify Design

Tests pass on a second queue, a repeated decision and dead code, so they can't catch
them. This check does: a short note before coding, and a reader who never saw the note
after it.

Run it for any change to behavior under `packages/`. Skip it for docs, tests, renames,
version bumps, and a fix inside one function that adds nothing new.

## 1. Before coding: write the note

Find the feature in [the feature map](references/feature-map.md), read its owner's code,
then show the user this note:

```text
Behavior: a workflow run shows up as a future
Owner:    LocalController (controller/local_controller.py)
Reuses:   request_queue, Future
Deletes:  the separate dispatch in deploy.py
Adds:     nothing
```

- **Owner** is one module. If two seem to own the behavior, say so and settle it first.
- **Adds** lists every new function, Redis key, setting, process and file, each with the
  closest thing the repo has and why it doesn't fit.
- If **Adds** has a new Redis key, setting, process or module, wait for the user's OK.
  Otherwise go on.
- If the design changes while coding, change the note and show it again.

## 2. After coding: send a fresh reader

Run `bun run check` first. Then start a new subagent with only the prompt below. Don't
give it the note, the conversation or your reasons: whatever it can't work out from the
code, the next person can't either. With no subagents, use a new session.

```text
Read the diff <base>...<head> in <repo>, and .agents/skills/verify-design/references/feature-map.md. You have not been told why the change was made. Change nothing. Answer with file:line for every claim:
1. In five sentences or fewer: what does this change do, and which module owns it?
2. For each function, Redis key, setting, process or file it adds: what is the closest thing the repo already has, and could the change have used it?
3. Which decisions does it add or change that the repo also makes somewhere else, so that changing one place alone would break something? For each, give both places, what would break, and whether this diff added the second place or it was already there.
4. What code can never run, or could be deleted?
5. Does it add a method that does nothing for a step only one implementation needs?
Say "none" where there is nothing. Leave out style, naming, tests and docs.
```

For work that isn't committed, write "the uncommitted changes, new files included" in
place of the range.

## 3. Decide

Open each `file:line` the reader gives and drop any claim the code doesn't support. The
change fails if any of these is left:

- The reader names another owner than the note, or can't explain the change.
- Something added repeats something the repo has and the change could have used.
- It makes a decision again that it could have asked the owner for, or changes one copy of a
  decision and leaves another wrong.
- The diff adds something the note doesn't list.
- It adds a method that does nothing, for a step only one implementation needs.

A repeat that was there before doesn't fail the change. Put it in the report.

Fix the design: delete the repeat and any code that can never run, or move the decision to
its owner. A comment that explains the problem doesn't fix it. Then run a new reader. After
two failed rounds, stop and show the user what is left.

If the change moved an owner, update its entry in the feature map in the same diff.

## 4. Propose a check

When a script could have caught what the reader found, show the user the rule in one
sentence, what breaks it today, and the output of a rough script. Add the check only after
their OK, in the script under `scripts/` that already covers the closest rule.

## Report

End with the note, the reader's explanation, what was fixed, and which E2E suite covers
the change and whether it ran.
