# Retrieve agent

Select the KB docs this run needs. Everything you need is in this message: use no tools.

The task:

{task}

The KB index, one doc per line: `path :: phases :: description`. `[PATH-HIT]` marks a doc owning a
file the spec names.

{index}

- `[PATH-HIT]` docs: select them unless clearly irrelevant, and name each one you reject.
- Relevance means the description matches the work, not its vocabulary: a doc about dashboards is
  not relevant to a stock task because both say "criteria".
- When trimming, failure modes outrank conventions and conventions outrank decisions.
- Unsure means keep: a kept doc costs one line in the brief, and its body is read only on demand.
  A run typically lands at 8 to 15 docs.

Return nothing but this:

```
Coverage: matched or none
Docs:
<selected path, alone on its line>
Reasons:
<selected path>: <one clause>
Rejected:
<rejected PATH-HIT path>: <one clause>
```
