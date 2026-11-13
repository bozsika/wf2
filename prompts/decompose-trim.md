The {subtasks} subtask specs you wrote total {sub_kb} KB against an epic spec of {epic_kb} KB. On
top of its own slice of the epic, an average subtask spec carries {share}% of it again; this
project allows {max_share}%. A subtask carries its spec through every call of its build, so these
copies cost more than anything else you decided.

These epic sections sit nearly whole in more than half of the subtask specs:

{shared}

Write the subtask specs again from narrower extracts. In each spec, cut every section named above
to the items that subtask's criteria depend on: run your extraction again with narrower line
ranges, do not retype the text. Keep every success criterion where it is, word for word. A subtask
is told where the epic spec is and may open a section its own spec refers to and does not carry,
so a cut costs it one read, never the fact.

{notes}Leave `{run_dir}/graph.json` as it is. Do not edit product code, do not commit. If you are told
to wrap up, return what you have.

Return `DECOMPOSED` then one line per subtask (n, spec size in KB), or `BLOCKED: <question>` on
the first line.
