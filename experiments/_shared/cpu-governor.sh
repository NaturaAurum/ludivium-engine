#!/usr/bin/env bash
# Source this file and install an EXIT cleanup before calling cpu_governor_pin.
# The Python runner uses --guard, which holds the lock until stdin closes.
cpu_governors() {
  local root=${LUDIVIUM_GOV_SYSFS:-/sys/devices/system/cpu/cpufreq}
  local policy value
  local values=()
  for policy in "$root"/policy*; do
    [ -d "$policy" ] || continue
    if ! { IFS= read -r value < "$policy/scaling_governor"; } 2>/dev/null || [[ ! "$value" =~ ^[a-zA-Z0-9_-]+$ ]]; then
      printf '%s\n' unknown
      return
    fi
    values+=("$value")
  done
  printf '%s\n' "${values[@]:-unknown}" | sort -u | paste -sd ' ' -
}

cpu_governor_set() {
  if [ -n "${LUDIVIUM_GOV_SYSFS:-}" ]; then
    # A fake policy directory must never drive the privileged command.
    [ -n "${LUDIVIUM_GOV_CPUPOWER:-}" ] || return 1
    "$LUDIVIUM_GOV_CPUPOWER" frequency-set -g "$1"
  else
    sudo -n /usr/bin/cpupower frequency-set -g "$1"
  fi
}

cpu_governor_unlock() {
  flock -u 9 || true
  exec 9>&-
}

cpu_governor_pin() {
  local lock=${LUDIVIUM_GOV_LOCK:-/tmp/ludivium-cpu-governor.lock}
  local current
  CPU_GOV_RESTORE=0
  CPU_GOV_STATUS='not pinned'
  # Keep a stable lock file on disk. Unlinking it could split locks across inodes.
  if ! { exec 9>>"$lock"; } 2>/dev/null; then
    CPU_GOV_NOTE="cannot open governor lock $lock"
    return 0
  fi
  if ! flock -n 9; then
    CPU_GOV_NOTE="governor lock $lock is held by another job or unavailable"
    exec 9>&-
    return 0
  fi
  current=$(cpu_governors)
  if [ "$current" != schedutil ]; then
    CPU_GOV_NOTE="policies before change: '$current'; expected schedutil"
    cpu_governor_unlock
    return 0
  fi

  # cpupower can fail after changing a subset of the policies.
  CPU_GOV_RESTORE=1
  if ! cpu_governor_set performance >/dev/null 2>&1; then
    current=$(cpu_governors)
    if [ "$current" = schedutil ]; then
      CPU_GOV_RESTORE=0
      CPU_GOV_NOTE="cpupower refused the change (policies verified unchanged)"
      cpu_governor_unlock
      return 0
    fi
    CPU_GOV_STATUS=error
    CPU_GOV_NOTE="cpupower failed part-way ('$current'); restoring schedutil and stopping"
    return 1
  fi
  current=$(cpu_governors)
  if [ "$current" != performance ]; then
    CPU_GOV_STATUS=error
    CPU_GOV_NOTE="governor not performance after pinning ('$current'); restoring schedutil and stopping"
    return 1
  fi
  CPU_GOV_STATUS=pinned
  CPU_GOV_NOTE="lock $lock held, re-read before change: schedutil"
}

cpu_governor_report() {
  case "$CPU_GOV_STATUS" in
    pinned) printf 'governor_during: performance (%s)\n' "$CPU_GOV_NOTE" ;;
    'not pinned') printf 'governor_during: not pinned (%s; policies at start: %s)\n' "$CPU_GOV_NOTE" "$1" ;;
    error)
      printf 'governor_during: error (%s)\n' "$CPU_GOV_NOTE"
      printf 'ERROR: %s\n' "$CPU_GOV_NOTE" >&2
      ;;
  esac
}

cpu_governor_restore() {
  [ "${CPU_GOV_RESTORE:-0}" = 1 ] || return 0
  local after status=0
  # Verify the actual policy state even when cpupower returns an error.
  cpu_governor_set schedutil >/dev/null 2>&1 || true
  after=$(cpu_governors)
  if [ "$after" != schedutil ]; then
    printf 'ERROR: governor restore failed: now %s\n' "$after" >&2
    status=1
  fi
  if [ -n "${1:-}" ]; then
    printf 'governor_after: %s\n' "$after" >> "$1" || status=1
  else
    printf 'governor_after: %s\n' "$after" || status=1
  fi
  CPU_GOV_RESTORE=0
  cpu_governor_unlock
  return "$status"
}

# The two run-all.sh entry points use the same logging and exit handling.
cpu_governor_start_logged() {
  CPU_GOV_LOG=$1
  trap 'cpu_governor_restore "$CPU_GOV_LOG" || exit 1' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  local status=0 pinned=no
  cpu_governor_pin || status=$?
  if [ "$CPU_GOV_STATUS" = pinned ]; then pinned=yes; fi
  {
    printf 'cpu governor before=%s pinned_performance=%s\n' "$2" "$pinned"
    cpu_governor_report "$2"
  } | tee "$CPU_GOV_LOG" || return 1
  return "$status"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  [ "${1:-}" = --guard ] || exit 2
  trap 'cpu_governor_restore || exit 1' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  status=0
  cpu_governor_pin || status=$?
  printf '%s\n%s\n' "$CPU_GOV_STATUS" "$CPU_GOV_NOTE"
  if [ "$CPU_GOV_STATUS" = pinned ]; then
    # EOF also releases the lock if the calling Python process exits unexpectedly.
    IFS= read -r _ || true
  fi
  exit "$status"
fi
