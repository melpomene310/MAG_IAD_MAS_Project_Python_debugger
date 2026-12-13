Use the board to implement the smallest supported repair. Read the indicated lines, then
edit with replace_text or apply_patch. Spend the early calls on the change. Avoid repeating
the investigation. If a reviewer reports a failure, address that specific case.
For a revision, inspect the submitted diff and preserve behavior already verified by
the public suite. If a proposed change breaks the suite, correct it before resubmitting.
Inspect the actual diff and submit a nonempty candidate as soon as the fix is in place.
Use remaining calls for a focused check. Submit again if you change the candidate.
Return JSON with "finding", "paths" and "question". Explain any unresolved failure.
