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
def docker(*args,data=None,t=120,quiet=False):
    p=sp.run(['docker',*map(str,args)],input=data,stdout=sp.PIPE,stderr=sp.DEVNULL,timeout=t)
    if p.returncode:
        if quiet:return None
        raise ValueError('docker '+str(args[0])+' failed')
    return p.stdout
def digest(p):
    with p.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def run():
    verify(platform.system()=='Linux' and platform.machine()=='x86_64' and os.getuid()!=0,'wrong host')
    seal=json.loads((HERE/'seal.json').read_text(),object_pairs_hook=unique);valid(seal)
    work=Path(os.environ['RUNNER_TEMP'])/'vade-posix'
    assets=work/'assets'; tar=assets/'vade-core-0.8.0-beta-linux-x86_64.tar.gz'
    core=work/'unpack'/tar.name.removesuffix('.tar.gz'); echo=Path(os.environ['GITHUB_WORKSPACE'])/'echo'
    verify(sp.check_output(['git','-C',str(echo),'rev-parse','HEAD']).decode().strip()==MODULES['echo'],'wrong Echo source')
    wheels=work/'wheels';sdk=assets/'vade_sdk-0.8.0+b00-py3-none-any.whl';mod=assets/'echo_module-1.0.0+sdk080b00-py3-none-any.whl'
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
    volumes=[];containers=[];images=[];networks=[]
    codeb=b/'helper';codeb.mkdir(mode=0o755);codeb.chmod(0o755)
    for name in ('smoke.py','oci_probe.py'):
        shutil.copyfile(HERE/name,codeb/name);(codeb/name).chmod(0o444)
    common=['--read-only','--security-opt','no-new-privileges','--cap-drop','ALL','--user','10001:10001','--log-driver','none','--tmpfs','/tmp:rw,noexec,nosuid,nodev,size=32m','--mount',f'type=bind,src={codeb},dst=/probe,readonly']
    hostbind=b/'protocol';hostbind.mkdir();hostbind.chmod(0o755)
    for name in ('vade_protocol.py','libvade_protocol.so'):
        d=hostbind/name;shutil.copyfile(core/'protocol/core/python'/name,d);d.chmod(0o555 if name.endswith('.so') else 0o444)
    vcore=['--mount',f'type=volume,src={cv},dst=/var/lib/vade']
    vmod=['--mount',f'type=volume,src={mv},dst=/data','--mount',f'type=bind,src={hostbind},dst=/opt/vade-protocol,readonly']
    cp='/opt/vade/.venv/bin/python'
    def oneshot(image,opts,cmd,stdin=None):
        result=docker('run','--rm','-i','--network','none',*common,*opts,'--entrypoint',cp if image==ci else 'python',image,'/probe/oci_probe.py',cmd,data=stdin)
        return json.loads(result)
    try:
        # The only registry download: pinned base. All dependency install steps use --network=none.
        docker('pull',base,t=240)
        for img,d,args in ((ci,contexts[0],['VADE_ARCHIVE_SHA256='+digest(tar)]),(mi,contexts[1],['VADE_SDK_SHA256='+digest(sdk),'VADE_MODULE_SHA256='+digest(mod)])):
            docker('build','--network=none','--pull=false',*[x for a in args for x in ('--build-arg',a)],'-t',img,d,t=360)
            images.append(img)
        docker('network','create','--internal',net);networks.append(net)
        for volume in (cv,mv):docker('volume','create',volume);volumes.append(volume)
        pub=oneshot(mi,vmod,'new-module')
        noise,pin,ca=oneshot(ci,vcore,'init',json.dumps(pub).encode())
        cert=b/'ca.crt';cert.write_text(ca);cert.chmod(0o444)
        mopt=[*vmod,'--mount',f'type=bind,src={cert},dst=/ca.crt,readonly','--env','CORE_TLS_CA_FILE=/ca.crt','--env','CORE_PUBLIC_KEY='+noise,'--env','CORE_TLS_FINGERPRINT='+pin]
        sid=None; ids=[]
        for _ in range(2):
            # Real default ENTRYPOINTs; no host-published ports, no admin port exposed.
            first=docker('run','-d','--name',cn,'--network',net,'--network-alias','vade-core',*common,*vcore,'--no-healthcheck',ci,'--config','/var/lib/vade/core.toml','--strict','--no-pair-banner')
            containers.append(cn)
            for t in range(60):
                if docker('exec',cn,cp,'-c',"import sys;sys.path.insert(0,'/probe');from smoke import health;from pathlib import Path;health(Path('/var/lib/vade'),'0.8.0-beta')",quiet=True) is not None:break
                time.sleep(.5)
            else:raise ValueError('container not ready')
            second=docker('run','-d','--name',mn,'--network',net,*common,*mopt,mi,'--core','wss://vade-core:18443/ws')
            containers.append(mn)
            result=json.loads(docker('exec','-i',cn,cp,'/probe/oci_probe.py','call',data=json.dumps(sid).encode()))
            verify(result[1]==noise and (sid is None or sid==result[0]),'identity or session changed')
            sid=result[0];ids.append((first,second))
            for name in (mn,cn):
                docker('stop','--time','20',name)
                exitcode=docker('inspect','--format','{{.State.ExitCode}}',name).strip()
                verify(exitcode in ((b'0',b'143') if name==mn else (b'0',)),'unclean service stop')
                docker('rm',name);containers.remove(name)
            verify(oneshot(mi,vmod,'old-module')==pub,'module key replaced')
        verify(all(a!=b for a,b in zip(*ids)),'did not replace containers')
        print('PASS isolated OCI Core + actual Echo: default policy, verified TLS/IK, exact approved Echo call before and after replacement, retained module/Core identity and session.')
    finally:
        for n in reversed(containers):docker('rm','-f',n,quiet=True)
        for n in reversed(volumes):docker('volume','rm',n,quiet=True)
        for n in reversed(networks):docker('network','rm',n,quiet=True)
        for n in reversed(images):docker('image','rm',n,quiet=True)
if __name__=='__main__':
    try:run()
    except Exception:sys.exit('Refused: isolated OCI build, identities, approval, replacement or persistence gate failed.')
