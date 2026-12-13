from pathlib import Path
import fcntl, hashlib, json, os, shutil, subprocess, sys, time
from types import SimpleNamespace
base=Path(__file__).resolve().parent
sys.path.insert(0,str(base/'support'))
from mlp_base import IsolatedIdleTrial, check_topology
from mlp_kernel_gate import MinimalGate
from idle_board_trial import RESTORE, check_removed, check_loaded
from isolated_idle_policy import CENTRAL, DEFAULT, LOCKS, LIBRARIES, MACHINE, KERNEL, digest, lock_owned, trusted_file
from accelerator_release_gate_v2 import require_release
class CapacityWindow(IsolatedIdleTrial):
    def __init__(self, boot, tag):
        self.boot=boot
        self.package=tag
        self.target=Path('/lib/firmware/xilinx')/tag
        self.driver=base/'zocl.refcount.ko'
        self.kernel_gate=MinimalGate()
        self.log=(base/'lifecycle.jsonl').open('x')
        self.pl_mutation_started=False
        self.gdm_isolated=False
        self.release_checked=False
        self.worker=None
        self.held_locks=[]
        self.active=CENTRAL/'active'
    def guard(self,identity=None):
        if digest(self.active/'lease.json')!=self.lease_hash or any(not lock_owned(path,os.getpid()) for path in LOCKS):
            raise RuntimeError('capacity window ownership changed')
        if self.gdm_isolated and subprocess.getoutput('systemctl is-active gdm.service')!='inactive':
            raise RuntimeError('graphical isolation lost')
        self.snapshot('owner_guard')
        return True
    def take(self,scope='QWEN3_4B_XRT_BUFFER_CAPACITY',compute=False):
        for path in LOCKS:
            fd=os.open(path,os.O_RDWR|os.O_NOFOLLOW|os.O_CREAT,0o600)
            stream=os.fdopen(fd,'r+')
            trusted_file(path)
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            self.held_locks.append(stream)
        self.active.mkdir(mode=0o700)
        record=dict(owner='A',pid=os.getpid(),scope=scope,identity=MACHINE+':'+self.boot,window=self.package,compute_authorized=compute)
        (self.active/'lease.json').write_text(json.dumps(record))
        self.lease_hash=digest(self.active/'lease.json')
    def finish(self):
        self.guard()
        self.active.rename(CENTRAL/'history'/self.package)
        for s in reversed(self.held_locks):s.close()
def main():
    pins=json.loads((base/'pins.json').read_text())
    assert os.geteuid()==0 and os.uname().release==KERNEL and digest('/etc/machine-id')==MACHINE
    for name,value in pins.items():
        trusted_file(base/name)
        assert digest(base/name)==value,name
    for path,pin in LIBRARIES.items(): assert digest(path)==pin
    defaultdir=Path('/lib/firmware/xilinx')/DEFAULT
    for name,pin in RESTORE.items():assert digest(defaultdir/name)==pin
    boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    assert boot==sys.argv[1]
    assert not (CENTRAL/'active').exists() and not Path('/sys/module/zocl').exists()
    assert 'cma=1300M' in Path('/proc/cmdline').read_text().split()
    tag=base.name
    p=CapacityWindow(boot,tag)
    assert not os.path.lexists(p.target) and not (CENTRAL/'history'/tag).exists()
    for name in ['a11-mlp.bit.bin','a11-mlp.dtbo']:
        assert not os.path.lexists('/lib/firmware/'+name)
    raw=subprocess.check_output(['dmesg','--raw']).decode()
    assert p.kernel_gate.observe_action(boot,raw,sys.argv[2],'none')['allowed'],'preflight log changed'
    before=p.snapshot('initial')
    assert before['overlays']=={DEFAULT+'_image_1':'applied'} and not before['device_holders']
    orig=subprocess.getoutput('systemctl is-active gdm.service')
    assert orig=='active'
    p.take()
    try:
        p.service('stop')
        p.no_users(module_loaded=False)
        p.wait_prepl_quiet()
        p.target.mkdir(mode=0o755)
        for name in ('a11-mlp.bit.bin','a11-mlp.dtbo','shell.json'):
            shutil.copyfile(base/name,p.target/name)
            assert digest(p.target/name)==pins[name]
        p.remove(DEFAULT)
        check_removed(p.snapshot('default_removed'),False)
        p.command(['insmod',str(p.driver)],True)
        check_removed(p.snapshot('driver_unbound'),True)
        assert Path('/sys/module/zocl/srcversion').read_text().strip()=='15F2AC2306CB3CB7257CFCB'
        p.command(['dfx-mgr-client','-load',tag],True)
        check_loaded(p.snapshot('fixture_loaded'),tag)
        p.no_users(module_loaded=True)
        with (base/'bo.log').open('x') as log:
            child=subprocess.Popen([str(base/'capacity-probe-a53'),str(base/'w4a8.xclbin')],cwd=base,stdout=log,stderr=subprocess.STDOUT)
            code=child.wait()
        check_topology(p.snapshot('worker_exited'),tag)
        scan,refs,allowed=p.observation()
        require_release(scan,refs,allowed,boot_id=boot)
        p.worker=SimpleNamespace(state='RELEASE_PRECHECK_PASSED')
        p.release_checked=True
        p.remove(tag)
        check_removed(p.snapshot('fixture_removed'),True)
        p.no_users(module_loaded=True)
        p.command(['rmmod','zocl'],True)
        check_removed(p.snapshot('driver_removed'),False)
        p.command(['dfx-mgr-client','-load',DEFAULT],True)
        end=p.snapshot('default_restored')
        assert end['overlays']==before['overlays'] and end['vart_sha256']==before['vart_sha256']
        p.service('start')
        assert subprocess.getoutput('systemctl is-active gdm.service')=='active'
        p.finish()
        (base/'result.json').write_text(json.dumps(dict(worker_exit=code,boot_id=boot,default_restored=True,lease_released=True,compute_submissions=0)))
        return code
    except Exception as exc:
        if not p.pl_mutation_started:
            if p.gdm_isolated:p.service('start')
            p.finish()
            raise
        p.park(repr(exc))
if __name__=='__main__':sys.exit(main())

