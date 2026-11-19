"""Resource names, gcloud arguments, and VM startup scripts for HW-8."""

from dataclasses import dataclass
import base64
import ipaddress
import json
from pathlib import Path
import re

from http_contract import ZONE_NAME, dataset_prefix

ROOT = Path(__file__).resolve().parent
# IPv4 probes for a regional external passthrough Network Load Balancer
# with instance group backends and a regional (non-legacy) health check.
HEALTH_PROBERS = "35.191.0.0/16,209.85.204.0/22"
IAP_PROBERS = "35.235.240.0/20"
WEB_UNIT = "cs528-hw8-server.service"
REPORTER_UNIT = "cs528-hw8-reporter.service"


def read_config(path):
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(config, dict):
        raise ValueError("Configuration must be a JSON object.")
    return validate_config(config)


def validate_config(config):
    patterns = {
        "projectId": r"[a-z][a-z0-9-]{4,28}[a-z0-9]",
        "account": r"[A-Za-z0-9_.+\-]+@[A-Za-z0-9.\-]+",
        "bucketName": r"[a-z0-9][a-z0-9_.-]+[a-z0-9]",
        "region": r"[a-z][a-z0-9-]*[0-9]",
        "machineType": r"[a-z0-9-]+",
    }
    for key, pattern in patterns.items():
        if not isinstance(config.get(key), str) or not re.fullmatch(pattern, config[key]):
            raise ValueError(f"Set a valid {key} in the configuration.")
    zones = config.get("zones")
    if (not isinstance(zones, list) or len(zones) != 2
            or not all(isinstance(zone, str) and ZONE_NAME.fullmatch(zone)
                       and zone.rsplit("-", 1)[0] == config["region"] for zone in zones)
            or zones[0] == zones[1]):
        raise ValueError("Specify two distinct zones in the configured region.")
    dataset_prefix(config.get("objectPrefix"))
    if type(config.get("maxFileIndex")) is not int or config["maxFileIndex"] < 0:
        raise ValueError("maxFileIndex must be a nonnegative integer.")
    if type(config.get("port")) is not int or not 1024 <= config["port"] <= 65535:
        raise ValueError("Use an application port between 1024 and 65535.")
    if not isinstance(config.get("clientIp"), str):
        raise ValueError("Set clientIp to the workstation's public IPv4 address.")
    try:
        client_ip = ipaddress.IPv4Address(config["clientIp"])
    except ipaddress.AddressValueError as error:
        raise ValueError("Set clientIp to the workstation's public IPv4 address.") from error
    if not client_ip.is_global or client_ip.is_multicast:
        raise ValueError("clientIp must be a public unicast IPv4 address.")
    return config


@dataclass(frozen=True)
class Resource:
    collection: tuple[str, ...]
    name: str
    scope: tuple[str, ...] = ()
    options: tuple[str, ...] = ()
    ownership: str = "description"
    lookup_name: str = ""
    delete_options: tuple[str, ...] = ()
    create_type: tuple[str, ...] = ()

    def command(self, action):
        if action == "create":
            return [*self.collection, action, *self.create_type, self.name, *self.scope, *self.options]
        options = self.delete_options if action == "delete" else ()
        return [*self.collection, action, self.lookup_name or self.name, *self.scope, *options]

    @property
    def kind(self):
        return " ".join(self.collection)


@dataclass(frozen=True)
class Machine:
    name: str
    zone: str
    group: str = ""

    @property
    def zone_flag(self):
        return f"--zone={self.zone}"


class Topology:
    def __init__(self, config, run_id):
        self.config = config
        self.run_id = run_id
        self.prefix = f"cs528-hw8-{run_id}"
        self.description = f"CS528 HW8 deployment {run_id}"
        self.labels = f"assignment=cs528-hw8,hw8_run={run_id}"
        self.region_flag = f"--region={config['region']}"
        self.servers = tuple(Machine(f"{self.prefix}-web-{index}", zone,
                                     f"{self.prefix}-group-{index}")
                             for index, zone in enumerate(config["zones"], 1))
        self.reporter = Machine(f"{self.prefix}-reporter", config["zones"][0])
        self.network = f"{self.prefix}-vpc"
        self.subnet = f"{self.prefix}-subnet"
        self.router = f"{self.prefix}-router"
        self.nat = f"{self.prefix}-nat"
        self.address = f"{self.prefix}-ip"
        self.health_check = f"{self.prefix}-health"
        self.backend_service = f"{self.prefix}-backends"
        self.forwarding_rule = f"{self.prefix}-forward"
        self.client_firewall = f"{self.prefix}-client"
        self.topic = f"{self.prefix}-denials"
        self.subscription = f"{self.prefix}-reporting"
        self.server_account = f"{self.prefix}-web"
        self.reporter_account = f"{self.prefix}-reporter"
        self.audit_prefix = f"hw8-logs/{run_id}/"
        self.audit_object = f"{self.audit_prefix}forbidden-requests.jsonl"
        self.log_name = f"{self.prefix}-http"
        self.bootstrap_dir = ROOT / "evidence" / f"bootstrap-{run_id}"
        self.base, self.compute, self.load_balancer = self.resources()

    def email(self, account):
        return f"{account}@{self.config['projectId']}.iam.gserviceaccount.com"

    @property
    def bucket_uri(self):
        return f"gs://{self.config['bucketName']}"

    @property
    def audit_uri(self):
        return f"{self.bucket_uri}/{self.audit_object}"

    @property
    def sample_uri(self):
        return f"{self.bucket_uri}/{self.config['objectPrefix']}0.html"

    def resources(self):
        config = self.config
        marker = f"--description={self.description}"
        labels = f"--labels={self.labels}"
        region = (self.region_flag,)
        base = [
            Resource(("iam", "service-accounts"), account,
                     options=(marker, f"--display-name=HW-8 {role}"),
                     lookup_name=self.email(account))
            for account, role in ((self.server_account, "web"), (self.reporter_account, "reporter"))
        ]
        base.extend([
            Resource(("compute", "networks"), self.network,
                     options=(marker, "--subnet-mode=custom")),
            Resource(("compute", "networks", "subnets"), self.subnet, region,
                     (marker, f"--network={self.network}", "--range=10.58.0.0/24",
                      "--enable-private-ip-google-access")),
            Resource(("compute", "routers"), self.router, region,
                     (marker, f"--network={self.network}")),
            Resource(("compute", "routers", "nats"), self.nat,
                     (*region, f"--router={self.router}"),
                     ("--nat-all-subnet-ip-ranges", "--auto-allocate-nat-external-ips"),
                     ownership="router"),
        ])
        web_tag, admin_tag = f"{self.prefix}-web", f"{self.prefix}-ssh"
        for name, sources, port, tag in (
            (self.client_firewall, f"{config['clientIp']}/32", config["port"], web_tag),
            (f"{self.prefix}-probes", HEALTH_PROBERS, config["port"], web_tag),
            (f"{self.prefix}-iap", IAP_PROBERS, 22, admin_tag),
        ):
            base.append(Resource(("compute", "firewall-rules"), name, options=(
                marker, f"--network={self.network}", "--direction=INGRESS",
                f"--allow=tcp:{port}", f"--source-ranges={sources}", f"--target-tags={tag}",
            )))
        base.extend([
            Resource(("compute", "addresses"), self.address, region,
                     (marker, "--network-tier=PREMIUM")),
            Resource(("compute", "health-checks"), self.health_check, region,
                     (marker, f"--port={config['port']}", "--request-path=/healthz",
                      "--check-interval=5s", "--timeout=2s", "--healthy-threshold=2",
                      "--unhealthy-threshold=2", "--enable-logging"), create_type=("http",)),
            Resource(("pubsub", "topics"), self.topic, options=(labels,), ownership="label"),
            Resource(("pubsub", "subscriptions"), self.subscription, options=(
                labels, f"--topic={self.topic}", "--ack-deadline=60", "--message-retention-duration=1d",
            ), ownership="label"),
        ])
        compute = []
        for vm in (*self.servers, self.reporter):
            role = "server" if vm.group else "reporter"
            account = self.server_account if vm.group else self.reporter_account
            tags = f"{admin_tag},{web_tag}" if vm.group else admin_tag
            compute.extend([
                Resource(("compute", "disks"), vm.name, (vm.zone_flag,),
                         ("--image-family=debian-12", "--image-project=debian-cloud",
                          "--size=10GB", "--type=pd-standard", labels), ownership="label"),
                Resource(("compute", "instances"), vm.name, (vm.zone_flag,),
                         (marker, labels, f"--machine-type={config['machineType']}",
                          f"--subnet={self.subnet}", "--no-address",
                          f"--disk=name={vm.name},boot=yes,auto-delete=no",
                          f"--service-account={self.email(account)}", "--scopes=cloud-platform",
                          f"--tags={tags}", "--metadata=block-project-ssh-keys=TRUE",
                          f"--metadata-from-file=startup-script={self.bootstrap_dir / (role + '.sh')}"),
                         delete_options=("--keep-disks=all",)),
            ])
            if vm.group:
                compute.append(Resource(("compute", "instance-groups", "unmanaged"),
                                        vm.group, (vm.zone_flag,), (marker,)))
        backend_service = Resource(("compute", "backend-services"), self.backend_service, region, (
            marker, "--load-balancing-scheme=EXTERNAL", "--protocol=TCP",
            "--session-affinity=NONE", f"--health-checks={self.health_check}",
            f"--health-checks-region={config['region']}",
        ))
        forwarding_rule = Resource(("compute", "forwarding-rules"), self.forwarding_rule, region, (
            marker, "--load-balancing-scheme=EXTERNAL", "--ip-protocol=TCP", "--network-tier=PREMIUM",
            f"--ports={config['port']}", f"--address={self.address}",
            f"--backend-service={self.backend_service}",
        ))
        return base, compute, [backend_service, forwarding_rule]

    def runtime(self):
        config = self.config
        project = config["projectId"]
        return {key: config[key] for key in ("projectId", "bucketName", "objectPrefix", "port")} | {
            "topicPath": f"projects/{project}/topics/{self.topic}",
            "subscriptionPath": f"projects/{project}/subscriptions/{self.subscription}",
            "auditObject": self.audit_object,
            "logName": self.log_name,
        }


def startup_script(files, runtime, program, unit, description):
    target = "/opt/cs528-hw8"
    payloads = {name: (ROOT / name).read_bytes() for name in files}
    payloads["runtime.json"] = json.dumps(runtime).encode("utf-8")
    lines = [
        "#!/bin/bash",
        "set -euo pipefail",
        "export DEBIAN_FRONTEND=noninteractive",
        "exec > >(tee -a /var/log/cs528-hw8-startup.log) 2>&1",
        f"install -d -m 755 {target}",
        f"cd {target}",
    ]
    for name, contents in payloads.items():
        encoded = base64.b64encode(contents).decode("ascii")
        lines.append(f"printf '%s' '{encoded}' | base64 -d > {name}")
    lines.extend([
        "if [ ! -f .dependencies-installed ]; then",
        "    apt=(apt-get -o Acquire::ForceIPv4=true -o Acquire::Retries=2 -o Acquire::https::Timeout=15)",
        "    for attempt in 1 2 3 4; do",
        '        if "${apt[@]}" -o APT::Update::Error-Mode=any update &&',
        '           "${apt[@]}" install -y --no-install-recommends python3-venv ca-certificates curl; then',
        "            break",
        "        fi",
        '        if [ "$attempt" -eq 4 ]; then',
        "            printf '%s\\n' 'Debian package installation failed after four attempts.' >&2",
        "            exit 1",
        "        fi",
        '        sleep "$((attempt * 15))"',
        "    done",
        "    python3 -m venv .venv",
        "    .venv/bin/python -m pip install --disable-pip-version-check --retries 5 -r requirements.txt",
        "    touch .dependencies-installed",
        "fi",
        "if ! id -u hw8app >/dev/null 2>&1; then",
        "    useradd --system --no-create-home --shell /usr/sbin/nologin hw8app",
        "fi",
        f"cat > /etc/systemd/system/{unit} <<'HW8_UNIT'",
        "[Unit]",
        f"Description={description}",
        "Wants=network-online.target",
        "After=network-online.target",
        "[Service]",
        "User=hw8app",
        f"WorkingDirectory={target}",
        "Environment=PYTHONUNBUFFERED=1",
        f"ExecStart={target}/.venv/bin/python {target}/{program}",
        "Restart=on-failure",
        "RestartSec=5",
        "TimeoutStopSec=60",
        "NoNewPrivileges=true",
        "PrivateTmp=true",
        "ProtectSystem=strict",
        "ProtectHome=true",
        "[Install]",
        "WantedBy=multi-user.target",
        "HW8_UNIT",
        "systemctl daemon-reload",
        f"systemctl enable --now {unit}",
        "",
    ])
    return "\n".join(lines)


def startup_scripts(topology):
    runtime = topology.runtime()
    return {
        "server.sh": startup_script(("server.py", "service.py", "http_contract.py", "requirements.txt"),
                                    runtime, "server.py", WEB_UNIT, "CS528 HW-8 web server"),
        "reporter.sh": startup_script(("subscriber.py", "audit.py", "requirements.txt"),
                                      runtime, "subscriber.py", REPORTER_UNIT, "CS528 HW-8 reporter"),
    }
