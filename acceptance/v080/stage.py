"""Fetch exact same-repository Actions originals; no GITHUB_TOKEN read outside this step."""
from pathlib import Path
import hashlib
import json
import os
import re
import shutil
import subprocess as sp
import sys
import tarfile
import zipfile
ROOT=Path(__file__).resolve().parents[2]
CORE='1051a907bafe926eb377a0fcfbaf763f13d1e32e'
CI='50286130630'
CLIENT_MANIFEST='5600e981a2b6154a265c93625bc6dd61d7ec31c3c10d71952d83972ee004186c'
MODULES={'echo':'b2103447113661dd0abef2b5343dedbfc37acebd','fs':'5f6f501a991e277381be20cb5652de82429c6877','mcp-bridge':'29bd49a3841f3a85e3769533de4c3fe024ab95c3','memory':'3912316583523f1e50c9d9c267d1234c3ef5e2aa','model':'96016b201fb816fd2a36da54216bcd35d4f2d126','shell':'a5a5ea282dd5c4dbbe51a2c76127859bc6a328c1','web':'278006fd941dfd5848cb3c6eea551999b8754883'}
APPROVED={'server_run_id': 50294203393, 'server_artifact_id': 17226511347, 'server_artifact_sha256': '21bd1fc5d8c9098eb0fe2d5751ec20f89904ec7a3f2f5e03d666dee74ad9f805', 'server_receipt_sha256': 'd3488f321437077c96d14c2ecf19ef6dedc79a6a4a0dc864a52169425fe0c247', 'container_base_index_sha256': '5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016'}
def unique(rows):
    if len(dict(rows))!=len(rows):raise ValueError('duplicate fields')
    return dict(rows)
def valid(obj):
    good=(set(obj)=={'server_run_id','server_artifact_id','server_artifact_sha256','server_receipt_sha256','container_base_index_sha256'}
          and all(type(obj[k]) is int and 0<obj[k]<10**17 for k in ('server_run_id','server_artifact_id'))
          and all(isinstance(obj[k],str) and re.fullmatch(r'[0-9a-f]{64}',obj[k]) and len(set(obj[k]))>1 for k in ('server_artifact_sha256','server_receipt_sha256','container_base_index_sha256')))
    if not good or obj!=APPROVED:raise ValueError('candidate not independently sealed')
def run():
    seal=json.loads(Path(__file__).with_name('seal.json').read_text(),object_pairs_hook=unique);valid(seal)
    work=Path(os.environ['RUNNER_TEMP'])/'vade-posix';work.mkdir(mode=0o700)
    os.umask(0o077)
    source=ROOT/'subject'
    if sp.check_output(['git','-C',str(source),'rev-parse','HEAD']).decode().strip()!=CORE:raise ValueError('unexpected checkout')
    sys.path.insert(0,str(source/'tools'))
    import beta_handoff as h
    import beta_release as b
    packet=work/'packet';packet.mkdir()
    runid,aid=seal['server_run_id'],seal['server_artifact_id']
    base='repos/lshub2010/Vade/actions/'
    cli_env={'PATH':os.environ['PATH'],'HOME':str(work),'GH_CONFIG_DIR':str(work/'gh-config'),'GH_TOKEN':os.environ.pop('GH_TOKEN'),'GH_PROMPT_DISABLED':'1','GH_NO_UPDATE_NOTIFIER':'1'}
    # gh follows GitHub's signed storage redirect. No response header/URL ever logged.
    for endpoint,name in [(f'runs/{runid}','run.json'),(f'artifacts/{aid}','artifact.json')]:
        with (packet/name).open('xb') as f:
            sp.run(['gh','api','--hostname','github.com',base+endpoint],check=True,env=cli_env,stdout=f,stderr=sp.DEVNULL,timeout=30)
    meta=json.loads((packet/'artifact.json').read_bytes())
    if not (meta.get('id')==aid and 0<meta['size_in_bytes']<=128*1024**2 and meta.get('digest')=='sha256:'+seal['server_artifact_sha256']):raise ValueError('artifact metadata changed')
    with (packet/'artifact.zip').open('xb') as f:
        sp.run(['gh','api','--hostname','github.com',base+f'artifacts/{aid}/zip'],check=True,env=cli_env,stdout=f,stderr=sp.DEVNULL,timeout=120)
    cli_env.pop('GH_TOKEN')
    env=h.envelope(packet,h.CORE,CORE,server=True)
    if (env['repository_id'],env['run_id'],env['artifact_id'],env['run_attempt'],env['zip_sha256'])!=(1455331784,str(runid),aid,1,seal['server_artifact_sha256']):raise ValueError('source run changed')
    receipt,receiptsha,hashes=h.zip_data(packet/'artifact.zip', b.server_files()|{b.SERVER}, b.SERVER)
    if receiptsha!=seal['server_receipt_sha256'] or receipt!={'tag':'v0.8.0-beta','core':CORE,'modules':MODULES,'ci_run_id':CI,'build_run_id':str(runid),'client_manifest_sha256':CLIENT_MANIFEST,'files':hashes}:raise ValueError('unapproved handoff')
    expected={'vade-core-0.8.0-beta-linux-x86_64.tar.gz':'26d1b5566d64fa5d1064d59c43c28a8bbeaafb77a89456925f81ed7d187a732f',
              'vade-core-0.8.0-beta-linux-aarch64.tar.gz':'ab2edb69a3e504e4042829c4f974cc891ebbeef28fdfe7808002828757ab34bc',
              'vade_sdk-0.8.0+b00-py3-none-any.whl':'48063644b87d2a7ab2a07f011eaa687c66164a8c94f6f4691d2e24268cc3bd2c',
              'echo_module-1.0.0+sdk080b00-py3-none-any.whl':'bf7060c37425e8d6d31f905d75a0213b3e53c7b205f781e01adce6b62ff189d9'}
    if any(hashes.get(k)!=v for k,v in expected.items()):raise ValueError('native acceptance lane asset changed')
    output=work/'assets';output.mkdir()
    with zipfile.ZipFile(packet/'artifact.zip') as ar:
        for name in sorted(hashes):
            # hashes keys derived from exact approved fixed beta.server_files(); no dynamic paths.
            with ar.open(name) as src,(output/name).open('xb') as dest:shutil.copyfileobj(src,dest)
            if b.digest(output/name)!=hashes[name]:raise ValueError('copy changed')
    for arch,name in b.CORES.items():
        sp.run([sys.executable,str(source/'tools/check_linux_sources.py'),str(source),CORE,str(output/name),'--sha256',hashes[name]],check=True,stdout=sp.DEVNULL,stderr=sp.DEVNULL)
    print('PASS approved server artifact and receipt; 25 members; source mapped for both Linux archives.')
if __name__=='__main__':
    try:run()
    except Exception:sys.exit('Refused: sealed GitHub artifact, provenance or static source check failed.')
