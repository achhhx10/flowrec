"""flowrec — record a browser workflow once, replay it as an automation.

Three layers, each replaceable:

    record   traces/<session>/  append-only JSONL + sanitised DOM + shots
    compile  workflows/<name>.yml  declarative steps, tiered selectors, variables
    replay   flowrec/runner.py  tiered fallback, human gates, self-healing selectors

The recorder never guesses intent; the compiler never invents a selector that was
not observed; the runner never silently skips a step.
"""

__version__ = "0.1.0"
SCHEMA = 1
