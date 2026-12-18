"""Build reviewed Dockerfiles offline; real app images/native data, exact wheels, never a privileged container."""
import hashlib
import json
import os
from pathlib import Path
import platform
import secrets
import shutil
import subprocess as sp
import sys
import time
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE))
from stage import MODULES, valid, unique
from smoke import verify
# Public logs consist exclusively of source-defined phase names and outcome tokens.
# Docker and probe stdout, stderr, IDs, environment and inputs are never logged.
PHASES = frozenset({
    'host-and-seal', 'build-contexts', 'runtime-inputs', 'local-daemon', 'pinned-base',
    'build-core', 'build-echo', 'private-network', 'named-volumes', 'module-enrollment',
    'core-enrollment', 'start-core', 'core-readiness', 'start-echo', 'approved-echo',
    'retained-session', 'admin-drain-echo', 'wait-echo', 'live-ack-receipt', 'admin-reenable-echo',
    'stop-core', 'stopped-audit-and-state', 'retained-module-key',
    'replacement-ids', 'cleanup',
})
PROBE_PHASES = frozenset({
    'service-uid', 'module-key', 'core-certificate', 'core-enrollment',
    'core-identity', 'tls-readiness', 'native-handshake', 'native-attachment',
    'echo-registration', 'approval-request', 'approval-decision', 'echo-result',
    'admin-bootstrap','admin-auth','admin-preview','admin-fail-closed','admin-toggle',
    'retained-message','completed-turn-barrier','live-drain-receipt',
    'stopped-volume-readonly','stopped-private-copy-dir','stopped-copy-sessions','stopped-copy-blobs','stopped-copy-pairing','stopped-copy-audit',
    'stopped-integrity-sessions','stopped-integrity-blobs','stopped-integrity-pairing','stopped-integrity-audit',
    'stopped-turn','stopped-drain-receipt',
})
current = 'host-and-seal'
generation = ''
failure = None
def begin(phase):
    global current
    if phase not in PHASES:
        raise ValueError('invalid phase')
    current = phase
    print(f'OCI {generation}{phase} BEGIN', flush=True)
def ok():
    print(f'OCI {generation}{current} PASS', flush=True)
STOP_FAILURES=frozenset({'forced-or-killed','terminated-no-clean-exit','unexpected-exit','oom','status-invalid'})
class StopFailure(Exception):
    def __init__(self, reason):
        super().__init__()
        self.reason=reason
class ProbeFailure(Exception):
    def __init__(self, phase):
        super().__init__()
        self.phase = phase
def public_failure(exc):
    if isinstance(exc, ProbeFailure) and exc.phase in PROBE_PHASES:
        reason = 'probe-' + exc.phase
    elif isinstance(exc, StopFailure) and exc.reason in STOP_FAILURES:
        reason=exc.reason
    elif isinstance(exc, sp.TimeoutExpired):
        reason = 'timeout'
    elif isinstance(exc, sp.CalledProcessError):
        reason = 'command-rejected'
    elif isinstance(exc, OSError):
        reason = 'system-error'
    else:
        reason = 'gate-failed'
    print(f'OCI {generation}{current} FAIL {reason}', flush=True)
def docker(*args,data=None,t=120,quiet=False,probe=False):
    p=sp.run(['docker',*map(str,args)],input=data,stdout=sp.PIPE,stderr=sp.DEVNULL,timeout=t)
    if p.returncode:
        if quiet:return None
        if probe:
            # The probe reports a fixed label without rendering any underlying error.
            # Treat even a genuinely unexpected/invalid reply as a nonzero failure.
            if len(p.stdout)<=256:
                try:
                    packet=json.loads(p.stdout)
                    if isinstance(packet,dict) and set(packet)=={'phase'} and packet['phase'] in PROBE_PHASES:
                        raise ProbeFailure(packet['phase'])
                except (ValueError,TypeError):
                    pass
        raise sp.CalledProcessError(p.returncode, 'docker')
    return p.stdout
def exited_cleanly(exited, oom):
    if oom==b'true':raise StopFailure('oom')
    if oom!=b'false' or not exited.isdigit():raise StopFailure('status-invalid')
    if exited==b'137':raise StopFailure('forced-or-killed')
    if exited in (b'130',b'143'):raise StopFailure('terminated-no-clean-exit')
    if exited!=b'0':raise StopFailure('unexpected-exit')
def digest(p):
    with p.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def run():
    global generation,failure
    begin('host-and-seal')
    verify(platform.system()=='Linux' and platform.machine()=='x86_64' and os.getuid()!=0,'wrong host')
    seal=json.loads((HERE/'seal.json').read_text(),object_pairs_hook=unique);valid(seal)
    work=Path(os.environ['RUNNER_TEMP'])/'vade-posix'
    assets=work/'assets'; tar=assets/'vade-core-0.8.0-beta-linux-x86_64.tar.gz'
    core=work/'unpack'/tar.name.removesuffix('.tar.gz'); echo=Path(os.environ['GITHUB_WORKSPACE'])/'echo'
    verify(sp.check_output(['git','-C',str(echo),'rev-parse','HEAD'],stderr=sp.DEVNULL).decode().strip()==MODULES['echo'],'wrong Echo source')
    wheels=work/'wheels';sdk=assets/'vade_sdk-0.8.0+b00-py3-none-any.whl';mod=assets/'echo_module-1.0.0+sdk080b00-py3-none-any.whl'
    ok()
    begin('build-contexts')
    b=work/'oci';b.mkdir(mode=0o700);prefix='vade-validation-'+secrets.token_hex(8)
    ci=prefix+'-core';mi=prefix+'-echo';net=prefix+'-network'
    cv=prefix+'-core-data';mv=prefix+'-echo-data';cn=prefix+'-server';mn=prefix+'-module'
    base='python:3.12-slim@sha256:'+seal['container_base_index_sha256']
    # Contexts contain only public reviewed build inputs, no .git, certificates, state or tokens.
    contexts=[]
    for name,src in [('core',core/'deploy'),('echo',echo)]:
        dst=b/name;dst.mkdir();contexts.append(dst)
        for file in (('.dockerignore','container_health.py','container_verify.py') if name=='core' else ('.dockerignore','pyproject.toml','manifest.json')):
            shutil.copyfile(src/file,dst/file)
        original=(src/'Dockerfile').read_text()
        verify(original.count('FROM python:3.12-slim')==2,'unexpected build recipe')
        (dst/'Dockerfile').write_text(original.replace('FROM python:3.12-slim','FROM '+base))
        if name=='echo':shutil.copytree(src/'src/echo_module',dst/'src/echo_module')
        dep=dst/'dist/container';dep.mkdir(parents=True)
        if name=='core':shutil.copyfile(tar,dep/'vade-core.tar.gz');dep=dep/'wheels';dep.mkdir()
        else:
            for p in (sdk,mod):shutil.copyfile(p,dep/p.name)
        for p in wheels.glob('*.whl'):shutil.copyfile(p,dep/p.name)
    ok()
    begin('runtime-inputs')
    volumes=[];containers=[];images=[];networks=[]
    codeb=b/'helper';codeb.mkdir(mode=0o755);codeb.chmod(0o755)
    for name in ('smoke.py','oci_probe.py'):
        shutil.copyfile(HERE/name,codeb/name);(codeb/name).chmod(0o444)
    common=['--read-only','--security-opt','no-new-privileges','--cap-drop','ALL','--user','10001:10001','--log-driver','none','--tmpfs','/tmp:rw,noexec,nosuid,nodev,size=32m','--mount',f'type=bind,src={codeb},dst=/probe,readonly']
    hostbind=b/'protocol';hostbind.mkdir();hostbind.chmod(0o755)
    for name in ('vade_protocol.py','libvade_protocol.so'):
        d=hostbind/name;shutil.copyfile(core/'protocol/core/python'/name,d);d.chmod(0o555 if name.endswith('.so') else 0o444)
    vcore=['--mount',f'type=volume,src={cv},dst=/var/lib/vade']
    # Existing named volume, no Docker copy-up, and no write capability from
    # the stopped receipt helper. Live Core and initial provisioning stay RW.
    vcore_stopped=['--mount',f'type=volume,src={cv},dst=/var/lib/vade,readonly,volume-nocopy']
    vmod=['--mount',f'type=volume,src={mv},dst=/data','--mount',f'type=bind,src={hostbind},dst=/opt/vade-protocol,readonly']
    cp='/opt/vade/.venv/bin/python'
    def oneshot(image,opts,cmd,stdin=None):
        result=docker('run','--rm','-i','--network','none',*common,*opts,'--entrypoint',cp if image==ci else 'python',image,'/probe/oci_probe.py',cmd,data=stdin,probe=True)
        return json.loads(result)
    ok()
    try:
        begin('local-daemon')
        docker('version','--format','{{.Server.Version}}',t=10)
        ok()
        begin('pinned-base')
        # The only registry download: pinned base. All dependency install steps use --network=none.
        docker('pull',base,t=240)
        ok()
        for img,d,args in ((ci,contexts[0],['VADE_ARCHIVE_SHA256='+digest(tar)]),(mi,contexts[1],['VADE_SDK_SHA256='+digest(sdk),'VADE_MODULE_SHA256='+digest(mod)])):
            begin('build-core' if img==ci else 'build-echo')
            docker('build','--network=none','--pull=false',*[x for a in args for x in ('--build-arg',a)],'-t',img,d,t=360)
            images.append(img)
            ok()
        begin('private-network')
        docker('network','create','--internal',net);networks.append(net)
        ok()
        begin('named-volumes')
        for volume in (cv,mv):docker('volume','create',volume);volumes.append(volume)
        ok()
        begin('module-enrollment')
        pub=oneshot(mi,vmod,'new-module')
        ok()
        begin('core-enrollment')
        admin_pass='Aa!9'+secrets.token_urlsafe(32)
        noise,pin,ca=oneshot(ci,vcore,'init',json.dumps([pub,admin_pass]).encode())
        cert=b/'ca.crt';cert.write_text(ca);cert.chmod(0o444)
        mopt=[*vmod,'--mount',f'type=bind,src={cert},dst=/ca.crt,readonly','--env','CORE_TLS_CA_FILE=/ca.crt','--env','CORE_PUBLIC_KEY='+noise,'--env','CORE_TLS_FINGERPRINT='+pin]
        ok()
        previous=None; acks=[]; ids=[]
        for cycle in (1,2):
            generation=f'gen{cycle} '
            # Real default ENTRYPOINTs; no host-published ports, no admin port exposed.
            begin('start-core')
            first=docker('run','-d','--name',cn,'--network',net,'--network-alias','vade-core',*common,*vcore,'--no-healthcheck',ci,'--config','/var/lib/vade/core.toml','--strict','--no-pair-banner')
            containers.append(cn)
            ok()
            begin('core-readiness')
            for t in range(60):
                if docker('exec',cn,cp,'-c',"import sys;sys.path.insert(0,'/probe');from smoke import health;from pathlib import Path;health(Path('/var/lib/vade'),'0.8.0-beta')",t=15,quiet=True) is not None:break
                if docker('inspect','--format','{{.State.Running}}',cn,t=5).strip()!=b'true':
                    raise sp.CalledProcessError(1,'core process exited')
                time.sleep(.5)
            else:raise ValueError('container not ready')
            ok()
            begin('start-echo')
            second=docker('run','-d','--name',mn,'--network',net,'--init',*common,*mopt,mi,'--core','wss://vade-core:18443/ws')
            containers.append(mn)
            ok()
            begin('approved-echo')
            result=json.loads(docker('exec','-i',cn,cp,'/probe/oci_probe.py','call',data=json.dumps(previous).encode(),probe=True))
            ok()
            begin('retained-session')
            sid,pub_key,tid=result
            verify(pub_key==noise and (previous is None or previous==[sid,tid]),'identity or session changed')
            previous=[sid,tid];ids.append((first,second))
            ok()
            begin('admin-drain-echo')
            def toggle(op):
                return json.loads(docker('exec','-i',cn,cp,'/probe/oci_probe.py',op,
                                         data=json.dumps(admin_pass).encode(),probe=True))
            verify(toggle('disable-echo') is True,'managed drain request failed')
            ok()
            begin('wait-echo')
            # Do not signal Echo. The real module/drain must let its process
            # exit naturally (under Compose-equivalent --init), not 137/143.
            waited=docker('wait',mn,t=40).strip()
            code,oom=docker('inspect','--format','{{.State.ExitCode}} {{.State.OOMKilled}}',mn,t=10).split()
            exited_cleanly(code,oom)
            if waited!=code:raise StopFailure('status-invalid')
            docker('rm',mn);containers.remove(mn)
            ok()
            begin('live-ack-receipt')
            live=json.loads(docker('exec','-i',cn,cp,'/probe/oci_probe.py','drain-receipt',
                                   data=json.dumps([admin_pass,cycle]).encode(),probe=True,t=25))
            verify(len(live)==cycle and live[:-1]==acks,'previous Noise receipt changed')
            acks=live
            ok()
            begin('admin-reenable-echo')
            verify(toggle('enable-echo') is True,'restore original enabled state')
            ok()
            begin('stop-core')
            docker('stop','--time','30',cn,t=45)
            code,oom=docker('inspect','--format','{{.State.ExitCode}} {{.State.OOMKilled}}',cn,t=10).split()
            exited_cleanly(code,oom)
            docker('rm',cn);containers.remove(cn)
            ok()
            begin('stopped-audit-and-state')
            verify(oneshot(ci,vcore_stopped,'stopped-state',json.dumps({'session':sid,'turn':tid,'acks':acks}).encode()) is True,'drain or state proof')
            ok()
            begin('retained-module-key')
            verify(oneshot(mi,vmod,'old-module')==pub,'module key replaced')
            ok()
        generation=''
        begin('replacement-ids')
        verify(all(a!=b for a,b in zip(*ids)),'did not replace containers')
        ok()
    except Exception as exc:
        public_failure(exc)
        failure=True
        raise
    finally:
        generation=''
        begin('cleanup')
        cleaned=True
        for names,cmd in ((containers,('rm','-f')),(volumes,('volume','rm')),
                          (networks,('network','rm')),(images,('image','rm'))):
            for n in reversed(names):
                try:
                    cleaned=(docker(*cmd,n,t=20,quiet=True) is not None) and cleaned
                except Exception:
                    cleaned=False
        if cleaned:
            ok()
        else:
            print('OCI cleanup FAIL resource-removal',flush=True)
            if not failure:
                failure=True
                raise ValueError('cleanup')
    print('PASS isolated OCI Core + actual Echo: default policy, verified TLS/IK, exact approved Echo call before and after replacement, retained module/Core identity and session; authenticated Noise drain with clean exits.')
if __name__=='__main__':
    try:run()
    except Exception as exc:
        if not failure:
            public_failure(exc)
        sys.exit(1)
