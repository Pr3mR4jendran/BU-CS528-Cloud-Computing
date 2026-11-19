"""Provision, verify, and remove the HW-8 deployment with the Google Cloud CLI."""

import argparse
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import uuid

from client import DEFAULT_COUNTRY, get_file, parse_target, write_result
from infrastructure import ROOT, Topology, read_config, startup_scripts, validate_config

STATE_FILE = ROOT / "state.json"
REQUIRED_APIS = (
    "compute.googleapis.com", "pubsub.googleapis.com", "storage.googleapis.com",
    "logging.googleapis.com", "iam.googleapis.com", "iap.googleapis.com",
    "cloudresourcemanager.googleapis.com",
)


def save_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


@contextmanager
def deployment_lock():
    with (ROOT / ".deployment.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError("Another HW-8 deployment operation is running.") from error
        yield


def read_state(required=True):
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if not required:
            return None
        raise RuntimeError("Run the deployment's up action to create state.json.") from None
    if state.get("version") != 1 or not re.fullmatch(r"[a-f0-9]{10}", state.get("runId", "")):
        raise RuntimeError("Unrecognized HW-8 state file.")
    validate_config(state["config"])
    return state


def not_found(message):
    if re.search(r"PERMISSION_DENIED|UNAUTHENTICATED|permission.*denied|reauthentication|\b40[13]\b",
                 message, re.I):
        return False
    return bool(re.search(r"\bNOT_FOUND\b|\bwas not found\b|\bcould not be found\b|"
                          r"\bdoes not exist\b|\bNo URLs matched\b|matched no objects or files",
                          message, re.I))


class Gcloud:
    def __init__(self, topology, evidence):
        self.topology = topology
        self.evidence = evidence
        self.executable = shutil.which("gcloud.cmd") or shutil.which("gcloud")
        if not self.executable:
            raise RuntimeError("Install Google Cloud CLI and put gcloud on PATH.")
        evidence.mkdir(parents=True, exist_ok=True)

    def run(self, args, *, check=True, timeout=240):
        config = self.topology.config
        command = [self.executable, *args, f"--project={config['projectId']}",
                   f"--account={config['account']}", "--quiet"]
        result = subprocess.run(command, capture_output=True, encoding="utf-8",
                                errors="replace", timeout=timeout)
        with (self.evidence / "commands.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(dict(timestamp=datetime.now(timezone.utc).isoformat(),
                                         arguments=args, returnCode=result.returncode,
                                         stdout=result.stdout, stderr=result.stderr)) + "\n")
        if check and result.returncode:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip()
                               or f"gcloud exited with code {result.returncode}.")
        return result

    def json(self, args, *, optional=False, timeout=90):
        result = self.run([*args, "--format=json"], check=not optional, timeout=timeout)
        if result.returncode:
            if not_found(result.stderr):
                return None
            raise RuntimeError(result.stderr.strip())
        return json.loads(result.stdout)

    def lookup(self, resource):
        topology = self.topology
        if resource.ownership == "router":
            router = self.lookup(next(item for item in topology.base if item.name == topology.router))
            return next((nat for nat in (router or {}).get("nats", [])
                         if nat["name"] == resource.name), None)
        if resource.collection == ("iam", "service-accounts"):
            # Describe can return permission denied for an absent account. Use
            # an authorized list to distinguish this from an inaccessible account.
            result = self.run([*resource.command("describe"), "--format=json"], check=False)
            if result.returncode:
                accounts = self.json(["iam", "service-accounts", "list",
                                      f"--filter=email={resource.lookup_name}"])
                if not any(account["email"] == resource.lookup_name for account in accounts):
                    return None
                raise RuntimeError(result.stderr.strip())
            value = json.loads(result.stdout)
        else:
            value = self.json(resource.command("describe"), optional=True)
        if value is None:
            return None
        if resource.ownership == "label":
            owned = value.get("labels", {}).get("hw8_run") == topology.run_id
        else:
            owned = value.get("description") == topology.description
        if not owned:
            raise RuntimeError(f"Ownership mismatch for {resource.kind} {resource.name}.")
        return value

    def ensure(self, resource):
        if self.lookup(resource) is None:
            print(f"Creating {resource.kind} {resource.name}", flush=True)
            self.run(resource.command("create"))


def preflight(gc):
    topology = gc.topology
    config = topology.config
    billing = gc.json(["billing", "projects", "describe", config["projectId"]])
    if not billing.get("billingEnabled"):
        raise RuntimeError("Enable billing on the selected Google Cloud project.")
    services = gc.json(["services", "list", "--enabled"])
    enabled = {entry["config"]["name"] for entry in services}
    missing = [api for api in REQUIRED_APIS if api not in enabled]
    if missing:
        gc.run(["services", "enable", *missing])
    bucket = gc.json(["storage", "buckets", "describe", topology.bucket_uri])
    if not bucket.get("uniform_bucket_level_access"):
        raise RuntimeError("The existing dataset bucket needs uniform bucket-level access for scoped IAM.")
    sample = gc.json(["storage", "objects", "describe", topology.sample_uri])
    if int(sample["size"]) <= 0:
        raise RuntimeError("The sample dataset object is empty.")
    for vm in topology.servers:
        gc.json(["compute", "machine-types", "describe", config["machineType"], vm.zone_flag])
    save_json(gc.evidence / "preflight.json", dict(sample=sample, enabledBilling=True))
    return int(sample["size"])


def shared_iam(gc, action):
    topology = gc.topology
    server = topology.email(topology.server_account)
    reporter = topology.email(topology.reporter_account)
    for account, role, prefix, label in (
        (server, "roles/storage.objectViewer", topology.config["objectPrefix"], "dataset"),
        (reporter, "roles/storage.objectUser", topology.audit_prefix, "audit"),
    ):
        bucket = topology.config["bucketName"]
        condition = gc.evidence / f"iam-{label}.json"
        save_json(condition, {
            "title": f"hw8-{label}-{topology.run_id}",
            "expression": f"resource.name.startsWith('projects/_/buckets/{bucket}/objects/{prefix}')",
        })
        yield ["storage", "buckets", action, topology.bucket_uri, f"--member=serviceAccount:{account}",
               f"--role={role}", f"--condition-from-file={condition}"]
    yield ["projects", action, topology.config["projectId"], f"--member=serviceAccount:{server}",
           "--role=roles/logging.logWriter", "--condition=None"]


def apply_iam(gc, state):
    topology = gc.topology
    server = topology.email(topology.server_account)
    reporter = topology.email(topology.reporter_account)
    state["iamStarted"] = True
    save_json(STATE_FILE, state)
    for command in shared_iam(gc, "add-iam-policy-binding"):
        gc.run(command)
    gc.run(["pubsub", "topics", "add-iam-policy-binding", topology.topic,
            f"--member=serviceAccount:{server}", "--role=roles/pubsub.publisher"])
    gc.run(["pubsub", "subscriptions", "add-iam-policy-binding", topology.subscription,
            f"--member=serviceAccount:{reporter}", "--role=roles/pubsub.subscriber"])
    for account in (server, reporter):
        gc.run(["iam", "service-accounts", "add-iam-policy-binding", account,
                f"--member=user:{topology.config['account']}", "--role=roles/iam.serviceAccountUser",
                "--condition=None"])


def attach_backends(gc):
    topology = gc.topology
    group_commands = ["compute", "instance-groups", "unmanaged"]
    for vm in topology.servers:
        members = gc.json([*group_commands, "list-instances", vm.group, vm.zone_flag])
        names = {member["instance"].rsplit("/", 1)[-1] for member in members}
        if names - {vm.name}:
            raise RuntimeError(f"Unexpected member of {vm.group}: {', '.join(sorted(names - {vm.name}))}")
        if vm.name not in names:
            gc.run([*group_commands, "add-instances", vm.group, vm.zone_flag, f"--instances={vm.name}"])

    backend = topology.load_balancer[0]
    service = gc.lookup(backend)
    groups = {entry["group"].rsplit("/", 1)[-1] for entry in service.get("backends", [])}
    if groups - {vm.group for vm in topology.servers}:
        raise RuntimeError(f"Unexpected backend groups in {backend.name}.")
    for vm in topology.servers:
        if vm.group not in groups:
            gc.run(["compute", "backend-services", "add-backend", backend.name, topology.region_flag,
                    f"--instance-group={vm.group}", f"--instance-group-zone={vm.zone}"])


def backend_health(gc, *, pending=False, timeout=45):
    topology = gc.topology
    results = gc.json(["compute", "backend-services", "get-health", topology.backend_service,
                       topology.region_flag], optional=pending, timeout=timeout) or []
    health = {
        entry["instance"].rsplit("/", 1)[-1]: entry.get("healthState", "UNKNOWN")
        for group in results
        for entry in (group.get("status") or {}).get("healthStatus", [])
        if "instance" in entry
    }
    save_json(gc.evidence / "backend-health.json", results)
    return {vm.name: health.get(vm.name, "PENDING") for vm in topology.servers}


def show_health(health):
    print(", ".join(f"{name} {status}" for name, status in health.items()), flush=True)


def wait_for_health(gc):
    print("Waiting up to 10 minutes for both web servers to pass /healthz.", flush=True)
    deadline = time.monotonic() + 600
    previous = None
    while time.monotonic() < deadline:
        health = backend_health(gc, pending=True)
        if health != previous:
            show_health(health)
            previous = health
        if all(status == "HEALTHY" for status in health.values()):
            return
        time.sleep(10)
    raise RuntimeError("The backends did not become healthy. See the startup diagnostics in README.md.")


def provision(config, evidence):
    state = read_state(required=False)
    new_run = state is None or state["status"] == "deleted"
    if new_run:
        state = dict(version=1, runId=uuid.uuid4().hex[:10], config=config, iamStarted=False)
    elif state["status"] in ("deleting", "cleanup_failed"):
        raise RuntimeError("Finish the current deployment's down action before running up.")
    elif state["config"] != config:
        raise RuntimeError("Configuration differs from state.json. Use the original configuration to resume.")
    topology = Topology(config, state["runId"])
    scripts = startup_scripts(topology)
    digest = hashlib.sha256("".join(scripts.values()).encode("utf-8")).hexdigest()
    if not new_run and state["appDigest"] != digest:
        raise RuntimeError("App or startup files changed since provisioning began. Run down before replacing them.")
    gc = Gcloud(topology, evidence)
    state["sampleSize"] = preflight(gc)
    state.update(status="provisioning", appDigest=digest, backendService=topology.backend_service,
                 clientFirewall=topology.client_firewall, servers=[asdict(vm) for vm in topology.servers],
                 reporter=asdict(topology.reporter), auditUri=topology.audit_uri)
    save_json(STATE_FILE, state)
    try:
        topology.bootstrap_dir.mkdir(parents=True, exist_ok=True)
        for name, script in scripts.items():
            (topology.bootstrap_dir / name).write_text(script, encoding="utf-8", newline="\n")
        for resource in topology.base:
            gc.ensure(resource)
        apply_iam(gc, state)
        for resource in topology.compute:
            gc.ensure(resource)
        backend, forwarding_rule = topology.load_balancer
        gc.ensure(backend)
        attach_backends(gc)
        gc.ensure(forwarding_rule)
        address = gc.json(["compute", "addresses", "describe", topology.address, topology.region_flag])
        state["loadBalancerUrl"] = f"http://{address['address']}:{config['port']}"
        save_json(STATE_FILE, state)
        wait_for_health(gc)
    except (Exception, KeyboardInterrupt):
        state["status"] = "incomplete"
        save_json(STATE_FILE, state)
        print(f"Progress saved in {STATE_FILE}. Deployment details are in {evidence}.", flush=True)
        raise
    state["status"] = "ready"
    save_json(STATE_FILE, state)
    print(f"READY {state['loadBalancerUrl']}\nNext, run deploy.py verify from the allowed workstation.")


def read_audit(gc):
    result = gc.run(["storage", "cat", gc.topology.audit_uri], check=False, timeout=45)
    if result.returncode:
        if not_found(result.stderr):
            return None
        raise RuntimeError(result.stderr.strip())
    return result.stdout


def verify(gc, state):
    if state["status"] != "ready":
        raise RuntimeError("Finish deploy.py up before running verify.")
    health = backend_health(gc)
    show_health(health)
    if any(status != "HEALTHY" for status in health.values()):
        raise RuntimeError("Both web servers must pass the health check for verification.")
    config = gc.topology.config
    zones = set(config["zones"])
    target = parse_target(state["loadBalancerUrl"])
    path = f"/{config['objectPrefix']}0.html"
    seen = set()
    with (gc.evidence / "requests.jsonl").open("x", encoding="utf-8") as stream:
        for sequence in range(1, 31):
            attempt = time.monotonic()
            result = get_file(target, sequence, path, DEFAULT_COUNTRY, 5, zones)
            write_result(result, stream)
            if result["error"] or result["bytesReceived"] != state["sampleSize"]:
                raise RuntimeError(result["error"] or "Received a file with an unexpected size.")
            seen.add(result["zone"])
            time.sleep(max(0, attempt + 1 - time.monotonic()))
            if seen == zones:
                break
        else:
            raise RuntimeError(f"Only saw {', '.join(sorted(seen))} in 30 requests.")
        denial = get_file(target, sequence + 1, path, "Iran", 20, zones)
        write_result(denial, stream)
        if denial["error"] or not denial["requestId"]:
            raise RuntimeError(denial["error"] or "The denial is missing its request ID.")

    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        records = read_audit(gc) or ""
        matches = [json.loads(line) for line in records.splitlines() if line.strip()]
        matches = [event for event in matches if event["event_id"] == denial["requestId"]]
        if matches:
            if len(matches) != 1 or matches[0]["event_type"] != "forbidden_request":
                raise RuntimeError("The reporter logged an unexpected result for the denial.")
            save_json(gc.evidence / "reporter-event.json", matches[0])
            print(f"VERIFIED file downloads from both zones and reporter event {denial['requestId']}.")
            print(f"Evidence: {gc.evidence}")
            return
        time.sleep(5)
    raise RuntimeError("The reporter did not record the denied request within 90 seconds.")


def drop_resource(gc, resource):
    value = gc.lookup(resource)
    if value is None:
        return
    if resource.name == gc.topology.router and (value.get("nats") or value.get("bgpPeers")):
        raise RuntimeError("Cloud Router still contains NAT configurations or BGP peers.")
    print(f"Deleting {resource.kind} {resource.name}", flush=True)
    gc.run(resource.command("delete"))


def clear_shared_iam(gc):
    for resource in gc.topology.base:
        if resource.collection == ("iam", "service-accounts"):
            gc.lookup(resource)  # Require ownership for any runtime identities that still exist.
    for command in shared_iam(gc, "remove-iam-policy-binding"):
        result = gc.run(command, check=False)
        if result.returncode and not re.search(r"binding .*not found|no matching binding",
                                               result.stderr, re.I):
            raise RuntimeError(result.stderr.strip())


def down(gc, state):
    if state["status"] == "deleted":
        print("This HW-8 deployment has already been removed.")
        return
    topology = gc.topology
    state["status"] = "deleting"
    save_json(STATE_FILE, state)
    errors = []
    resources = topology.base + topology.compute + topology.load_balancer

    # Remove forwarding, backend attachments, groups, VMs, and disks in reverse
    # dependency order. A VM deletion preserves all disks for ownership checks.
    stopped = True
    for resource in reversed(topology.compute + topology.load_balancer):
        try:
            drop_resource(gc, resource)
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            errors.append(f"{resource.name}: {error}")
            if resource.collection == ("compute", "instances"):
                stopped = False
    try:
        audit = read_audit(gc)
        if audit is not None:
            (gc.evidence / "forbidden-requests.jsonl").write_text(audit, encoding="utf-8")
            if stopped:
                gc.run(["storage", "rm", "--all-versions", topology.audit_uri])
                if read_audit(gc) is not None:
                    raise RuntimeError("The audit object is still available after removal.")
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        errors.append(f"Audit export/removal: {error}")
    if state.get("iamStarted"):
        try:
            clear_shared_iam(gc)
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            errors.append(f"Shared IAM cleanup: {error}")
        else:
            state["iamStarted"] = False
            save_json(STATE_FILE, state)
    for resource in reversed(topology.base):
        if state.get("iamStarted") and resource.collection == ("iam", "service-accounts"):
            continue
        try:
            drop_resource(gc, resource)
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            errors.append(f"{resource.name}: {error}")

    remaining = []
    for resource in resources:
        try:
            attempts = 4 if resource.collection == ("iam", "service-accounts") else 1
            for attempt in range(attempts):
                if gc.lookup(resource) is None:
                    break
                if attempt + 1 < attempts:
                    time.sleep(2 ** attempt)
            else:
                remaining.append(resource.name)
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            errors.append(f"Could not verify {resource.name}: {error}")
    sample_present = False
    try:
        sample_present = bool(gc.json(["storage", "objects", "describe", topology.sample_uri]))
    except (RuntimeError, subprocess.TimeoutExpired) as error:
        errors.append(f"Dataset verification: {error}")
    state["status"] = "cleanup_failed" if errors or remaining else "deleted"
    save_json(STATE_FILE, state)
    save_json(gc.evidence / "cleanup.json", dict(status=state["status"], remaining=remaining,
                                                errors=errors, samplePresent=sample_present))
    if state["status"] != "deleted":
        raise RuntimeError(f"Cleanup needs attention. See {gc.evidence / 'cleanup.json'} and rerun down.")
    print(f"CLEANUP VERIFIED. The original dataset sample is available. Evidence: {gc.evidence}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "up", "status", "verify", "down"))
    parser.add_argument("--config", type=Path, default=ROOT / "config.json",
                        help="JSON config for plan and up")
    args = parser.parse_args()

    if args.action == "plan":
        config = read_config(args.config)
        topology = Topology(config, "preview")
        print(f"Project {config['projectId']} | Region {config['region']} | Client {config['clientIp']}/32")
        for resource in topology.base + topology.compute + topology.load_balancer:
            print(resource.kind, resource.name, *resource.scope)
        return

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    evidence = ROOT / "evidence" / f"{args.action}-{stamp}"
    if args.action == "up":
        with deployment_lock():
            provision(read_config(args.config), evidence)
    elif args.action == "down":
        with deployment_lock():
            state = read_state()
            down(Gcloud(Topology(state["config"], state["runId"]), evidence), state)
    else:
        state = read_state()
        gc = Gcloud(Topology(state["config"], state["runId"]), evidence)
        if args.action == "verify":
            verify(gc, state)
        else:
            print(f"Deployment {state['runId']} is {state['status']}.")
            backend = gc.topology.load_balancer[0]
            if gc.lookup(backend) is not None:
                print(state.get("loadBalancerUrl", "Forwarding rule pending"))
                show_health(backend_health(gc))
            print(f"Details: {evidence}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit(130)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        raise SystemExit(str(error)) from error
