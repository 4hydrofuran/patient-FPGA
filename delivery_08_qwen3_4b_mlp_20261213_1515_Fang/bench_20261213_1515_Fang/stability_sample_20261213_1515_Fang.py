"""Stream Linux thermal, CPU-frequency, OOM and memory observations as JSON lines."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import time


def sample_stream(duration, interval, output, stop=None, ready=None, extra=None, include_memory=True):
    hwmon = Path("/sys/class/hwmon")
    temp = {}
    fan = {}
    for device in sorted(hwmon.glob("hwmon*")):
        name = (device/"name").read_text().strip()
        for group, files in ((temp,device.glob("temp*_input")),(fan,device.glob("pwm[0-9]"))):
            for f in sorted(files):
                key = f"{name}/{device.name}/{f.name}"
                group[key] = f
    if not temp:
        raise RuntimeError("no temperature channels found")
    thresholds = {}
    for key,f in temp.items():
        for p in f.parent.glob(f.name.removesuffix("_input")+"_*"):
            if p.name.endswith(("_crit","_max","_label")):
                thresholds[key+"/"+p.name] = p.read_text().strip()
    zones = {}
    for zone in Path("/sys/class/thermal").glob("thermal_zone*"):
        zones[zone.name] = {p.name:p.read_text().strip() for p in zone.iterdir()
                            if p.name=="type" or p.name.startswith("trip_point_")}
    policies = sorted(Path("/sys/devices/system/cpu/cpufreq").glob("policy*"))
    cpu = {p.name:{name:(p/name).read_text().strip() for name in
                   ("scaling_governor","related_cpus","scaling_min_freq","scaling_max_freq")} for p in policies}
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    def emit(obj):
        print(json.dumps(obj),file=output,flush=True)
    emit(dict(kind="start",machine_sha256=hashlib.sha256(Path("/etc/machine-id").read_bytes()).hexdigest(),
              boot_id=boot,temp_millidegree_paths={k:str(f) for k,f in temp.items()},
              hwmon_labels_and_limits=thresholds,thermal_zone_trip_points=zones,cpufreq_policies=cpu,
              fan_pwm_paths={k:str(f) for k,f in fan.items()},interval_s=interval))
    begin = time.monotonic()
    due = begin
    count = 0
    while True:
        now = time.monotonic()
        if now<due:
            if stop is None:
                time.sleep(due-now)
            else:
                stop.wait(due-now)
        optional = {}
        if include_memory:
            memory = {}
            for line in Path("/proc/meminfo").read_text().splitlines():
                key,_,value = line.partition(":")
                if key in ("MemAvailable","CmaFree"):
                    amount,unit=value.split()
                    if unit!="kB": raise ValueError("unexpected memory unit")
                    memory[key]=int(amount)
            optional["memory_kib"] = memory
        vmstat = dict(s.split() for s in Path("/proc/vmstat").read_text().splitlines())
        emit(dict(kind="sample",monotonic_ns=time.monotonic_ns(),
                  temp_millidegrees={k:int(p.read_text()) for k,p in temp.items()},
                  fan_pwm={k:int(p.read_text()) for k,p in fan.items()},
                  cpufreq_scaling_cur_khz={p.name:int((p/"scaling_cur_freq").read_text()) for p in policies},
                  oom_kill_total=int(vmstat["oom_kill"]),**optional,
                  **(extra() if extra else {})))
        count+=1
        if ready is not None:
            ready.set()
        if (stop is not None and stop.is_set()) or (duration is not None and time.monotonic()>=begin+duration):
            break
        due=max(due+interval,time.monotonic())
        if duration is not None:
            due=min(begin+duration,due)
    emit(dict(kind="end",samples=count,elapsed_s=time.monotonic()-begin,boot_id=boot))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--duration-s",type=int,required=True)
    parser.add_argument("--interval-s",type=int,default=5)
    parser.add_argument("--output",type=Path,help="create a local JSONL record (default stdout)")
    args=parser.parse_args()
    if min(args.duration_s,args.interval_s)<=0:
        parser.error("duration and interval must be positive")
    if args.output:
        with args.output.open("x",encoding="utf8") as output:
            sample_stream(args.duration_s,args.interval_s,output)
    else:
        sample_stream(args.duration_s,args.interval_s,sys.stdout)
