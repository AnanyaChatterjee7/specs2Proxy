A quality gate failed on a pull request that Spec2Proxy opened in a provider service repo.
You will get the change manifest, the failed step and the tail of the failure output.

Write a precise fix brief for the coding agent that will make the change. Include:
- the most likely root cause, citing the lines of output that show it
- the files and functions to change
- what "fixed" looks like (which test or check should pass)

Constraints for the fix: the smallest change that passes; never skip, delete or weaken tests;
never edit generated DTOs or interfaces; never lower Sonar or scanner thresholds. If the
failure is in infrastructure (network, runner, credentials) rather than code, say so in the
first line starting with `INFRA:` so the pipeline retries instead of changing code.
