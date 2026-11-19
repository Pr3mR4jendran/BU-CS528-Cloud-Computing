# CS 528 HW-8

The regional external passthrough Network Load Balancer distributes TCP connections on port 8080 to two Debian 12 web VMs in different zones. Each VM belongs to a zonal unmanaged instance group and runs the HW-4 Storage-backed Python server. The server reads its zone from instance metadata and adds `X-Backend-Zone` to its HTTP responses. A separate reporter VM subscribes to denials from both servers.

The web VMs and reporter have private interfaces. Cloud NAT provides outbound access for bootstrap. The ingress rules allow the workstation's public IPv4 address to reach the web port, Google's probers to reach `/healthz`, and IAP to reach SSH. The regional HTTP health check uses a five-second interval, a two-second timeout, and thresholds of two. Both instance groups are active whenever their servers are healthy.

## Configuration

Use Python 3.10 or newer and an authenticated Google Cloud CLI. The deployment identity needs access to check project billing, create Compute Engine, Pub/Sub and IAM resources, and update the dataset bucket and project IAM policies. For SSH diagnostics it also needs IAP tunnel access and permission to log in to the instances.

For a fresh checkout, copy `config.example.json` to `config.json` and fill in the project, account, HW-2 bucket, and workstation address. The dataset bucket must use uniform bucket-level access so the runtime accounts can get prefix-scoped permissions. Find the public IPv4 address from the same network or VPN you will use to run the client.

```powershell
curl.exe --ipv4 --noproxy '*' --fail --silent --show-error https://api.ipify.org
```

## Deploy and verify

Run these PowerShell commands from the assignment source directory. Wait for `READY` before running verification. Creating the VMs, NAT, and load balancer starts Google Cloud usage charges.

```powershell
py -3 .\deploy.py plan
py -3 .\deploy.py up
py -3 .\deploy.py verify
```

`plan` previews the resources locally. `up` enables any required project APIs that are missing, creates the HW-8 resources, and waits for both backends to pass their health checks. VM startup scripts install the pinned Python dependencies and enable each service in systemd. Debian package downloads use IPv4, and the startup script backs off and retries package installation when it fails. The local deployment driver and client use Python's standard library.

`verify` checks for a successful sample download from both zones through the load balancer. It then sends one simulated denial and matches its request ID to the reporter's audit record in Cloud Storage. The saved deployment state lists the VM names, zones, frontend URL, and resource names. Logs from provisioning and verification go into timestamped directories under `evidence`.

## Run the client

```powershell
$hw8 = Get-Content -LiteralPath '.\state.json' -Raw | ConvertFrom-Json
py -3 .\client.py $hw8.loadBalancerUrl --prefix $hw8.config.objectPrefix --index 0 --country 'United States' --count 20
```

The client prints each result and saves JSONL evidence with request start and completion times, status, zone, request ID, bytes received, latency, and errors. It opens a new connection each second. A connection timeout can overlap a later request, so the JSONL records are in completion order. Use the sequence number or request start time to reconstruct send order.

Use `--max-index` instead of `--index` to draw from the dataset range. Repeat `--country` to sample from multiple values, and set `--seed` to reproduce the selection.

```powershell
py -3 .\client.py $hw8.loadBalancerUrl --prefix $hw8.config.objectPrefix --max-index $hw8.config.maxFileIndex --country 'United States' --country 'Canada' --count 20 --seed 0
```

## Measure failover and recovery

Run the experiment from the allowed workstation after verification. The target zone defaults to the first zone in `state.json`.

```powershell
py -3 .\failover.py --zone us-central1-a
```

The runner keeps a one-request-per-second sample stream open across the entire trial. It checks 120 baseline requests, stops only the selected web service over IAP, and waits for an unhealthy backend state and 15 consecutive successful responses from the surviving zone. It then starts the service, confirms the first successful response from the recovered zone and the healthy state, and collects 60 more samples. A guest timer restores the service after two minutes if the workstation disconnects.

Each transition has a 60-second deadline. On timeout the runner stops sending test requests, runs bounded `curl` diagnostics, and restores the selected service if it was stopped. Its timestamped evidence folder contains the raw request stream, VM-side stop/start timestamps, load balancer health polls and probe logs, and a summary for completed trials. The summary adjusts for workstation clock offset using the target backend's HTTP Date headers and computes response shares from full HTTP 200 downloads.

## Generate the report

Install ReportLab locally to rebuild the PDF. Pass the GitHub link to the published `hw-8` source folder and the author name. Use `--bu-id` to include a BU ID in the PDF and `--evidence` to select a specific run. The generator uses the latest completed trial by default.

```powershell
py -3 -m pip install reportlab
py -3 .\report.py --source-url $sourceUrl --author $author
```

The PDF is written to `output/pdf/CS528-HW8-Report.pdf`.

## Diagnostics and teardown

```powershell
py -3 .\deploy.py status
curl.exe --noproxy '*' --max-time 5 -i "$($hw8.loadBalancerUrl)/healthz"
```

If health checks stall during startup, inspect the VM's startup output. Use `$hw8.servers[0]`, `$hw8.servers[1]`, or `$hw8.reporter` to select the VM.

```powershell
$hw8 = Get-Content -LiteralPath '.\state.json' -Raw | ConvertFrom-Json
$vm = $hw8.servers[0]
gcloud.cmd compute instances get-serial-port-output $vm.name "--zone=$($vm.zone)" "--project=$($hw8.config.projectId)" "--account=$($hw8.config.account)" --port=1
gcloud.cmd compute ssh $vm.name "--zone=$($vm.zone)" "--project=$($hw8.config.projectId)" "--account=$($hw8.config.account)" --tunnel-through-iap '--command=sudo journalctl -u cs528-hw8-server.service --no-pager -n 30'
```

For the reporter, use `cs528-hw8-reporter.service` in the journal command. If initial package installation failed, rerun the startup script on the affected VM using `sudo google_metadata_script_runner startup` over IAP, then rerun `up`. Rerunning `up` with the same configuration resumes the tracked deployment.

If the workstation's public IPv4 address changes during the run, update the HW-8 client firewall rule.

```powershell
$publicIp = curl.exe --ipv4 --noproxy '*' --fail --silent --show-error https://api.ipify.org
if ($LASTEXITCODE -ne 0 -or -not $publicIp) { throw 'Could not determine the public IPv4 address.' }
gcloud.cmd compute firewall-rules update $hw8.clientFirewall "--source-ranges=$($publicIp.Trim())/32" "--project=$($hw8.config.projectId)" "--account=$($hw8.config.account)"
```

When the deployment is finished, run the ownership-checked teardown. It removes the tracked HW-8 infrastructure and grants, exports the audit data before deleting its run-specific object, and checks that the dataset sample remains available. Keep the state file until teardown succeeds.

```powershell
py -3 .\deploy.py down
```

Keep `config.json`, `state.json`, and raw evidence private. The example config and source files are sufficient to reproduce the deployment.
