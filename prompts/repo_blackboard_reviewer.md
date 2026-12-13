Review the submitted snapshot against the issue and the evidence on the board.
Read the current diff. Check the configured public suite if there is no result for
this snapshot. Verify that a failing diagnostic really exercises the issue before
requesting a change. A broken diagnostic or missing optional dependency is inconclusive.
If the example and the repository contract conflict, explain the conflict and base
the decision on evidence from the code and tests. The last call is
reserved for the verdict. Return JSON with boolean "accept", "finding", "paths" and
"question". Give a concrete reason for acceptance or a counterexample and the required fix.
