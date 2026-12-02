#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Digest-pinned Kubernetes conformance campaign for Elastic EP issue #35376.
# Each scenario creates an independent three-allocation cluster (2 GPUs per
# allocation by default), so a completed scenario is a durable resume point.

set -Eeuo pipefail

readonly REVISED_M1_SHA="fac58ef11de0fc12c139a4d08332400403592656"
readonly APP="sglang-elastic-ep-35376"

SGLANG_IMAGE="${SGLANG_IMAGE:-}"
EXPECTED_IMAGE_ID="${EXPECTED_IMAGE_ID:-}"
EXPECTED_CANDIDATE_SHA="${EXPECTED_CANDIDATE_SHA:-$REVISED_M1_SHA}"
EXPECTED_MILESTONE="${EXPECTED_MILESTONE:-m1}"
EXPECTED_VALIDATION_REVISION="${EXPECTED_VALIDATION_REVISION:-}"
NAMESPACE_PREFIX="${NAMESPACE_PREFIX:-sglang-elastic-ep-35376}"
MODEL="${MODEL:-deepseek-ai/DeepSeek-V2-Lite-Chat}"
MODEL_REVISION="${MODEL_REVISION:-85864749cd611b4353ce1decdb286193298f64c7}"
GPU_RESOURCE_KEY="${GPU_RESOURCE_KEY:-nvidia.com/gpu}"
GPU_RESOURCE_COUNT="${GPU_RESOURCE_COUNT:-2}"
RDMA_RESOURCE_KEY="${RDMA_RESOURCE_KEY:-}"
RDMA_RESOURCE_COUNT="${RDMA_RESOURCE_COUNT:-1}"
UCX_TLS="${UCX_TLS:-}"
UCX_NET_DEVICES="${UCX_NET_DEVICES:-}"
MOONCAKE_IB_DEVICE="${MOONCAKE_IB_DEVICE:-}"
SGLANG_TCP_STORE_PORT="${SGLANG_TCP_STORE_PORT:-29600}"
HF_TOKEN_SECRET_NAME="${HF_TOKEN_SECRET_NAME:-}"
HF_CACHE_PVC="${HF_CACHE_PVC:-}"
IMAGE_PULL_SECRET="${IMAGE_PULL_SECRET:-}"
NODE_SELECTOR_KEY="${NODE_SELECTOR_KEY:-}"
NODE_SELECTOR_VALUE="${NODE_SELECTOR_VALUE:-}"
SCENARIOS="${SCENARIOS:-m1-tail,m1-non-tail,m1-partial-tail,m1-partial-non-tail}"
STARTUP_TIMEOUT_SECONDS="${STARTUP_TIMEOUT_SECONDS:-1800}"
RECOVERY_TIMEOUT_SECONDS="${RECOVERY_TIMEOUT_SECONDS:-1200}"
REQUEST_TIMEOUT_SECONDS="${REQUEST_TIMEOUT_SECONDS:-180}"
POD_ACTIVE_DEADLINE_SECONDS="${POD_ACTIVE_DEADLINE_SECONDS:-7200}"
CLEANUP_TIMEOUT_SECONDS="${CLEANUP_TIMEOUT_SECONDS:-300}"
KEEP_RESOURCES="${KEEP_RESOURCES:-false}"
LOCAL_PORT="${LOCAL_PORT:-21000}"
RUN_ID="${RUN_ID:-$(date -u +%Y%m%dt%H%M%Sz)}"
readonly ARTIFACT_ROOT="$(pwd -P)/sglang-35376-validation-artifacts"
readonly EVIDENCE_DIR="$ARTIFACT_ROOT/evidence-$RUN_ID"

VERDICT="INCONCLUSIVE"
VERDICT_REASON="campaign did not complete"
CURRENT_SCENARIO="preflight"
CURRENT_NAMESPACE=""
CURRENT_SCENARIO_DIR=""
PORT_FORWARD_PID=""
IMPLEMENTATION_PHASE=false
FINALIZED=false
CLEANUP_STATUS="NOT_STARTED"
FAILURE_COMMAND=""
FAILURE_LINE=""
FAILURE_EXIT_CODE=""

EVENT_LOG="$EVIDENCE_DIR/events.log"
STAGE_LOG="$EVIDENCE_DIR/stages.tsv"
RESULTS_FILE="$EVIDENCE_DIR/results.tsv"

prepare_artifact_root() {
  local current_dir target_parent target_name runner_source
  current_dir="$(pwd -P)"
  target_parent="$(dirname "$ARTIFACT_ROOT")"
  target_name="$(basename "$ARTIFACT_ROOT")"
  if [[ "$target_parent" != "$current_dir" || \
        "$target_name" != sglang-35376-validation-artifacts ]]; then
    printf 'Refusing unsafe artifact root: %s\n' "$ARTIFACT_ROOT" >&2
    return 1
  fi
  if [[ -e "$ARTIFACT_ROOT" || -L "$ARTIFACT_ROOT" ]]; then
    rm -rf -- "$ARTIFACT_ROOT"
  fi
  mkdir -p "$EVIDENCE_DIR"
  touch "$ARTIFACT_ROOT/.sglang-35376-artifact-root"
  touch "$EVENT_LOG" "$STAGE_LOG" "$RESULTS_FILE"
  runner_source="${BASH_SOURCE[0]:-stdin}"
  printf '%s\n' "$runner_source" > "$ARTIFACT_ROOT/runner-source.txt"
  if [[ -r "$runner_source" ]]; then
    cp -- "$runner_source" \
      "$ARTIFACT_ROOT/run_elastic_ep_allocation_replacement_k8s.sh"
    if [[ "$(dirname "$runner_source")" == . && \
          "$(basename "$runner_source")" == .sglang-35376-runner.tmp ]]; then
      rm -f -- "$runner_source"
    fi
  fi
}

emit() {
  local level="$1"
  shift
  local line="[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $level: $*"
  printf '%s\n' "$line" | tee -a "$EVENT_LOG"
}

mark_stage() {
  local scenario="$1" stage="$2" status="$3" detail="${4:-}"
  printf '%s\t%s\t%s\t%s\t%s\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$scenario" "$stage" "$status" "$detail" \
    >> "$STAGE_LOG"
  emit INFO "scenario=$scenario stage=$stage status=$status $detail"
}

die() {
  FAILURE_COMMAND="${BASH_COMMAND:-}"
  FAILURE_LINE="${BASH_LINENO[0]:-0}"
  FAILURE_EXIT_CODE=1
  VERDICT_REASON="$*"
  if [[ "$IMPLEMENTATION_PHASE" == true ]]; then
    VERDICT="NO"
  else
    VERDICT="INCONCLUSIVE"
  fi
  emit FAILURE "$*"
  exit 1
}

require_command() {
  command -v "$1" >/dev/null 2>&1 || die "required command not found: $1"
}

kube() {
  kubectl --request-timeout=30s "$@"
}

api() {
  local method="$1" path="$2" body="${3:-}" output="${4:-/dev/stdout}"
  local status rc
  local -a args=(-sS --retry 2 --retry-all-errors --max-time "$REQUEST_TIMEOUT_SECONDS" -X "$method")
  if [[ -n "$body" ]]; then
    args+=(-H 'Content-Type: application/json' --data "$body")
  fi
  set +e
  status="$(curl "${args[@]}" -o "$output" -w '%{http_code}' \
    "http://127.0.0.1:${LOCAL_PORT}${path}" 2>"${output}.stderr")"
  rc=$?
  set -e
  printf '%s\n' "$status" > "${output}.status"
  if [[ "$output" != /dev/stdout ]]; then
    jq -nc \
      --arg time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
      --arg method "$method" --arg path "$path" --arg status "$status" \
      --argjson curl_exit "$rc" \
      '{time:$time,method:$method,path:$path,http_status:$status,curl_exit:$curl_exit}' \
      >> "$EVIDENCE_DIR/http-requests.jsonl"
  fi
  [[ "$rc" -eq 0 && "$status" =~ ^2[0-9][0-9]$ ]]
}

stop_port_forward() {
  if [[ -n "$PORT_FORWARD_PID" ]]; then
    kill "$PORT_FORWARD_PID" 2>/dev/null || true
    wait "$PORT_FORWARD_PID" 2>/dev/null || true
    PORT_FORWARD_PID=""
  fi
}

cleanup_namespace() {
  stop_port_forward
  [[ -n "$CURRENT_NAMESPACE" ]] || return 0
  if [[ "$KEEP_RESOURCES" == true ]]; then
    CLEANUP_STATUS="RESOURCES_RETAINED"
    emit WARNING "preserving namespace=$CURRENT_NAMESPACE because KEEP_RESOURCES=true"
    return 0
  fi
  emit INFO "deleting and verifying namespace=$CURRENT_NAMESPACE"
  kube delete namespace "$CURRENT_NAMESPACE" --wait=true \
    --timeout="${CLEANUP_TIMEOUT_SECONDS}s" \
    > "$EVIDENCE_DIR/${CURRENT_NAMESPACE}.cleanup.txt" 2>&1 || {
      CLEANUP_STATUS="CLEANUP_FAILED"
      return 1
    }
  if kube get namespace "$CURRENT_NAMESPACE" >/dev/null 2>&1; then
    CLEANUP_STATUS="CLEANUP_FAILED"
    emit FAILURE "namespace still exists after cleanup: $CURRENT_NAMESPACE"
    return 1
  fi
  CLEANUP_STATUS="VERIFIED_DELETED"
  emit INFO "cleanup verified namespace=$CURRENT_NAMESPACE"
}

render_shareable_result() {
  echo '===== SGLANG_35376_RESULT_BEGIN ====='
  echo "verdict=$VERDICT"
  echo "reason=$VERDICT_REASON"
  echo "run_id=$RUN_ID"
  echo "candidate_commit=$EXPECTED_CANDIDATE_SHA"
  echo "validation_revision=$EXPECTED_VALIDATION_REVISION"
  echo "image=$SGLANG_IMAGE"
  echo "image_digest=$EXPECTED_IMAGE_ID"
  echo "model=$MODEL@$MODEL_REVISION"
  echo "cleanup=$CLEANUP_STATUS"
  while IFS=$'\t' read -r scenario result detail; do
    [[ -n "$scenario" ]] || continue
    echo "scenario.$scenario=$result | $detail"
  done < "$RESULTS_FILE"
  [[ -z "$FAILURE_LINE" ]] || echo "failure_line=$FAILURE_LINE"
  [[ -z "$FAILURE_EXIT_CODE" ]] || echo "failure_exit_code=$FAILURE_EXIT_CODE"
  [[ -z "$FAILURE_COMMAND" ]] || echo "failure_command=$FAILURE_COMMAND"
  echo "summary=$EVIDENCE_DIR/SUMMARY.md"
  echo "events=$EVENT_LOG"
  if [[ -n "$CURRENT_SCENARIO_DIR" ]]; then
    echo "current_scenario_evidence=$CURRENT_SCENARIO_DIR"
  fi
  echo '===== SGLANG_35376_RESULT_END ====='
}

write_summary() {
  local summary="$EVIDENCE_DIR/SUMMARY.md"
  {
    echo '# Elastic EP #35376 conformance summary'
    echo
    echo "- Run ID: \`$RUN_ID\`"
    echo "- Artifact root: \`$ARTIFACT_ROOT\`"
    echo "- Final verdict: **$VERDICT**"
    echo "- Reason: $VERDICT_REASON"
    echo "- Candidate image: \`$SGLANG_IMAGE\`"
    echo "- Expected image ID: \`$EXPECTED_IMAGE_ID\`"
    echo "- Expected candidate: \`$EXPECTED_CANDIDATE_SHA\` ($EXPECTED_MILESTONE)"
    echo "- Validation revision: \`$EXPECTED_VALIDATION_REVISION\`"
    echo "- Revised M1 commit: \`$REVISED_M1_SHA\`"
    echo "- Model: \`$MODEL@$MODEL_REVISION\`"
    echo "- Scenarios: \`$SCENARIOS\`"
    echo "- Cleanup: \`$CLEANUP_STATUS\`"
    [[ -z "$FAILURE_LINE" ]] || echo "- Failure line: \`$FAILURE_LINE\`"
    [[ -z "$FAILURE_COMMAND" ]] || echo "- Failure command: \`$FAILURE_COMMAND\`"
    echo
    echo '## Immediately shareable result'
    echo
    echo '```text'
    render_shareable_result
    echo '```'
    echo
    echo '## Scenario results'
    echo
    echo '| Scenario | Verdict | Detail |'
    echo '|---|---|---|'
    while IFS=$'\t' read -r scenario result detail; do
      [[ -n "$scenario" ]] || continue
      echo "| $scenario | $result | ${detail//|/\\|} |"
    done < "$RESULTS_FILE"
    echo
    echo '## Stage ledger'
    echo
    echo '| Time (UTC) | Scenario | Stage | Status | Detail |'
    echo '|---|---|---|---|---|'
    while IFS=$'\t' read -r time scenario stage status detail; do
      [[ -n "$time" ]] || continue
      echo "| $time | $scenario | $stage | $status | ${detail//|/\\|} |"
    done < "$STAGE_LOG"
    echo
    echo '## Evidence'
    echo
    echo 'Each scenario directory contains image identities, API payloads, baseline and recovered outputs, pod descriptions, logs, and Kubernetes events.'
  } > "$summary"

  jq -n \
    --arg verdict "$VERDICT" \
    --arg reason "$VERDICT_REASON" \
    --arg image "$SGLANG_IMAGE" \
    --arg image_id "$EXPECTED_IMAGE_ID" \
    --arg candidate "$EXPECTED_CANDIDATE_SHA" \
    --arg milestone "$EXPECTED_MILESTONE" \
    --arg summary "$summary" \
    '{schema_version:1,verdict:$verdict,reason:$reason,image:$image,image_id:$image_id,candidate_commit:$candidate,milestone:$milestone,summary:$summary}' \
    > "$EVIDENCE_DIR/verdict.json"
}

finalize() {
  local rc=$?
  [[ "$FINALIZED" == false ]] || return
  FINALIZED=true
  trap - EXIT
  set +e
  if [[ -n "$CURRENT_NAMESPACE" && -n "$CURRENT_SCENARIO_DIR" ]]; then
    capture_cluster "$CURRENT_SCENARIO_DIR"
  fi
  if ! cleanup_namespace; then
    VERDICT="INCONCLUSIVE"
    VERDICT_REASON="cleanup could not be positively verified for $CURRENT_NAMESPACE"
    rc=1
  fi
  if [[ "$CURRENT_SCENARIO" != preflight ]] && ! awk -F '\t' -v s="$CURRENT_SCENARIO" '$1 == s {found=1} END {exit !found}' "$RESULTS_FILE"; then
    printf '%s\t%s\t%s\n' "$CURRENT_SCENARIO" "$VERDICT" "$VERDICT_REASON" >> "$RESULTS_FILE"
  fi
  if [[ "$rc" -eq 0 && "$VERDICT" == INCONCLUSIVE ]]; then
    VERDICT="YES"
    VERDICT_REASON="all selected scenarios passed"
  fi
  write_summary || true
  printf 'FINAL_VERDICT=%s\n' "$VERDICT"
  printf 'SUMMARY_PATH=%s\n' "$EVIDENCE_DIR/SUMMARY.md"
  printf 'EVIDENCE_DIR=%s\n' "$EVIDENCE_DIR"
  printf 'ARTIFACT_ROOT=%s\n' "$ARTIFACT_ROOT"
  render_shareable_result
  exit "$rc"
}

validate_inputs() {
  for command in kubectl curl jq python3; do require_command "$command"; done
  [[ "$SGLANG_IMAGE" =~ @sha256:[0-9a-f]{64}$ ]] || die "SGLANG_IMAGE must be digest-pinned"
  [[ "$EXPECTED_IMAGE_ID" =~ ^sha256:[0-9a-f]{64}$ ]] || die "EXPECTED_IMAGE_ID must be sha256:<64 hex>"
  [[ "${SGLANG_IMAGE##*@}" == "$EXPECTED_IMAGE_ID" ]] || die "image reference and EXPECTED_IMAGE_ID differ"
  [[ "$EXPECTED_CANDIDATE_SHA" =~ ^[0-9a-f]{40}$ ]] || die "EXPECTED_CANDIDATE_SHA must be a full commit"
  [[ "$EXPECTED_VALIDATION_REVISION" =~ ^[0-9a-f]{40}$ ]] || die "EXPECTED_VALIDATION_REVISION must be a full commit"
  [[ "$EXPECTED_MILESTONE" == m1 ]] || die "EXPECTED_MILESTONE must be m1"
  [[ -n "$RDMA_RESOURCE_KEY" && -n "$UCX_TLS" && -n "$UCX_NET_DEVICES" && -n "$MOONCAKE_IB_DEVICE" ]] || \
    die "RDMA_RESOURCE_KEY, UCX_TLS, UCX_NET_DEVICES, and MOONCAKE_IB_DEVICE are required"
  [[ "$GPU_RESOURCE_COUNT" == 2 ]] || die "this allocation-width campaign requires GPU_RESOURCE_COUNT=2"
  [[ "$RDMA_RESOURCE_COUNT" =~ ^[1-9][0-9]*$ ]] || die "RDMA_RESOURCE_COUNT must be a positive integer"
  [[ "$CLEANUP_TIMEOUT_SECONDS" =~ ^[1-9][0-9]*$ ]] || die "CLEANUP_TIMEOUT_SECONDS must be a positive integer"
  [[ "$KEEP_RESOURCES" == true || "$KEEP_RESOURCES" == false ]] || die "KEEP_RESOURCES must be true or false"
  kube version -o json > "$EVIDENCE_DIR/kubernetes-version.json"
  mark_stage preflight inputs PASSED
}

yaml_optional_pull_secret() {
  [[ -z "$IMAGE_PULL_SECRET" ]] || cat <<EOF
  imagePullSecrets:
    - name: "$IMAGE_PULL_SECRET"
EOF
}

yaml_optional_selector() {
  [[ -z "$NODE_SELECTOR_KEY" ]] || cat <<EOF
  nodeSelector:
    $NODE_SELECTOR_KEY: "$NODE_SELECTOR_VALUE"
EOF
}

yaml_optional_hf_env() {
  [[ -z "$HF_TOKEN_SECRET_NAME" ]] || cat <<EOF
        - name: HF_TOKEN
          valueFrom:
            secretKeyRef:
              name: "$HF_TOKEN_SECRET_NAME"
              key: HF_TOKEN
EOF
}

yaml_optional_cache() {
  [[ -z "$HF_CACHE_PVC" ]] || cat <<EOF
        - name: hf-cache
          mountPath: /root/.cache/huggingface
EOF
}

yaml_optional_cache_volume() {
  [[ -z "$HF_CACHE_PVC" ]] || cat <<EOF
    - name: hf-cache
      persistentVolumeClaim:
        claimName: "$HF_CACHE_PVC"
EOF
}

render_pod() {
  local name="$1" role="$2" node_rank="$3" service="$4" allocation="$5" incarnation="$6"
  local join_mode="${7:-}" offset="${8:-0}"
  local geometry join_args=""
  if [[ "$join_mode" == recover ]]; then
    geometry="--tp 2 --nnodes 1 --node-rank 0 --attn-dp-size 2"
    join_args="--elastic-ep-join-mode recover --elastic-ep-join-rank-offset $offset"
  else
    geometry="--tp 6 --nnodes 3 --node-rank $node_rank --attn-dp-size 6"
  fi
  cat <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: "$name"
  namespace: "$CURRENT_NAMESPACE"
  labels:
    app.kubernetes.io/name: "$APP"
    app.kubernetes.io/instance: "$CURRENT_SCENARIO-$RUN_ID"
    allocation-role: "$role"
spec:
  restartPolicy: Never
  activeDeadlineSeconds: $POD_ACTIVE_DEADLINE_SECONDS
$(yaml_optional_pull_secret)
$(yaml_optional_selector)
  affinity:
    podAntiAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
        - labelSelector:
            matchLabels:
              app.kubernetes.io/instance: "$CURRENT_SCENARIO-$RUN_ID"
          topologyKey: kubernetes.io/hostname
  containers:
    - name: sglang
      image: "$SGLANG_IMAGE"
      imagePullPolicy: Always
      command: ["/bin/bash", "-lc"]
      args:
        - |
          set -Eeuo pipefail
          test "\$(cat /opt/candidate-source/.candidate-head)" = "$EXPECTED_CANDIDATE_SHA"
          test "\$(cat /opt/candidate-source/.candidate-milestone)" = "$EXPECTED_MILESTONE"
          python /usr/local/bin/probe-elastic-ep-35376 \
            --expected-candidate "$EXPECTED_CANDIDATE_SHA" \
            --expected-milestone "$EXPECTED_MILESTONE"
          exec sglang serve \
            --model-path "$MODEL" \
            --revision "$MODEL_REVISION" \
            --host 0.0.0.0 --port 30000 \
            --device cuda --trust-remote-code \
            $geometry \
            --dist-init-addr "$service:26555" \
            --enable-dp-lm-head \
            --chunked-prefill-size 6144 \
            --elastic-ep-backend mooncake \
            --moe-a2a-backend nixl \
            --deepep-mode low_latency \
            --disable-flashinfer-autotune \
            --load-balance-method round_robin \
            --enable-eplb --ep-num-redundant-experts 2 \
            --moe-dense-tp-size 1 \
            --disable-custom-all-reduce \
            --elastic-ep-initial-size 6 \
            --max-ep-size 8 \
            --elastic-ep-retiree-lifecycle external \
            --elastic-ep-allocation-id "$allocation" \
            --elastic-ep-allocation-incarnation "$incarnation" \
            $join_args \
            --mooncake-ib-device "$MOONCAKE_IB_DEVICE"
      env:
        - name: PYTHONUNBUFFERED
          value: "1"
        - name: PYTHONPATH
          value: /opt/candidate-source/python
        - name: SGLANG_RUST_BUILD_MODE
          value: never
        - name: SGLANG_NIXL_EP_BF16_DISPATCH
          value: "1"
        - name: SGLANG_NIXL_EP_NUM_MAX_DISPATCH_TOKENS_PER_RANK
          value: "1024"
        - name: SGLANG_TCP_STORE_PORT
          value: "$SGLANG_TCP_STORE_PORT"
        - name: UCX_TLS
          value: "$UCX_TLS"
        - name: UCX_NET_DEVICES
          value: "$UCX_NET_DEVICES"
        - name: MOONCAKE_IB_DEVICE
          value: "$MOONCAKE_IB_DEVICE"
        - name: NCCL_DEBUG
          value: INFO
$(yaml_optional_hf_env)
      resources:
        limits:
          $GPU_RESOURCE_KEY: "$GPU_RESOURCE_COUNT"
          $RDMA_RESOURCE_KEY: "$RDMA_RESOURCE_COUNT"
      volumeMounts:
        - name: dshm
          mountPath: /dev/shm
$(yaml_optional_cache)
  volumes:
    - name: dshm
      emptyDir:
        medium: Memory
$(yaml_optional_cache_volume)
EOF
}

start_port_forward() {
  local service="$1" log="$2"
  stop_port_forward
  kube -n "$CURRENT_NAMESPACE" port-forward "service/$service" "$LOCAL_PORT:30000" > "$log" 2>&1 &
  PORT_FORWARD_PID=$!
  for _ in $(seq 1 60); do
    if curl -fsS --max-time 2 "http://127.0.0.1:${LOCAL_PORT}/health" >/dev/null; then return 0; fi
    kill -0 "$PORT_FORWARD_PID" 2>/dev/null || return 1
    sleep 2
  done
  return 1
}

wait_for_server() {
  local service="$1" scenario_dir="$2" deadline=$((SECONDS + STARTUP_TIMEOUT_SECONDS))
  while (( SECONDS < deadline )); do
    if start_port_forward "$service" "$scenario_dir/port-forward.log"; then return 0; fi
    sleep 10
  done
  return 1
}

capture_cluster() {
  local scenario_dir="$1"
  [[ -n "$CURRENT_NAMESPACE" ]] || return 0
  mkdir -p "$scenario_dir"
  kube -n "$CURRENT_NAMESPACE" get pods -o wide > "$scenario_dir/pods.txt" 2>&1 || true
  kube -n "$CURRENT_NAMESPACE" get pods -o json > "$scenario_dir/pods.json" 2>&1 || true
  kube -n "$CURRENT_NAMESPACE" get pods,services -o yaml > "$scenario_dir/resources.yaml" 2>&1 || true
  kube -n "$CURRENT_NAMESPACE" get events --sort-by=.lastTimestamp > "$scenario_dir/events.txt" 2>&1 || true
  kube -n "$CURRENT_NAMESPACE" get events -o json > "$scenario_dir/events.json" 2>&1 || true
  for pod in $(kube -n "$CURRENT_NAMESPACE" get pods -o name 2>/dev/null || true); do
    local short="${pod#pod/}"
    kube -n "$CURRENT_NAMESPACE" describe "$pod" > "$scenario_dir/${short}.describe.txt" 2>&1 || true
    kube -n "$CURRENT_NAMESPACE" logs "$pod" --all-containers --timestamps --prefix \
      > "$scenario_dir/${short}.log" 2>&1 || true
    kube -n "$CURRENT_NAMESPACE" logs "$pod" --all-containers --timestamps --prefix --previous \
      > "$scenario_dir/${short}.previous.log" 2>&1 || true
  done
}

capture_runtime_preflight() {
  local pod="$1" scenario_dir="$2"
  kube -n "$CURRENT_NAMESPACE" exec "$pod" -- bash -lc '
    set -Eeuo pipefail
    echo "=== nvidia-smi ==="
    nvidia-smi -L
    nvidia-smi --query-gpu=index,uuid,name,driver_version,pci.bus_id --format=csv
    echo "=== infiniband devices ==="
    find /dev/infiniband -maxdepth 1 -type c -o -type f | sort
    echo "=== rdma links ==="
    command -v rdma >/dev/null && rdma link show || true
    echo "=== ibv devices ==="
    command -v ibv_devinfo >/dev/null && ibv_devinfo -l || true
    echo "=== ucx ==="
    command -v ucx_info >/dev/null && ucx_info -v || true
    echo "=== configured transport ==="
    printf "UCX_TLS=%s\nUCX_NET_DEVICES=%s\nMOONCAKE_IB_DEVICE=%s\n" \
      "$UCX_TLS" "$UCX_NET_DEVICES" "$MOONCAKE_IB_DEVICE"
    python - <<"PY"
import json
import torch
print(json.dumps({
    "torch": torch.__version__,
    "torch_cuda": torch.version.cuda,
    "cuda_available": torch.cuda.is_available(),
    "cuda_device_count": torch.cuda.device_count(),
}, sort_keys=True))
if not torch.cuda.is_available():
    raise SystemExit("CUDA is unavailable")
PY
  ' > "$scenario_dir/${pod}.runtime-preflight.txt" 2>&1
}

delete_allocation_and_prove_stopped() {
  local pod="$1" scenario_dir="$2" reason="$3"
  local uid
  kube -n "$CURRENT_NAMESPACE" get pod "$pod" -o json \
    > "$scenario_dir/${pod}.before-deletion.json"
  uid="$(jq -r '.metadata.uid // empty' "$scenario_dir/${pod}.before-deletion.json")"
  [[ -n "$uid" ]] || die "$pod has no Kubernetes UID before deletion"
  printf '%s\n' "$uid" > "$scenario_dir/${pod}.uid"
  kube -n "$CURRENT_NAMESPACE" logs "$pod" --all-containers --timestamps --prefix \
    > "$scenario_dir/${pod}.before-deletion.log" 2>&1 || true
  kube -n "$CURRENT_NAMESPACE" delete pod "$pod" --wait=true --timeout=180s \
    > "$scenario_dir/${pod}.deletion.txt" 2>&1 || \
    die "$reason: Kubernetes did not confirm deletion of pod=$pod uid=$uid"
  if kube -n "$CURRENT_NAMESPACE" get pod "$pod" >/dev/null 2>&1; then
    die "$reason: pod API object still exists after synchronous deletion: $pod"
  fi
  jq -n --arg pod "$pod" --arg uid "$uid" --arg reason "$reason" \
    --arg time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    '{pod:$pod,uid:$uid,reason:$reason,api_object_absent:true,verified_at:$time}' \
    > "$scenario_dir/${pod}.termination-proof.json"
}

verify_pod_images() {
  local scenario_dir="$1"
  kube -n "$CURRENT_NAMESPACE" get pods -o json | jq -e --arg digest "$EXPECTED_IMAGE_ID" '
    [.items[].status.containerStatuses[]?.imageID] as $ids
    | ($ids | length) > 0
    and all($ids[]; contains($digest))
  ' > "$scenario_dir/image-verification.json"
}

wait_state() {
  local jq_filter="$1" output="$2" deadline=$((SECONDS + RECOVERY_TIMEOUT_SECONDS))
  while (( SECONDS < deadline )); do
    if api GET /is_scaling_elastic_ep "" "$output.tmp" 2>/dev/null; then
      jq -c --arg time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
        '. + {observed_at:$time}' "$output.tmp" >> "${output%.json}.history.jsonl" || true
    fi
    if [[ -s "$output.tmp" ]] && jq -e "$jq_filter" "$output.tmp" >/dev/null; then
      mv "$output.tmp" "$output"
      return 0
    fi
    sleep 5
  done
  [[ ! -f "$output.tmp" ]] || mv "$output.tmp" "$output"
  return 1
}

wait_recovery_ready() {
  local runtime="$1" operation="$2" output="$3" deadline=$((SECONDS + RECOVERY_TIMEOUT_SECONDS))
  while (( SECONDS < deadline )); do
    if api GET "/elastic_ep_recovery/$operation?runtime_instance_id=$runtime" "" "$output.tmp" 2>/dev/null; then
      jq -c --arg time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
        '. + {observed_at:$time}' "$output.tmp" >> "${output%.json}.history.jsonl" || true
      local phase
      phase="$(jq -r '.recovery_phase // empty' "$output.tmp")"
      if [[ "$phase" == ready ]]; then mv "$output.tmp" "$output"; return 0; fi
      if [[ "$phase" == failed ]]; then mv "$output.tmp" "$output"; return 1; fi
    fi
    sleep 5
  done
  [[ ! -f "$output.tmp" ]] || mv "$output.tmp" "$output"
  return 1
}

generate() {
  local output="$1"
  api POST /generate \
    '{"text":"The capital of France is","sampling_params":{"temperature":0,"max_new_tokens":16}}' \
    "$output"
  jq -e '.text | type == "string" and length > 0' "$output" >/dev/null
}

run_scenario() {
  local scenario="$1" mode target_offset target_index
  CURRENT_SCENARIO="$scenario"
  IMPLEMENTATION_PHASE=false
  case "$scenario" in
    m1-tail) mode=complete; target_offset=4; target_index=2 ;;
    m1-non-tail) mode=complete; target_offset=2; target_index=1 ;;
    m1-partial-tail) mode=partial; target_offset=4; target_index=2 ;;
    m1-partial-non-tail) mode=partial; target_offset=2; target_index=1 ;;
    *) die "unknown scenario: $scenario" ;;
  esac

  local scenario_token="${scenario//-/_}"
  CURRENT_NAMESPACE="${NAMESPACE_PREFIX}-${scenario//_/-}-${RUN_ID,,}"
  CURRENT_NAMESPACE="${CURRENT_NAMESPACE:0:63}"
  local dir="$EVIDENCE_DIR/$scenario" service="${scenario_token//_/-}-primary"
  CURRENT_SCENARIO_DIR="$dir"
  mkdir -p "$dir"
  mark_stage "$scenario" namespace STARTED "$CURRENT_NAMESPACE"
  kube create namespace "$CURRENT_NAMESPACE" > "$dir/namespace.txt"

  cat <<EOF | kube apply -f -
apiVersion: v1
kind: Service
metadata:
  name: "$service"
  namespace: "$CURRENT_NAMESPACE"
spec:
  selector:
    app.kubernetes.io/instance: "$CURRENT_SCENARIO-$RUN_ID"
    allocation-role: a0
  ports:
    - name: http
      port: 30000
      targetPort: 30000
    - name: dist
      port: 26555
      targetPort: 26555
EOF

  local -a pod_names=() allocation_incarnations=()
  local i pod incarnation
  for i in 0 1 2; do
    pod="${scenario_token//_/-}-a$i"
    incarnation="${scenario_token}-a${i}-${RUN_ID}"
    pod_names+=("$pod")
    allocation_incarnations+=("$incarnation")
    render_pod "$pod" "a$i" "$i" "$service" "allocation-$i" "$incarnation" | kube apply -f -
  done
  mark_stage "$scenario" cluster CREATED

  wait_for_server "$service" "$dir" || { capture_cluster "$dir"; die "$scenario server did not become healthy"; }
  verify_pod_images "$dir" || { capture_cluster "$dir"; die "$scenario pods did not run the expected image digest"; }
  for pod in "${pod_names[@]}"; do
    capture_runtime_preflight "$pod" "$dir" || \
      { capture_cluster "$dir"; die "$scenario runtime/RDMA preflight failed for $pod"; }
  done
  api GET /is_scaling_elastic_ep "" "$dir/state-initial.json"
  jq -e --arg runtime "$(jq -r '.runtime_instance_id' "$dir/state-initial.json")" '
    ($runtime | length) > 0 and .allocation_width == 2 and .effective_ep_size == 6
  ' "$dir/state-initial.json" >/dev/null || die "$scenario runtime topology is not 3x2 allocations"
  printf '%s\n' '{"text":"The capital of France is","sampling_params":{"temperature":0,"max_new_tokens":16}}' \
    > "$dir/deterministic-request.json"
  api POST /generate "$(<"$dir/deterministic-request.json")" "$dir/baseline.json" || \
    { capture_cluster "$dir"; die "$scenario baseline inference failed"; }
  jq -e '.output_ids | type == "array" and length > 0' "$dir/baseline.json" >/dev/null || \
    { capture_cluster "$dir"; die "$scenario baseline did not return output_ids"; }
  mark_stage "$scenario" baseline PASSED

  local runtime generation target_pod target_pod_uid old_incarnation operation replacement_incarnation membership_epoch
  runtime="$(jq -r '.runtime_instance_id' "$dir/state-initial.json")"
  generation="$(jq -r '.topology_generation' "$dir/state-initial.json")"
  target_pod="${pod_names[$target_index]}"
  old_incarnation="${allocation_incarnations[$target_index]}"
  target_pod_uid="$(kube -n "$CURRENT_NAMESPACE" get pod "$target_pod" -o jsonpath='{.metadata.uid}')"
  jq -n --arg allocation "allocation-$target_index" \
    --arg allocation_incarnation "$old_incarnation" --arg pod "$target_pod" \
    --arg pod_uid "$target_pod_uid" \
    '{allocation_id:$allocation,allocation_incarnation:$allocation_incarnation,pod:$pod,pod_uid:$pod_uid}' \
    > "$dir/failed-allocation-identity.json"
  operation="${scenario_token}-recover-${RUN_ID}"
  replacement_incarnation="${scenario_token}-replacement-${RUN_ID}"
  membership_epoch="$(date +%s)"

  IMPLEMENTATION_PHASE=true
  if [[ "$mode" == complete ]]; then
    delete_allocation_and_prove_stopped "$target_pod" "$dir" "complete allocation failure"
    mark_stage "$scenario" fault INJECTED "complete allocation deletion verified"
  else
    kube -n "$CURRENT_NAMESPACE" exec "$target_pod" -- \
      python /usr/local/bin/inject-partial-gpu-rank-failure --local-gpu-index 0 --signal KILL \
      > "$dir/fault.txt" 2>&1
    mark_stage "$scenario" fault INJECTED "one local GPU rank killed"
  fi

  # Drive a forward so NIXL observes the fault, then require the retained fault state.
  api POST /generate \
    '{"text":"fault observation probe","sampling_params":{"temperature":0,"max_new_tokens":4}}' \
    "$dir/fault-probe.json" >/dev/null 2>&1 || true
  wait_state '.is_scaling_elastic_ep == true' "$dir/state-faulted.json" || \
    { capture_cluster "$dir"; die "$scenario fault was not observed"; }

  if [[ "$mode" == partial ]]; then
    local retire_body
    retire_body="$(jq -nc \
      --arg runtime "$runtime" --arg operation "$operation" \
      --arg allocation "allocation-$target_index" --arg failed "$old_incarnation" \
      --argjson generation "$generation" --argjson offset "$target_offset" \
      '{runtime_instance_id:$runtime,operation_id:$operation,allocation_id:$allocation,failed_allocation_incarnation:$failed,topology_generation:$generation,rank_offset:$offset,rank_count:2}')"
    api POST /retire_elastic_ep_allocation "$retire_body" "$dir/retire-response.json" || \
      { capture_cluster "$dir"; die "$scenario retirement request failed"; }
    wait_state ".scale_phase == \"serving_degraded\" and (.safe_to_terminate_ranks | sort) == [$target_offset,$((target_offset + 1))]" \
      "$dir/state-retired.json" || { capture_cluster "$dir"; die "$scenario did not publish the complete safe range"; }
    generation="$(jq -r '.topology_generation' "$dir/state-retired.json")"
    delete_allocation_and_prove_stopped "$target_pod" "$dir" "safe partial allocation retirement"
    mark_stage "$scenario" retirement PASSED "safe range [$target_offset,$((target_offset + 2))) and deletion verified"
  fi

  local observe_body recover_body replacement_pod
  observe_body="$(jq -nc \
    --arg runtime "$runtime" --arg allocation "allocation-$target_index" \
    --arg failed "$old_incarnation" --argjson generation "$generation" \
    --argjson offset "$target_offset" --argjson epoch "$membership_epoch" \
    '{runtime_instance_id:$runtime,topology_generation:$generation,allocation_id:$allocation,rank_offset:$offset,rank_count:2,failed_allocation_incarnation:$failed,membership_epoch:$epoch}')"
  api POST /observe_elastic_ep_allocation "$observe_body" "$dir/observe-response.json" || \
    { capture_cluster "$dir"; die "$scenario membership observation failed"; }

  recover_body="$(jq -nc \
    --arg runtime "$runtime" --arg operation "$operation" \
    --arg allocation "allocation-$target_index" --arg failed "$old_incarnation" \
    --arg replacement "$replacement_incarnation" --argjson generation "$generation" \
    --argjson offset "$target_offset" \
    '{runtime_instance_id:$runtime,operation_id:$operation,allocation_id:$allocation,failed_allocation_incarnation:$failed,replacement_allocation_incarnation:$replacement,topology_generation:$generation,rank_offset:$offset,rank_count:2}')"
  api POST /recover_elastic_ep_allocation "$recover_body" "$dir/recover-response.json" || \
    { capture_cluster "$dir"; die "$scenario recovery authorization failed"; }

  replacement_pod="${scenario_token//_/-}-replacement"
  render_pod "$replacement_pod" replacement 0 "$service" "allocation-$target_index" \
    "$replacement_incarnation" recover "$target_offset" | kube apply -f -
  mark_stage "$scenario" replacement CREATED "$replacement_pod"

  wait_recovery_ready "$runtime" "$operation" "$dir/recovery-final.json" || \
    { capture_cluster "$dir"; die "$scenario recovery did not reach READY"; }
  jq -e --arg runtime "$runtime" --arg operation "$operation" \
    --arg allocation "allocation-$target_index" --arg failed "$old_incarnation" \
    --arg replacement "$replacement_incarnation" --argjson offset "$target_offset" \
    --argjson count 2 \
    '.recovery_succeeded == true and .terminal == true and .recovery_phase == "ready" and
     .runtime_instance_id == $runtime and .operation_id == $operation and
     .allocation_id == $allocation and .failed_allocation_incarnation == $failed and
     .replacement_allocation_incarnation == $replacement and
     .rank_offset == $offset and .rank_count == $count and
     (.committed_topology_generation | type == "number") and
     (.warmup_correlation_id | type == "string" and length > 0) and
     (.ready_ranks | sort) == [$offset, ($offset + 1)]' \
    "$dir/recovery-final.json" >/dev/null || \
    { capture_cluster "$dir"; die "$scenario READY status lacked complete correlation evidence"; }
  local replacement_uid
  replacement_uid="$(kube -n "$CURRENT_NAMESPACE" get pod "$replacement_pod" -o jsonpath='{.metadata.uid}')"
  [[ -n "$replacement_uid" && "$replacement_uid" != "$target_pod_uid" ]] || \
    { capture_cluster "$dir"; die "$scenario replacement pod identity was not fresh"; }
  jq -n --arg old_uid "$target_pod_uid" --arg new_uid "$replacement_uid" \
    --arg old_incarnation "$old_incarnation" --arg new_incarnation "$replacement_incarnation" \
    '{old_pod_uid:$old_uid,new_pod_uid:$new_uid,old_allocation_incarnation:$old_incarnation,new_allocation_incarnation:$new_incarnation,pod_uid_changed:($old_uid != $new_uid),allocation_incarnation_changed:($old_incarnation != $new_incarnation)}' \
    > "$dir/replacement-identity-proof.json"
  api POST /generate "$(<"$dir/deterministic-request.json")" "$dir/recovered.json" || \
    { capture_cluster "$dir"; die "$scenario recovered inference failed"; }
  jq -e --slurpfile before "$dir/baseline.json" \
    '(.output_ids | type == "array" and length > 0) and .output_ids == $before[0].output_ids' \
    "$dir/recovered.json" >/dev/null || \
    { capture_cluster "$dir"; die "$scenario recovered output_ids differ from baseline"; }
  jq -n --slurpfile before "$dir/baseline.json" --slurpfile after "$dir/recovered.json" \
    '{output_ids_equal:($before[0].output_ids == $after[0].output_ids),baseline_output_ids:$before[0].output_ids,recovered_output_ids:$after[0].output_ids}' \
    > "$dir/output-ids-parity.json"
  capture_cluster "$dir"
  mark_stage "$scenario" recovery PASSED "correlated READY and exact output_ids parity"
  printf '%s\tYES\t%s\n' "$scenario" 'correlated READY, safe membership, and exact output_ids parity' >> "$RESULTS_FILE"
  IMPLEMENTATION_PHASE=false
  cleanup_namespace || die "$scenario cleanup could not be positively verified"
  CURRENT_NAMESPACE=""
  CURRENT_SCENARIO_DIR=""
}

main() {
  validate_inputs
  IFS=',' read -r -a selected <<< "$SCENARIOS"
  local scenario
  for scenario in "${selected[@]}"; do
    scenario="${scenario//[[:space:]]/}"
    [[ -n "$scenario" ]] || continue
    if awk -F '\t' -v s="$scenario" '$1 == s && $2 == "YES" {found=1} END {exit !found}' "$RESULTS_FILE"; then
      mark_stage "$scenario" resume SKIPPED "already passed in RESULTS_FILE"
      continue
    fi
    run_scenario "$scenario"
  done
  VERDICT="YES"
  VERDICT_REASON="all selected scenarios passed"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  prepare_artifact_root
  trap finalize EXIT
  trap 'VERDICT_REASON="interrupted by signal"; exit 130' INT TERM
  main "$@"
fi
