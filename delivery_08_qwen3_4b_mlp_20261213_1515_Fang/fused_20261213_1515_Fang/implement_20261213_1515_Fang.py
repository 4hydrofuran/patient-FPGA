"""Use the existing licensed Windows Vivado for the exported fused design."""
from pathlib import Path
import argparse,hashlib,json,os,re,shutil,subprocess,sys,time

root=Path(__file__).resolve().parents[3]
queue=Path('/home/member-a/kv260-build/ra02-coordinator')
def digest(p):return hashlib.sha256(p.read_bytes()).hexdigest()
def save(p,v):
    with p.open('x') as f:json.dump(v,f,indent=2)

def stage():
    job=json.loads((queue/'active.json').read_bytes())
    assert job['owner']=='A' and not job['board_authorized'] and Path.cwd()==queue/'work'/job['job']
    result=json.loads((queue/'results'/(origin+'.json')).read_bytes())
    src=queue/'work'/origin
    pins=json.loads((src/'fused-link-inputs.json').read_bytes())
    assert pins['target_mhz']==args.target_mhz
    assert pins['config_sha256']==digest(Path(__file__).with_name(f'link-{args.target_mhz}mhz.cfg'))
    if result['exit_code']!=0:
        assert 'valid license was not found' in (src/'_x/link/vivado/vpl/runme.log').read_text()
    assert (src/'_x/link/vivado/vpl/ipirun.tcl').is_file()
    platform=Path('/home/member-a/AMDDesignTools/2026.1/Vitis/base_platforms/kv260_base')
    work.mkdir()
    shutil.copyfile(src/'fused-link-inputs.json',work/'fused-link-inputs.json')
    shutil.copytree(src/'_x/link',work/'link')
    shutil.copytree(platform,work/'kv260_base')
    (work/'cache').mkdir()
    target='C:/Patientqwen/local/'+work.name
    vpl=work/'link/vivado/vpl'
    reloc={}
    for name,pairs in {'ipirun.tcl':[(str(platform),target+'/kv260_base',2),(str(src/'.ipcache'),target+'/cache',1)],
                       'vpl.tcl':[(str(src/'_x/link'),target+'/link',1)]}.items():
        p=vpl/name;data=p.read_bytes();before=digest(p)
        for a,b,n in pairs:
            assert data.count(a.encode())==n,(name,a)
            data=data.replace(a.encode(),b.encode())
        p.write_bytes(data);reloc[name]={'before':before,'after':digest(p)}
    assert 'skip the impl for export_script' in (vpl/'vpl.tcl').read_text()
    (vpl/'implement_exported.tcl').write_text('source vpl.tcl\n'
        'if {[llength [get_projects -quiet]] != 0} {close_project}\n'
        'if {[llength [get_projects -quiet]] == 0} {open_project prj/prj.xpr}\n'
        'foreach r [get_runs] {if {[string match -nocase {*scripts generated*} [get_property STATUS $r]]} {reset_run $r}}\n'
        'launch_runs synth_1 -jobs 2\nwait_on_run synth_1\n'
        'if {[get_property PROGRESS [get_runs synth_1]] ne {100%}} {error {synthesis incomplete}}\n'
        'launch_runs impl_1 -to_step write_bitstream -jobs 2\nwait_on_run impl_1\n'
        'if {![file exists prj/prj.runs/impl_1/MPSoC_ext_platform_wrapper.bit]} {error {bitstream missing}}\nexit 0\n')
    save(work/'request.json',dict(job=job['job'],source_job=origin,relocated=reloc,target_mhz=args.target_mhz,board_access=False))
    # Native launch occurs on the Windows host, avoiding the known WSL interop failure.
    while not (work/'completion.json').exists():time.sleep(3)
    return json.loads((work/'completion.json').read_bytes())['exit_code']

def native():
    request=json.loads((work/'request.json').read_bytes())
    assert request['target_mhz']==args.target_mhz and request['source_job']==origin
    vpl=work/'link/vivado/vpl'
    for n,v in request['relocated'].items():assert digest(vpl/n)==v['after']
    vivado='D:/AMDDesignTools/2026.1/Vivado/bin/vivado.bat'
    cmd=[vivado,'-mode','batch','-notrace','-source','implement_exported.tcl']
    with (work/'console.log').open('xb') as log:
        proc=subprocess.Popen(cmd,cwd=vpl,stdout=log,stderr=subprocess.STDOUT)
        save(work/'started.json',dict(pid=proc.pid,argv=cmd,job=request['job']))
        code=proc.wait()
    status='IMPLEMENTATION_FAILED'
    if code==0:
        impl=vpl/'prj/prj.runs/impl_1'
        checkpoint=impl/'MPSoC_ext_platform_wrapper_routed.dcp'
        audit=root/'platform/qwen35/a07/control/audit_implementation.tcl'
        with (work/'audit.log').open('xb') as log:
            code=subprocess.run([vivado,'-mode','batch','-notrace','-source',str(audit),'-tclargs',
                                 str(checkpoint),str(work/'reports')],cwd=work,stdout=log,stderr=subprocess.STDOUT).returncode
        status='ROUTE_AUDIT_FAILED'
        if code==0:
            sys.path.insert(0,str(root/'platform/qwen3_4b/linear'))
            from routed_clock import clock_facts
            hwh=vpl/'prj/prj.gen/sources_1/bd/MPSoC_ext_platform/hw_handoff/MPSoC_ext_platform.hwh'
            facts=clock_facts(hwh,work/'reports',args.target_mhz,'w4a8_mlp_1')
            save(work/'routed-result.json',dict(facts=facts,dcp_sha256=digest(checkpoint),hwh_sha256=digest(hwh),
                                               bit_sha256=digest(impl/'MPSoC_ext_platform_wrapper.bit')))
            status='TIMING_AND_ROUTING_VERIFIED' if facts['timing_and_routing_met'] else 'TIMING_OR_ROUTING_FAILED'
    save(work/'completion.json',dict(exit_code=code,console_sha256=digest(work/'console.log'),
        status=status,request_sha256=digest(work/'request.json')))
    return code
if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target-mhz',type=int,choices=(150,200),default=150)
    parser.add_argument('--export-job',default='01796655197010244107-A-qwen4b-fused150-export-991fea47')
    args=parser.parse_args()
    origin=args.export_job
    assert re.fullmatch(r'[0-9]{20}-A-qwen4b-fused'+str(args.target_mhz)+r'-export-[0-9a-f]{8}',origin)
    work=root/('local/q4f1' if args.target_mhz==150 else 'local/q4f2')
    if os.name!='nt':
        raise SystemExit(stage())
    try:
        code=native()
    except Exception as error:
        request=work/'request.json'
        completion=work/'completion.json'
        if request.is_file() and not completion.exists():
            save(completion,dict(exit_code=1,status='NATIVE_BUILD_OR_AUDIT_FAILED',
                                 request_sha256=digest(request),error=str(error)))
        raise
    raise SystemExit(code)
