"""Take a managed, allocation-only window for the reviewed 4B container."""
import hashlib
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from types import SimpleNamespace

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
from capacity_window import CapacityWindow
from accelerator_release_gate_v2 import require_release
from idle_board_trial import RESTORE, check_loaded, check_removed
from isolated_idle_policy import CENTRAL, DEFAULT, KERNEL, LIBRARIES, MACHINE, digest, trusted_file
from mlp_base import check_topology
from profile_readback import require, validate


def run(boot, reviewed_log, layers, mode="capacity"):
    compute=mode!="capacity"
    web=mode=="--web"
    multi=mode in ("--multi","--web")
    graph=mode in ("--graph","--multi","--web")
    require(os.geteuid() == 0 and os.uname().release == KERNEL and digest("/etc/machine-id") == MACHINE,
            "wrong execution host")
    require(Path("/proc/sys/kernel/random/boot_id").read_text().strip() == boot and
            "cma=1300M" in Path("/proc/cmdline").read_text().split(), "wrong cold boot")
    require(layers in (1,24,30,36) and BASE.name.startswith("qwen4b-profile-"), "invalid trial")
    trusted_file(BASE)
    pins = json.loads((BASE/"pins.json").read_bytes())
    for name, expected in pins.items():
        path = BASE/name
        trusted_file(path)
        require(digest(path) == expected, "staged input differs: "+name)
    for path, expected in LIBRARIES.items():
        require(digest(path) == expected, "XRT library differs")
    for name, expected in RESTORE.items():
        require(digest(Path("/lib/firmware/xilinx")/DEFAULT/name) == expected, "default firmware differs")
    link = json.loads((BASE/"link-result.json").read_bytes())
    require(link["target_mhz"] in (150,200) and link["routed"]["timing_and_routing_met"],"unverified kernel clock")
    app = "qwen3-4b-"+str(link["target_mhz"])
    binaries = (app+".bit.bin", app+".dtbo", "shell.json")
    package = json.loads((BASE/"manifest.json").read_bytes())
    require(package["scope"] == "OFFLINE_PAIRED_4B_FIRMWARE" and
            package["link_review_sha256"] == pins["link-result.json"] and
            package["files"]["runtime/"+app+".xclbin"] == pins[app+".xclbin"] == link["xclbin_sha256"],
            "container/firmware review mismatch")
    for name in binaries:
        require(package["files"]["firmware/"+app+"/"+name] == pins[name], "unexpected firmware "+name)
    require(not (CENTRAL/"active").exists() and not Path("/sys/module/zocl").exists(), "board occupied")
    require(subprocess.run(["pgrep","-x","llama-server"]).returncode == 1, "model worker still active")
    units = subprocess.check_output(["systemctl","list-units","--state=active","--no-legend",
                                     "qwen4b-quality-*.service"],text=True)
    require(not units.strip(), "quality supervisor still active")
    p = CapacityWindow(boot,BASE.name)
    require(not os.path.lexists(p.target) and not (CENTRAL/"history"/p.package).exists(), "trial already used")
    for name in binaries[:2]:
        require(not os.path.lexists(Path("/lib/firmware")/name), "firmware name already occupied")
    raw = subprocess.check_output(["dmesg","--raw"]).decode()
    require(hashlib.sha256(raw.encode()).hexdigest() == reviewed_log and
            p.kernel_gate.observe_action(boot,raw,reviewed_log,"none")["allowed"], "kernel log requires review")
    bases = re.findall(r"cma: Reserved 1300 MiB at (0x[0-9a-fA-F]+) on node", raw)
    require(len(bases) == 1,"CMA base unavailable")
    start = int(bases[0],16)
    before = p.snapshot("initial")
    require(before["overlays"] == {DEFAULT+"_image_1":"applied"} and not before["device_holders"] and
            subprocess.getoutput("systemctl is-active gdm.service") == "active", "unexpected initial state")
    if compute:
        require((layers in (24,30,36) and "-multi" in BASE.name if multi else
                 layers==1 and BASE.name.endswith("-graph" if graph else "-l0")) and
                json.loads((BASE/"inputs/profile.json").read_bytes())["boot_id"]==boot,
                "compute requires matching board profile")
        if multi:
            dep=json.loads((BASE/"inputs/deployment.json").read_bytes())
            require(dep["projections"]==[[i,op] for i in range(layers) for op in ("gate","up","down")],
                    "multilayer route differs from lease")
        scope="QWEN3_4B_STEP364_LAYER0_GRAPH" if graph else "QWEN3_4B_STEP364_LAYER0_SIX_PROJECTIONS"
        p.take(scope="QWEN3_4B_STEP364_MULTILAYER" if multi else scope,compute=True)
    else:
        p.take()
    try:
        p.service("stop")
        p.no_users(module_loaded=False)
        p.target.mkdir(mode=0o755)
        for name in binaries:
            shutil.copyfile(BASE/name,p.target/name)
            require(digest(p.target/name) == pins[name], "firmware staging mismatch")
        p.remove(DEFAULT)
        check_removed(p.snapshot("default_removed"),False)
        p.command(["insmod",str(p.driver)],True)
        check_removed(p.snapshot("driver_unbound"),True)
        require(Path("/sys/module/zocl/srcversion").read_text().strip() == "15F2AC2306CB3CB7257CFCB",
                "unexpected ZOCL driver")
        p.command(["dfx-mgr-client","-load",p.package],True)
        check_loaded(p.snapshot("fixture_loaded"),p.package)
        p.no_users(module_loaded=True)
        p.guard()
        if compute:
            # Keep the central deployment lock and lease while the normal backend holds the device lock.
            device_lock=p.held_locks[-1]
            require(os.path.samefile(device_lock.fileno(),"/run/lock/patient-qwen-linear.lock"),"wrong device lock")
            with (BASE/("generation.json" if graph else "projections.json")).open("xb") as output,(BASE/"worker.stderr").open("xb") as errors:
                fcntl.flock(device_lock,fcntl.LOCK_UN)
                try:
                    name="web_model_worker.py" if web else "multilayer_worker.py" if multi else ("layer0_graph_worker.py" if graph else "layer0_worker.py")
                    worker=subprocess.run([sys.executable,"-IB",BASE/name],stdout=output,stderr=errors)
                finally:
                    fcntl.flock(device_lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
            p.guard()
            if worker.returncode:
                closed=(BASE/"server-exit.json")
                require(multi and closed.exists() and json.loads(closed.read_bytes())["returncode"]==0,
                        "inspect failed worker before hardware release")
        else:
            with (BASE/"buffers.jsonl").open("xb") as output,(BASE/"worker.stderr").open("xb") as errors:
                worker = subprocess.run([BASE/"profile-buffers-a53",BASE/(app+".xclbin"),BASE/"link-result.json",
                                         str(layers)], stdout=output, stderr=errors)
        check_topology(p.snapshot("worker_exited"),p.package)
        scan,refs,allowed = p.observation()
        require_release(scan,refs,allowed,boot_id=boot)
        p.worker = SimpleNamespace(state="RELEASE_PRECHECK_PASSED")
        p.release_checked = True
        p.remove(p.package)
        check_removed(p.snapshot("fixture_removed"),True)
        p.no_users(module_loaded=True)
        p.command(["rmmod","zocl"],True)
        check_removed(p.snapshot("driver_removed"),False)
        p.command(["dfx-mgr-client","-load",DEFAULT],True)
        end = p.snapshot("default_restored")
        require(end["overlays"] == before["overlays"] and end["vart_sha256"] == before["vart_sha256"],
                "default restore mismatch")
        p.service("start")
        require(subprocess.getoutput("systemctl is-active gdm.service") == "active","GDM restore failed")
        p.finish()
    except Exception as error:
        if p.pl_mutation_started:
            p.park(repr(error))
        if p.gdm_isolated:
            p.service("start")
        p.finish()
        raise
    result = dict(worker_exit=worker.returncode, layers=layers, boot_id=boot, cma_begin=start,
                  cma_end_exclusive=start+(1300<<20), default_restored=True, lease_released=True,
                  compute_submissions=0, board_profile=None)
    if multi:
        result["compute_submissions"]=None
        if worker.returncode==0 and web:
            result["web_session"]=json.loads((BASE/"generation.json").read_bytes())["session"]
            result["web_model_turns"]=1
        elif worker.returncode==0:
            result["request_completed_calls"]=json.loads((BASE/"generation.json").read_bytes())["graph"]["completed_calls"]
    elif graph:
        log=(BASE/"server.log").read_text(errors="replace").splitlines()
        result["compute_submissions"]=sum("KV260_JOB_RETURN " in line for line in log)
        require(result["compute_submissions"]>0,"no hardware returns")
    elif compute:
        result["compute_submissions"]=6
        result["bit_exact_elements"]=sum(r["bit_exact_elements"] for r in json.loads((BASE/"projections.json").read_bytes()))
        require(result["bit_exact_elements"]==161280,"incomplete layer-0 result")
    elif worker.returncode == 0:
        profile = validate((BASE/"buffers.jsonl").read_bytes(),link,layers,start,result["cma_end_exclusive"])
        profile.update(status="BOARD_VERIFIED",boot_id=boot,source_xo_sha256=link["source_xo_sha256"],
                       kernel_build_id=0xB4040001,build_id_source="expected from accepted XO, compute check pending")
        result["board_profile"] = profile
    with (BASE/"result.json").open("x") as out:
        json.dump(result,out,indent=2)
    return worker.returncode


if __name__ == "__main__":
    mode=sys.argv[4] if len(sys.argv)==5 else "capacity"
    require(mode in ("capacity","--layer0","--graph","--multi","--web"),"unexpected window mode")
    raise SystemExit(run(sys.argv[1],sys.argv[2],int(sys.argv[3]),mode))
