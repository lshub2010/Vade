"""Private helper run as service UID, never log stdin/stdout. One fixed benign echo only."""
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
import hashlib
import ssl
from smoke import TEXT, verify, certs, config, ctx, inspect_state, health, req
BASE=Path('/var/lib/vade')
# Private parent reads only these fixed labels on a nonzero exit, never traces.
failure_phase='service-uid'
def step(name):
    global failure_phase
    failure_phase=name
def pub_module(create):
    step("module-key")
    from vade_sdk.transport import load_or_create_key
    path=Path('/data/module.key')
    verify(create != path.exists(),'identity volume state')
    _,pub=load_or_create_key(path)
    verify(stat.S_IMODE(path.stat().st_mode)==0o600,'module key permissions')
    return pub.hex()
def init_core(root,pub,password):
    from vade.identity.store import load_or_create
    from vade.identity.whitelist import Whitelist,fp8_hex
    verify(re.fullmatch('[0-9a-f]{64}',pub) is not None,'echo pub')
    verify(not (root/'data').exists(),'must start clean')
    step("core-certificate")
    certs(root); config(root,internal=True)
    step("core-enrollment")
    identity=load_or_create(root/'data')
    native=load_or_create(root/'test-device') # only a disposable validation identity
    # Official offline enrollment of a disposable device; normal admin workflow not simulated.
    path=root/'test-device.pub';path.write_text(native.public_key.hex()+'\n')
    import subprocess
    admin=[sys.executable,'-m','vade','--config',str(root/'core.toml'),'admin']
    subprocess.run(admin+['trust-ui','--pubkey-file',str(path)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=True)
    # Documented offline bootstrap of ONLY the synthetic administrator. Password
    # arrives via stdin, never argv, environment, image or a readable state file.
    step('admin-bootstrap')
    subprocess.run(admin+['init','--password-stdin'],input=password.encode()+b'\n',
                   stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=True)
    key=bytes.fromhex(pub)
    Whitelist(root/'data/identity/whitelist.json').add('com.example.echo','main',fp8_hex(key),public_key=key)
    cert=(root/'server.crt').read_text()
    return [identity.public_key.hex(),hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert)).hexdigest(),(root/'ca.crt').read_text()]
def set_echo_enabled(root,password,enable):
    # Same-origin loopback CLI login is the public documented management path,
    # not a browser write, a guard bypass, or a direct whitelist mutation.
    step('admin-auth')
    origin='https://127.0.0.1:18444'
    node='/admin/api/nodes/com.example.echo%23main'
    def exchange(method,path,body=None,headers=None,expected=200):
        st,_,raw=req(root,18444,method,path,headers={
            'Origin':origin,'Content-Type':'application/json',**(headers or {})},
            body=None if body is None else json.dumps(body))
        verify(st==expected,'unexpected admin status')
        return json.loads(raw)
    challenge=exchange('POST','/admin/api/login/challenge',{})
    tokens=exchange('POST','/admin/api/login',{'password':password,'challenge_id':challenge['challenge_id']},
                    {'X-AC-Client':'cli'})
    verify(tokens.get('mode')=='device','wrong admin session mode')
    auth={'Authorization':'Bearer '+tokens['access_token'],'X-CSRF-Token':tokens['csrf_token']}
    try:
        step('admin-preview')
        def preview(enabled,connected):
            value=exchange('GET',node+'/governance',headers=auth)
            verify(value['id']=='com.example.echo#main' and value['enabled'] is enabled
                   and value['connected'] is connected,'unexpected Echo state')
            return value
        before=preview(not enable,not enable)
        expected_tools=['add','boom','echo','sleep']
        if not enable:
            verify(before['impact']['tool_count']==4 and
                   sorted(before['impact']['tool_names'])==expected_tools,'unexpected module tools')
            step('admin-fail-closed')
            # All requests are confined to the same TLS admin listener.
            for headers,status in (({'If-Match':before['etag']},401),
                                   ({**auth,'If-Match':before['etag'],'Origin':'https://127.0.0.1:18443'},403)):
                exchange('PATCH',node,{'enabled':False},headers,expected=status)
            verify(preview(True,True)['etag']==before['etag'],'rejected request changed node')
        step('admin-toggle')
        updated=exchange('PATCH',node,{'enabled':enable},{**auth,'If-Match':before['etag']})
        verify(updated.get('ok') is True and updated['id']=='com.example.echo#main'
               and isinstance(updated.get('audit_id'),str) and bool(updated['audit_id'])
               and not updated.get('audit_unavailable'),'unaudited module control')
        preview(enable,False)
    finally:
        exchange('POST','/admin/api/logout',{},auth)
    return True

def stopped_state(root,expected_drains):
    from vade.audit.reader import AuditReader
    step('stopped-state')
    inspect_state(root)
    rows=AuditReader(root/'data/audit/audit.db').query(kind='rpc',module_id='com.example.echo',limit=100)
    records=[r for r in rows['items'] if r['method']=='module/drain']
    verify(len(records)==expected_drains and all(r['instance_id']=='main' and r['status']=='ok'
           and r['extra'].get('direction')=='out' and r['extra'].get('e2e') is True for r in records),
           'missing acknowledged Noise drain')
    return True

def call_echo(root,sid):
    import asyncio
    return asyncio.run(asyncio.wait_for(_call_echo(root,sid),45))
async def _call_echo(root,sid):
    import asyncio
    from vade.identity.store import load_or_create
    from vade.crypto_gateway.session import CryptoSession
    from vade.transport.framing import FrameType,decode_handshake,encode_handshake
    from websockets.asyncio.client import connect
    step('core-identity')
    verify((root/'data/core.key').is_file() and (root/'test-device/core.key').is_file(),'identity continuity')
    # Device and server only on dedicated disposable volume, not in image or public CI logs.
    server=load_or_create(root/'data');device=load_or_create(root/'test-device')
    step('tls-readiness')
    health(root,'0.8.0-beta')
    import secrets
    step('native-handshake')
    async with connect('wss://127.0.0.1:18443/ws',ssl=ctx(root),proxy=None,open_timeout=5) as ws:
        chan=CryptoSession(device.ffi,mode='ik',role='initiator',connection='module_initiated',remote_pub=server.public_key)
        await ws.send(encode_handshake(chan.start()));chan.read_handshake(decode_handshake(await asyncio.wait_for(ws.recv(),5)));chan.establish()
        async def rpc(method,**params):
            tag=secrets.token_hex(10)
            await ws.send(chan.seal(FrameType.RPC,json.dumps(dict(jsonrpc='2.0',id=tag,method=method,params=params)).encode()))
            for _ in range(100):
                hdr,payload=chan.open(await asyncio.wait_for(ws.recv(),6))
                if hdr.type is not FrameType.RPC:continue
                msg=json.loads(payload)
                if msg.get('id')==tag:
                    verify('result' in msg,method)
                    return msg['result']
            raise ValueError('no RPC reply')
        step('native-attachment')
        fresh=sid is None
        if fresh:sid=(await rpc('ui/attach',session_id=None))['session_id']
        attached=await rpc('ui/attach',session_id=sid,native_approval_v1=True)
        verify(attached['session_id']==sid and attached['native_approval_v1'] is True,'retained session')
        step('retained-message')
        if fresh:
            await rpc('ui/submit',session_id=sid,client_msg_id=secrets.token_hex(8),
                      content=[{'type':'text','text':TEXT}])
        for _ in range(40):
            # This read and the later stopped-state DB check prove the original
            # completed turn survived; the replacement does not submit again.
            rows=(await rpc('ui/attach',session_id=sid))['snapshot']['messages']
            if any(r.get('role')=='user' and TEXT in str(r.get('content','')) for r in rows):break
            await asyncio.sleep(.2)
        else:raise ValueError('missing retained message')
        # Refresh the native approval lease after checking history.
        lease=(await rpc('ui/attach',session_id=sid,native_approval_v1=True))['approval_lease']

        step('echo-registration')
        for _ in range(90):
            rows=(await rpc('ui/modules'))['modules']
            if any(r['module_id']=='com.example.echo' and r['instance_id']=='main' and r['online'] and [p['id'] for p in r['pages']]==['echo'] for r in rows):break
            await asyncio.sleep(.25)
        else:raise ValueError('missing live echo registration')
        args={'text':'vade-echo'}; name='com.example.echo/echo'
        page=dict(module_id='com.example.echo',instance_id='main',page_id='echo',tool='echo',args=args,session_id=sid,client_call_id=secrets.token_hex(8))
        step('approval-request')
        offer=await rpc('ui/tool.call',**page); p=offer['approval']
        verify(p['tool']==name and p['args']==args and p['expires_at']>time.time()*1000,'unsupported approval')
        step('approval-decision')
        verify(await rpc('approval/decide',session_id=sid,scope='once',decision='approve',request_id=p['request_id'],approval_lease=lease)=={'ok':True},'one-time approval')
        step('echo-result')
        r=await rpc('ui/tool.call',**page,call_id=offer['call_id'],approval_id=p['request_id'])
        verify(r.get('status')=='ok' and r.get('result')=={'text':'vade-echo','len':9},'live echo reply')
        return [sid,server.public_key.hex()]
def main():
    os.umask(0o077)
    verify(os.getuid()==os.geteuid()==10001,'wrong service uid')
    op=sys.argv[1]
    if op in ('new-module','old-module'):value=pub_module(op=='new-module')
    elif op=='init': value=init_core(BASE,*json.load(sys.stdin))
    elif op in ('disable-echo','enable-echo'):value=set_echo_enabled(BASE,json.load(sys.stdin),op=='enable-echo')
    elif op=='stopped-state': value=stopped_state(BASE,json.load(sys.stdin))
    elif op=='call': value=call_echo(BASE,json.load(sys.stdin))
    else:raise ValueError('unsupported validation operation')
    print(json.dumps(value))
if __name__=='__main__':
    try: main()
    except Exception:
        print(json.dumps({'phase':failure_phase}))
        sys.exit(1)
