"""Launch the installed ARM64 model and text gateway for one leased offline board run."""
import argparse
import http.client
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import time
import uuid

from offline_sessions import network_state, observe, save
from quality_batch import MODEL_SHA256, SETTINGS, require, sha
from worker_observation import digest, listener, pin_model

if Path(__file__).is_file():
    sys.path.append(str(Path(__file__).resolve().parents[2]/"platform/a1"))
from lease import CENTRAL, require as require_lease


GATEWAY = "d11_20261126_0235_Fang/text_gateway.mjs"


def verify_installed(runtime, web, runtime_release, web_release):
    release = json.loads(runtime_release.read_bytes())
    web_record = json.loads(web_release.read_bytes())
    require(release["scope"] == "AARCH64_CANDIDATE_RUNTIME" and
            release["model_sha256"] == web_record["model_sha256"] == MODEL_SHA256,
            "release model differs")
    manifest = json.loads((runtime/"manifest.json").read_bytes())
    expected_manifest = {k:v for k,v in release.items() if k not in ("archive","archive_bytes","archive_sha256")}
    require(manifest == expected_manifest, "runtime manifest differs from release")
    web_raw = (web/"manifest.json").read_bytes()
    require(sha(web_raw) == web_record["manifest_sha256"], "web manifest differs from release")
    files = json.loads(web_raw)
    require(GATEWAY in files and "runtime/node" in files, "incomplete web release")
    for name, expected in files.items():
        require(digest(web/name) == expected, "installed web file differs: " + name)
    for name, item in release["members"].items():
        path = runtime/name
        require(path.stat().st_size == item["bytes"] and digest(path) == item["sha256"],
                "installed runtime file differs: " + name)
    for p in (runtime/"bin/llama-server", runtime/"lib/libqwen3_4b_linear.so", web/"runtime/node"):
        with p.open("rb") as f:
            elf = f.read(20)
        require(elf[:6] == b"\x7fELF\x02\x01" and elf[18:20] == b"\xb7\x00",
                "expected little-endian AArch64 ELF: " + p.name)
    return release


def request(port, path):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        body = response.read()
        return json.loads(body) if response.status == 200 else None
    finally:
        connection.close()


def wait_ready(proc, port, path, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        require(proc.poll() is None, f"service exited during startup: {proc.returncode}")
        try:
            if request(port, path) is not None:
                return listener(Path("/proc")/str(proc.pid), port)
        except (OSError, http.client.HTTPException):
            pass
        time.sleep(1)
    raise TimeoutError("service readiness deadline exceeded")


def launch(args):
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    machine = digest(Path("/etc/machine-id"))
    policy = json.loads(args.policy.read_bytes())
    require(platform.machine() == "aarch64" and machine == policy["machine_sha256"] and
            boot != str(uuid.UUID(args.previous_boot)), "board identity or cold boot differs")
    require(os.geteuid() != 0, "run as the board application user inside the coordinator's lease")
    def check_lease():
        lease = require_lease(CENTRAL, os.environ.get("A1_BOARD_LEASE",""), machine+":"+boot)
        require(lease["owner"] == "A", "expected A's board lease")
    check_lease()
    require(0 < args.model_port < 65536 and 0 < args.web_port < 65536 and
            args.model_port != args.web_port, "invalid service ports")
    network_state()
    release = verify_installed(args.runtime, args.web, args.runtime_release, args.web_release)
    cfg = json.loads(args.deployment.read_bytes())
    require(digest(args.runtime_release) == policy["release_manifest_sha256"] and
            digest(args.deployment) == policy["deployment_sha256"] and cfg["fpga_required"] is True and
            cfg["trace_batches"] is True and cfg["projections"] and cfg["model_sha256"] == MODEL_SHA256 and
            release["members"]["bin/llama-server"]["sha256"] == policy["executable_sha256"] and
            (args.deployment.parent/cfg["host_library"]["file"]).samefile(args.runtime/"lib/libqwen3_4b_linear.so"),
            "installed route differs from selected policy")
    require(digest(args.fixtures) == policy["full_requests_sha256"], "unexpected quality fixture")
    pin = pin_model(args.model)
    require(pin["sha256"] == MODEL_SHA256, "unexpected GGUF")
    run = args.output.resolve()
    run.mkdir(mode=0o700, exist_ok=False)
    args.model_pin = run/"model-pin.json"
    save(args.model_pin, pin)
    args.log = run/"model.log"
    args.web_manifest = args.web/"manifest.json"
    args.output = run/"offline-sessions"
    state = dict(status="STARTING", boot_id=boot, machine_sha256=machine, model_pid=None, gateway_pid=None)
    env = os.environ.copy()
    for key in ("A1_BOARD_LEASE", "A1_LEASE_TOKEN", "QWEN3_4B_DEPLOYMENT", "QWEN3_4B_TRACE_JOBS"):
        env.pop(key, None)
    cmd = [str(args.runtime/"bin/llama-server"), "-m", str(args.model), "--host", "127.0.0.1",
           "--port", str(args.model_port)]
    for key, value in SETTINGS.items():
        cmd.append(key)
        if value is not True:
            cmd.append(value)
    try:
        with args.log.open("xb") as log:
            model = subprocess.Popen(cmd, stdout=log, stderr=log, start_new_session=True,
                                     env=dict(env, QWEN3_4B_DEPLOYMENT=str(args.deployment.resolve())))
        args.pid = state["model_pid"] = model.pid
        save(run/"services.json", state)
        wait_ready(model, args.model_port, "/health", 1200)
        web_cmd = [str(args.web/"runtime/node"), str(args.web/GATEWAY), str(args.web_port),
                   str(args.model_port), str(run/"sessions")]
        with (run/"gateway.log").open("xb") as log:
            gateway = subprocess.Popen(web_cmd, stdout=log, stderr=log, env=env, start_new_session=True)
        args.gateway_pid = state["gateway_pid"] = gateway.pid
        save(run/"services.json", state)
        wait_ready(gateway, args.web_port, "/api/cases", 90)
        observe(args, before_turn=check_lease)
        gateway.terminate()
        state["gateway_exit"] = gateway.wait(timeout=60)
        require(state["gateway_exit"] == 0, "gateway did not drain normally")
        slots = request(args.model_port, "/slots")
        require(isinstance(slots, list) and len(slots) == 1 and slots[0]["is_processing"] is False,
                "model slot is not idle after closing the gateway")
        model.terminate()
        state["model_exit"] = model.wait(timeout=120)
        require(state["model_exit"] == 0, "model service did not exit normally")
        state["status"] = "SERVICES_EXITED_AFTER_12_TURNS"
    except BaseException as error:
        state.update(status="REQUIRES_COORDINATOR_REVIEW", error=repr(error))
        raise
    finally:
        save(run/"services.json", state)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("runtime", "web", "runtime_release", "web_release", "policy", "fixtures",
                 "deployment", "model", "output"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--previous-boot", required=True)
    parser.add_argument("--model-port", required=True, type=int)
    parser.add_argument("--web-port", required=True, type=int)
    launch(parser.parse_args())
