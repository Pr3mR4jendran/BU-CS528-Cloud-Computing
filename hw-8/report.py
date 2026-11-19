"""Build the HW-8 submission PDF from a completed failover run."""

import argparse
from html import escape
import json
from math import ceil
from pathlib import Path
from urllib.parse import urlsplit

from failover import aligned, good, instant
from infrastructure import ROOT

try:
    from reportlab.graphics.shapes import Circle, Drawing, Line, String
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import PageBreak, Paragraph, Preformatted, SimpleDocTemplate, Spacer, Table, TableStyle
except ImportError as error:
    raise SystemExit("PDF generation requires ReportLab. Install it with py -3 -m pip install reportlab.") from error

REPORT_TITLE = "CS528 Homework 8"
INK = colors.HexColor("#14283C")
MUTED = colors.HexColor("#455C70")
BLUE = colors.HexColor("#245EAA")
TEAL = colors.HexColor("#007A74")
RED = colors.HexColor("#B43731")
RULE = colors.HexColor("#D4DEE8")
PALE = colors.HexColor("#EEF4F8")
STYLES = {
    "label": ParagraphStyle("label", fontName="Helvetica-Bold", fontSize=9, leading=12,
                            textColor=BLUE, spaceAfter=7),
    "title": ParagraphStyle("title", fontName="Helvetica-Bold", fontSize=29, leading=33,
                            textColor=INK, spaceAfter=6),
    "heading": ParagraphStyle("heading", fontName="Helvetica-Bold", fontSize=13, leading=16,
                              textColor=INK, spaceBefore=12, spaceAfter=6, keepWithNext=True),
    "body": ParagraphStyle("body", fontName="Helvetica", fontSize=10, leading=14.2,
                           textColor=INK, spaceAfter=7),
    "small": ParagraphStyle("small", fontName="Helvetica", fontSize=8.5, leading=11.5,
                            textColor=MUTED, spaceAfter=6),
    "cell": ParagraphStyle("cell", fontName="Helvetica", fontSize=9, leading=12, textColor=INK),
    "th": ParagraphStyle("th", fontName="Helvetica-Bold", fontSize=8.6, leading=11, textColor=colors.white),
    "numeric": ParagraphStyle("numeric", fontName="Helvetica", fontSize=9, leading=12,
                              textColor=INK, alignment=TA_RIGHT),
    "code": ParagraphStyle("code", fontName="Courier", fontSize=8.6, leading=12, textColor=INK),
}


def para(text, style="body"):
    return Paragraph(text, STYLES[style])


def table(headers, rows, widths, numeric=(), padding=5):
    data = [[para(escape(header), "th") for header in headers]]
    data += [[para(escape(str(value)), "numeric" if index in numeric else "cell")
              for index, value in enumerate(row)] for row in rows]
    result = Table(data, colWidths=widths, hAlign="LEFT", repeatRows=1)
    result.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), INK),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [PALE, colors.white]),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), padding),
        ("BOTTOMPADDING", (0, 0), (-1, -1), padding),
        ("LEFTPADDING", (0, 0), (-1, -1), 9),
        ("RIGHTPADDING", (0, 0), (-1, -1), 9),
        ("LINEBELOW", (0, -1), (-1, -1), 0.5, RULE),
    ]))
    return result


def code(lines):
    return Table([[Preformatted("\n".join(lines), STYLES["code"])]], colWidths=[500], hAlign="LEFT",
                 style=[("BACKGROUND", (0, 0), (0, 0), PALE),
                        ("LEFTPADDING", (0, 0), (0, 0), 10),
                        ("TOPPADDING", (0, 0), (0, 0), 7),
                        ("BOTTOMPADDING", (0, 0), (0, 0), 7)])


def seconds(value):
    return "Unavailable" if value is None else f"{value:.1f} s"


def show_utc(value):
    return instant(value).strftime("%H:%M:%S.%f")[:-3] + " UTC"


def ratio_cell(count, total):
    return f"{count} ({100 * count / total:.1f}%)" if total else str(count)


def timeline(rows, run):
    drawing = Drawing(500, 118)
    zones = run["zones"]
    zone_y = {zones[0]: 75, zones[1]: 55}
    palette = {zones[0]: BLUE, zones[1]: TEAL}
    offset = run["clockAlignment"]["offsetSec"]
    metrics = run["metrics"]
    for x0, edge, title, latest in (
        (49, run["stop"]["afterAtUtc"], "Service stopped",
         max(metrics["stopToObservedUnhealthySec"], metrics["stopToSurvivorRunSec"],
             metrics["stopToLastOutageErrorSec"] or 0)),
        (296, run["start"]["beforeAtUtc"], "Service started",
         max(metrics["startToObservedHealthySec"], metrics["startToRecoveredResponseSec"])),
    ):
        left, right = -5, max(20, 5 * ceil((latest + 3) / 5))
        width = 187

        def x(seconds_from_edge):
            return x0 + (seconds_from_edge - left) * width / (right - left)

        drawing.add(String(x0, 101, title, fontName="Helvetica-Bold", fontSize=9.2, fillColor=INK))
        for y in (75, 55, 35):
            drawing.add(Line(x0, y, x0 + width, y, strokeColor=RULE, strokeWidth=0.7))
        drawing.add(Line(x(0), 26, x(0), 91, strokeColor=MUTED, strokeWidth=0.7, strokeDashArray=[2, 2]))
        ticks = [left, *range(0, right + 1, 10 if right > 30 else 5)]
        if ticks[-1] != right:
            ticks.append(right)
        for tick in ticks:
            drawing.add(String(x(tick), 13, str(tick), textAnchor="middle", fontName="Helvetica",
                               fontSize=7.5, fillColor=MUTED))
        for row in rows:
            delay = (aligned(row["completedAtUtc"], offset) - instant(edge)).total_seconds()
            if left <= delay <= right:
                success = good(row, run["sampleSize"])
                y = zone_y[row["zone"]] if success else 35
                color = palette[row["zone"]] if success else RED
                drawing.add(Circle(x(delay), y, 2.5, fillColor=color, strokeColor=None))
    for text, y, color in (("Zone A", 75, BLUE), ("Zone B", 55, TEAL), ("Failed", 35, RED)):
        drawing.add(String(0, y - 2.5, text, fontName="Helvetica", fontSize=8, fillColor=color))
    drawing.add(String(250, 0, "Seconds from the corresponding service event", textAnchor="middle",
                       fontName="Helvetica", fontSize=8, fillColor=MUTED))
    return drawing


def setup_page(run, url, author, bu_id=None):
    health = run["healthCheck"]
    a, b = run["zones"]
    path = health["httpHealthCheck"]["requestPath"]
    port = health["httpHealthCheck"]["port"]
    day = instant(run["stop"]["afterAtUtc"]).strftime("%B %d, %Y")
    source = escape(url, quote=True)
    attribution = [author]
    if bu_id:
        attribution.append(f"BU ID: {bu_id}")
    attribution.append(day)
    return [
        para(REPORT_TITLE, "title"),
        para(" &nbsp; | &nbsp; ".join(escape(item) for item in attribution), "small"),
        para(f"Two copies of the HW-4 Python web server serve the same Cloud Storage dataset in "
             f"<b>{escape(run['region'])}</b>. Each response carries <b>X-Backend-Zone</b> "
             "from the serving VM's Compute Engine metadata. The client records which backend "
             "answered each request."),
        para(f'<link href="{source}" color="#245EAA"><b>GitHub source, configuration, and deployment scripts</b></link>'),
        para(f'<link href="{source}" color="#245EAA">{source}</link>', "small"),
        para("Deployment configuration", "heading"),
        table(("Component", "Configuration"), (
            ("Web backends", f"One Debian 12 web VM in each of {a} and {b}. Each belongs to a zonal unmanaged instance group."),
            ("Load balancer", f"Regional external passthrough Network Load Balancer with one static IPv4 address. TCP port {run['port']} forwards to both groups."),
            ("Health check", f"HTTP {path} on port {port}. Interval {health['checkIntervalSec']} s, timeout {health['timeoutSec']} s, {health['unhealthyThreshold']} consecutive failures, {health['healthyThreshold']} successes. Transition logging enabled."),
            ("Reporter", "Both servers publish denied requests to the same Pub/Sub topic. The subscriber VM writes run-specific audit records to Cloud Storage."),
            ("Networking and identity", "Private VM interfaces use Cloud NAT. Firewalls allow the participant's public IPv4 address, health probes, and IAP SSH. VM service accounts use scoped Storage and Pub/Sub grants."),
        ), [116, 384]),
        para("Reproduce the deployment and experiment", "heading"),
        para("Install Python 3.10 or newer and the Google Cloud CLI. Authenticate with "
             "<b>gcloud auth login</b> and open the <b>hw-8</b> source folder. Copy <b>config.example.json</b> "
             "to <b>config.json</b> and fill in the project, account, existing dataset bucket, and "
             "the workstation's public IPv4 address. The dataset bucket uses uniform bucket-level "
             "access. Use an account with project provisioning and IAP SSH permissions."),
        code([r"py -3 .\deploy.py plan", r"py -3 .\deploy.py up", r"py -3 .\deploy.py verify",
              r"$hw8 = Get-Content .\state.json -Raw | ConvertFrom-Json",
              r"py -3 .\client.py $hw8.loadBalancerUrl --prefix $hw8.config.objectPrefix --count 20",
              rf"py -3 .\failover.py --zone {run['targetZone']}"]),
        Spacer(1, 7),
        para("Wait for READY before verification. The verify command checks file downloads from both "
             "zones and matches a simulated denial against the reporter audit. The experiment records "
             "request samples, health observations, and service events under <b>evidence</b>. Run "
             "<b>py -3 .\\deploy.py down</b> after collecting the results to remove the experiment resources.", "small"),
    ]


def results_page(run, rows):
    metrics = run["metrics"]
    a, b = run["zones"]
    failures = run["phases"]["outage"]["failed"]
    clock = run["clockAlignment"]
    transitions = [
        ("Stop to first response in the sustained survivor run", seconds(metrics["stopToSurvivorRunSec"])),
        ("Stop to first polled UNHEALTHY state", seconds(metrics["stopToObservedUnhealthySec"])),
        ("Stop to logged UNHEALTHY probe transition", seconds(metrics["stopToLoggedUnhealthySec"])),
        ("Stop to last completed failed request", seconds(metrics["stopToLastOutageErrorSec"]) if failures else "0 failed attempts"),
        ("Start to first successful response from the recovered zone", seconds(metrics["startToRecoveredResponseSec"])),
        ("Start to first polled HEALTHY state", seconds(metrics["startToObservedHealthySec"])),
        ("Start to logged HEALTHY probe transition", seconds(metrics["startToLoggedHealthySec"])),
    ]
    distribution = []
    for key, label in (("baseline", "Before service stop"), ("outage", "Service stopped"),
                       ("recovery", "After start command"), ("total", "Entire trial")):
        phase = run["phases"][key]
        distribution.append((label, phase["attempts"], ratio_cell(phase["byZone"][a], phase["successful"]),
                             ratio_cell(phase["byZone"][b], phase["successful"]), phase["failed"]))
    error_types = ", ".join(f"{name} ({count})" for name, count in metrics["outageErrorTypes"].items())
    failure_line = f"Stopped-service errors by type were {error_types}." if failures else (
        "Every request started during the outage received a valid response. At one request per second, "
        "the client can miss a short interruption.")
    return [
        para("MEASUREMENTS", "label"),
        para("Failover and recovery", "title"),
        para(f"The client requested <b>{escape(run['samplePath'])}</b> once per second over fresh TCP "
             f"connections. After {run['baselineSamples']} baseline requests, I stopped the Python service "
             f"in <b>{escape(run['targetZone'])}</b> at <b>{show_utc(run['stop']['afterAtUtc'])}</b>. "
             f"I issued the start command at <b>{show_utc(run['start']['beforeAtUtc'])}</b> "
             f"after confirming at least {run['requiredSurvivorStreak']} consecutive valid responses "
             f"from {escape(run['survivorZone'])}. The client ran across both transitions."),
        para("Transition timings", "heading"),
        table(("Measured interval", "Elapsed"), transitions, [372, 128], numeric=(1,), padding=4),
        Spacer(1, 6),
        para(f"{escape(failure_line)} Guest timestamps bracket the service commands. I aligned workstation "
             f"timestamps using HTTP Date headers from the stopped VM before shutdown "
             f"(estimated adjustment {clock['offsetSec']:+.2f} s, uncertainty +/-{clock['uncertaintySec']:.2f} s). "
             "Health polls record when the control plane reported each state. The logged times come "
             "from individual probe transitions. One-second client samples overlap during timeouts, "
             "so an earlier request can finish after a later one.", "small"),
        para("Requests served by each backend", "heading"),
        table(("Phase by request start", "Attempts", f"A {a}", f"B {b}", "Failed"),
              distribution, [142, 66, 115, 115, 62], numeric=(1, 2, 3, 4), padding=4),
        Spacer(1, 6),
        para("Shares use successful full-file HTTP 200 responses as the denominator. The load balancer "
             "hashes each TCP connection, including its source port, so the measured shares can vary. "
             '<link href="https://docs.cloud.google.com/load-balancing/docs/network/ext-netlb-traffic-distribution" '
             'color="#245EAA">Google Cloud traffic distribution</link>', "small"),
        para("Client results near the service events", "heading"),
        timeline(rows, run),
    ]


def page_footer(canvas, document):
    canvas.setStrokeColor(RULE)
    canvas.line(50, 39, 562, 39)
    canvas.setFillColor(MUTED)
    canvas.setFont("Helvetica", 8)
    canvas.drawString(50, 26, REPORT_TITLE)
    canvas.drawRightString(562, 26, f"{document.page}")


def build(evidence, output, url, author, bu_id=None):
    run = json.loads((evidence / "summary.json").read_text(encoding="utf-8"))
    if run["status"] != "completed":
        raise ValueError("Choose evidence from a completed failover run.")
    rows = [json.loads(line) for line in (evidence / "requests.jsonl").read_text(encoding="utf-8").splitlines()]
    if len(rows) != run["phases"]["total"]["attempts"]:
        raise ValueError("The summary and request log have different attempt counts.")
    output.parent.mkdir(parents=True, exist_ok=True)
    document = SimpleDocTemplate(str(output), pagesize=letter, title=REPORT_TITLE,
                                 author=author, leftMargin=50, rightMargin=50, topMargin=44, bottomMargin=51)
    document.build(setup_page(run, url, author, bu_id) + [PageBreak()] + results_page(run, rows),
                   onFirstPage=page_footer, onLaterPages=page_footer)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, help="failover evidence directory (default: latest completed run)")
    parser.add_argument("--source-url", required=True, help="GitHub URL for the hw-8 source folder")
    parser.add_argument("--author", required=True)
    parser.add_argument("--bu-id", help="BU ID to print under the report title")
    parser.add_argument("--output", type=Path, default=ROOT / "output" / "pdf" / "CS528-HW8-Report.pdf")
    args = parser.parse_args()
    url = urlsplit(args.source_url)
    if url.scheme != "https" or url.hostname != "github.com" or not url.path.strip("/"):
        parser.error("Use an HTTPS URL for the source folder on GitHub.")
    evidence = args.evidence or next((path for path in sorted((ROOT / "evidence").glob("failover-*"), reverse=True)
                                      if (path / "summary.json").is_file()), None)
    if evidence is None:
        parser.error("Run failover.py to collect the measured results first.")
    build(evidence, args.output, args.source_url, args.author, args.bu_id)
    print(args.output.resolve())


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit(str(error)) from error
