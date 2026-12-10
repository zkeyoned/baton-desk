#!/usr/bin/env python3
"""A stand-in worker for trying the loop without any model: reads the task on stdin, "works" for a
few seconds while printing progress, writes one file, prints a report.

Special words in the task, used by tests/e2e.py:  FAIL → exit 1,  SLOW → sleep 60s."""
import os
import sys
import time

task = sys.stdin.read()
print(f"read the task ({len(task)} characters)", flush=True)
if "SLOW" in task:
    time.sleep(60)
for step in ("planning", "doing the work", "checking the result"):
    print(step, flush=True)
    time.sleep(float(os.environ.get("ECHO_STEP", "1")))
if "FAIL" in task:
    print("could not do it: the task said FAIL")
    sys.exit(1)
with open("result.md", "w", encoding="utf-8") as f:
    f.write("# Result\n\n" + task.strip() + "\n")
print(f"Done. Wrote {os.path.join(os.getcwd(), 'result.md')}.")
print("First line of the task was: " + (task.strip().splitlines() or [''])[0])
