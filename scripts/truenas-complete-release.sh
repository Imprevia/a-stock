# Ordinary full-release readbacks. Sourced by deploy-truenas-k3s.sh.

ordinary_release_revision() {
  helm list --all --namespace "$NAMESPACE" --filter "^${RELEASE_NAME}$" --output json | python3 -c '
import json, re, sys
items = json.load(sys.stdin)
if not isinstance(items, list):
    raise SystemExit(1)
if not items:
    print("absent")
    raise SystemExit(0)
if len(items) != 1 or not isinstance(items[0], dict):
    raise SystemExit(1)
release = items[0]
revision = str(release.get("revision", ""))
if (release.get("name") != sys.argv[1] or release.get("namespace") != sys.argv[2]
        or not re.fullmatch(r"[1-9][0-9]*", revision)):
    raise SystemExit(1)
print(revision)
if release.get("status") != "deployed":
    raise SystemExit(1)
' "$RELEASE_NAME" "$NAMESPACE"
}

ordinary_effective_values() {
  local chart
  chart="$(mktemp -d "$TMP_DIR/effective-values.XXXXXX")" || return 1
  cp -R "$OPERATION_CHART_DIR/." "$chart" || return 1
  chmod u+w "$chart/templates" || return 1
  printf '%s\n' 'apiVersion: v1' 'kind: ConfigMap' 'metadata:' '  name: effective-values' 'data:' '  values: {{ mustToJson .Values | quote }}' \
    > "$chart/templates/release-effective-values-private.yaml" || return 1
  helm template "$RELEASE_NAME" "$chart" --namespace "$NAMESPACE" \
    --kube-version "$TARGET_KUBERNETES_VERSION" -f "$VALUES_FILE" \
    --set "image.repository=$DEPLOY_IMAGE_REPOSITORY" --set "image.tag=$DEPLOY_IMAGE_TAG" \
    --set component=all --show-only templates/release-effective-values-private.yaml | python3 -c '
import json, sys, yaml
value = yaml.safe_load(sys.stdin)
print(json.dumps(json.loads(value["data"]["values"]), sort_keys=True))'
}

ordinary_candidate_tag_absent() {
  remote "set -eu
rows=\$(sudo -n k3s ctr --namespace k8s.io images ls)
printf '%s\\n' \"\$rows\" | awk -v image='$IMAGE' '\$1 == image {found=1} END {exit found}'"
}

ordinary_image_config_digest() {
  local digest="$1"
  remote "sudo -n k3s ctr --namespace k8s.io content get '$digest'" | python3 -c '
import hashlib, json, re, sys
raw = sys.stdin.buffer.read()
if "sha256:" + hashlib.sha256(raw).hexdigest() != sys.argv[1]:
    raise SystemExit(1)
value = json.loads(raw)["config"]["digest"]
if not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
    raise SystemExit(1)
print(value)
' "$digest"
}

ordinary_runtime_pod() {
  local image="$1" digest="$2" config_digest
  config_digest="$(ordinary_image_config_digest "$digest")" || return 1
  verify_frozen_runtime_image "${image%:*}" "${image##*:}" "$digest" "$config_digest"
}

ordinary_snapshot() {
  local snapshot="$1" packet image
  mkdir -p "$snapshot" || return 1
  ordinary_release_revision > "$snapshot/revision" || return 1
  capture_preserved_resource_identities "$(<"$TMP_DIR/ordinary-candidate")" secrets > "$snapshot/expected-secrets" || return 1
  if [[ "$(<"$snapshot/revision")" == absent ]]; then
    # A retained database may outlive the Helm release. Its absence must be
    # proved before treating release absence as a fresh installation.
    local residue resource_args
    residue="$(kubectl get statefulset,service,deployment,pvc,ingress --namespace "$NAMESPACE" \
      -l "app.kubernetes.io/instance=$RELEASE_NAME" -o name)" || return 1
    [[ -z "$residue" ]] || return 1
    resource_args="$(python3 - "$TMP_DIR/ordinary-candidate" <<'PY'
import re, sys, yaml
kinds = {"Deployment", "StatefulSet", "Service", "PersistentVolumeClaim", "Ingress"}
with open(sys.argv[1]) as stream:
    for item in yaml.safe_load_all(stream):
        if item and item.get("kind") in kinds:
            name = item["metadata"]["name"]
            if not re.fullmatch(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?", name):
                raise SystemExit(1)
            print(item["kind"].lower() + "/" + name)
PY
)" || return 1
    local -a exact_resources=()
    mapfile -t exact_resources <<< "$resource_args"
    ((${#exact_resources[@]} >= 5)) || return 1
    residue="$(kubectl get "${exact_resources[@]}" --namespace "$NAMESPACE" --ignore-not-found -o name)" || return 1
    [[ -z "$residue" ]] || return 1
    return 0
  fi
  local revision
  revision="$(<"$snapshot/revision")"
  helm get manifest "$RELEASE_NAME" --namespace "$NAMESPACE" --revision "$revision" > "$snapshot/stored" || return 1
  helm get hooks "$RELEASE_NAME" --namespace "$NAMESPACE" --revision "$revision" > "$snapshot/hooks" || return 1
  helm get values "$RELEASE_NAME" --all --namespace "$NAMESPACE" --revision "$revision" -o json > "$snapshot/values" || return 1
  printf '%s\n---\n%s\n' "$(<"$snapshot/stored")" "$(<"$snapshot/hooks")" > "$snapshot/packet" || return 1
  packet="$(<"$snapshot/packet")"
  require_render_has_no_cronjob 'complete stored release and hooks' "$packet" || return 1
  kubectl get deployment,statefulset,service,pvc,ingress --namespace "$NAMESPACE" \
    -l "app.kubernetes.io/instance=$RELEASE_NAME" -o yaml | python3 "$PACKET_VALIDATOR" compare-complete-live-release \
    --desired "$snapshot/stored" --release-name "$RELEASE_NAME" --namespace "$NAMESPACE" || return 1
  verify_live_database_contract >/dev/null || return 1
  capture_preserved_resource_identities "$packet" release > "$snapshot/identities" || return 1
  awk -F '\t' '$1 == "secret" {print; found=1} END {if (!found) exit 1}' \
    "$snapshot/identities" > "$snapshot/secrets" || return 1
  image="$(python3 - "$snapshot/stored" <<'PY'
import re, sys, yaml
with open(sys.argv[1]) as stream:
    images = [container["image"] for doc in yaml.safe_load_all(stream)
              if doc and doc.get("kind") == "Deployment"
              for container in doc["spec"]["template"]["spec"]["containers"]
              if container.get("name") == "dashboard"]
if len(images) != 1 or not re.fullmatch(r"[a-zA-Z0-9_.:/-]+:[a-zA-Z0-9_.-]+", images[0]):
    raise SystemExit(1)
print(images[0])
PY
)" || return 1
  printf '%s\n' "$image" > "$snapshot/image" || return 1
  local digest pod
  digest="$(capture_containerd_image_digest "$image")" || return 1
  pod="$(ordinary_runtime_pod "$image" "$digest")" || return 1
  [[ -n "$pod" ]] || return 1
  printf '%s\n' "$digest" > "$snapshot/digest" || return 1
  printf '%s\n' "$pod" > "$snapshot/pod" || return 1
  kubectl --request-timeout=20s exec -i --namespace "$NAMESPACE" "$pod" -c dashboard -- python -B - image \
    < "$ORDINARY_ALEMBIC" > "$snapshot/migrations" || return 1
  kubectl --request-timeout=20s exec -i --namespace "$NAMESPACE" "$pod" -c dashboard -- python -B - db \
    < "$ORDINARY_ALEMBIC" > "$snapshot/db" || return 1
  verify_exact_containerd_image_digest "$image" "$digest" || return 1
  [[ "$(ordinary_runtime_pod "$image" "$digest")" == "$pod" ]] || return 1
  [[ "$(ordinary_release_revision)" == "$revision" ]]
}

ordinary_choose_path() {
  local before="$TMP_DIR/ordinary-before" comparison migration
  if [[ "$(<"$before/revision")" == absent ]]; then
    ORDINARY_PATH=first_install
    return 0
  fi
  comparison="$(python3 "$PACKET_VALIDATOR" compare-application-images-only \
    --current "$before/packet" --desired "$TMP_DIR/ordinary-candidate" \
    --current-values "$before/values" --desired-values "$TMP_DIR/ordinary-values" \
    --release-name "$RELEASE_NAME" --namespace "$NAMESPACE")" || return 1
  migration="$(python3 "$ORDINARY_ALEMBIC" classify --current "$before/migrations" \
    --candidate "$TMP_DIR/ordinary-migrations" --db "$before/db")" || return 1
  migration="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["status"])' <<< "$migration")" || return 1
  case "$migration:$comparison" in
    same:image-only) ORDINARY_PATH=image_only ;;
    forward:*) ORDINARY_PATH=migration ;;
    same:other) ORDINARY_PATH=configuration ;;
    *) return 1 ;;
  esac
}

ordinary_acceptance() {
  local status="$1" check
  shift
  for check in "$@"; do ORDINARY_ACCEPTANCE+=(--acceptance "$check=$status"); done
}

ordinary_verify_published() {
  local before="$TMP_DIR/ordinary-before" after="$TMP_DIR/ordinary-after"
  if ! ordinary_snapshot "$after"; then
    ordinary_acceptance unknown stored_release live_release ready_pod postgres alembic pvc secret jobs cronjobs
    return 1
  fi
  ordinary_acceptance passed live_release postgres
  if [[ "$(<"$after/revision")" != "$ORDINARY_REVISION" ]] || ! \
    python3 "$PACKET_VALIDATOR" compare-release-exact --current "$after/packet" \
      --desired "$TMP_DIR/ordinary-candidate"; then
    ordinary_acceptance failed stored_release
    return 1
  fi
  if [[ "$(<"$after/image")" != "$IMAGE" || "$(<"$after/digest")" != "$FROZEN_IMAGE_DIGEST" ]]; then
    ordinary_acceptance failed ready_pod
    return 1
  fi
  ordinary_acceptance passed ready_pod
  if ! cmp -s "$after/migrations" "$TMP_DIR/ordinary-migrations" || ! \
    python3 "$ORDINARY_ALEMBIC" classify --current "$after/migrations" \
      --candidate "$TMP_DIR/ordinary-migrations" --db "$after/db" >/dev/null; then
    ordinary_acceptance failed alembic
    return 1
  fi
  ordinary_acceptance passed alembic
  if ! python3 - "$after/values" "$TMP_DIR/ordinary-values" <<'PY'
import json, sys

def canonical(path):
    with open(path) as stream:
        return json.dumps(json.load(stream), sort_keys=True)

if canonical(sys.argv[1]) != canonical(sys.argv[2]):
    raise SystemExit(1)
PY
  then
    ordinary_acceptance failed stored_release
    return 1
  fi
  ordinary_acceptance passed stored_release
  local prior_secrets
  if ! cmp -s "$after/secrets" "$before/expected-secrets"; then
    ordinary_acceptance failed secret
    return 1
  fi
  if [[ -f "$before/secrets" ]]; then
    if ! prior_secrets="$(capture_preserved_resource_identities "$(<"$before/packet")" secrets)" || \
      [[ "$prior_secrets" != "$(<"$before/secrets")" ]]; then
      ordinary_acceptance failed secret
      return 1
    fi
  fi
  ordinary_acceptance passed secret
  if [[ -f "$before/identities" ]] && ! cmp -s \
    <(awk -F '\t' '$1 == "pvc"' "$before/identities") \
    <(awk -F '\t' '$1 == "pvc"' "$after/identities"); then
    ordinary_acceptance failed pvc
    return 1
  fi
  ordinary_acceptance passed pvc
  if ! require_all_application_cronjobs_absent 'full release acceptance'; then
    ordinary_acceptance failed cronjobs
    return 1
  fi
  ordinary_acceptance passed cronjobs
  if ! require_namespace_jobs_absent 'full release acceptance'; then
    ordinary_acceptance failed jobs
    return 1
  fi
  ordinary_acceptance passed jobs
}

ordinary_before_helm() {
  local revision render identities before="$TMP_DIR/ordinary-before"
  ORDINARY_REASON=drift_before_write
  assert_clean_worktree
  verify_reviewed_deploy_source
  if [[ -f "$before/identities" ]]; then
    identities="$(capture_preserved_resource_identities "$(<"$before/packet")" release)" \
      || die 'could not read preserved resource identities before write'
    [[ "$identities" == "$(<"$before/identities")" ]] || die 'preserved resource identity drifted before write'
  fi
  identities="$(capture_preserved_resource_identities "$(<"$TMP_DIR/ordinary-candidate")" secrets)" \
    || die 'could not read candidate Secret identities before write'
  [[ "$identities" == "$(<"$before/expected-secrets")" ]] || die 'candidate Secret identity drifted before write'
  [[ "$(sha256sum "$VALUES_FILE")" == "$ORDINARY_VALUES_HASH" ]] || die 'frozen values bytes drifted'
  verify_generic_deploy_precondition
  require_namespace_jobs_absent 'full release Helm precondition' || die 'namespace Jobs drifted before write'
  render="$(render_release_packet "$OPERATION_CHART_DIR" "$VALUES_FILE" "" "$TARGET_KUBERNETES_VERSION" \
    "$RELEASE_NAME" "$NAMESPACE" --set "image.repository=$DEPLOY_IMAGE_REPOSITORY" \
    --set "image.tag=$DEPLOY_IMAGE_TAG" --set component=all)" || die 'frozen release packet cannot render'
  [[ "$(sha256_text "$render")" == "$GENERIC_RENDER_SHA256" ]] || die 'frozen release packet drifted'
  verify_exact_containerd_image_digest "$IMAGE" "$FROZEN_IMAGE_DIGEST" || die 'candidate image drifted before write'
  revision="$(ordinary_release_revision)" || die 'could not verify Helm revision before write'
  [[ "$revision" == "$ORDINARY_REVISION" ]] || die 'unexpected Helm revision before write'
  ORDINARY_REASON=helm_write_failed
  ORDINARY_WRITE_STATE=unknown
}

ordinary_observe_failed_helm() {
  # An atomic rollback can itself create a revision. Report the observed number
  # without treating a successful status read as proof of the requested update.
  ORDINARY_REVISION="$(ordinary_release_revision)" || true
}

ordinary_after_helm() {
  local expected=1
  if [[ "$ORDINARY_REVISION" != absent ]]; then expected=$((ORDINARY_REVISION + 1)); fi
  ORDINARY_REVISION="$(ordinary_release_revision)" || return 1
  [[ "$ORDINARY_REVISION" == "$expected" ]] || return 1
  ORDINARY_WRITE_STATE=written
  ORDINARY_REASON=release_readback_failed
}

ordinary_verify_http() {
  local lan="${DEPLOY_LAN_BASE_URL:-}" port
  if [[ -z "$lan" ]]; then
    port="$(python3 - "$TMP_DIR/ordinary-candidate" <<'PY'
import sys, yaml
with open(sys.argv[1]) as stream:
    services = [item for item in yaml.safe_load_all(stream) if item and item.get("kind") == "Service"
                and item["spec"].get("type") == "NodePort"]
if len(services) == 1:
    ports = services[0]["spec"]["ports"]
    if len(ports) != 1 or not isinstance(ports[0].get("nodePort"), int):
        raise SystemExit(1)
    print(ports[0]["nodePort"])
elif services:
    raise SystemExit(1)
PY
)" || return 1
    if [[ -n "$port" ]]; then
      lan="http://${TRUENAS_HOST}:${port}"
    else
      lan="http://${INGRESS_HOST}:${TRUENAS_INGRESS_PORT}"
    fi
  fi
  ORDINARY_HTTP_EVIDENCE="$TMP_DIR/ordinary-http.json"
  python3 "$ORDINARY_SCRIPT_DIR/truenas-release-http.py" --lan-base-url "$lan" \
    --tailscale-base-url "${DEPLOY_TAILSCALE_BASE_URL:-}" > "$ORDINARY_HTTP_EVIDENCE"
}
