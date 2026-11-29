# Ordinary release receipt state. Sourced by deploy-truenas-k3s.sh.

ordinary_clock() {
  python3 -c 'import time; print(time.monotonic_ns() // 1_000_000)'
}

ordinary_stage() {
  local next="$1" now
  now="$(ordinary_clock)" || return 1
  if [[ -n "$ORDINARY_STAGE" ]]; then
    local elapsed=$((now - ORDINARY_STAGE_START))
    ORDINARY_TIMINGS+=(--duration "$ORDINARY_STAGE=$elapsed")
    ordinary_log_event passed "$elapsed"
  fi
  ORDINARY_STAGE="$next"
  ORDINARY_STAGE_START="$now"
  ordinary_log_event start
}

ordinary_log_event() {
  if [[ -n "$ORDINARY_LOG" ]]; then
    local -a details=()
    if [[ -n "${2:-}" ]]; then details+=(--elapsed-ms "$2"); fi
    if [[ -n "${3:-}" ]]; then details+=(--reason "$3"); fi
    python3 "$ORDINARY_RECEIPT" log-event --no-env --repo-root "$ORDINARY_REPO" --log-path "$ORDINARY_LOG" \
      --stage "$ORDINARY_STAGE" --event "$1" "${details[@]}" >/dev/null 2>&1 || true
  fi
}

ordinary_terminal_receipt() {
  local result="$1" now reason
  local -a evidence=() outcome=()
  now="$(ordinary_clock)" || now="$ORDINARY_STAGE_START"
  local elapsed=$((now - ORDINARY_STAGE_START))
  ORDINARY_TIMINGS+=(--duration "$ORDINARY_STAGE=$elapsed")
  if ((result == 0)); then
    ordinary_log_event passed "$elapsed"
  else
    reason="${ORDINARY_REASON:-stage_failed}"
    if (( result == 129 || result == 130 || result == 143 )); then reason=interrupted; fi
    ordinary_log_event failed "$elapsed" "$reason"
    outcome=(--failure-stage "$ORDINARY_STAGE" --reason "$reason")
  fi
  [[ -z "$ORDINARY_LOG" ]] || evidence+=(--log-path "$ORDINARY_LOG")
  [[ -z "$ORDINARY_PATH" ]] || evidence+=(--path "$ORDINARY_PATH")
  [[ ! "$ORDINARY_REVISION" =~ ^[1-9][0-9]*$ ]] || evidence+=(--helm-revision "$ORDINARY_REVISION")
  [[ ! "${REVIEWED_GIT_HEAD:-}" =~ ^[0-9a-f]{40}$ ]] || evidence+=(--commit "$REVIEWED_GIT_HEAD")
  [[ -z "${IMAGE:-}" ]] || evidence+=(--image "$IMAGE")
  [[ ! "${ORDINARY_MANIFEST_DIGEST:-}" =~ ^sha256:[0-9a-f]{64}$ ]] || evidence+=(--manifest-digest "$ORDINARY_MANIFEST_DIGEST")
  [[ -z "${ORDINARY_ARCHIVE_BYTES:-}" ]] || evidence+=(--archive-bytes "$ORDINARY_ARCHIVE_BYTES")
  [[ -z "${ORDINARY_HTTP_EVIDENCE:-}" ]] || evidence+=(--http-evidence "$ORDINARY_HTTP_EVIDENCE")
  python3 "$ORDINARY_RECEIPT" receipt --no-env --repo-root "$ORDINARY_REPO" --exit-code "$result" \
    --write-state "$ORDINARY_WRITE_STATE" --total-ms "$((now - ORDINARY_START))" \
    "${evidence[@]}" "${outcome[@]}" "${ORDINARY_TIMINGS[@]}" "${ORDINARY_ACCEPTANCE[@]}" >&8 || \
  python3 "$ORDINARY_RECEIPT" receipt --no-env --repo-root "$ORDINARY_REPO" --exit-code "$result" \
    --write-state "$ORDINARY_WRITE_STATE" --total-ms "$((now - ORDINARY_START))" \
    "${outcome[@]}" "${ORDINARY_TIMINGS[@]}" >&8
}

ordinary_on_exit() {
  local result=$?
  trap - EXIT
  ordinary_terminal_receipt "$result" || true
  exit "$result"
}

ordinary_init_receipt() {
  ORDINARY_START="$(ordinary_clock)" || return 1
  ORDINARY_STAGE_START="$ORDINARY_START"
  ORDINARY_STAGE=preflight
  ORDINARY_REASON=source_or_preflight_failed
  ORDINARY_PATH=''
  ORDINARY_REVISION=''
  ORDINARY_WRITE_STATE=not_written
  ORDINARY_LOG=''
  ORDINARY_TIMINGS=()
  ORDINARY_ACCEPTANCE=()
  # Only fixed typed data survives. External commands can emit values or
  # credentials in diagnostics, so never redirect their output into the log.
  exec 8>&1
  trap ordinary_on_exit EXIT
  exec >/dev/null 2>&1
  ORDINARY_LOG="$(python3 "$ORDINARY_RECEIPT" init-log --no-env --repo-root "$ORDINARY_REPO")" || return 1
  ordinary_log_event start
}
