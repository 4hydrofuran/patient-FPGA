"""Drive the four-session text application check through its normal loopback endpoints."""
import argparse
import html
import json
import os
import platform
import re
import threading
import time
import urllib.request
from pathlib import Path

from quality_batch import MODEL_SHA256, SETTINGS, hardware_segment, require, sha
from stability_sample import sample_stream
from worker_observation import digest, identity, listener, start_ticks


SESSIONS = (
    ("F0413_C01", (("F0413_Q11",1), ("F0413_Q11",2), ("F0413_Q10",1))),
    ("F0417_C01", (("F0417_Q11",1), ("F0417_Q11",2), ("F0417_C01_BG_Q_smoking",1))),
    ("F0413_C01", (("F0413_Q16",1), ("F0413_Q16",2), ("F0413_Q16",3))),
    ("F0417_C01", (("F0417_Q17",1), ("F0417_Q17",2), ("F0417_Q17",3))),
)


def save(path, value):
    tmp=path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2)+"\n",encoding="utf8")
    tmp.replace(path)


def api(port, route, obj=None, as_html=False):
    body=None if obj is None else json.dumps(obj).encode()
    req=urllib.request.Request(f"http://127.0.0.1:{port}"+route,data=body,headers={"Content-Type":"application/json"})
    with urllib.request.urlopen(req,timeout=2460) as response:
        if as_html:return response.read().decode("utf8")
        result=json.load(response)
        require("error" not in result, str(result.get("error","web application error")))
        return result


def replay(port, fixture, dest, after_turn, before_turn=None):
    turns={(q["case"],q["id"],q["turn"]):q["question"] for q in fixture["turns"]}
    cards=api(port,"/api/cases")["cases"]
    offered=[(c["id"],group["id"],q["turn"],q["question"]) for c in cards
             for group in c["question_cards"] for q in group["turns"]]
    require(offered==[(*key,text) for key,text in turns.items()] and len(turns)==72, "web question cards differ")
    finished=[]
    for i,(case,chain) in enumerate(SESSIONS,1):
        sid=api(port,"/api/open",{"caseId":case})["session"]
        require(re.fullmatch(r"[0-9a-f-]{36}",sid) and sid not in finished,"invalid session identity")
        prefix=dest/f"session-{i:02d}"
        prefix.mkdir()
        save(prefix/"opened.json",dict(session=sid,case=case))
        for j,(qid,t) in enumerate(chain,1):
            if before_turn is not None:
                before_turn()
            question=turns[case,qid,t]
            tag=f"offline-{i}-{j}"
            reply=api(port,"/api/text-turn",dict(session=sid,id=tag,text=question))
            require((reply["id"],reply["session"],reply["transcript"],reply["output"])==(tag,sid,question,"text")
                    and reply["reply"].strip(),"web reply differs from submitted turn")
            record=api(port,"/api/report?session="+sid)["records"][-1]
            raw=record["raw_model"]
            require((record["status"],record["response_source"],record["model_question"],record["reply"],record["id"])==
                    ("completed","model",question,reply["reply"],tag) and raw["reason"]=="stop" and
                    raw["answer_cache"]=="bypass" and raw["usage"]["prompt_tokens_details"]["cached_tokens"]==
                    raw["timings"]["cache_n"]==0 and (raw["usage"]["prompt_tokens"],raw["usage"]["completion_tokens"])==
                    (raw["timings"]["prompt_n"],raw["timings"]["predicted_n"]),"missing uncached completed model turn")
            item=dict(case=case,question_id=qid,turn=t,record=record)
            save(prefix/f"turn-{j:02d}.json",item)
            after_turn(prefix,j,item)
        ended=api(port,"/api/end",{"session":sid})
        require(ended["ended"] and ended["session"]==sid and ended["outcomes"]=={"completed":3},"incomplete session")
        save(prefix/"report.json",ended)
        page=html.unescape(api(port,"/history/"+sid,as_html=True))
        require(page.count("<section>")==3 and all(r["transcript"] in page and r["reply"] in page for r in ended["records"]),
                "saved session cannot be replayed")
        finished.append(sid)
    page=api(port,"/history",as_html=True)
    require(all("/history/"+sid in page for sid in finished),"history index omits a session")
    return finished


def network_state(net=Path("/sys/class/net")):
    states={}
    for device in sorted(net.iterdir()):
        if device.name=="lo":continue
        try:carrier=int((device/"carrier").read_text())
        except OSError:carrier=None
        states[device.name]=dict(operstate=(device/"operstate").read_text().strip(),carrier=carrier)
    require("eth0" in states and all(s["carrier"]!=1 and (s["carrier"]==0 or s["operstate"] in
            ("down","notpresent","lowerlayerdown")) and s["operstate"] not in ("up","dormant") for s in states.values()),
            "network link is active or the management interface is missing")
    return states


def observe(args, before_turn=None):
    policy=json.loads(args.policy.read_bytes());wire=args.fixtures.read_bytes()
    require(sha(wire)==policy["full_requests_sha256"],"unexpected quality fixture")
    cfg=args.deployment.read_bytes();config=json.loads(cfg)
    pin=json.loads(args.model_pin.read_bytes())
    machine=sha(Path("/etc/machine-id").read_bytes())
    boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    require(platform.machine()=="aarch64" and machine==policy["machine_sha256"] and boot!=args.previous_boot
            and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",args.previous_boot),"board identity or boot differs")
    worker=identity(args.pid,args.model_port)
    dep=worker["deployment"]
    require(pin["sha256"]==config["model_sha256"]==MODEL_SHA256 and worker["model_file"]==pin["model_file"] and
            worker["settings"]==SETTINGS and worker["executable_sha256"]==policy["executable_sha256"] and dep and
            sha(cfg)==policy["deployment_sha256"]==dep["sha256"] and dep["trace_batches"] and not worker["trace_jobs"],
            "candidate worker does not match the approved configuration")
    gateway=Path("/proc")/str(args.gateway_pid)
    release=json.loads(args.web_release.read_bytes())
    manifest_raw=args.web_manifest.read_bytes()
    require(release["manifest_sha256"]==sha(manifest_raw) and release["model_sha256"]==MODEL_SHA256,
            "web manifest differs from the selected release")
    manifest=json.loads(manifest_raw)
    gateway_start=start_ticks(gateway)
    gateway_socket=listener(gateway,args.web_port)
    require(digest(gateway/"exe")==manifest["runtime/node"] and gateway_socket>0,
            "packaged web runtime does not own loopback port")
    argv=(gateway/"cmdline").read_bytes().split(b"\0")
    user_args=[os.fsdecode(a) for a in argv if a]
    require(len(user_args)==5 and user_args[2:4]==[str(args.web_port),str(args.model_port)],"unexpected gateway endpoints")
    app=(gateway/"cwd"/user_args[1]).resolve()
    rel="d11_20261126_0235_Fang/text_gateway.mjs"
    require(app==(args.web_manifest.parent/rel).resolve() and
            all(digest(args.web_manifest.parent/name)==value for name,value in manifest.items()),"web release differs")
    dest=args.output;dest.mkdir(exist_ok=False)
    info=dict(scope="BOARD_OFFLINE_TEXT_SESSIONS",status="RUNNING",machine_sha256=machine,previous_boot=args.previous_boot,
              boot_id=boot,network_start=network_state(),deployment_sha256=sha(cfg),fixture_sha256=sha(wire),
              web_manifest_sha256=sha(manifest_raw),web_release_sha256=digest(args.web_release),worker=worker,
              model_log=str(args.log.resolve()),gateway_pid=args.gateway_pid,gateway_socket=gateway_socket,
              gateway_start_ticks=gateway_start,physical_power_cycle_evidence="external UART and operator record")
    save(dest/"run.json",info)
    ready=threading.Event();stop=threading.Event();errors=[]
    def monitor():
        try:
            with (dest/"thermal.jsonl").open("x",encoding="utf8") as f:
                sample_stream(None,5,f,stop,ready,lambda:{"network":network_state()})
        except BaseException as error:errors.append(repr(error));ready.set()
    thread=threading.Thread(target=monitor)
    thread.start()
    try:
        require(ready.wait(30) and not errors,"thermal monitor startup failed")
        with args.log.open("rb") as log:
            require(os.path.samestat(os.fstat(log.fileno()),Path(f"/proc/{args.pid}/fd/2").stat()),"unexpected model log")
            require(not any(b"KV260_LINEAR_BATCH " in line for line in log),"model worker was already used")
            info["model_log_start"]=log.tell()
            initial=(0,0,0)
            def after_turn(prefix,j,item):
                nonlocal initial
                require(not errors and thread.is_alive(),"thermal sampling stopped")
                segment=log.read()
                graph=hardware_segment(config["projections"],segment.decode(errors="replace").splitlines(),initial,item["record"]["raw_model"]["usage"])
                initial=(initial[0]+graph["completed_calls"],initial[1]+graph["completed_calls"],initial[2]+graph["graph_publications"])
                require(identity(args.pid,args.model_port)==worker and listener(gateway,args.web_port)==gateway_socket
                        and start_ticks(gateway)==gateway_start,"worker changed")
                save(prefix/f"graph-{j:02d}.json",dict(network=network_state(),graph=graph,source_sha256=sha(segment),
                                                       log_end=log.tell(),monotonic_ns=time.monotonic_ns()))
            info["first_session_start_ns"]=time.monotonic_ns()
            info["sessions"]=replay(args.web_port,json.loads(wire),dest,after_turn,before_turn)
            info["last_review_end_ns"]=time.monotonic_ns()
            info["model_completed_calls"]=initial[1]
        info["network_end"]=network_state()
        stop.set();thread.join()
        require(not errors,"thermal monitor failed")
        first,*samples,last=[json.loads(line) for line in (dest/"thermal.jsonl").read_text().splitlines()]
        require(first["boot_id"]==last["boot_id"]==boot and last["samples"]==len(samples) and len(samples)>=2 and
                samples[0]["monotonic_ns"]<=info["first_session_start_ns"]<=info["last_review_end_ns"]<=samples[-1]["monotonic_ns"] and
                samples[0]["oom_kill_total"]==samples[-1]["oom_kill_total"],"incomplete sampling or OOM kill")
        info.update(status="12_TURNS_RECORDED",peak_millidegrees={k:max(s["temp_millidegrees"][k] for s in samples)
                    for k in samples[0]["temp_millidegrees"]},thermal_limits_review="PENDING")
    except BaseException as error:
        info.update(status="FAILED",error=repr(error))
        raise
    finally:
        stop.set();thread.join()
        save(dest/"run.json",info)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("policy","fixtures","deployment","model_pin","web_manifest","web_release","log","output"):
        p.add_argument(name,type=Path)
    for name in ("pid","gateway-pid","web-port","model-port"):
        p.add_argument("--"+name,required=True,type=int)
    p.add_argument("--previous-boot",required=True)
    observe(p.parse_args())
