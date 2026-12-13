"""Identify the local llama-server and sample Linux memory during a request."""
import hashlib
import json
import os
from pathlib import Path
import threading
import time


def digest(path):
    sha = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            sha.update(block)
    return sha.hexdigest()


def file_id(path):
    s = path.stat()
    return dict(device=s.st_dev, inode=s.st_ino, size=s.st_size,
                mtime_ns=s.st_mtime_ns, ctime_ns=s.st_ctime_ns)


def start_ticks(proc):
    return int((proc/"stat").read_text().rsplit(")", 1)[1].split()[19])


def listener(proc, port):
    address = f"0100007F:{port:04X}"
    inodes = [cols[9] for line in (proc/"net/tcp").read_text().splitlines()[1:]
              if (cols := line.split())[1] == address and cols[3] == "0A"]
    if len(inodes) != 1:
        raise ValueError("expected a single IPv4 loopback listener")
    link = f"socket:[{inodes[0]}]"
    for fd in (proc/"fd").iterdir():
        try:
            if os.readlink(fd) == link:
                return int(inodes[0])
        except FileNotFoundError:
            continue
    raise ValueError("worker does not own the requested listening socket")


def identity(pid, port):
    proc = Path("/proc")/str(pid)
    ticks = start_ticks(proc)
    sock = listener(proc, port)
    argv = [os.fsdecode(a) for a in (proc/"cmdline").read_bytes().split(b"\0") if a]
    if not argv or Path(argv[0]).name != "llama-server":
        raise ValueError("expected the model server")
    def arg(name):
        if argv.count(name) != 1:
            raise ValueError("expected one worker option " + name)
        return argv[argv.index(name)+1]
    settings = {k:arg(k) for k in ("-t","-tb","-np","-ngl","-c","-b","-ub","--reasoning","--alias")}
    settings.update({k:k in argv for k in ("--no-repack","--no-warmup","--offline")})
    if arg("--host") != "127.0.0.1" or int(arg("--port")) != port:
        raise ValueError("server endpoint differs from the requested endpoint")
    cwd = (proc/"cwd").resolve(strict=True)
    model = (cwd/arg("-m")).resolve(strict=True)
    mapped = set()
    for line in (proc/"maps").read_text().splitlines():
        fields = line.split(maxsplit=5)
        major,minor = (int(v,16) for v in fields[3].split(":"))
        mapped.add((os.makedev(major,minor),int(fields[4])))
    def require_mapped(path):
        ident = file_id(path)
        if (ident["device"],ident["inode"]) not in mapped:
            raise ValueError("file identity absent from worker mappings: " + path.name)
        return ident
    config = None
    env = {}
    # Read only the two routing controls into the receipt.
    for item in (proc/"environ").read_bytes().split(b"\0"):
        key, _, value = item.partition(b"=")
        if key in (b"QWEN3_4B_DEPLOYMENT",b"QWEN3_4B_TRACE_JOBS"):
            env[key] = os.fsdecode(value)
    if b"QWEN3_4B_DEPLOYMENT" in env:
        path = (cwd/env[b"QWEN3_4B_DEPLOYMENT"]).resolve(strict=True)
        raw = path.read_bytes()
        cfg = json.loads(raw)
        fused = cfg.get("backend") == "QWEN3_4B_FUSED"
        selection = cfg.get("layers" if fused else "projections")
        if cfg["fpga_required"] is not True or not selection:
            raise ValueError("missing required candidate route")
        library = path.parent/cfg["host_library"]["file"]
        require_mapped(library)
        library_hash = digest(library)
        if library_hash != cfg["host_library"]["sha256"]:
            raise ValueError("mapped host library differs from deployment")
        config = dict(sha256=hashlib.sha256(raw).hexdigest(), host_library_sha256=library_hash,
                      trace_batches=cfg.get("trace_batches",False))
        if fused:
            config["fused_layers"] = selection
        else:
            config["selected_projections"] = len(selection)
    record = dict(pid=pid, start_ticks=ticks, socket_inode=sock, port=port,
                  executable_sha256=digest(proc/"exe"), settings=settings,
                  model_file=require_mapped(model), deployment=config, trace_jobs=env.get(b"QWEN3_4B_TRACE_JOBS")=="1")
    if start_ticks(proc) != ticks or listener(proc,port) != sock:
        raise ValueError("model worker changed during identification")
    return record


def memory_sample(proc):
    def kib(path, keys, optional=()):
        data = {}
        for line in path.read_text().splitlines():
            key, _, rest = line.partition(":")
            if key in keys or key in optional:
                n, unit = rest.split()
                if unit != "kB":
                    raise ValueError("unexpected kernel memory unit")
                data[key] = int(n)
        if not keys <= data.keys():
            raise ValueError("incomplete proc memory sample")
        return data
    t = time.monotonic_ns()
    m = kib(Path("/proc/meminfo"), {"MemTotal","MemAvailable","MemFree"}, ("CmaFree",))
    p = kib(proc/"status", {"VmRSS","VmHWM"})
    # Non-CMA development kernels can still exercise the sampling path.
    return dict(monotonic_ns=t, model_rss_kib=p["VmRSS"], model_lifetime_hwm_kib=p["VmHWM"],
                system_occupied_kib=m["MemTotal"]-m["MemFree"],
                system_unavailable_kib=m["MemTotal"]-m["MemAvailable"], cma_free_kib=m.get("CmaFree"))


class MemoryWindow:
    def __init__(self, pid, interval=2.0):
        self.proc = Path("/proc")/str(pid)
        self.interval = interval
        self.stop = threading.Event()
        self.samples = []
        self.error = None
        self.thread = threading.Thread(target=self._collect,daemon=True)

    def _collect(self):
        try:
            while not self.stop.wait(self.interval):
                self.samples.append(memory_sample(self.proc))
        except Exception as error:
            self.error = error

    def __enter__(self):
        self.samples.append(memory_sample(self.proc))
        self.thread.start()
        return self

    def __exit__(self, kind, value, traceback):
        self.stop.set()
        self.thread.join()
        if kind is None:
            if self.error is not None:
                raise self.error
            self.samples.append(memory_sample(self.proc))


def pin_model(path):
    before = file_id(path)
    sha = digest(path)
    if before != file_id(path):
        raise ValueError("model changed during hash verification")
    return dict(model_file=before, sha256=sha)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Fingerprint the model once before starting timed workers.")
    parser.add_argument("model", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    pin = pin_model(args.model)
    with args.output.open("x",encoding="utf-8") as f:
        json.dump(pin,f,indent=2)
