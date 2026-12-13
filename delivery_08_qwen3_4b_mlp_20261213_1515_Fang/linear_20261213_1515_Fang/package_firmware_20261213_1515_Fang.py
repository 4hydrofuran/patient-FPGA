"""Bind the reviewed xclbin, routed bitstream and static overlay into a board package."""
import argparse
from array import array
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from link_candidate import XO_HASH, bind_bitstream, digest
from routed_clock import CLOCKS, require


def verify_payload(bit, firmware):
    raw=bit.read_bytes()
    require(raw[:13]==bytes.fromhex("00090ff00ff00ff00ff0000001"),"unexpected bitstream header")
    pos=13
    for tag in b"abcde":
        size=4 if tag==ord("e") else 2
        require(raw[pos:pos+1]==bytes([tag]) and pos+1+size<=len(raw),"incomplete bitstream header")
        length=int.from_bytes(raw[pos+1:pos+1+size],"big")
        pos+=1+size
        require(0<length<=len(raw)-pos,"bad bitstream field length")
        field=raw[pos:pos+length]
        pos+=length
        if tag==ord("b"):
            require(field.rstrip(b"\0").lower()==b"xck26-sfvc784-2lv-c","unexpected target part")
        if tag==ord("e"):
            require(pos==len(raw) and length%4==0,"incomplete configuration payload")
            words=array("I")
            require(words.itemsize==4,"32-bit words required")
            words.frombytes(field)
            words.byteswap()
            require(words.tobytes()==firmware.read_bytes(),"firmware differs from the routed payload")
            return length


def convert(bit, work):
    shutil.copyfile(bit,work/"routed.bit")
    (work/"firmware.bif").write_text("all: { routed.bit }\n",encoding="ascii")
    with (work/"bootgen.log").open("xb") as log:
        subprocess.run(["bootgen","-arch","zynqmp","-process_bitstream","bin","-image","firmware.bif"],
                       cwd=work,stdout=log,stderr=subprocess.STDOUT,check=True)
    require("Bootgen v2026.1" in (work/"bootgen.log").read_text(errors="replace"),
            "unexpected bootgen version")
    firmware=work/"routed.bit.bin"
    return firmware,verify_payload(bit,firmware)


def package(link, xclbin, bit, hwh, overlay_dir, out):
    reviewed=json.loads(link.read_bytes())
    target_mhz=reviewed["target_mhz"]
    source_xo=reviewed["source_xo_sha256"]
    require(source_xo in (XO_HASH,"f91f92b64736fa7c188c7966966e6480b36f096de9c0b50e8e5603c4748d6974"),
            "unexpected source kernel")
    fused=source_xo!=XO_HASH
    app_name=f"qwen3-4b-{'fused-' if fused else ''}{target_mhz}"
    require(reviewed["status"]=="TIMING_AND_ROUTING_VERIFIED"
            and target_mhz in CLOCKS and reviewed["routed"]["target_mhz"]==target_mhz and reviewed["routed"]["timing_and_routing_met"] is True,
            "expected reviewed 4B implementation")
    oh=json.loads((overlay_dir/"overlay.json").read_bytes())
    hh=digest(hwh)
    require(oh["application"]==app_name and oh["scope"]=="OFFLINE_OVERLAY_MERGE" and
            oh["hwh_sha256"]==reviewed["routed"]["sha256"][hwh.name]==hh and
            oh["hwh_clock_hz"]==int(reviewed["routed"]["cu_pin"]["CLKFREQUENCY"]),"overlay/design mismatch")
    meta=reviewed["container_metadata"]
    require(meta["cu_address"]==oh["cu_base"] and meta["cu_span"]==oh["cu_span"]
            and meta["interrupt_id"]==oh["cu_irq"][0],"container and overlay address or IRQ differs")
    require(digest(xclbin)==reviewed["xclbin_sha256"] and digest(bit)==reviewed["bit_sha256"],
            "implementation files changed")
    out.mkdir()
    with TemporaryDirectory(dir=out) as tmp:
        work=Path(tmp)
        payload=work/"payload"
        app=payload/"firmware"/app_name
        app.mkdir(parents=True)
        runtime=payload/"runtime"
        runtime.mkdir()
        packed=runtime/(app_name+".xclbin")
        shutil.copyfile(xclbin,packed)
        require(digest(packed)==reviewed["xclbin_sha256"] and
                bind_bitstream(packed,bit,work)==reviewed["bit_sha256"],"packaged container differs")
        firmware,n=convert(bit,work)
        final=app/(app_name+".bit.bin")
        shutil.copyfile(firmware,final)
        verify_payload(bit,final)
        for name,key in ((app_name+".dtbo","dtbo_sha256"),("shell.json","shell_sha256")):
            shutil.copyfile(overlay_dir/name,app/name)
            require(digest(app/name)==oh[key],"wrong overlay file: "+name)
        files={p.relative_to(payload).as_posix():digest(p) for p in payload.rglob("*") if p.is_file()}
        report=dict(scope="OFFLINE_PAIRED_4B_FIRMWARE",files=files,configuration_bytes=n,
                    source_xo_sha256=source_xo,link_review_sha256=digest(link),hwh_sha256=hh,
                    overlay_review_sha256=digest(overlay_dir/"overlay.json"),board_load=None)
        (payload/"manifest.json").write_text(json.dumps(report,indent=2)+"\n",encoding="utf8")
        for name in ("bootgen.log","bit-section.log"):
            shutil.copyfile(work/name,out/name)
        payload.rename(out/"package")
    return report


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("link","xclbin","bit","hwh","overlay_dir","out"):
        p.add_argument(name,type=Path)
    a=p.parse_args()
    print(json.dumps(package(a.link.resolve(),a.xclbin.resolve(),a.bit.resolve(),a.hwh.resolve(),
                             a.overlay_dir.resolve(),a.out.resolve())))
