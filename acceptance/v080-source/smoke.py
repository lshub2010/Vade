"""Synthetic fresh account, loopback only. No keys/cookies/payloads in output."""
import contextlib
import datetime as dt
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time

ORIGIN = 'https://127.0.0.1:18443'
TEXT = 'Vade 验收'
def verify(ok, reason):
    if not ok:
        raise ValueError(reason)
def certs(root):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID, ExtendedKeyUsageOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Disposable local acceptance')])
    now = dt.datetime.now(dt.timezone.utc)
    ca = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now-dt.timedelta(minutes=5))
          .not_valid_after(now+dt.timedelta(days=1)).add_extension(x509.BasicConstraints(ca=True,path_length=0),True)
          .sign(key, hashes.SHA256()))
    leaf = ec.generate_private_key(ec.SECP256R1())
    crt = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'vade-core')]))
           .issuer_name(name).public_key(leaf.public_key()).serial_number(x509.random_serial_number())
           .not_valid_before(now-dt.timedelta(minutes=5)).not_valid_after(now+dt.timedelta(days=1))
           .add_extension(x509.BasicConstraints(ca=False,path_length=None),True)
           .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),False)
           .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1')),x509.DNSName('vade-core')]),False)
           .sign(key, hashes.SHA256()))
    (root/'ca.crt').write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    (root/'server.crt').write_bytes(crt.public_bytes(serialization.Encoding.PEM))
    (root/'server.key').write_bytes(leaf.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
def config(root, *, internal=False):
    conf=root/'core.toml'
    address='0.0.0.0' if internal else '127.0.0.1'
    conf.write_text('[core]\nlisten="'+address+':18443"\nadmin_host="127.0.0.1:18444"\ndata_dir='+json.dumps(str(root/'data'))+'\n[tls]\ncert='+json.dumps(str(root/'server.crt'))+'\nkey='+json.dumps(str(root/'server.key'))+'\n[llm]\nprovider="mock"\n')
    with conf.open('a', encoding='utf-8') as out:
        out.write('\n[server]\nui_origins = '+json.dumps([ORIGIN])+'\nlisten_hosts = ["127.0.0.1"]\n')
    return conf
def ctx(root):
    return ssl.create_default_context(cafile=str(root/'ca.crt'))
def req(root,port,m,path,**kw):
    c=http.client.HTTPSConnection('127.0.0.1',port,context=ctx(root),timeout=5)
    try:
        c.connect()
        verify(c.sock.getpeercert(binary_form=True)==ssl.PEM_cert_to_DER_cert((root/'server.crt').read_text()),'unexpected TLS leaf')
        c.request(m,path,**kw)
        r=c.getresponse(); content=r.read(65537)
        verify(len(content)<=65536,'oversize')
        return r.status, r.getheaders(), content
    finally:
        c.close()
def paired(root,code):
    from http.cookies import SimpleCookie
    def redeem():
        return req(root,18443,'POST','/ui/session',body=json.dumps({'pair_code':code,'client_name':'disposable'}),headers={'Origin':ORIGIN,'Content-Type':'application/json'})
    st,headers,_=redeem()
    verify(st==200,'pairing')
    cookies=SimpleCookie()
    for k,v in headers:
        if k.lower()=='set-cookie': cookies.load(v)
    st,headers,_=redeem()
    verify(st in {400,401,403,409,410} and not any(k.lower()=='set-cookie' for k,_ in headers),'code replay')
    return [cookies['__Host-ac_ui'].value,cookies['__Host-ac_csrf'].value]
def health(root,v,legacy=False):
    for port,path in [(18443,'/healthz'),(18444,'/admin/api/health')]:
        status,_,b=req(root,port,'GET',path); data=json.loads(b)
        # v0.2.0-beta.1 AdminConfig.from_app() had a fixed default '1.0.0'. Do not
        # apply this historical expectation to today's unstamped Mac source.
        expected='1.0.0' if legacy and port==18444 else v
        verify(status==200 and data.get('version')==expected and data.get('ok') is True and (port!=18443 or data.get('policy_mode')=='default'),'listener health/version')
    verify(req(root,18443,'GET','/admin/api/health')[0] in {403,404},'admin exposed on data')
def connect_ui(root,creds,sid=None):
    import asyncio
    return asyncio.run(asyncio.wait_for(aconnect_ui(root,creds,sid), 25))
async def aconnect_ui(root,creds,sid):
    import asyncio
    from websockets.asyncio.client import connect
    async with connect('wss://127.0.0.1:18443/ws',ssl=ctx(root),origin=ORIGIN,proxy=None,
                 additional_headers={'Cookie':'__Host-ac_ui='+creds[0]},open_timeout=5) as ws:
        async def call(method,p):
            ident=secrets.token_hex(8); p['csrf']=creds[1]
            await ws.send(json.dumps({'id':ident,'jsonrpc':'2.0','method':method,'params':p}))
            for _ in range(100):
                r=json.loads(await asyncio.wait_for(ws.recv(),8))
                if r.get('id')==ident:
                    verify('result' in r,method);return r['result']
            raise ValueError('missing RPC response')
        result=await call('ui/attach',{'session_id':sid})
        actual=result['session_id']
        if sid is None:
            await call('ui/submit',{'session_id':actual,'client_msg_id':secrets.token_hex(10),'content':[{'type':'text','text':TEXT}]})
        else: verify(actual==sid,'session identity changed')
        for _ in range(40):
            snap=(await call('ui/attach',{'session_id':actual}))['snapshot']
            if any(msg.get('role')=='user' and TEXT in str(msg.get('content','')) for msg in snap['messages']): break
            await asyncio.sleep(.2)
        else: raise ValueError('missing retained user message')
        return actual
def inspect_state(root):
    files=['sessions.db','blob.sqlite3','pairing.sqlite3','audit/audit.db']
    for name in files:
        path=root/'data'/name
        verify(path.is_file(),'missing database')
        with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True) as db:
            verify(db.execute('pragma quick_check').fetchall()==[('ok',)],'database integrity')
    with sqlite3.connect((root/'data/sessions.db').as_uri()+'?mode=ro',uri=True) as db:
        verify(db.execute("select count(*) from turns where state='completed' and user_text like ?",('%'+TEXT+'%',)).fetchone()==(1,),'turn not completed')
def service_env(root):
    return {**{k:os.environ[k] for k in ('PATH','PYTHONPATH','PYTHONDONTWRITEBYTECODE','LANG','LC_ALL','TMPDIR') if k in os.environ},'HOME':str(root)}
def operands(cfg):return [sys.executable,'-m','vade','--config',str(cfg),'--strict']
@contextlib.contextmanager
def service(root,version,fixed=None,legacy=False):
    # Do not expose CI command files, service tokens, proxy creds or user configuration to Core.
    env=service_env(root)
    if fixed is not None:env['VADE_SETUP_TOKEN']=fixed
    proc=subprocess.Popen(operands(root/'core.toml'),env=env,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    ready=threading.Event(); code=[]
    def read():
        for line in proc.stdout:
            m=re.fullmatch(rb'pair_code=([^ ]+) purpose=browser expires_in=[0-9]+s\s*',line)
            if m and not code:code.append(m[1].decode());ready.set()
    thread=threading.Thread(target=read,daemon=True);thread.start()
    try:
        verify(ready.wait(30),'startup timeout')
        health(root,version,legacy=legacy)
        yield code[0]
    finally:
        if proc.poll() is None: proc.send_signal(signal.SIGTERM)
        try:rc=proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill();proc.wait();raise ValueError('graceful stop timeout') from None
        thread.join(1);proc.stdout.close()
        verify(rc==0,'abnormal shutdown')
def duplicate(root):
    p=subprocess.run(operands(root/'core.toml')+['--no-pair-banner'],env=service_env(root),stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=12)
    verify(p.returncode!=0 and b'another core is already running with data dir' in p.stdout,'second instance was not refused by data lock')
def admin_post(root,path,body):
    return req(root,18444,'POST',path,body=json.dumps(body),
               headers={'Origin':'https://127.0.0.1:18444','Content-Type':'application/json'})
def owner_headers(creds):
    return {'Origin':ORIGIN,'Sec-Fetch-Site':'same-origin','Content-Type':'application/json',
            'Cookie':'__Host-ac_ui='+creds[0]+'; __Host-ac_csrf='+creds[1],
            'x-vade-csrf':creds[1]}

def upload_synthetic(root,creds):
    headers=owner_headers(creds)
    data=b'local source-only owner attachment\n'; digest=hashlib.sha256(data).hexdigest()
    status,_,body=req(root,18443,'POST','/ui/blob',headers=headers,
        body=json.dumps({'kind':'file','mime':'text/plain','name':'source-test.txt','size':len(data),'sha256':digest}))
    verify(status==201,'source owner blob begin')
    endpoint='/ui/blob/upload/'+json.loads(body)['upload_id']
    verify(req(root,18443,'PUT',endpoint+'?offset=0',headers={**headers,'Content-Type':'application/octet-stream'},body=data)[0]==200,
           'source owner blob part')
    status,_,body=req(root,18443,'POST',endpoint+'/complete',headers=headers,
        body=json.dumps({'size':len(data),'sha256':digest}))
    verify(status==201,'source owner blob complete')
    return json.loads(body)['file_id'], data

def owner_read(root,creds,file_id,expected=None,no_csrf=False):
    headers=owner_headers(creds)
    if no_csrf:
        del headers['x-vade-csrf']
    status,response,body=req(root,18443,'POST','/ui/blob/read',headers=headers,
        body=json.dumps({'file_id':file_id,'variant':'stored'}))
    if expected is not None:
        returned={k.lower():v for k,v in response}
        verify(status==200 and body==expected and returned.get('x-vade-blob-read')=='owner-post-v1'
               and returned.get('etag')=='"sha256:'+hashlib.sha256(expected).hexdigest()+'"',
               'source owner bytes')
    return status,body

def bare():
    from vade import __version__ as v
    import vade_protocol
    verify(os.getuid()==os.geteuid()!=0 and vade_protocol.protocol_version()==1,'identity/protocol')
    verify(v=='0.2.0-beta.1','source version marker')
    verify(Path(sys.modules['vade'].__file__).resolve().is_relative_to(Path(os.environ['VADE_TEST_SUBJECT']).resolve()),
           'source package path')
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix='vade-validation-') as tmp:
        root=Path(tmp).resolve();certs(root);config(root)
        with service(root,v) as code:
            old=(root/'data/setup.token').read_bytes()
            duplicate(root);verify(old==(root/'data/setup.token').read_bytes(),'lock did not protect token')
            creds=paired(root,code);sid=connect_ui(root,creds)
            status,headers,_=req(root,18443,'OPTIONS','/ui/blob/read',
                headers={'Origin':ORIGIN,'Sec-Fetch-Site':'same-origin'})
            verify(status==204 and {k.lower():v for k,v in headers}.get('x-vade-blob-read')=='owner-post-v1',
                   'source owner capability')
            blob_id, expected=upload_synthetic(root,creds)
            owner_read(root,creds,blob_id,expected)
            verify(owner_read(root,creds,blob_id,no_csrf=True)[0]==403,'source owner missing CSRF')
        inspect_state(root);saved=root/'frozen';shutil.copytree(root/'data',saved)
        with service(root,v) as second_code:
            foreign=paired(root,second_code)
            denied=owner_read(root,foreign,blob_id)
            missing=owner_read(root,foreign,'blb_'+'0'*26)
            verify(denied[0]==404 and denied==missing,'source foreign owner indistinct')
            owner_read(root,creds,blob_id,expected)
            fresh=(root/'data/setup.token').read_bytes()
            verify(old!=fresh,'uninitialised rotation')
            previous=admin_post(root,'/admin/setup/unlock',{'setup_token':old.decode().strip()})
            verify(previous[0] in (401,403) and not any(k.lower()=='set-cookie' for k,_ in previous[1]),'stale setup token')
            verify(admin_post(root,'/admin/setup/unlock',{'setup_token':fresh.decode().strip()})[0]==200,'fresh setup token')
            connect_ui(root,creds,sid)
        # Restore a STOPPED backup to unused path, not over a live ledger.
        (root/'data').rename(root/'retained-current');shutil.copytree(saved,root/'data')
        with service(root,v):
            connect_ui(root,creds,sid)
            owner_read(root,creds,blob_id,expected)
        inspect_state(root)
        # Independent disposable fixed-token path; never restore an old grant in a live service.
        fix=root/'fixed';fix.mkdir();certs(fix);config(fix);token=secrets.token_hex(32)
        for i in range(2):
            with service(fix,v,token):
                verify((fix/'data/setup.token').read_text().strip()==token,'explicit fixed token')
                if i:
                    st,_,_=admin_post(fix,'/admin/setup',{'password':'Ab1!'+secrets.token_urlsafe(24),'setup_token':token})
                    verify(st==200,'synthetic admin setup')
        # Simulate the documented residual credential after a stopped upgrade and require cleanup.
        (fix/'data/setup.token').write_text(secrets.token_urlsafe(24))
        with service(fix,v):
            verify(not (fix/'data/setup.token').exists(),'initialized setup token cleanup')
            verify(admin_post(fix,'/admin/setup/unlock',{'setup_token':token})[0]==404,'initialized setup disabled')
if __name__=='__main__':
    try:bare()
    except Exception as exc:sys.exit('bare validation failed: '+(str(exc) if type(exc) is ValueError and re.fullmatch('[a-zA-Z /._-]{1,80}',str(exc)) else type(exc).__name__))
    print('PASS exact source-only nonroot strict CLI and browser owner route: native library; both trusted TLS listeners; pairing/replay; mock turn; second-instance lock; restart; stopped snapshot restoration; stale/fixed/initialized setup-token lifecycle.')
