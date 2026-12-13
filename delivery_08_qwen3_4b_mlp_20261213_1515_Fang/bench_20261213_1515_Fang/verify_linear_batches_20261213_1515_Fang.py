"""Compare one request's logged model rows, host submissions and graph publications."""
import argparse
import json
import re
from pathlib import Path

from expected_linear_calls import expected_calls

MARKER = "KV260_LINEAR_BATCH "
FIELDS = ("rows", "final_rows", "attempts_total", "completed_tiles_total",
          "published_projections_total", "linear_status", "graph_status")


def verify(projections, lines, initial=(0, 0, 0)):
    if not projections:
        raise ValueError("a linear candidate must select at least one projection")
    if len(initial) != 3 or any(type(n) is not int or n < 0 for n in initial):
        raise ValueError("invalid starting counter snapshot")
    prev = tuple(initial)
    batches = []
    for line in lines:
        if MARKER not in line:
            continue
        data = line.split(MARKER, 1)[1].strip().split()
        if len(data) != len(FIELDS):
            raise ValueError("incomplete batch record")
        values = {}
        for word in data:
            match = re.fullmatch(r"([a-z_]+)=(-?[0-9]+)", word)
            if not match or match[1] in values:
                raise ValueError("malformed batch field")
            values[match[1]] = int(match[2])
        if values.keys() != set(FIELDS):
            raise ValueError("missing or unexpected batch field")
        if values["graph_status"] or values["linear_status"]:
            raise ValueError(f"batch {len(batches) + 1} failed: {values}")
        rows, outputs = values["rows"], values["final_rows"]
        expected = expected_calls(projections, [(rows, outputs)])["expected_linear_calls"]
        published = sum(layer != 35 or outputs > 0 for layer, _ in projections)
        observed = tuple(values[k] for k in FIELDS[2:5])
        delta = tuple(new - old for new, old in zip(observed, prev))
        if delta != (expected, expected, published):
            raise ValueError(f"batch {len(batches) + 1}: observed {delta}, expected {(expected, expected, published)}")
        batches.append({"rows": rows, "final_rows": outputs, "expected_calls": expected,
                        "host_completed": delta[1], "graph_publications": delta[2]})
        prev = observed
    if not batches:
        raise ValueError("no KV260 batch records")
    return {"scope": "HOST_RETURNS_AND_GRAPH_PUBLICATION", "microbatches": batches,
            "completed_calls": prev[1] - initial[1], "graph_publications": prev[2] - initial[2],
            "hardware_global_count": None}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("projections", type=Path)
    parser.add_argument("log", type=Path, help="log segment for this request from its exclusive worker")
    parser.add_argument("--initial", type=int, nargs=3, default=(0, 0, 0),
                        metavar=("ATTEMPTS", "COMPLETED", "PUBLISHED"), help="counters immediately before this request")
    args = parser.parse_args()
    with args.log.open(encoding="utf-8", errors="replace") as lines:
        print(json.dumps(verify(json.loads(args.projections.read_text(encoding="utf-8")), lines, args.initial), indent=2))
