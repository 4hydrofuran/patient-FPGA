"""Count linear-kernel submissions from the selected projections and actual llama microbatches."""
import argparse
import json
from pathlib import Path


def expected_calls(projections, microbatches):
    """projections: [layer, op] pairs; microbatches: [input_rows, final_layer_rows] pairs.

    final_layer_rows is the actual number selected at inp_out_ids. When no
    gather is present, use input_rows. A different graph must supply its own
    schedule. The KV260 linear kernel accepts at most eight rows per call.
    """
    if not microbatches:
        raise ValueError("missing microbatch schedule")
    selected = set()
    for layer, op in projections:
        if type(layer) is not int or not 0 <= layer < 36 or op not in ("gate", "up", "down"):
            raise ValueError("invalid Qwen3-4B projection")
        if (layer, op) in selected:
            raise ValueError("duplicate projection")
        selected.add((layer, op))
    final = sum(layer == 35 for layer, _ in selected)
    earlier = len(selected) - final
    by_t = [0] * 9
    per_batch = []
    for rows, outputs in microbatches:
        if type(rows) is not int or type(outputs) is not int or not 0 <= outputs <= rows or rows < 1:
            raise ValueError("invalid microbatch input or output count")
        count = 0
        for width, projections_at_width in ((rows, earlier), (outputs, final)):
            full, tail = divmod(width, 8)
            by_t[8] += full * projections_at_width
            if tail:
                by_t[tail] += projections_at_width
            count += (full + bool(tail)) * projections_at_width
        per_batch.append(count)
    return {"expected_linear_calls": sum(per_batch), "per_microbatch": per_batch,
            "by_physical_T": {t: n for t, n in enumerate(by_t) if n}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("projections", type=Path, help='JSON list such as [[0,"gate"],[0,"up"]]')
    parser.add_argument("microbatches", type=Path, help="JSON list of [input_rows, final_layer_rows]")
    args = parser.parse_args()
    print(json.dumps(expected_calls(json.loads(args.projections.read_text(encoding="utf-8")),
                                    json.loads(args.microbatches.read_text(encoding="utf-8"))), indent=2))
