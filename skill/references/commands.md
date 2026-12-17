# roadmap-coach command contract

Always pass `--json`. Exit codes: 0 ok, 1 refusal with a reason (`{"error": ..., "code": 1}`
on stdout), 2 vault problem, 3 internal. Item ids are `"<note>::<item text prefix>"`; the
note part may be a basename (`Error Handling`) or a relative path; the prefix must be unique.

## Read

| Command | Returns |
| --- | --- |
| `status --json` | `goals[]` with `roadmaps[]` (percent, `here` chain, `pointer`), `next[]` (item details), `due[]`, `rollup_suggestions[]`, `status_suggestions[]`, `streak`, `last_active`, `warnings[]` |
| `tree [--focus NOTE] [--depth N] [--due] --json` | nested nodes: `id, kind, name, label, note, scope, total, ticked, answered, percent, due, here, next_here, children` |
| `tree --focus NOTE` (no json) | the drawing to show the user: lineage + subtree, bars, `◀ here`, `●` next, `✓`, `↻` |
| `next [--in NOTE] [--count N] --json` | array; each has `pick {id, roadmap, scope, node, reason}` plus the item detail fields below |
| `item ID --json` | `id, note, title, status, scope, chain[], text, raw, state (empty\|answered\|ticked), answer, links[{target, why, resolved}], item_links[], siblings[{text, state, skipped}], next_note, skipped, touched, review, history[], stored_checkpoints` |
| `due --json` | `[{id, node, note, text, review{interval_days, due, passes, misses, consecutive_misses}, has_checkpoint}]` |
| `find WORD...` | items whose text contains every word |
| `here [--set NOTE]` | the per-roadmap pointer `next` starts from |
| `doctor --json` | counts, parse warnings, orphaned sidecar history, git guard state |
| `commit-line` | `gcm "feat(ml): learn Цикл for; review 2"` built from today's history |

## Sidecar only (no note changes)

| Command | Effect |
| --- | --- |
| `skip --item ID [--undo]` | `next` passes over the item until nothing else is left |
| `touch --item ID` | explain mode: the topic came up outside the loop |
| `here --set NOTE` | pointer for the note's roadmap |
| `checkpoint frame --item ID [--spec FILE] [--review]` | spec from the file or stdin; `--review` reuses a stored checkpoint instead |
| `checkpoint assess --token T --selected a[,b]` | grades; records history; with `--review` frames also updates the schedule |
| `review done --item ID --outcome pass\|miss` | a review answered in prose |

Checkpoint spec (JSON):

```json
{
  "prompt": "What does the ? operator call to convert the error type?",
  "choices": [
    {"key": "from", "text": "From::from on the error"},
    {"key": "into-ok", "text": "Into::into on the Ok value"},
    {"key": "display", "text": "Display::fmt, then re-wrap"}
  ],
  "expected": ["from"],
  "rationale": "? desugars to a match that returns Err(From::from(e))."
}
```

`frame` returns `{token, prompt, choices[{key, text}], escape_key, multi, review,
expires_in_minutes}`. Display keys are fresh letters; the escape choice is always last.
Tokens expire after 30 minutes. `assess` returns `{item, outcome, rationale, expected,
selected, review, review_state}`.

## Writes to notes (always `--dry-run` first, then ask, then real)

| Command | Effect |
| --- | --- |
| `answer --item ID --text-file F [--tick] [--replace]` | writes the `>` block under the item; `--tick` ticks in the same write; `--replace` needed for a non-empty existing answer |
| `tick --item ID` | refuses without an answer (roll-up boxes exempt) |
| `untick --item ID` | clears the review schedule |
| `status set --note NOTE todo\|in-progress\|solid` | one frontmatter line |
| `append --note NOTE --text-file F [--section H]` | adds lines at the end of a level-2 section (created if missing) or of the file |
| `create --path REL --text-file F` | a new note; refuses to overwrite |
| `progress-note` | regenerates `Roadmap Progress.md` in the vault root |

Each write prints `{"applied": true|false, "dry_run": ..., "summary": ..., "diff": ...}`.
Writes refuse when the note is not tracked by git; `create` and a first `progress-note` are
exempt (nothing to protect yet). `--text-file -` reads stdin.

After a successful `tick` or `answer --tick` the binary records history, starts the review
schedule (1 → 3 → 7 → 14 → 30 days), moves the pointer to that note, and counts the day
toward the streak. A day counts with one tick or one review (pass or miss) in any roadmap.
