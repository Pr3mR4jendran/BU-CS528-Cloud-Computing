"""Create the HW-9 supporting VMs and collect verification from the deployed server."""

import argparse
import ast
import base64
from collections import Counter
from datetime import datetime, timezone
import gzip
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import time
from uuid import uuid4


ROOT = Path(__file__).resolve().parent
APP_DIR = "/opt/cs528-hw9"
REPORTER_UNIT = "cs528-hw9-reporter"
ASSIGNMENT = "cs528-hw9"
UNSUPPORTED = ("PUT", "DELETE", "HEAD", "CONNECT", "OPTIONS", "TRACE", "PATCH")
DISTINCT_TARGET = 300


def run(command, *, check=True, timeout=180):
    result = subprocess.run(command, cwd=ROOT, capture_output=True, encoding="utf-8",
                            errors="replace", timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip()
                           or f"{Path(command[0]).name} exited {result.returncode}")
    return result


def is_missing(error):
    if re.search(r"PERMISSION_DENIED|UNAUTHENTICATED|permission.*denied|\b40[13]\b", error, re.I):
        return False
    return bool(re.search(r"NOT_FOUND|was not found|does not exist|could not be found|No URLs matched",
                          error, re.I))


def executable(name):
    path = shutil.which(name + (".cmd" if name == "gcloud" and os.name == "nt" else ""))
    path = path or shutil.which(name)
    if path is None:
        raise RuntimeError(f"Install {name} and add it to PATH.")
    return path


class Lab:
    def __init__(self):
        self.project = os.environ.get("HW9_PROJECT_ID", "")
        self.region = os.environ.get("HW9_REGION", "us-central1")
        self.zone = os.environ.get("HW9_ZONE", self.region + "-a")
        self.prefix = os.environ.get("HW9_PREFIX", ASSIGNMENT)
        if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", self.project):
            raise ValueError("Set HW9_PROJECT_ID to the GKE project ID.")
        if not re.fullmatch(r"[a-z]+(?:-[a-z0-9]+)+", self.region):
            raise ValueError("Set HW9_REGION to the GKE region.")
        if not re.fullmatch(re.escape(self.region) + r"-[a-z]", self.zone):
            raise ValueError("Set HW9_ZONE to a zone in HW9_REGION.")
        if not re.fullmatch(r"[a-z][a-z0-9-]{2,21}[a-z0-9]", self.prefix):
            raise ValueError("Set HW9_PREFIX to the resource prefix used by deploy.sh.")

        self.kubeconfig = ROOT / ".hw9" / f"{self.project}-{self.region}-{self.prefix}.kubeconfig"
        if not self.kubeconfig.is_file():
            raise RuntimeError("Run deploy.sh up or status to configure access to the GKE cluster.")
        self.gcloud = executable("gcloud")
        self.kubectl = executable("kubectl")
        config = self.kube("configmap", "web-runtime")
        try:
            self.runtime = json.loads(config["data"]["runtime.json"])
        except (KeyError, json.JSONDecodeError) as error:
            raise RuntimeError("The GKE ConfigMap is missing a valid runtime.json.") from error
        if self.runtime["projectId"] != self.project:
            raise RuntimeError("The GKE runtime project differs from HW9_PROJECT_ID.")

        self.bucket = self.runtime["bucketName"]
        self.object_prefix = self.runtime["objectPrefix"].strip("/") + "/"
        self.subscription = f"{self.prefix}-reporter"
        self.reporter_account = f"{self.prefix}-report@{self.project}.iam.gserviceaccount.com"
        self.audit_object = f"hw9-logs/{self.prefix}/forbidden-requests.jsonl"
        self.vm_tag = f"{self.prefix}-support"
        service = self.kube("service", "web")
        ingress = service.get("status", {}).get("loadBalancer", {}).get("ingress", [])
        if not ingress or "ip" not in ingress[0]:
            raise RuntimeError("The GKE LoadBalancer Service is waiting for an external IPv4 address.")
        self.ip = str(ipaddress.IPv4Address(ingress[0]["ip"]))
        self.port = next(port["port"] for port in service["spec"]["ports"] if port["protocol"] == "TCP")
        self.url = f"http://{self.ip}" + (f":{self.port}" if self.port != 80 else "")

    def cloud(self, *args, **kwargs):
        return run([self.gcloud, f"--project={self.project}", "--quiet", *args], **kwargs)

    def cloud_json(self, *args, allow_missing=False):
        result = self.cloud(*args, "--format=json", check=False)
        if result.returncode:
            if allow_missing and is_missing(result.stderr):
                return None
            raise RuntimeError(result.stderr.strip() or result.stdout.strip())
        return json.loads(result.stdout)

    def kube(self, kind, name):
        result = run([self.kubectl, "--kubeconfig", str(self.kubeconfig), "--namespace", self.prefix,
                      "get", kind, name, "-o", "json"])
        return json.loads(result.stdout)

    def vm(self, role):
        return f"{self.prefix}-{role}"

    def ssh(self, role, command, **kwargs):
        return self.cloud("compute", "ssh", self.vm(role), f"--zone={self.zone}",
                          "--tunnel-through-iap", f"--command={command}", **kwargs)

    def scp(self, source, destination):
        return self.cloud("compute", "scp", str(source), str(destination), f"--zone={self.zone}",
                          "--tunnel-through-iap", timeout=300)


def save_json(path, payload):
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def evidence_dir(stage):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = ROOT / "evidence" / f"{stage}-{stamp}"
    path.mkdir(parents=True)
    return path


def reporter_startup(lab):
    runtime = dict(projectId=lab.project, bucketName=lab.bucket, auditObject=lab.audit_object,
                   subscriptionPath=f"projects/{lab.project}/subscriptions/{lab.subscription}")
    sources = {name: (ROOT / name).read_bytes() for name in ("subscriber.py", "audit.py", "requirements.txt")}
    sources["runtime.json"] = json.dumps(runtime).encode("utf-8")
    payloads = []
    for name, contents in sources.items():
        encoded = base64.b64encode(contents).decode("ascii")
        payloads.append(f"base64 -d > {APP_DIR}/{name} <<'PAYLOAD'\n{encoded}\nPAYLOAD")

    return f"""#!/bin/bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
exec > >(tee -a /var/log/cs528-hw9-reporter-startup.log) 2>&1
exec 9>/run/lock/cs528-hw9-reporter.lock
flock 9
install -d -m 755 {APP_DIR}
if [ ! -x {APP_DIR}/.venv/bin/python ]; then
    apt-get -o DPkg::Lock::Timeout=120 update
    apt-get -o DPkg::Lock::Timeout=120 install -y python3-venv ca-certificates
    python3 -m venv {APP_DIR}/.venv
fi
{chr(10).join(payloads)}
if ! id -u hw9app >/dev/null 2>&1; then
    useradd --system --no-create-home --shell /usr/sbin/nologin hw9app
fi
{APP_DIR}/.venv/bin/python -m pip install --disable-pip-version-check -r {APP_DIR}/requirements.txt
cat > /etc/systemd/system/{REPORTER_UNIT}.service <<'UNIT'
[Unit]
Description=CS 528 HW-9 country reporter
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=0

[Service]
User=hw9app
WorkingDirectory={APP_DIR}
Environment=PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
ExecStart={APP_DIR}/.venv/bin/python {APP_DIR}/subscriber.py
Restart=on-failure
RestartSec=5
TimeoutStopSec=60
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable {REPORTER_UNIT}.service
systemctl restart {REPORTER_UNIT}.service
"""


def configure_ssh(lab, network):
    description = f"CS 528 HW-9 support SSH ({lab.prefix})"
    # The targeted deny rule takes precedence over the default VPC's public SSH allow rule.
    rules = (("iap-ssh", 900, "allow", "35.235.240.0/20"),
             ("deny-ssh", 901, "deny", "0.0.0.0/0"))
    for suffix, priority, action, source in rules:
        name = f"{lab.prefix}-{suffix}"
        rule = lab.cloud_json("compute", "firewall-rules", "describe", name, allow_missing=True)
        if rule is None:
            lab.cloud("compute", "firewall-rules", "create", name, f"--network={network}",
                      "--direction=INGRESS", f"--priority={priority}", f"--action={action.upper()}", "--rules=tcp:22",
                      f"--source-ranges={source}", f"--target-tags={lab.vm_tag}",
                      f"--description={description}")
        elif (rule.get("description") != description or not rule["network"].endswith("/" + network)
              or rule.get("sourceRanges") != [source] or rule.get("targetTags") != [lab.vm_tag]
              or rule.get("priority") != priority or rule.get("disabled")
              or rule.get("direction") != "INGRESS"
              or rule.get({"allow": "allowed", "deny": "denied"}[action]) != [
                  {"IPProtocol": "tcp", "ports": ["22"]}]):
            raise RuntimeError(f"Firewall rule {name} differs from the HW-9 settings.")


def configure_reporter_identity(lab, directory):
    display_name = "CS 528 HW-9 country reporter"
    accounts = lab.cloud_json("iam", "service-accounts", "list", f"--filter=email={lab.reporter_account}")
    if not accounts:
        lab.cloud("iam", "service-accounts", "create", lab.reporter_account.split("@")[0],
                  f"--display-name={display_name}")
    elif accounts[0].get("displayName") != display_name or accounts[0].get("disabled"):
        raise RuntimeError(f"Service account {lab.reporter_account} cannot be reused.")

    member = f"--member=serviceAccount:{lab.reporter_account}"
    condition = directory / "reporter-audit-condition.json"
    save_json(condition, dict(
        title=f"{lab.prefix}-reporter-audit",
        expression=f"resource.name.startsWith('projects/_/buckets/{lab.bucket}/objects/"
                   f"{lab.audit_object.rsplit('/', 1)[0]}/')",
    ))
    lab.cloud("pubsub", "subscriptions", "add-iam-policy-binding", lab.subscription,
              member, "--role=roles/pubsub.subscriber", "--format=none")
    lab.cloud("storage", "buckets", "add-iam-policy-binding", f"gs://{lab.bucket}",
              member, "--role=roles/storage.objectUser", f"--condition-from-file={condition}",
              "--format=none")


def ensure_vm(lab, role, network, subnet, *, startup=None):
    name = lab.vm(role)
    zone = f"--zone={lab.zone}"
    email = lab.reporter_account if role == "reporter" else None
    instance = lab.cloud_json("compute", "instances", "describe", name, zone, allow_missing=True)
    startup_flag = [f"--metadata-from-file=startup-script={startup}"] if startup else []
    if instance is None:
        print(f"Creating {name} in {lab.zone}...", flush=True)
        image = ("--image-family=debian-12", "--image-project=debian-cloud") if email else (
            "--image-family=ubuntu-2404-lts-amd64", "--image-project=ubuntu-os-cloud")
        identity = [f"--service-account={email}", "--scopes=cloud-platform"] if email else [
            "--no-service-account", "--no-scopes"]
        lab.cloud("compute", "instances", "create", name, zone, *image, *identity, *startup_flag,
                  "--machine-type=e2-micro", "--boot-disk-size=10GB", "--boot-disk-type=pd-standard",
                  f"--network={network}", f"--subnet={subnet}", f"--tags={lab.vm_tag}",
                  f"--labels=assignment={ASSIGNMENT},role={role}", timeout=360)
        return False

    labels = instance.get("labels", {})
    interface = instance["networkInterfaces"][0]
    emails = [item["email"] for item in instance.get("serviceAccounts", [])]
    if (labels.get("assignment") != ASSIGNMENT or labels.get("role") != role
            or emails != ([email] if email else []) or lab.vm_tag not in instance.get("tags", {}).get("items", [])
            or not interface["network"].endswith("/" + network)
            or not interface["subnetwork"].endswith("/" + subnet)):
        raise RuntimeError(f"VM {name} differs from the HW-9 settings.")

    metadata = {entry["key"]: entry.get("value") for entry in instance.get("metadata", {}).get("items", [])}
    changed = startup is not None and metadata.get("startup-script") != startup.read_text(encoding="utf-8")
    if changed:
        lab.cloud("compute", "instances", "add-metadata", name, zone, *startup_flag)
    if instance["status"] == "TERMINATED":
        lab.cloud("compute", "instances", "start", name, zone, timeout=360)
        return False
    print(f"Reusing {name} ({instance['status']}).", flush=True)
    return changed


def wait_for_ssh(lab, role, command, *, seconds=420):
    deadline = time.monotonic() + seconds
    detail = ""
    while time.monotonic() < deadline:
        try:
            result = lab.ssh(role, command, check=False, timeout=25)
            if result.returncode == 0:
                return result.stdout
            detail = result.stderr.strip() or result.stdout.strip()
        except subprocess.TimeoutExpired:
            detail = "SSH timed out."
        time.sleep(6)
    raise RuntimeError(f"{lab.vm(role)} did not become ready. {detail}")


def setup_vms(lab, client_binary):
    client_binary = client_binary.resolve(strict=True)
    with client_binary.open("rb") as stream:
        header = stream.read(20)
    if header[:5] != b"\x7fELF\x02" or header[18:20] != b"\x3e\x00":
        raise ValueError("Supply the instructor's x86-64 Linux http-client binary.")

    subscription = lab.cloud_json("pubsub", "subscriptions", "describe", lab.subscription)
    if subscription["topic"] != lab.runtime["topicPath"]:
        raise RuntimeError("The reporter subscription points to a different topic than the GKE runtime.")
    cluster = lab.cloud_json("container", "clusters", "describe", f"{lab.prefix}-gke",
                             f"--location={lab.region}")
    network = cluster["network"].rsplit("/", 1)[-1]
    subnet = cluster["subnetwork"].rsplit("/", 1)[-1]

    directory = lab.kubeconfig.parent / f"{lab.project}-{lab.prefix}-vm-setup"
    directory.mkdir(exist_ok=True)
    startup = directory / "reporter-startup.sh"
    startup.write_text(reporter_startup(lab), encoding="utf-8", newline="\n")
    # Use a controlled upload name for the Linux executable.
    staged_binary = directory / "http-client"
    if client_binary != staged_binary:
        shutil.copyfile(client_binary, staged_binary)

    lab.cloud("services", "enable", "iap.googleapis.com", "--format=none")
    configure_ssh(lab, network)
    configure_reporter_identity(lab, directory)
    reporter_updated = ensure_vm(lab, "reporter", network, subnet, startup=startup)
    ensure_vm(lab, "client", network, subnet)

    print("Waiting for the client VM's IAP SSH connection...", flush=True)
    wait_for_ssh(lab, "client", "true")
    remote = f"/tmp/{lab.prefix}-http-client-{uuid4().hex}"
    lab.scp(staged_binary, f"{lab.vm('client')}:{remote}")
    lab.ssh("client", f"sudo install -D -m 0755 {remote} {APP_DIR}/http-client")
    help_output = lab.ssh("client", f"{APP_DIR}/http-client --help").stdout
    (directory / "http-client-help.txt").write_text(help_output, encoding="utf-8")

    print("Waiting for the reporter's systemd service...", flush=True)
    if reporter_updated:
        wait_for_ssh(lab, "reporter", "true")
        lab.ssh("reporter", "sudo google_metadata_script_runner startup", timeout=480)
    wait_for_ssh(lab, "reporter", f"sudo systemctl is-active {REPORTER_UNIT}.service")
    print(f"Ready on Compute Engine: {lab.vm('reporter')} and {lab.vm('client')} in {lab.zone}.")
    print(f"GKE endpoint {lab.url}")


def json_lines(text):
    return [json.loads(line) for line in text.splitlines() if line.strip().startswith("{")]


def wait_for_records(read, matches, description, *, seconds=90):
    deadline = time.monotonic() + seconds
    while True:
        records = read()
        if matches(records):
            return records
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Timed out verifying {description}.")
        time.sleep(4)


def curl_check(lab, directory, name, method, path, expected, *, country=None, data=None, severity=None):
    curl = executable("curl")
    headers = directory / f"{name}.headers"
    body = directory / f"{name}.body"
    args = ["--head"] if method == "HEAD" else ["--request", method]
    if country:
        args += ["--header", f"X-country: {country}"]
    if data is not None:
        args += ["--header", "Content-Type: application/json", "--data-binary", json.dumps(data)]

    url = f"{lab.url}/{path}"
    result = run([curl, "--http1.1", "--silent", "--show-error", "--connect-timeout", "10",
                  "--max-time", "35", "--dump-header", str(headers), "--output", str(body),
                  "--write-out", "%{http_code}", *args, url], timeout=45)
    status = int(result.stdout.strip())
    request_ids = re.findall(r"^X-Request-Id:[ \t]*(\S+)", headers.read_text(encoding="utf-8"),
                             re.MULTILINE | re.IGNORECASE)
    if status != expected or len(request_ids) != 1:
        raise RuntimeError(f"curl {method} {url} returned HTTP {status}. See {headers}.")
    print(f"curl {method:7} {url} -> HTTP {status}  X-Request-Id {request_ids[0]}", flush=True)
    return dict(method=method, url=url, status=status, event_id=request_ids[0], severity=severity)


def verify_http(lab, *, http_only=False):
    directory = evidence_dir("curl")
    print(f"Writing curl evidence to {directory}", flush=True)
    sample = lab.object_prefix + "0.html"
    missing = lab.object_prefix + f"hw9-missing-{uuid4().hex}.html"
    checks = [
        curl_check(lab, directory, "get", "GET", sample, 200),
        curl_check(lab, directory, "post", "POST", "", 200, data={"filename": sample}),
        curl_check(lab, directory, "missing", "GET", missing, 404, severity="WARNING"),
    ]
    downloaded = (directory / "get.body").read_bytes()
    if not downloaded.startswith(b"<!DOCTYPE html>") or downloaded != (directory / "post.body").read_bytes():
        raise RuntimeError("GET and POST did not return the same dataset HTML.")

    for method in UNSUPPORTED:
        checks.append(curl_check(lab, directory, method.lower(), method, sample, 501, severity="ERROR"))
    if not http_only:
        denied = curl_check(lab, directory, "iran", "GET", sample, 400, country="Iran", severity="CRITICAL")
        checks.append(denied)
    save_json(directory / "http-results.json", checks)

    expected = {item["event_id"]: (item["status"], item["severity"]) for item in checks if item["severity"]}
    log_name = f"projects/{lab.project}/logs/{lab.runtime['logName']}"
    cloud_logs = wait_for_records(
        lambda: lab.cloud_json("logging", "read", f"logName={log_name}", "--freshness=10m", "--limit=200"),
        lambda entries: expected.items() <= {
            entry.get("jsonPayload", {}).get("event_id"): (
                entry.get("jsonPayload", {}).get("status"), entry.get("severity"))
            for entry in entries
        }.items(),
        "Cloud Logging request IDs and severities",
    )
    hits = [entry for entry in cloud_logs if entry.get("jsonPayload", {}).get("event_id") in expected]
    save_json(directory / "cloud-logging.json", hits)
    print(f"Cloud Logging matched {len(expected)} HTTP error request IDs and severities.")

    if not http_only:
        command = f"sudo journalctl -u {REPORTER_UNIT}.service --no-pager -o cat -n 400"
        reports = wait_for_records(lambda: json_lines(lab.ssh("reporter", command, timeout=30).stdout),
                                  lambda entries: any(entry.get("event_id") == denied["event_id"]
                                      and entry.get("country") == "Iran"
                                      and entry.get("status") == 400
                                      and entry.get("severity") == "WARNING" for entry in entries),
                                  "the simulated Iran denial on the reporter VM's stdout")
        report = next(entry for entry in reports if entry.get("event_id") == denied["event_id"]
                      and entry.get("severity") == "WARNING")
        save_json(directory / "reporter-stdout.json", report)
        print(f"Reporter stdout on {lab.vm('reporter')} (matched by request ID)")
        print(json.dumps(report, ensure_ascii=False))


def client_responses(lines):
    """Parse the supplied binary's verbose output using the HW-4 response contract."""
    responses, current = [], None
    for line in lines:
        request = re.match(r"^Requesting\s+(\S+)\s+from\s+(\S+)\s+(\d+)", line)
        if request:
            current = dict(filename=request[1].lstrip("/"), status=None, event_id=None, body_valid=False)
            responses.append(current)
        elif current is not None:
            status = re.match(r"^(\d{3})\s+", line)
            event = re.match(r"^x-request-id:\s*(\S+)", line, re.I)
            if status:
                current["status"] = int(status[1])
            elif event:
                current["event_id"] = event[1]
            elif line.startswith(("b'", 'b"')):
                try:
                    body = ast.literal_eval(line.strip())
                except (ValueError, SyntaxError):
                    continue
                current["body_valid"] = isinstance(body, bytes) and body.startswith(
                    b"<!DOCTYPE html>" if current["status"] == 200 else b"Permission denied.")
    return responses


def read_audit(lab):
    uri = f"gs://{lab.bucket}/{lab.audit_object}"
    result = lab.cloud("storage", "cat", uri, check=False)
    if not result.returncode:
        return json_lines(result.stdout)
    if is_missing(result.stderr):
        return []
    raise RuntimeError(result.stderr.strip())


def run_client(lab, requests, max_index):
    directory = evidence_dir("client")
    remote = f"/tmp/{lab.prefix}-{directory.name}"
    args = [f"{APP_DIR}/http-client", "-d", lab.ip, "-b", "none", "-w", lab.object_prefix.strip("/"),
            "-n", str(requests), "-i", str(max_index), "-p", str(lab.port), "-r", "0", "-t", "60", "-v"]
    script = directory / "run-client.sh"
    script.write_text(f"""#!/bin/bash
{shlex.join(args)} > {remote}.stdout.txt 2> {remote}.stderr.txt
result=$?
gzip -f {remote}.stdout.txt || exit 1
exit "$result"
""", encoding="utf-8", newline="\n")
    save_json(directory / "command.json", dict(vm=lab.vm("client"), zone=lab.zone, arguments=args))
    print(f"Running on {lab.vm('client')} ({lab.zone}) against {lab.url}", flush=True)
    print(shlex.join(args), flush=True)
    lab.scp(script, f"{lab.vm('client')}:{remote}.sh")
    result = lab.ssh("client", f"bash {remote}.sh", check=False, timeout=1200)
    for extension in ("stdout.txt.gz", "stderr.txt"):
        lab.scp(f"{lab.vm('client')}:{remote}.{extension}", directory / f"client.{extension}")

    with gzip.open(directory / "client.stdout.txt.gz", "rt", encoding="utf-8", errors="replace") as stream:
        responses = client_responses(stream)
    save_json(directory / "responses.json", responses)
    counts = Counter(str(record["status"]) for record in responses)
    successes = {record["filename"] for record in responses if record["status"] == 200 and record["body_valid"]}
    denials = {record["event_id"]: record["filename"] for record in responses if record["status"] == 400}
    event_ids = {record["event_id"] for record in responses if record["event_id"]}
    verified = (
        result.returncode == 0 and len(responses) == len(event_ids) == requests
        and len(successes) >= DISTINCT_TARGET
        and all(record["status"] in (200, 400) and record["body_valid"] for record in responses)
    )
    matched = []
    if verified and denials:
        def audit_matches(entries):
            ids = Counter(entry.get("event_id") for entry in entries)
            return denials.items() <= {
                entry["event_id"]: entry.get("filename") for entry in entries
                if ids[entry.get("event_id")] == 1 and entry.get("event_type") == "forbidden_request"
                and entry.get("status") == 400 and entry.get("country")
            }.items()

        try:
            entries = wait_for_records(lambda: read_audit(lab), audit_matches, "client country-denial audit entries")
        except RuntimeError as error:
            print(error, flush=True)
            verified = False
        else:
            matched = [entry for entry in entries if entry.get("event_id") in denials]
            save_json(directory / "reporter-audit.json", matched)
    summary = dict(vm=lab.vm("client"), zone=lab.zone, endpoint=lab.url, requests=requests,
                   responses=len(responses), distinctFilesServed=len(successes), statusCounts=dict(counts),
                   denialsVerified=len(matched), exitCode=result.returncode, passed=verified)
    save_json(directory / "summary.json", summary)
    print(json.dumps(summary, indent=2))
    print(f"Client evidence {directory}")
    if not verified:
        raise RuntimeError("Client verification failed. Review the saved summary and stdout/stderr.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    vms = commands.add_parser("vms", help="create or reuse the client and reporter Compute Engine VMs")
    vms.add_argument("--client-binary", type=Path, default=ROOT.parent / "HW-4" / "http-client")
    verify = commands.add_parser("verify", help="verify curl, Cloud Logging, and reporter evidence")
    verify.add_argument("--http-only", action="store_true", help="run the HTTP and Cloud Logging checks")
    client = commands.add_parser("client", help="run and verify the supplied client on its VM")
    client.add_argument("--requests", type=int, default=350)
    client.add_argument("--max-file-index", type=int, default=11999)
    args = parser.parse_args()
    if args.action == "client" and (args.requests < DISTINCT_TARGET or args.max_file_index < DISTINCT_TARGET - 1):
        parser.error(f"Use enough requests and object indices for {DISTINCT_TARGET} distinct downloads.")

    try:
        lab = Lab()
        if args.action == "vms":
            setup_vms(lab, args.client_binary)
        elif args.action == "verify":
            verify_http(lab, http_only=args.http_only)
        else:
            run_client(lab, args.requests, args.max_file_index)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"HW-9: {error}\n")


if __name__ == "__main__":
    main()
