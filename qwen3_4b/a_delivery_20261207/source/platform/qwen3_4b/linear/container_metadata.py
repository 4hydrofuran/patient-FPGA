"""Read linked kernel registers, physical memory and XRT groups from a real container."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from xml.etree import ElementTree
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/"qwen35/a11"))
from audit_metadata import audit


def check_groups(connections, topology, physical, windows):
    rows = connections["m_connection"]
    memories = topology["m_mem_data"]
    if int(connections["m_count"]) != len(rows) or int(topology["m_count"]) != len(memories):
        raise ValueError("XRT group counts differ from entries")
    logical = {}
    for row in rows:
        arg, cu, group = (int(row[k]) for k in ("arg_index", "m_ip_layout_index", "mem_data_index"))
        if cu != 0 or not 0 <= arg < 6 or not 0 <= group < len(memories):
            raise ValueError("unexpected group connection")
        if logical.setdefault(arg, group) != group:
            raise ValueError("ambiguous argument group")
        m = memories[group]
        span = int(m["m_sizeKB"],0)*1024
        if (m["m_type"], m["m_tag"], m["m_used"]) != ("MEM_DRAM", "HP0", "1") or (
                int(m["m_base_address"],0),span) != (windows[arg]["base"],windows[arg]["span"]):
            raise ValueError("group differs from the checked physical DDR window")
    if set(logical) != set(range(len(physical))) or len(physical) != 6:
        raise ValueError("incomplete argument group map")
    return [logical[i] for i in range(6)]


def inspect(xclbin, xo, hwh, out):
    artifacts = out/"artifacts"
    reports = out/"reports/implementation"
    out.mkdir()
    artifacts.mkdir()
    reports.mkdir(parents=True)
    shutil.copyfile(hwh,artifacts/"MPSoC_ext_platform.hwh")
    for name in ("IP_LAYOUT","MEM_TOPOLOGY","CONNECTIVITY","GROUP_TOPOLOGY","GROUP_CONNECTIVITY","EMBEDDED_METADATA"):
        path = reports/(name + (".xml" if name == "EMBEDDED_METADATA" else ".json"))
        kind = "RAW" if name == "EMBEDDED_METADATA" else "JSON"
        with (reports/(name+".log")).open("xb") as log:
            subprocess.run(["xclbinutil","--input",str(xclbin),"--dump-section",f"{name}:{kind}:{path}"],
                           stdout=log,stderr=subprocess.STDOUT,check=True)
    hashes = {p.relative_to(out).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
              for p in out.rglob("*") if p.is_file() and p.suffix in (".xml",".hwh",".json")}
    (out/"files.sha256.json").write_text(json.dumps(hashes,indent=2)+"\n",encoding="utf8")
    board = audit(out)
    with zipfile.ZipFile(xo) as archive:
        declared = ElementTree.fromstring(archive.read("w4a8_linear_v1/kernel.xml")).find(".//kernel")
    linked, = ElementTree.parse(reports/"EMBEDDED_METADATA.xml").findall(".//kernel")
    if linked.get("name") != declared.get("name"):
        raise ValueError("linked kernel name differs from XO")
    def extract(kernel, tag, keys):
        return [tuple(entry.attrib[k] for k in keys) for entry in kernel.findall(".//"+tag)]
    for tag, keys in (("arg",("name","id","port","size","offset","hostSize","addressQualifier","type")),
                      ("port",("name","mode","dataWidth","portType"))):
        a=extract(declared, tag, keys)
        b=extract(linked, tag, keys)
        if tag=="port":
            a,b=sorted(a),sorted(b)
        if a != b:
            raise ValueError(f"linked {tag} metadata differs from XO")
    groups=json.loads((reports/"GROUP_CONNECTIVITY.json").read_bytes())["group_connectivity"]
    topology=json.loads((reports/"GROUP_TOPOLOGY.json").read_bytes())["group_topology"]
    group_ids=check_groups(groups,topology,board["argument_groups"],board["argument_address_windows"])
    memory=json.loads((reports/"MEM_TOPOLOGY.json").read_bytes())["mem_topology"]
    physical=board["argument_groups"]
    if int(memory["m_count"]) != len(memory["m_mem_data"]) or any(
            not 0<=g<len(memory["m_mem_data"]) for g in physical):
        raise ValueError("invalid physical memory map")
    ip=json.loads((reports/"IP_LAYOUT.json").read_bytes())["ip_layout"]
    layout,=ip["m_ip_data"]
    if int(ip["m_count"]) != 1:
        raise ValueError("unexpected IP count")
    if (layout["m_type"],layout["m_ip_control"],layout["m_int_enable"],int(layout["m_interrupt_id"])) != (
            "IP_KERNEL","AP_CTRL_HS","1",1):
        raise ValueError("CU control or interrupt differs from the KV260 irq2 design")
    kernel,=[m for m in ElementTree.parse(hwh).iter("MODULE") if m.get("INSTANCE")=="w4a8_linear_v1_1"]
    irq,=[p for p in kernel.iter("PORT") if p.get("NAME")=="interrupt"]
    sink,=irq.findall("CONNECTIONS/CONNECTION")
    if (irq.get("SENSITIVITY"),sink.get("INSTANCE"),sink.get("PORT")) != (
            "LEVEL_HIGH","axi_intc_0_intr_1_interrupt_concat","In1"):
        raise ValueError("HWH interrupt route differs from linked IP layout")
    return dict(scope="LINKED_CONTAINER_METADATA",cu_address=board["cu_address"],cu_span=board["cu_span"],
                interrupt_id=board["cu_interrupt"],argument_names=[a["name"] for a in board["arguments"]],
                xrt_group_ids=group_ids,physical_bank_ids=board["argument_groups"],
                address_windows=board["argument_address_windows"],group_connection_rows=int(groups["m_count"]),
                section_sha256=hashes,board_allocation=None)
