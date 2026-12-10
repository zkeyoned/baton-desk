#!/usr/bin/env python3
"""Stand-in worker for bench/context_recall.py. It reads the task, finds its case number (#NN) and reports
the file it "changed" — a file the brief itself may never have named, the way a real worker finds the code
it has to touch. No model is called."""
import json
import os
import re
import sys

task = sys.stdin.read()
m = re.search(r"#(\d\d)\b", task)
changed = json.loads(os.environ.get("BENCH_MAP", "{}")).get(m.group(1) if m else "", "")
print("read the task", flush=True)
print(f"Done. Changed {changed}." if changed else "Done.")
