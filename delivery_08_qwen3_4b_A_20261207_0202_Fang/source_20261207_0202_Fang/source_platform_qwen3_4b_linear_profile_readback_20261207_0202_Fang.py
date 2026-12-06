"""Validate the complete set of concurrent 4B XRT buffer readbacks."""

import hashlib
import json


def require(ok, message):
    if not ok:
        raise ValueError(message)


def validate(raw, link, layers, cma_begin, cma_end):
    require(layers in (1, 24, 30, 36) and 0 <= cma_begin < cma_end <= 2**31, "unexpected trial range")
    meta = link["container_metadata"]
    groups = meta["xrt_group_ids"]
    require(len(groups) == len(meta["address_windows"]) == 6 and
            all(type(g) is int and g >= 0 for g in groups), "invalid link groups")
    first, *buffers, last = [json.loads(line) for line in raw.splitlines() if line.strip()]
    require(first["uuid"] == link["xclbin_uuid"] and first["groups"] == groups and
            first["page_bytes"] == 4096 and isinstance(first["device"], str) and first["device"].strip(),
            "XRT identity or page size mismatch")
    # Scratch is allocated at open, then W and group-scale BOs per projection.
    layout = [(2, 65536), (3, 8192), (4, 262144), (5, 8192)]
    layout += [(0, 9830400), (1, 614400)] * (3 * layers)
    require(len(buffers) == len(layout), "incomplete buffer list")
    spans = []
    for index, (row, (arg, size)) in enumerate(zip(buffers, layout)):
        require((row["buffer"],row["argument"],row["bytes"]) == (index,arg,size), "allocation differs from host")
        address = row["address"]
        window = meta["address_windows"][arg]
        require(type(address) is int and address % 4096 == 0 and cma_begin <= address and
                address+size <= cma_end and window["base"] <= address and
                address+size <= window["base"]+window["span"], "BO outside CMA or argument aperture")
        spans.append((address,address+size))
    spans.sort()
    require(all(left[1] <= right[0] for left,right in zip(spans, spans[1:])), "overlapping BOs")
    total = sum(n for _,n in layout)
    require(last == dict(host_readback_bytes=total, simultaneous_buffers=len(layout), compute_submissions=0),
            "simultaneous readback incomplete")
    return dict(device_name=first["device"], device_index=0, argument_groups=groups,
                argument_address_windows=meta["address_windows"], xclbin_uuid=first["uuid"],
                xclbin_sha256=link["xclbin_sha256"], verified_bo_budget_bytes=total,
                bo_charge_alignment=8192, layers_in_trial=layers, buffer_count=len(layout),
                lowest_address=spans[0][0], end_exclusive=spans[-1][1],
                readback_log_sha256=hashlib.sha256(raw).hexdigest())
