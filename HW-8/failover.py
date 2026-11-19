"""Measure one HW-8 service outage and recovery through the live load balancer."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import os
import re
import shutil
import subprocess
from threading import Event, Lock
import time

from client import DEFAULT_COUNTRY, parse_target, run_samples, utc_now
from deploy import Gcloud, backend_health, deployment_lock, read_state, save_json
from infrastructure import ROOT, Topology, WEB_UNIT

BASELINE_SAMPLES = 120
SURVIVOR_STREAK = 15
RECOVERY_SAMPLES = 60
PHASE_LIMIT = 60
REQUEST_TIMEOUT = 2
GUEST_DATE = "date -u --iso-8601=ns"


class PhaseTimeout(RuntimeError):
    pass


def instant(value):
    value = value.replace(",", ".").replace("Z", "+00:00")
    value = re.sub(r"\.(\d+)", lambda match: "." + match[1][:6].ljust(6, "0"), value, count=1)
    return datetime.fromisoformat(value)


def elapsed(later, earlier):
    return (instant(later) - instant(earlier)).total_seconds()


def aligned(value, offset):
    return instant(value) + timedelta(seconds=offset)


def align_clock(rows, zone):
    # HTTP Date gives the VM's clock truncated to a whole second. It was
    # generated between the workstation's request start and completion.
    bounds = []
    for row in rows:
        if row["zone"] != zone or not row["responseDate"]:
            continue
        vm_floor = parsedate_to_datetime(row["responseDate"])
        lower = (vm_floor - instant(row["completedAtUtc"])).total_seconds()
        upper = (vm_floor - instant(row["startedAtUtc"])).total_seconds() + 1
        bounds.append((lower - 0.002, upper + 0.002))
    if not bounds:
        raise RuntimeError("The target VM provided no HTTP Date timestamps for clock alignment.")
    lower = max(pair[0] for pair in bounds)
    upper = min(pair[1] for pair in bounds)
    if lower > upper:
        raise RuntimeError("The clock offset changed during the baseline. Repeat after the workstation clock settles.")
    return dict(offsetSec=(lower + upper) / 2, uncertaintySec=(upper - lower) / 2, samples=len(bounds))


def good(row, sample_size):
    return row["status"] == 200 and row["error"] is None and row["bytesReceived"] == sample_size


def survivor_run(rows, zone, sample_size):
    """Return the final consecutive run of valid responses from the survivor."""
    run = []
    for row in rows:
        if not good(row, sample_size) or row["zone"] != zone:
            run.clear()
            continue
        if run and row["sequence"] != run[-1]["sequence"] + 1:
            run.clear()
        run.append(row)
    return run


def phase_counts(rows, zones, sample_size):
    accepted = Counter(row["zone"] for row in rows if good(row, sample_size))
    successful = sum(accepted.values())
    return {
        "attempts": len(rows),
        "successful": successful,
        "failed": len(rows) - successful,
        "byZone": {zone: accepted[zone] for zone in zones},
    }


def guest_times(output):
    dates = [line.strip() for line in output.splitlines()
             if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[,.]\d+\+00:00", line.strip())]
    return [instant(date).isoformat(timespec="microseconds") for date in dates]


def ssh(gc, vm, command, timeout=25):
    return gc.run(["compute", "ssh", vm.name, vm.zone_flag, "--tunnel-through-iap",
                   f"--command={command}"], timeout=timeout).stdout


def service_action(gc, vm, action, guard):
    commands = [GUEST_DATE, f"sudo systemctl {action} {WEB_UNIT}", GUEST_DATE,
                f"systemctl show --property=ActiveState --value {WEB_UNIT}"]
    if action == "stop":
        # Recover even if the workstation loses its connection while the service is down.
        commands.insert(0, f"sudo systemd-run --quiet --collect --on-active=120s "
                           f"--timer-property=AccuracySec=1s --unit={guard} /usr/bin/systemctl start {WEB_UNIT}")
    else:
        commands.append(f"(sudo systemctl stop {guard}.timer || true)")
    stdout = ssh(gc, vm, " && ".join(commands))
    dates = guest_times(stdout)
    expected = "inactive" if action == "stop" else "active"
    if len(dates) != 2 or expected not in stdout.splitlines():
        raise RuntimeError(f"Could not confirm the {action} timestamp and state on {vm.name}.")
    return {"beforeAtUtc": dates[0], "afterAtUtc": dates[1], "activeState": expected}


def health_poll(gc, timeout=15):
    before = utc_now()
    states = backend_health(gc, timeout=timeout)
    observation = dict(startedAtUtc=before, observedAtUtc=utc_now(), states=states)
    with (gc.evidence / "health-polls.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(observation) + "\n")
    return observation


def completed_through(rows, sequence):
    # A request that times out can finish after a subsequent successful request.
    return all(row["sequence"] == index for index, row in enumerate(rows[:sequence], 1)) and len(rows) >= sequence


def wait_samples(snapshot, future, through, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = snapshot()
        if completed_through(rows, through):
            return rows[:through]
        if future.done():
            future.result()
            raise RuntimeError("The request stream ended before the phase was complete.")
        time.sleep(0.2)
    raise RuntimeError("Timed out waiting for the requested sample window.")


def wait_transition(gc, vm, survivor, snapshot, future, event_at, *, restoring, sample_size, offset):
    expected = "HEALTHY" if restoring else "UNHEALTHY"
    deadline = instant(event_at) + timedelta(seconds=PHASE_LIMIT)
    observation = None
    while (remaining := (deadline - aligned(utc_now(), offset)).total_seconds()) > 0:
        try:
            poll = health_poll(gc, timeout=min(12, remaining))
        except subprocess.TimeoutExpired:
            continue
        if aligned(poll["observedAtUtc"], offset) > deadline:
            break
        if poll["states"][survivor.name] != "HEALTHY":
            raise RuntimeError("The surviving backend lost health during the experiment.")
        if poll["states"][vm.name] == expected and observation is None:
            observation = poll
        rows = [row for row in snapshot() if aligned(row["startedAtUtc"], offset) >= instant(event_at)
                and aligned(row["completedAtUtc"], offset) <= deadline]
        if restoring:
            eligible = [row for row in rows if good(row, sample_size) and row["zone"] == vm.zone]
            if observation and poll["states"][vm.name] == expected and eligible:
                return observation, min(eligible, key=lambda row: instant(row["completedAtUtc"]))
        else:
            streak = survivor_run(rows, survivor.zone, sample_size)
            if observation and poll["states"][vm.name] == expected and len(streak) >= SURVIVOR_STREAK:
                return observation, streak[0]
        if future.done():
            future.result()
            raise RuntimeError("The request stream ended during the health transition.")
        time.sleep(min(1.5, max(0, (deadline - aligned(utc_now(), offset)).total_seconds())))
    phase = "Recovery" if restoring else "Failover"
    raise PhaseTimeout(f"{phase} did not meet the {PHASE_LIMIT}-second deadline.")


def curl_diagnostics(evidence, url, path):
    curl = shutil.which("curl.exe") or shutil.which("curl")
    if not curl:
        return
    for label, suffix in (("health", "/healthz"), ("sample", path)):
        result = subprocess.run([curl, "--noproxy", "*", "--max-time", "4", "-sS",
                                 "-D", "-", "-o", os.devnull,
                                 url + suffix], capture_output=True, encoding="utf-8",
                                errors="replace", timeout=6)
        (evidence / f"curl-{label}.txt").write_text(
            f"curl exit {result.returncode}\n{result.stdout}{result.stderr}", encoding="utf-8")


def probe_transitions(gc, vm, stop_at, start_at):
    project = gc.topology.config["projectId"]
    query = (f'logName="projects/{project}/logs/compute.googleapis.com%2Fhealthchecks" '
             f'AND resource.type="gce_instance_group" AND resource.labels.instance_group_name="{vm.group}" '
             f'AND timestamp>="{stop_at}"')
    records, matches = [], {}
    try:
        for attempt in range(3):
            records = gc.json(["logging", "read", query, "--limit=40", "--order=asc"], timeout=15)
            for entry in records:
                probe = entry.get("jsonPayload", {}).get("healthCheckProbeResult", {})
                stamp = probe.get("probeCompletionTimestamp")
                if not stamp:
                    continue
                state = probe.get("healthState")
                if state == probe.get("previousHealthState"):
                    continue
                if state == "UNHEALTHY" and instant(stop_at) <= instant(stamp) < instant(start_at):
                    matches.setdefault("unhealthy", stamp)
                elif state == "HEALTHY" and instant(stamp) >= instant(start_at):
                    matches.setdefault("healthy", stamp)
            if len(matches) == 2:
                break
            if attempt < 2:
                time.sleep(4)
    except (RuntimeError, subprocess.TimeoutExpired) as error:
        print(f"Health transition log export: {error}")
    save_json(gc.evidence / "health-transitions.json", records)
    return matches


def summarize(rows, run, stop_poll, start_poll, first_recovered, probes):
    stop_at = run["stop"]["afterAtUtc"]
    start_at = run["start"]["beforeAtUtc"]
    zones = run["zones"]
    size = run["sampleSize"]
    offset = run["clockAlignment"]["offsetSec"]
    baseline = [row for row in rows if aligned(row["startedAtUtc"], offset) < instant(stop_at)]
    outage = [row for row in rows if instant(stop_at) <= aligned(row["startedAtUtc"], offset) < instant(start_at)]
    recovery = [row for row in rows if aligned(row["startedAtUtc"], offset) >= instant(start_at)]
    consecutive = survivor_run(outage, run["survivorZone"], size)
    if len(consecutive) < SURVIVOR_STREAK:
        raise RuntimeError("The final outage window did not sustain traffic on the surviving backend.")
    outage_errors = [row for row in outage if not good(row, size)]
    err_types = Counter((row["error"] or "Unexpected response size").split(":", 1)[0] for row in outage_errors)
    metrics = dict(
        stopToObservedUnhealthySec=elapsed(stop_poll["observedAtUtc"], stop_at) + offset,
        stopToSurvivorRunSec=elapsed(consecutive[0]["completedAtUtc"], stop_at) + offset,
        startToObservedHealthySec=elapsed(start_poll["observedAtUtc"], start_at) + offset,
        startToRecoveredResponseSec=elapsed(first_recovered["completedAtUtc"], start_at) + offset,
        outageErrorTypes=dict(err_types),
        survivorStreak=len(consecutive),
        stopToLastOutageErrorSec=(max(elapsed(row["completedAtUtc"], stop_at) + offset for row in outage_errors)
                                 if outage_errors else None),
        stopToLoggedUnhealthySec=elapsed(probes["unhealthy"], stop_at) if "unhealthy" in probes else None,
        startToLoggedHealthySec=elapsed(probes["healthy"], start_at) if "healthy" in probes else None,
    )
    if any(metrics[key] >= PHASE_LIMIT for key in (
        "stopToObservedUnhealthySec", "stopToSurvivorRunSec",
        "startToObservedHealthySec", "startToRecoveredResponseSec",
    )):
        raise PhaseTimeout("The measured transition exceeded the 60-second deadline.")
    return {**run, "status": "completed", "metrics": metrics, "probeTransitions": probes,
            "phases": {name: phase_counts(phase, zones, size) for name, phase in (
                ("baseline", baseline), ("outage", outage), ("recovery", recovery), ("total", rows))}}


def run_trial(gc, state, vm, survivor):
    topology = gc.topology
    config = topology.config
    for machine in (vm, survivor):
        resource = next(item for item in topology.compute if
                        item.kind == "compute instances" and item.name == machine.name)
        if gc.lookup(resource) is None:
            raise RuntimeError(f"Missing owned backend VM {machine.name}.")
    hc = gc.json(["compute", "health-checks", "describe", topology.health_check, topology.region_flag])
    save_json(gc.evidence / "health-check.json", hc)
    preflight = health_poll(gc)
    if set(preflight["states"].values()) != {"HEALTHY"}:
        raise RuntimeError("Both backends must be healthy before the trial.")
    before = utc_now()
    guest = ssh(gc, vm, f"{GUEST_DATE} && systemctl is-active {WEB_UNIT}")
    after = utc_now()
    dates = guest_times(guest)
    if len(dates) != 1 or "active" not in guest.splitlines():
        raise RuntimeError(f"The web service on {vm.name} must be active before testing.")
    target = parse_target(state["loadBalancerUrl"])
    path = f"/{config['objectPrefix']}0.html"
    settings = argparse.Namespace(count=BASELINE_SAMPLES + RECOVERY_SAMPLES + 3 * PHASE_LIMIT,
                                  index=0, max_index=None, seed=0, prefix=config["objectPrefix"],
                                  zones=config["zones"], timeout=REQUEST_TIMEOUT)
    run = dict(status="running", runId=state["runId"], zones=config["zones"], targetZone=vm.zone,
               survivorZone=survivor.zone, vmNames={vm.zone: vm.name, survivor.zone: survivor.name},
               region=config["region"], port=config["port"], samplePath=path, sampleSize=state["sampleSize"],
               baselineSamples=BASELINE_SAMPLES, requiredSurvivorStreak=SURVIVOR_STREAK,
               recoverySamples=RECOVERY_SAMPLES, phaseLimitSec=PHASE_LIMIT, timeoutSec=REQUEST_TIMEOUT,
               healthCheck={key: hc[key] for key in ("checkIntervalSec", "timeoutSec", "healthyThreshold",
                                                     "unhealthyThreshold", "httpHealthCheck")},
               preflightClock=dict(beforeAtUtc=before, vmAtUtc=dates[0], afterAtUtc=after))
    save_json(gc.evidence / "run.json", run)
    guard = "cs528-hw8-restore-" + gc.evidence.name.removeprefix("failover-").lower()
    stop, lock, rows = Event(), Lock(), []

    def record(row):
        with lock:
            rows.append(row)

    def snapshot():
        with lock:
            return sorted(rows, key=lambda row: row["sequence"])

    needs_restart = False
    with (gc.evidence / "requests.jsonl").open("x", encoding="utf-8") as stream, ThreadPoolExecutor(1) as pool:
        future = pool.submit(run_samples, settings, target, [DEFAULT_COUNTRY], stream, stop=stop, on_result=record)
        try:
            print(f"Collecting {BASELINE_SAMPLES} baseline requests, then stopping the web service in {vm.zone}.",
                  flush=True)
            baseline = wait_samples(snapshot, future, BASELINE_SAMPLES, BASELINE_SAMPLES + 12)
            if (any(not good(row, state["sampleSize"]) for row in baseline)
                    or {row["zone"] for row in baseline} != set(config["zones"])):
                raise RuntimeError("The baseline requires successful sample downloads from both zones.")
            run["clockAlignment"] = align_clock(baseline, vm.zone)
            offset = run["clockAlignment"]["offsetSec"]
            print(f"Estimated target VM clock offset {offset:+.3f} s "
                  f"(uncertainty +/-{run['clockAlignment']['uncertaintySec']:.3f} s).", flush=True)
            latest = health_poll(gc)
            if set(latest["states"].values()) != {"HEALTHY"}:
                raise RuntimeError("Backend health changed during the baseline.")
            needs_restart = True
            run["stop"] = service_action(gc, vm, "stop", guard)
            save_json(gc.evidence / "run.json", run)
            stop_at = run["stop"]["afterAtUtc"]
            print(f"Stopped {vm.zone} at {stop_at}. Waiting for survivor-only traffic.", flush=True)
            stop_poll, _ = wait_transition(gc, vm, survivor, snapshot, future, stop_at,
                                           restoring=False, sample_size=state["sampleSize"], offset=offset)
            run["start"] = service_action(gc, vm, "start", guard)
            needs_restart = False
            save_json(gc.evidence / "run.json", run)
            start_at = run["start"]["beforeAtUtc"]
            print(f"Started {vm.zone} at {start_at}. Waiting for the recovered backend.", flush=True)
            start_poll, first = wait_transition(gc, vm, survivor, snapshot, future, start_at,
                                               restoring=True, sample_size=state["sampleSize"], offset=offset)
            through = max(row["sequence"] for row in snapshot()) + RECOVERY_SAMPLES
            print(f"Both backends are serving. Collecting {RECOVERY_SAMPLES} more requests.", flush=True)
            wait_samples(snapshot, future, through, RECOVERY_SAMPLES + 12)
            stop.set()
            if set(health_poll(gc)["states"].values()) != {"HEALTHY"}:
                raise RuntimeError("One of the backends lost health during recovery.")
        except BaseException as error:
            stop.set()
            run.update(status="failed", error=str(error) or type(error).__name__)
            save_json(gc.evidence / "run.json", run)
            if isinstance(error, PhaseTimeout):
                try:
                    future.result(timeout=4)
                    curl_diagnostics(gc.evidence, state["loadBalancerUrl"], path)
                except (OSError, RuntimeError, TimeoutError, subprocess.TimeoutExpired) as diagnostic:
                    print(f"Timeout diagnostics: {diagnostic}", flush=True)
            raise
        finally:
            stop.set()
            if needs_restart:
                run["emergencyStart"] = service_action(gc, vm, "start", guard)
                save_json(gc.evidence / "run.json", run)
        future.result()

    probes = probe_transitions(gc, vm, stop_at, start_at)
    summary = summarize(snapshot(), run, stop_poll, start_poll, first, probes)
    save_json(gc.evidence / "summary.json", summary)
    run["status"] = "completed"
    save_json(gc.evidence / "run.json", run)
    print(json.dumps({"metrics": summary["metrics"], "phases": summary["phases"]}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zone", help="zone of the web VM to stop (default: first configured zone)")
    args = parser.parse_args()
    with deployment_lock():
        state = read_state()
        if state["status"] != "ready":
            raise RuntimeError("Deploy and verify HW-8 before running the experiment.")
        topology = Topology(state["config"], state["runId"])
        zone = args.zone or topology.servers[0].zone
        if zone not in state["config"]["zones"]:
            parser.error("Select a web VM zone from the saved deployment.")
        vm = next(machine for machine in topology.servers if machine.zone == zone)
        survivor = next(machine for machine in topology.servers if machine.zone != zone)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        gc = Gcloud(topology, ROOT / "evidence" / f"failover-{stamp}")
        print(f"Evidence directory: {gc.evidence}", flush=True)
        run_trial(gc, state, vm, survivor)
        print(f"Experiment complete. Summary: {gc.evidence / 'summary.json'}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit(130)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        raise SystemExit(str(error)) from error
