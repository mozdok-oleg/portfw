#!/usr/bin/env bash
set -euo pipefail

RULES_DB="${RULES_DB:-/etc/portfw/rules.db}"

lock_portfw() {
  local lock_fd
  exec {lock_fd}>>"${PORTFW_LOCK_FILE:-/run/portfw.lock}"
  flock -x "$lock_fd"
}

ensure_rule() {
  local table="$1" chain="$2" message status
  shift 2
  if message=$(iptables -w 5 -t "$table" -C "$chain" "$@" 2>&1); then
    return 0
  else
    status=$?
  fi
  if (( status != 1 )); then
    printf '%s\n' "$message" >&2
    return "$status"
  fi
  iptables -w 5 -t "$table" -A "$chain" "$@"
}

for_mapping_rules() {
  local action="$1"
  shift
  local proto="$1" in_if="$2" out_if="$3" src_ip="$4" dst_ip="$5" in_port="$6" dst_port="$7"
  "$action" nat PREROUTING -i "$in_if" -p "$proto" --dport "$in_port" -j DNAT --to-destination "${dst_ip}:${dst_port}"
  "$action" filter FORWARD -i "$in_if" -o "$out_if" -p "$proto" -d "$dst_ip" --dport "$dst_port" -m conntrack --ctstate NEW,ESTABLISHED,RELATED -j ACCEPT
  "$action" filter FORWARD -i "$out_if" -o "$in_if" -p "$proto" -s "$dst_ip" --sport "$dst_port" -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
  if [ -n "$src_ip" ]; then
    "$action" nat POSTROUTING -o "$out_if" -p "$proto" -d "$dst_ip" --dport "$dst_port" -j SNAT --to-source "$src_ip"
  else
    "$action" nat POSTROUTING -o "$out_if" -p "$proto" -d "$dst_ip" --dport "$dst_port" -j MASQUERADE
  fi
}

for_protocol_rules() {
  local action="$1" mode="$2" proto
  shift 2
  for proto in tcp udp; do
    [[ $mode == both || $mode == "$proto" ]] || continue
    for_mapping_rules "$action" "$proto" "$@"
  done
}

for_db_rules() {
  local action="$1" db="$2"
  local id ts in_if out_if src_ip dst_ip in_port dst_port mode
  while IFS='|' read -r id ts in_if out_if src_ip dst_ip in_port dst_port mode || [[ -n $id ]]; do
    [[ -n $id ]] || continue
    for_protocol_rules "$action" "$mode" "$in_if" "$out_if" "$src_ip" "$dst_ip" "$in_port" "$dst_port"
  done < "$db"
}

restore_rules() (
  [[ -f $RULES_DB ]] || return 0
  lock_portfw
  for_db_rules ensure_rule "$RULES_DB"
)

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
  restore_rules
fi
