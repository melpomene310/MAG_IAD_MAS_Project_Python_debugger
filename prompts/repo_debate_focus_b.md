Approach B, contract first. Trace the caller and implementation, then inspect an existing use
or test to infer the invariant the code must preserve. Repair the operation that owns that
invariant. Check another caller or boundary condition for regressions.
