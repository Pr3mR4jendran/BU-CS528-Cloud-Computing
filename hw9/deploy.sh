#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'USAGE'
Usage: bash deploy.sh preflight | build | up | status

Set HW9_PROJECT_ID and HW9_BUCKET to the course project and dataset bucket.
Optional: HW9_REGION (us-central1), HW9_NETWORK (default),
          HW9_SUBNETWORK (network default), HW9_PREFIX (cs528-hw9),
          HW9_OBJECT_PREFIX (pages).

preflight checks the project, billing, network, and dataset.
build publishes the image. up also provisions GKE and starts the web server.
status shows the Deployment, Pods, and Service after up.
USAGE
}

fail() {
    printf 'HW-9: %s\n' "$*" >&2
    exit 1
}

case "${1:-}" in
    -h|--help) usage; exit 0 ;;
    preflight|build|up|status) action="$1" ;;
    *) usage >&2; exit 2 ;;
esac
[[ $# == 1 ]] || fail "Pass one action. See --help."

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

project="${HW9_PROJECT_ID:?Set HW9_PROJECT_ID to the course project ID}"
bucket="${HW9_BUCKET:?Set HW9_BUCKET to the existing dataset bucket name}"
region="${HW9_REGION:-us-central1}"
network="${HW9_NETWORK:-default}"
subnetwork="${HW9_SUBNETWORK:-}"
prefix="${HW9_PREFIX:-cs528-hw9}"
object_prefix="${HW9_OBJECT_PREFIX:-pages}"
object_prefix="${object_prefix%/}"

[[ $project =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] || fail "Invalid project ID."
[[ $bucket =~ ^[a-z0-9][a-z0-9._-]+[a-z0-9]$ ]] || fail "Set HW9_BUCKET to a bucket name."
[[ $region =~ ^[a-z]+(-[a-z0-9]+)+$ ]] || fail "Set HW9_REGION to a region such as us-central1."
[[ $prefix =~ ^[a-z][a-z0-9-]{2,21}[a-z0-9]$ ]] || fail "HW9_PREFIX needs 4–23 lowercase letters, digits, or hyphens."
[[ $object_prefix =~ ^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$ ]] || fail "Set HW9_OBJECT_PREFIX to a dataset directory."
case "/$object_prefix/" in
    */../*|*/./*) fail "Use the dataset's object prefix without dot segments." ;;
esac

cluster="$prefix-gke"
repository="$prefix-images"
namespace="$prefix"
app="web"
config_map="web-runtime"
topic="$prefix-forbidden"
subscription="$prefix-reporter"
log_name="$prefix-http"
node_account="$prefix-nodes"
web_account="$prefix-web"
node_email="$node_account@$project.iam.gserviceaccount.com"
web_email="$web_account@$project.iam.gserviceaccount.com"
image_path="$region-docker.pkg.dev/$project/$repository/$app"
assignment_label="assignment=cs528-hw9"
sample="$object_prefix/0.html"

need() {
    command -v "$1" >/dev/null || fail "Install $1 and ensure it is on PATH."
}

cloud() {
    gcloud --quiet --project="$project" "$@"
}

cloud_value() {
    cloud "$@" | tr -d '\r'
}

preflight() {
    local lifecycle billing uniform_access
    [[ -n "$(cloud_value auth list --filter='status:ACTIVE' --format='value(account)')" ]] ||
        fail "Sign in with gcloud auth login."
    lifecycle="$(cloud_value projects describe "$project" --format='value(lifecycleState)')"
    [[ $lifecycle == ACTIVE ]] || fail "Project $project is not active."
    billing="$(cloud_value billing projects describe "$project" --format='value(billingEnabled)')"
    [[ ${billing,,} == true ]] || fail "Enable billing on $project."
    cloud compute networks describe "$network" --format='none'
    if [[ -n $subnetwork ]]; then
        cloud compute networks subnets describe "$subnetwork" --region="$region" --format='none'
    fi
    uniform_access="$(cloud_value storage buckets describe "gs://$bucket" --format='value(uniform_bucket_level_access)')"
    [[ ${uniform_access,,} == true ]] || fail "The dataset bucket needs uniform bucket-level access for the prefix IAM condition."
    cloud storage objects describe "gs://$bucket/$sample" --format='none'
    printf 'Preflight passed for %s in %s. Found gs://%s/%s.\n' "$project" "$region" "$bucket" "$sample"
}

build_image() {
    local repo_info build_identity source_hash tagged_image digest
    if repo_info="$(cloud_value artifacts repositories describe "$repository" --location="$region" \
        --format='value(format,labels.assignment)' 2>/dev/null)"; then
        [[ $repo_info == $'DOCKER\tcs528-hw9' ]] || fail "Choose an HW9_PREFIX with an unused Artifact Registry repository name."
    else
        cloud artifacts repositories create "$repository" --location="$region" \
            --repository-format=docker --immutable-tags --labels="$assignment_label"
    fi

    source_hash="$(sha256sum Dockerfile requirements.txt server.py service.py .dockerignore | sha256sum)"
    tagged_image="$image_path:source-${source_hash:0:20}"
    if digest="$(cloud_value artifacts docker images describe "$tagged_image" \
        --format='value(image_summary.digest)' 2>/dev/null)" && [[ -n $digest ]]; then
        printf 'Reusing %s\n' "$tagged_image"
    else
        build_identity="$(cloud_value builds get-default-service-account --region="$region" \
            --format='value(serviceAccountEmail)')"
        build_identity="${build_identity##*/}"
        [[ $build_identity == *@* ]] || fail "Cloud Build did not report a default build service account."
        cloud artifacts repositories add-iam-policy-binding "$repository" --location="$region" \
            --member="serviceAccount:$build_identity" --role=roles/artifactregistry.writer --format='none'
        cloud builds submit --region="$region" --tag="$tagged_image" .
        digest="$(cloud_value artifacts docker images describe "$tagged_image" --format='value(image_summary.digest)')"
    fi

    [[ $digest =~ ^sha256:[a-f0-9]{64}$ ]] || fail "Artifact Registry did not return a valid image digest."
    image="$image_path@$digest"
    printf 'Image %s\n' "$image"
}

create_account() {
    local name="$1" display_name="$2" existing_display_name
    if existing_display_name="$(cloud_value iam service-accounts describe "$name@$project.iam.gserviceaccount.com" \
        --format='value(displayName)' 2>/dev/null)"; then
        [[ $existing_display_name == "$display_name" ]] || fail "Choose an HW9_PREFIX with unused IAM service account names."
    else
        cloud iam service-accounts create "$name" --display-name="$display_name"
    fi
}

prepare_identities() {
    local subscription_topic bucket_condition
    if ! cloud pubsub topics describe "$topic" --format='none' >/dev/null 2>&1; then
        cloud pubsub topics create "$topic" --labels="$assignment_label"
    fi
    if subscription_topic="$(cloud_value pubsub subscriptions describe "$subscription" --format='value(topic)' 2>/dev/null)"; then
        [[ $subscription_topic == "projects/$project/topics/$topic" ]] ||
            fail "Subscription $subscription belongs to another topic. Choose an unused HW9_PREFIX."
    else
        cloud pubsub subscriptions create "$subscription" --topic="$topic" --labels="$assignment_label"
    fi

    create_account "$node_account" "CS 528 HW-9 GKE nodes"
    create_account "$web_account" "CS 528 HW-9 web server"
    cloud projects add-iam-policy-binding "$project" --member="serviceAccount:$node_email" \
        --role=roles/container.defaultNodeServiceAccount --condition=None --format='none'
    cloud artifacts repositories add-iam-policy-binding "$repository" --location="$region" \
        --member="serviceAccount:$node_email" --role=roles/artifactregistry.reader --format='none'

    bucket_condition="title=$prefix-dataset,expression=resource.name.startsWith('projects/_/buckets/$bucket/objects/$object_prefix/')"
    cloud storage buckets add-iam-policy-binding "gs://$bucket" --member="serviceAccount:$web_email" \
        --role=roles/storage.objectViewer --condition="$bucket_condition" --format='none'
    cloud pubsub topics add-iam-policy-binding "$topic" --member="serviceAccount:$web_email" \
        --role=roles/pubsub.publisher --format='none'
    cloud projects add-iam-policy-binding "$project" --member="serviceAccount:$web_email" \
        --role=roles/logging.logWriter --condition=None --format='none'
}

ensure_cluster() {
    local cluster_info
    local -a network_flags=(--network="$network")
    if cluster_info="$(cloud_value container clusters describe "$cluster" --location="$region" \
        --format='value(autopilot.enabled,resourceLabels.assignment)' 2>/dev/null)"; then
        [[ ${cluster_info,,} == $'true\tcs528-hw9' ]] || fail "Choose an HW9_PREFIX with an unused GKE cluster name."
        printf 'Reusing cluster %s\n' "$cluster"
    else
        if [[ -n $subnetwork ]]; then
            network_flags+=(--subnetwork="$subnetwork")
        fi
        cloud container clusters create-auto "$cluster" --location="$region" "${network_flags[@]}" \
            --service-account="$node_email" --labels="$assignment_label"
    fi
}

link_workload_identity() {
    local pool delay output status
    pool="$(cloud_value container clusters describe "$cluster" --location="$region" \
        --format='value(workloadIdentityConfig.workloadPool)')"
    [[ $pool == "$project.svc.id.goog" ]] || fail "Cluster $cluster did not report the expected GKE workload identity pool."

    for delay in 2 4 8 0; do
        if output="$(cloud iam service-accounts add-iam-policy-binding "$web_email" \
            --member="serviceAccount:$pool[$namespace/$app]" \
            --role=roles/iam.workloadIdentityUser --condition=None --format='none' 2>&1)"; then
            [[ -z $output ]] || printf '%s\n' "$output"
            return 0
        else
            status=$?
        fi

        if [[ $output != *"Identity Pool does not exist"* || $delay == 0 ]]; then
            printf '%s\n' "$output" >&2
            return "$status"
        fi
        printf 'Waiting for the GKE workload identity pool to become available.\n' >&2
        sleep "$delay"
    done
}

configure_kubeconfig() {
    local kubeconfig_path
    mkdir -p .hw9
    kubeconfig_path="$PWD/.hw9/$project-$region-$prefix.kubeconfig"
    case "$OSTYPE" in
        msys*|cygwin*) kubeconfig_path="$(cygpath -am "$kubeconfig_path")" ;;
    esac
    export KUBECONFIG="$kubeconfig_path"
}

connect_cluster() {
    cloud container clusters get-credentials "$cluster" --location="$region"
}

kubectl_command() {
    # Preserve paths in Kubernetes patches without changing the gcloud launcher environment.
    MSYS2_ARG_CONV_EXCL='*' MSYS_NO_PATHCONV=1 kubectl "$@"
}

kube() {
    kubectl_command --namespace="$namespace" "$@"
}

deploy_web() {
    local runtime config_hash deployment_patch ip http_status
    local service_patch='{"metadata":{"annotations":{"cloud.google.com/l4-rbs":"enabled"}}}'

    kubectl_command create namespace "$namespace" --dry-run=client -o json | kubectl_command apply -f -
    kube create serviceaccount "$app" --dry-run=client -o json | kube apply -f -
    kube annotate serviceaccount "$app" "iam.gke.io/gcp-service-account=$web_email" --overwrite

    runtime="$(cat <<JSON
{
  "projectId": "$project",
  "bucketName": "$bucket",
  "objectPrefix": "$object_prefix/",
  "topicPath": "projects/$project/topics/$topic",
  "logName": "$log_name",
  "port": 8080
}
JSON
)"
    config_hash="$(printf '%s' "$runtime" | sha256sum)"
    kube create configmap "$config_map" --from-literal="runtime.json=$runtime" \
        --dry-run=client -o json | kube apply -f -

    deployment_patch="$(cat <<JSON
[
  {"op":"add","path":"/spec/template/metadata/annotations","value":{"cs528/runtime-sha256":"${config_hash%% *}"}},
  {"op":"add","path":"/spec/template/spec/serviceAccountName","value":"$app"},
  {"op":"add","path":"/spec/template/spec/volumes","value":[{"name":"runtime","configMap":{"name":"$config_map"}}]},
  {"op":"add","path":"/spec/template/spec/containers/0/volumeMounts","value":[{"name":"runtime","mountPath":"/etc/cs528","readOnly":true}]},
  {"op":"add","path":"/spec/template/spec/containers/0/readinessProbe","value":{"httpGet":{"path":"/healthz","port":8080}}},
  {"op":"add","path":"/spec/template/spec/containers/0/resources","value":{"requests":{"cpu":"250m","memory":"512Mi","ephemeral-storage":"512Mi"}}}
]
JSON
)"
    kube create deployment "$app" --image="$image" --replicas=1 --port=8080 --dry-run=client -o json |
        kube patch --local -f - --type=json --patch="$deployment_patch" -o json |
        kube apply -f -
    kube rollout status "deployment/$app" --timeout=10m

    kube create service loadbalancer "$app" --tcp=80:8080 --dry-run=client -o json |
        kube patch --local -f - --type=merge --patch="$service_patch" -o json |
        kube apply -f -
    kube wait --for="jsonpath={.status.loadBalancer.ingress}" "service/$app" --timeout=10m
    ip="$(kube get "service/$app" -o 'jsonpath={.status.loadBalancer.ingress[0].ip}' | tr -d '\r')"
    [[ -n $ip ]] || fail "The LoadBalancer Service did not publish an IP address."
    printf 'GKE endpoint http://%s\n' "$ip"
    http_status="$(curl --fail --silent --show-error --retry 12 --retry-delay 5 --retry-all-errors \
        --max-time 20 --output /dev/null --write-out '%{http_code}' "http://$ip/$sample")"
    [[ $http_status == 200 ]] || fail "Sample GET returned HTTP $http_status."
    printf 'Dataset smoke test HTTP %s\n' "$http_status"
    printf 'Pub/Sub subscription projects/%s/subscriptions/%s\n' "$project" "$subscription"
    printf 'Kubeconfig %s\n' "$KUBECONFIG"
}

need gcloud
case "$action" in
    preflight)
        preflight
        ;;
    build)
        need sha256sum
        preflight
        cloud services enable artifactregistry.googleapis.com cloudbuild.googleapis.com --format='none'
        build_image
        ;;
    up)
        need sha256sum
        need kubectl
        need gke-gcloud-auth-plugin
        need curl
        preflight
        cloud services enable artifactregistry.googleapis.com cloudbuild.googleapis.com compute.googleapis.com \
            container.googleapis.com iam.googleapis.com iamcredentials.googleapis.com logging.googleapis.com \
            pubsub.googleapis.com storage.googleapis.com --format='none'
        build_image
        prepare_identities
        configure_kubeconfig
        ensure_cluster
        link_workload_identity
        connect_cluster
        deploy_web
        ;;
    status)
        need kubectl
        need gke-gcloud-auth-plugin
        configure_kubeconfig
        connect_cluster
        kube get deployments,pods,services
        ;;
esac
