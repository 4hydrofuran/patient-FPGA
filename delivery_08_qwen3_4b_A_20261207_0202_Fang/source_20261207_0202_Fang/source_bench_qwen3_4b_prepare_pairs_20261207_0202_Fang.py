"""Prepare literal requests once for both backends and both repeat batches."""
from pathlib import Path
import argparse
import hashlib
import json


def load_pinned(path, expected):
    data = Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f"fixture source digest changed: {path}")
    return json.loads(data.decode("utf-8-sig"))


def prepare(selection, rubric_path):
    specs = json.loads(selection.read_text(encoding="utf-8"))
    manifest = load_pinned(rubric_path, specs["source_sha256"])
    cards = {c["id"]:c for c in load_pinned(specs["casefile"],specs["casefile_sha256"])}
    turns = {(q["case"],q["question_id"],t["turn"]):t for q in manifest["chen_original"] for t in q["turns"]}
    requests = []
    for row in specs["performance_rounds"]:
        case, qid, turn = row["case"],row["id"],row["turn"]
        card = cards[case]
        system = "你扮演下列病例中的患者，用自然口语回答问诊者的问题。\n患者身份："+card["identity"]+"\n病例资料：\n"+"\n".join(f["text"] for f in card["facts"])
        messages = [dict(role="system",content=system)]
        for h in row["fixed_history"]:
            if (h["question_id"] != qid or h["turn"] >= turn or h["response_source"] != "gold.reference_answer"):
                raise ValueError(f"invalid earlier turn for {qid}")
            previous = turns[case,qid,h["turn"]]
            messages.extend([dict(role="user",content=previous["question"]),
                             dict(role="assistant",content=previous["gold"]["reference_answer"])])
        messages.append(dict(role="user",content=turns[case,qid,turn]["question"]))
        body = dict(model="d11-local", messages=messages, stream=True, stream_options=dict(include_usage=True),
                    temperature=specs["temperature"],seed=specs["seed"],max_tokens=specs["max_tokens"],
                    repeat_penalty=specs["repeat_penalty"],cache_prompt=specs["cache_prompt"])
        wire = json.dumps(body, ensure_ascii=False, separators=(",",":"))
        requests.append(dict(case=case, question_id=qid, turn=turn, body=wire,
                             sha256=hashlib.sha256(wire.encode()).hexdigest()))
    if len(requests)<10 or len({r["sha256"] for r in requests})!=len(requests):
        raise ValueError("insufficient distinct paired inputs")
    return dict(selection_sha256=hashlib.sha256(selection.read_bytes()).hexdigest(),
                context=specs["context"],threads=specs["threads"],requests=requests)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ("selection","rubric","output"):
        parser.add_argument(name,type=Path)
    args=parser.parse_args()
    data=prepare(args.selection,args.rubric)
    with args.output.open("x",encoding="utf-8") as f:
        json.dump(data,f,ensure_ascii=False,indent=2)
