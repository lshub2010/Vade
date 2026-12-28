"""Old package -> candidate against same state -> old against original stopped backup.
Only a temporary synthetic account; retain the migrated state without trying to downgrade it.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from smoke import service,certs,config,verify,paired,connect_ui,inspect_state

def phase(which,start):
    from vade import __version__ as version
    if which=='old':
        certs(start);config(start)
        with service(start,version,legacy=True) as code:
            creds=paired(start,code);sid=connect_ui(start,creds)
        inspect_state(start)
        (start/'ui-private.json').write_text(json.dumps([creds,sid]))
    else:
        creds,sid=json.loads((start/'ui-private.json').read_text())
        with service(start,version,legacy=(which=='restore')):
            connect_ui(start,creds,sid)
        inspect_state(start)

def driver(old,new):
    os.umask(0o077)
    verify(old.is_dir() and new.is_dir() and old!=new,'separate installs')
    with tempfile.TemporaryDirectory(prefix='vade-snapshot-') as temp:
        root=Path(temp).resolve()
        def invoke(tree,lane):
            env=dict(PATH=os.environ['PATH'],HOME=str(root),
                     PYTHONPATH=str(tree/'core')+os.pathsep+str(tree/'protocol/core/python'),PYTHONDONTWRITEBYTECODE='1',LANG='en_US.UTF-8')
            subprocess.run([str(tree/'.venv/bin/python'),str(Path(__file__).resolve()),lane,str(root)],
                           check=True,timeout=100,cwd=str(tree),env=env)
        invoke(old,'old')
        frozen=root/'previous-stopped'
        shutil.copytree(root/'data',frozen)
        invoke(new,'upgrade')
        # Do not point the previous binary at a potentially migrated current database.
        (root/'data').rename(root/'retained-upgrade');shutil.copytree(frozen,root/'data')
        invoke(old,'restore')
    print('PASS exact old -> candidate -> old/stopped snapshot: authenticated same session and message, one completed mock turn and four database integrity checks each time.')
if __name__=='__main__':
    if len(sys.argv)==4 and sys.argv[1]=='run':driver(Path(sys.argv[2]).resolve(),Path(sys.argv[3]).resolve())
    elif len(sys.argv)==3 and sys.argv[1] in {'old','upgrade','restore'}:phase(sys.argv[1],Path(sys.argv[2]))
    else:raise SystemExit(2)
