// Package monitor collects agentless server metrics over SSH, stores history, evaluates alerts, runs website
// uptime checks and watches backup freshness (blueprint §5.9–5.11).
package monitor

// The commands below are fixed in code (MON-03): no user input is ever interpolated into them. Service and
// container actions use a separate allowlisted builder (actions.go) that validates every argument.

// LightScript runs every 30 seconds: CPU, load, memory, network, uptime.
const LightScript = `LC_ALL=C; export LC_ALL
echo '##sys'
echo "hostname=$(hostname 2>/dev/null)"
echo "kernel=$(uname -sr 2>/dev/null)"
echo "uptime=$(cut -d' ' -f1 /proc/uptime 2>/dev/null)"
echo '##cpu'
grep '^cpu' /proc/stat
echo '##load'
cat /proc/loadavg
echo '##mem'
grep -E '^(MemTotal|MemFree|MemAvailable|Buffers|Cached|SwapTotal|SwapFree):' /proc/meminfo
echo '##net'
tail -n +3 /proc/net/dev
`

// HeavyScript runs every 5 minutes: storage, processes, services, containers, security, listening ports.
const HeavyScript = `LC_ALL=C; export LC_ALL
echo '##os'
( . /etc/os-release 2>/dev/null && echo "os=$PRETTY_NAME" )
echo "cores=$(grep -c '^processor' /proc/cpuinfo 2>/dev/null)"
echo "cpumodel=$(grep -m1 'model name' /proc/cpuinfo 2>/dev/null | cut -d: -f2- | sed 's/^ //')"
echo '##disk'
df -P -B1 -x tmpfs -x devtmpfs -x squashfs -x overlay 2>/dev/null | tail -n +2
df -P -B1 -t overlay / 2>/dev/null | tail -n +2
echo '##inode'
df -Pi -x tmpfs -x devtmpfs -x squashfs -x overlay 2>/dev/null | tail -n +2
df -Pi -t overlay / 2>/dev/null | tail -n +2
echo '##diskio'
cat /proc/diskstats 2>/dev/null
echo '##temp'
cat /sys/class/thermal/thermal_zone*/temp 2>/dev/null
echo '##procs'
ps -eo pid=,user=,comm=,pcpu=,pmem= --sort=-pcpu 2>/dev/null | head -n 10
echo '##procsmem'
ps -eo pid=,user=,comm=,pcpu=,pmem= --sort=-pmem 2>/dev/null | head -n 10
echo '##tcp'
if command -v ss >/dev/null 2>&1; then ss -H -tn state established 2>/dev/null | wc -l; fi
echo '##listen'
if command -v ss >/dev/null 2>&1; then ss -H -ltnp 2>/dev/null | head -n 50; fi
echo '##services'
if command -v systemctl >/dev/null 2>&1; then systemctl list-units --type=service --all --no-legend --no-pager --plain 2>/dev/null; fi
echo '##enabled'
if command -v systemctl >/dev/null 2>&1; then systemctl list-unit-files --type=service --no-legend --no-pager --plain 2>/dev/null; fi
echo '##docker'
if command -v docker >/dev/null 2>&1; then docker ps -a --no-trunc --format '{{.ID}}|{{.Names}}|{{.Image}}|{{.State}}|{{.Status}}|{{.Ports}}' 2>/dev/null; fi
echo '##dockerstats'
if command -v docker >/dev/null 2>&1; then docker stats --no-stream --format '{{.ID}}|{{.CPUPerc}}|{{.MemUsage}}' 2>/dev/null; fi
echo '##security'
echo "failed=$( (journalctl -q --since '-24 hours' 2>/dev/null | grep -c 'Failed password') 2>/dev/null || echo 0)"
echo "reboot=$([ -f /var/run/reboot-required ] && echo 1 || echo 0)"
echo "updates=$( (apt-get -s upgrade 2>/dev/null | grep -c '^Inst') 2>/dev/null || echo 0)"
echo "secupdates=$( (apt-get -s upgrade 2>/dev/null | grep '^Inst' | grep -ci security) 2>/dev/null || echo 0)"
`
