#!/usr/bin/env python3
"""A stand-in worker that makes real files, for demo_report.py: no model, just enough behaviour to show
work passing between workers. It reads the task on stdin and, depending on what the task asks for, writes

  counts.csv   hourly 429 counts (made-up but fixed numbers)
  chart.png    a bar chart of them — with a cropped y-axis unless the brief says to start it at 0
  report.pdf   a one-page report that puts the numbers and the chart together

The chart is the point: the first attempt gets it wrong, and the next attempt only gets it right because
the reason for the rejection is in its brief. Needs Pillow (pip install pillow)."""
import csv
import os
import re
import sys
import time

from PIL import Image, ImageDraw, ImageFont

task = sys.stdin.read()
low = task.lower()
STEP = float(os.environ.get("ECHO_STEP", "1"))
COUNTS = [38, 41, 35, 30, 28, 33, 40, 52, 61, 58, 49, 47, 55, 60, 418, 512, 467, 301, 122, 70, 54, 48, 44, 40]


def say(s):
    print(s, flush=True)
    time.sleep(STEP)


def font(size, bold=False):
    for path, idx in (("/System/Library/Fonts/Helvetica.ttc", 1 if bold else 0), ("/usr/share/fonts/truetype/dejavu/DejaVuSans%s.ttf" % ("-Bold" if bold else ""), 0)):
        try:
            return ImageFont.truetype(path, size, index=idx)
        except OSError:
            pass
    return ImageFont.load_default(size)


def inputs(name):
    for p in re.findall(r"(/\S+?/" + re.escape(name) + r")", task):
        if os.path.isfile(p):
            return p
    return ""


def read_counts():
    p = inputs("counts.csv")
    if not p:
        return COUNTS
    with open(p, newline="") as f:
        return [int(r["errors_429"]) for r in csv.DictReader(f)]


def chart(path, counts, honest):
    W, H, L, R, T, B = 1400, 760, 110, 50, 90, 90
    im = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(im)
    lo, hi = (0, 550) if honest else (300, 550)
    d.text((L, 26), "429 responses per hour · payments provider", font=font(34, True), fill="#111827")
    for v in range(lo, hi + 1, 50 if honest else 25):
        y = H - B - (v - lo) / (hi - lo) * (H - T - B)
        d.line((L, y, W - R, y), fill="#E5E7EB", width=1)
        d.text((L - 14, y), str(v), font=font(22), fill="#6B7280", anchor="rm")
    bw = (W - L - R) / len(counts)
    for i, c in enumerate(counts):
        y = H - B - max(0, c - lo) / (hi - lo) * (H - T - B)
        d.rectangle((L + i * bw + 6, y, L + (i + 1) * bw - 6, H - B), fill="#EF4444" if c > 100 else "#3B82F6")
        if i % 2 == 0:
            d.text((L + (i + .5) * bw, H - B + 12), f"{i:02d}", font=font(20), fill="#6B7280", anchor="ma")
    d.line((L, H - B, W - R, H - B), fill="#111827", width=2)
    if honest:
        x = L + 14 * bw
        for y in range(T, H - B, 16):
            d.line((x, y, x, y + 8), fill="#111827", width=2)
        d.text((x - 10, T + 4), "14:00 deploy", font=font(22, True), fill="#111827", anchor="ra")
    d.text((W - R, H - 34), "hour of day (UTC)", font=font(20), fill="#6B7280", anchor="rm")
    im.save(path)


def report(path, counts, chart_path):
    W, H = 1240, 1754
    im = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(im)
    peak = max(range(len(counts)), key=lambda i: counts[i])
    base = sorted(counts)[len(counts) // 2]
    d.rectangle((0, 0, W, 16), fill="#EF4444")
    d.text((90, 90), "Incident report", font=font(30), fill="#6B7280")
    d.text((90, 136), "The 429 storm on payments", font=font(64, True), fill="#111827")
    y = 260
    for line in (f"Peak: {counts[peak]} rejected calls in the hour from {peak:02d}:00, about {counts[peak] // max(base, 1)}x the usual {base}.",
                 f"Total for the day: {sum(counts):,} responses with status 429.",
                 "It began with the 14:00 deploy, which removed the back-off from the retry loop.",
                 "Fix shipped: honour Retry-After, add jitter. Back to normal by 19:00."):
        d.ellipse((96, y + 14, 108, y + 26), fill="#EF4444")
        d.text((128, y), line, font=font(29), fill="#1F2937")
        y += 58
    if chart_path:
        c = Image.open(chart_path).convert("RGB")
        w = W - 180
        c = c.resize((w, int(c.height * w / c.width)))
        im.paste(c, (90, y + 40))
        d.rectangle((90, y + 40, 90 + w, y + 40 + c.height), outline="#D1D5DB", width=2)
        y += 40 + c.height
    d.text((90, y + 40), "Chart checked in review: the y-axis starts at 0 and the deploy is marked.", font=font(24), fill="#6B7280")
    d.text((90, H - 110), "Put together on Baton Desk: numbers by Ada, chart by Cy, report by Ben. Stand-in workers, fixed data.", font=font(22), fill="#9CA3AF")
    im.save(path, "PDF", resolution=150.0)


print(f"read the task ({len(task)} characters)", flush=True)
brief = task.split("---")[0].lower()
if "report.pdf" in brief:
    say("reading the numbers and the chart")
    counts, cp = read_counts(), inputs("chart.png")
    say("laying out one page")
    report("report.pdf", counts, cp)
    say("checking the page")
    print("Done. Wrote report.pdf: one page, the numbers plus the chart" + ("." if cp else " (no chart was given)."))
elif "chart.png" in brief:
    honest = bool(re.search(r"(start|begin)[^.\n]{0,40}\b(at|from) 0\b|y-axis[^.\n]{0,30}\b0\b", low))
    say("reading counts.csv")
    counts = read_counts()
    say("drawing the bars")
    chart("chart.png", counts, honest)
    say("checking the picture")
    print("Done. Wrote chart.png. " + ("Y-axis from 0, the 14:00 deploy is marked." if honest else "Cropped the y-axis to 300-550 so the spike fills the frame."))
else:
    say("scanning logs/payments.log")
    say("counting status 429 per hour")
    with open("counts.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["hour", "errors_429"])
        w.writerows((f"{i:02d}:00", c) for i, c in enumerate(COUNTS))
    say("checking the totals")
    print(f"Done. Wrote counts.csv: 24 rows, {sum(COUNTS)} in total, peak {max(COUNTS)} at 15:00.")
