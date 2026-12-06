"""Sample Linux PTE presence by GGUF file offset without touching model data.

Pass a previously verified model and its analyze_gguf_pages.py layout. Page
counts are unique file offsets in this process, including overlapping VMAs
only once. They describe mapped pages, not CMA ownership or total file cache.
"""
import argparse
import array
import json
import os
from pathlib import Path
import time


def model_maps(proc, stat):
    result = []
    for line in (proc / "maps").read_text().splitlines():
        span, mode, offset, device, inode, *_ = line.split(maxsplit=5)
        major, minor = (int(v, 16) for v in device.split(":"))
        if (major, minor, int(inode)) == (os.major(stat.st_dev), os.minor(stat.st_dev), stat.st_ino):
            start, end = (int(v, 16) for v in span.split("-"))
            result.append((start, end, int(offset, 16), mode))
    return result


def sample(pid, source, layout, stage):
    proc = Path("/proc") / str(pid)
    page = os.sysconf("SC_PAGE_SIZE")
    stat = source.stat()
    if (page, stat.st_size) != (layout["page_bytes"], layout["gguf_bytes"]):
        raise ValueError("layout page or file size mismatch")
    start_ticks = (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]
    maps = model_maps(proc, stat)
    started = time.time()
    # 0 = unmapped, 1 = mapped without a present PTE, 2 = present.
    state = bytearray((stat.st_size + page - 1) // page)
    with (proc / "pagemap").open("rb", buffering=0) as pagemap:
        for start, end, offset, mode in maps:
            if "w" in mode:
                raise ValueError("writable GGUF mapping cannot identify original weight pages")
            if any(v % page for v in (start, end, offset)):
                raise ValueError("unaligned VMA")
            first = offset // page
            count = min((end - start) // page, len(state) - first)
            if count <= 0:
                continue
            pagemap.seek(start // page * 8)
            for i in range(0, count, 8192):
                n = min(8192, count - i)
                entries = array.array("Q")
                entries.frombytes(pagemap.read(n * 8))
                if len(entries) != n:
                    raise IOError("short pagemap read")
                for j, entry in enumerate(entries, first + i):
                    state[j] = max(state[j], 1 + (entry >> 63))
    if (start_ticks != (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]
            or maps != model_maps(proc, stat)):
        raise RuntimeError("process or model VMAs changed during sampling")
    rows = []
    intervals = []
    for r in layout["projection"]:
        lo, hi = r["interior_begin"], r["interior_end"]
        if not (0 <= lo <= hi <= stat.st_size and lo % page == hi % page == 0):
            raise ValueError("invalid tensor page interval")
        intervals.append((lo, hi))
        section = state[lo // page:hi // page]
        rows.append(dict(layer=r["layer"], op=r["op"], interior_bytes=hi-lo,
                         mapped_bytes=(len(section)-section.count(0))*page,
                         present_bytes=section.count(2)*page))
    intervals.sort()
    if any(a[1] > b[0] for a, b in zip(intervals, intervals[1:])):
        raise ValueError("overlapping tensor page intervals")
    mem = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":")
        if key in ("MemAvailable", "Cached", "CmaTotal", "CmaFree"):
            mem[key] = int(value.split()[0])
    return dict(stage=stage, pid=pid, start_ticks=start_ticks, sample_unix=started,
                sample_seconds=time.time()-started, page_bytes=page, meminfo_kib=mem,
                boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                model_path=str(source), model_device=stat.st_dev, model_inode=stat.st_ino,
                layout_model_sha256=layout["model_sha256"], model_vmas=len(maps),
                mapped_bytes=(len(state)-state.count(0))*page, present_bytes=state.count(2)*page,
                projections=rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pid", type=int)
    parser.add_argument("model", type=Path)
    parser.add_argument("layout", type=Path)
    parser.add_argument("stage")
    args = parser.parse_args()
    print(json.dumps(sample(args.pid, args.model, json.loads(args.layout.read_text()), args.stage)))
