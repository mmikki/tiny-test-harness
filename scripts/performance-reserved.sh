#!/bin/sh
# Run scripts/performance-compare.sh on half of the computer's cores, with
# nothing else on them, at a steady clock speed and with 4 GB of memory:
#
#   sudo scripts/performance-reserved.sh CHANGED [RUNS] [SECONDS] [PROTOCOL]
#
# It needs root for what it changes, and puts back when it ends, also when it
# is interrupted:
#   - every other program, of the system and the users, stays on the other cores;
#   - turbo off, and the processors' governor "performance";
#   - no sleep meanwhile, also with the lid closed.
# All of it is temporary: if this script is killed outright, a restart of the
# computer puts everything back. The measurement itself runs as you, not root.
# Memory's speed, the processors' last cache, the disk and heat stay shared.
set -eu
[ "$(id -u)" = 0 ] && [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ] || {
    echo "start it with sudo, from your own account" >&2
    exit 2
}
[ $# -ge 1 ] || { echo "usage: sudo $0 CHANGED [RUNS] [SECONDS] [PROTOCOL]" >&2; exit 2; }
project=$(cd "$(dirname "$0")/.." && pwd)
changed=$(cd "$1" && pwd)
shift
for supply in /sys/class/power_supply/*; do
    if [ "$(cat "$supply/type" 2>/dev/null)" = Mains ] && [ "$(cat "$supply/online")" = 0 ]; then
        echo "connect the charger first: the clock speed is lower on battery" >&2
        exit 2
    fi
done

# The second half of the cores, each with all its threads, and the rest.
list() { lscpu -p=CPU,CORE | awk -F, -v half="$1" '
    !/^#/ { cpu[n++] = $1; core[$1] = $2; if ($2 > last) last = $2 }
    END { for (i = 0; i < n; i++) if ((core[cpu[i]] > last / 2) == half) s = s (s == "" ? "" : ",") cpu[i]; print s }'; }
reserved=$(list 1)
others=$(list 0)
[ -n "$reserved" ] && [ -n "$others" ] || { echo "this computer has only one core" >&2; exit 2; }

unit=tth-performance
cpus=/sys/devices/system/cpu
saved=$(mktemp -d)
save() { [ ! -w "$1" ] || cat "$1" >"$saved/$(echo "$1" | tr / _)"; }
put_back() { [ ! -f "$saved/$(echo "$1" | tr / _)" ] || cat "$saved/$(echo "$1" | tr / _)" >"$1" || true; }
settings="$cpus/intel_pstate/no_turbo $cpus/cpufreq/boost $(ls $cpus/cpu*/cpufreq/scaling_governor)
    $(ls $cpus/cpu*/cpufreq/energy_performance_preference 2>/dev/null || true)"
for file in $settings; do save "$file"; done
user_cpus=$(systemctl show --property AllowedCPUs --value user.slice)
system_cpus=$(systemctl show --property AllowedCPUs --value system.slice)

restore() {
    trap - EXIT
    trap '' INT TERM HUP
    systemctl stop "$unit.service" 2>/dev/null || true
    systemctl set-property --runtime user.slice "AllowedCPUs=$user_cpus" || true
    systemctl set-property --runtime system.slice "AllowedCPUs=$system_cpus" || true
    for file in $settings; do put_back "$file"; done
    rm -rf "$saved"
    echo "the computer's settings are back as they were"
}
trap restore EXIT
trap 'exit 130' INT TERM HUP

systemctl set-property --runtime user.slice "AllowedCPUs=$others"
systemctl set-property --runtime system.slice "AllowedCPUs=$others"
for file in $cpus/cpu*/cpufreq/scaling_governor; do echo performance >"$file"; done
if [ -w "$cpus/intel_pstate/no_turbo" ]; then
    echo 1 >"$cpus/intel_pstate/no_turbo"
elif [ -w "$cpus/cpufreq/boost" ]; then
    echo 0 >"$cpus/cpufreq/boost"
fi
echo "processors $reserved are for the measurement, and $others for everything else"

home=$(getent passwd "$SUDO_USER" | cut -d: -f6)
systemd-inhibit --what=sleep:idle:handle-lid-switch --why="a performance measurement" \
    systemd-run --quiet --wait --pipe --collect --unit="$unit" --slice=tthperformance.slice \
    --property=AllowedCPUs="$reserved" --property=MemoryMax=4G --property=MemorySwapMax=0 \
    --property=WorkingDirectory="$project" --uid="$SUDO_USER" \
    --setenv=HOME="$home" --setenv=XDG_RUNTIME_DIR="/run/user/$(id -u "$SUDO_USER")" --setenv=PATH=/usr/local/bin:/usr/bin:/bin \
    "$project/scripts/performance-compare.sh" "$changed" "$@"
