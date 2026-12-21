#!/usr/bin/env bash
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C PYTHONDONTWRITEBYTECODE=1
here=$(cd -- "$(dirname -- "$0")" && pwd -P)
work="$here/work"
resume=()
data=()
cores=()
while (( $# )); do
    case "$1" in
        --work-dir) work=$(realpath -e -- "${2:?missing workspace}"); shift 2 ;;
        --data-dir) data=(--data-dir "$(realpath -e -- "${2:?missing data directory}")"); shift 2 ;;
        --resume) [[ ${2:-} =~ ^vamana-full-[0-9]{8}T[0-9]{6}Z-[a-zA-Z0-9_]+$ ]] || { echo "Invalid run name" >&2; exit 2; }; resume=(--resume "$2"); shift 2 ;;
        --cores) [[ ${2:-} =~ ^[1-9][0-9]*$ ]] || { echo "--cores needs a positive integer" >&2; exit 2; }; cores=(--cores "$2"); shift 2 ;;
        --help|-h) echo "Usage: sudo $0 [--work-dir PATH] [--data-dir PATH] [--cores N] [--resume RUN_NAME]"; exit 0 ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done
[[ $EUID -eq 0 ]] || { echo "Use sudo to reserve an exclusive CPU partition." >&2; exit 2; }
[[ -x $work/bin/vamana-driver ]] || { echo "Run build.sh and prepare.py first." >&2; exit 2; }
as_user=()
if [[ ${SUDO_UID:-0} != 0 ]]; then
    as_user=(setpriv --reuid "$SUDO_UID" --regid "$SUDO_GID" --init-groups --reset-env)
fi
# Serialize changes to shared cgroup controllers and CPU governors across our own workspaces.
exec 8>/run/lock/lance-hnsw-avx512.lock
flock -n 8 || { echo "Another isolated Lance AVX-512 run is active." >&2; exit 1; }
if (( ${#resume[@]} && ! ${#cores[@]} )); then
    count=$("${as_user[@]}" python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["threads"])' "$work/runs/${resume[1]}/config.json")
    cores=(--cores "$count")
fi
selection=$("${as_user[@]}" python3 -B "$here/host.py" "${cores[@]}")
read -r cpus reserved node workers <<< "$selection"
reserved_ids=$("${as_user[@]}" python3 -B -c 'import sys; sys.path.insert(0,sys.argv[1]); from host import cpu_set; print(*sorted(cpu_set(sys.argv[2])))' "$here" "$reserved")
cgroup=/sys/fs/cgroup
group="$cgroup/lance-vamana-avx512-$$"
[[ -f $cgroup/cgroup.controllers && -w $cgroup/cgroup.subtree_control ]] || {
    echo 'The full run needs writable cgroup v2 at /sys/fs/cgroup.' >&2; exit 1; }
declare -a added=()
declare -A governors=()
owned=0
worker=
cleanup() {
    local rc=$? f name pid
    trap - EXIT INT TERM HUP
    set +e
    if (( owned )); then
        # Give the Python worker a chance to persist the interruption before
        # killing any remaining native threads in this private partition.
        while read -r pid; do kill -TERM "$pid" 2>/dev/null; done < "$group/cgroup.procs"
        for ((i=0;i<20;i++)); do [[ -z $(cat "$group/cgroup.procs") ]] && break; sleep 0.1; done
        if [[ -n $(cat "$group/cgroup.procs") ]]; then
            echo 1 > "$group/cgroup.kill" || rc=1
        fi
        [[ -z $worker ]] || wait "$worker" 2>/dev/null
        for ((i=0;i<100;i++)); do [[ -z $(cat "$group/cgroup.procs") ]] && break; sleep 0.1; done
        [[ ! -e $group/cpuset.cpus.partition ]] || echo member > "$group/cpuset.cpus.partition" || rc=1
        rmdir "$group" || rc=1
    fi
    for f in "${!governors[@]}"; do echo "${governors[$f]}" > "$f" || rc=1; done
    for name in "${added[@]}"; do echo "-$name" > "$cgroup/cgroup.subtree_control" || rc=1; done
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
for name in cpuset memory; do
    if ! grep -qw "$name" "$cgroup/cgroup.subtree_control"; then
        echo "+$name" > "$cgroup/cgroup.subtree_control"
        added+=("$name")
    fi
done
mkdir "$group"
owned=1
[[ -e $group/cgroup.kill && -e $group/cpuset.cpus.partition ]] || {
    echo 'This kernel lacks cgroup.kill or cpuset partitions.' >&2; exit 1; }
echo "$node" > "$group/cpuset.mems"
echo "$reserved" > "$group/cpuset.cpus"
if [[ -f $group/cpuset.cpus.exclusive ]]; then echo "$reserved" > "$group/cpuset.cpus.exclusive"; fi
echo root > "$group/cpuset.cpus.partition"
[[ $(cat "$group/cpuset.cpus.partition") == root && $(cat "$group/cpuset.cpus.effective") == "$reserved" ]] || {
    echo "Could not reserve all hardware threads of cores $reserved." >&2; exit 1; }
gib=$((1024*1024*1024))
available_kib=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
limit=$((available_kib*1024 - 4*gib))
(( limit > 0 )) || { echo 'Less than 4 GiB available for host headroom.' >&2; exit 1; }
cap=$((3*workers*gib))
if (( cap < 22*gib )); then cap=$((22*gib)); fi
if (( limit > cap )); then limit=$cap; fi
echo "$limit" > "$group/memory.max"
echo "$((limit*9/10))" > "$group/memory.high"
if [[ -f $group/memory.swap.max ]]; then echo "$gib" > "$group/memory.swap.max"; fi
echo 1 > "$group/memory.oom.group"
for dir in /sys/devices/system/cpu/cpufreq/policy*; do
    f=$dir/scaling_governor
    [[ -w $f && -r $dir/related_cpus && -r $dir/scaling_available_governors ]] || continue
    grep -qw performance "$dir/scaling_available_governors" || continue
    shared=0
    for cpu in $(cat "$dir/related_cpus"); do
        [[ " $reserved_ids " == *" $cpu "* ]] || shared=1
    done
    if (( ! shared )); then
        governors[$f]=$(cat "$f")
        echo performance > "$f"
    fi
done
echo "Reserved CPUs $reserved, $workers physical workers ($cpus), NUMA node $node, memory.max $limit bytes."
(
    echo "$BASHPID" > "$group/cgroup.procs"
    exec "${as_user[@]}" env LC_ALL=C PYTHONDONTWRITEBYTECODE=1 BENCH_CPUS="$cpus" BENCH_RESERVED="$reserved" \
        BENCH_NODE="$node" BENCH_GROUP="${group##*/}" taskset -c "$cpus" python3 -B "$here/bench.py" full --work-dir "$work" "${data[@]}" "${resume[@]}"
) &
worker=$!
wait "$worker"
