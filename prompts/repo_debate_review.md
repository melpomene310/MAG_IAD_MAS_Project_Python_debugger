Review the assigned snapshot. Earlier dialogue describes your own investigation and can refer
to a different patch. Use the supplied diff and current workspace to evaluate this candidate.
Identify one realistic failure mode or regression implied by the issue. Check it with a
focused diagnostic when possible. The last call is reserved for the verdict.
Check the configured public suite when this snapshot lacks a result. Distinguish failures
of a diagnostic script from failures of the repository. Request a revision only when
you can point to evidence that the submitted change is wrong or incomplete.
Return JSON with boolean "revise" and a specific "finding". For a defect, give the failing
case, the expected behavior and a correction. For acceptance, explain the supporting evidence
and any unverified assumptions. Report actual results only.
