"""Fused seven-argument metadata check, adapted from the existing A11 audit.
Original linear audit remains unchanged.
"""
import argparse
import hashlib
import json
from pathlib import Path
import xml.etree.ElementTree as ET

ROOT=Path(__file__).resolve().parents[3]


def audit(release):
    pointer_ids=(0,1,2,3,5,6)
    hashes=json.loads((release/'files.sha256.json').read_text())
    evidence={}
    def checked(name):
        p=release/name; data=p.read_bytes();entry=hashes[name]
        expected=entry['sha256'] if isinstance(entry,dict) else entry
        actual=hashlib.sha256(data).hexdigest()
        if actual!=expected:raise ValueError('A07 pin differs: '+name)
        evidence[name]=actual
        return data
    hw=ET.fromstring(checked('artifacts/MPSoC_ext_platform.hwh'))
    metadata=ET.fromstring(checked('reports/implementation/EMBEDDED_METADATA.xml'))
    modules={m.attrib['INSTANCE']:m for m in hw.findall('.//MODULE')}
    kernel=modules['w4a8_mlp_1']
    intc=modules['axi_intc_0']
    params=lambda m:{p.attrib['NAME']:p.attrib['VALUE'] for p in m.findall('./PARAMETERS/PARAMETER')}
    kp,ip=params(kernel),params(intc)
    mem=json.loads(checked('reports/implementation/MEM_TOPOLOGY.json'))['mem_topology']['m_mem_data']
    con=json.loads(checked('reports/implementation/CONNECTIVITY.json'))['connectivity']['m_connection']
    ips=json.loads(checked('reports/implementation/IP_LAYOUT.json'))['ip_layout']['m_ip_data']
    if len(ips)!=1 or ips[0]['m_name']!='w4a8_mlp:w4a8_mlp_1':raise ValueError('unexpected kernels')
    bindings={int(v['arg_index']):int(v['mem_data_index']) for v in con if v['m_ip_layout_index']=='0'}
    if len(con)!=6 or set(bindings)!=set(pointer_ids):raise ValueError('ambiguous connections')
    groups=[bindings[i] for i in pointer_ids]
    windows=[dict(base=int(mem[g]['m_base_address'],0),span=int(mem[g]['m_sizeKB'],0)*1024) for g in groups]
    if any(mem[g]['m_used']!='1' or mem[g]['m_tag']!='HP0' for g in groups):raise ValueError('unexpected physical path')
    ranges=kernel.findall('./MEMORYMAP/MEMRANGE')
    if not ranges:ranges=kernel.findall('.//MEMRANGE')
    ports={r.attrib['MASTERBUSINTERFACE']:r.attrib for r in ranges if r.attrib.get('ADDRESSBLOCK')=='HP0_DDR_LOW'}
    expected_ports={'m_axi_gmem_w','m_axi_gmem_sw','m_axi_gmem_x','m_axi_gmem_y'}
    if set(ports)!=expected_ports:raise ValueError('MLP HWH master memory path differs')
    if any(int(r['BASEVALUE'],0)!=windows[0]['base'] or int(r['HIGHVALUE'],0)+1!=windows[0]['span'] for r in ports.values()):
        raise ValueError('xclbin and HWH physical window differ')
    args=metadata.findall('.//kernel/arg')
    if len(args)!=7:raise ValueError('7-argument fused ABI required')
    expected_names=['weights','weight_scales','input','input_scales','token_count','output','status']
    for i,(arg,name) in enumerate(zip(args,expected_names)):
        actual={'input_r':'input','output_r':'output'}.get(arg.attrib['name'],arg.attrib['name'])
        if int(arg.attrib['id'])!=i or actual!=name:raise ValueError('argument order differs')
    cu_addr=int(ips[0]['m_base_address'],0)
    ps=modules['ps_e']
    mapped=[r.attrib for r in ps.findall('.//MEMRANGE') if r.attrib['INSTANCE']=='w4a8_mlp_1']
    if len(mapped)!=1 or int(mapped[0]['BASEVALUE'],0)!=cu_addr:raise ValueError('CU HWH address differs')
    if int(ip['C_NUM_INTR_INPUTS'],0)!=32 or int(ip['C_KIND_OF_INTR'],0)!=0xfffffffd:
        raise ValueError('interrupt controller differs from reviewed irq2 path')
    return dict(domain='PC_METADATA_NOT_DEPLOYMENT',BOARD='NOT_TESTED',source_hashes=evidence,
                kernel='w4a8_mlp',cu_instance='w4a8_mlp_1',cu_address=cu_addr,
                cu_span=int(mapped[0]['HIGHVALUE'],0)+1-cu_addr,cu_interrupt=int(ips[0]['m_interrupt_id']),
                argument_groups=groups,argument_address_windows=windows,arguments=[a.attrib for a in args],
                intc_params=ip,kernel_params=kp,
                warning='Addressability is metadata, NOT verified allocation capacity or safe global memory budget')


