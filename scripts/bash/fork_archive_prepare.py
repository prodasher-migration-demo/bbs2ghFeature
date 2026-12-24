#!/usr/bin/env python3
"""EXPERIMENTAL: group Bitbucket forks, export one archive per root, download via SCP.
Fail closed on unknown origin or export response. Run only against synthetic test data.
"""
import argparse, csv, json, os, pathlib, re, subprocess, sys, urllib.parse, urllib.request, base64

p=argparse.ArgumentParser()
p.add_argument('--csv',required=True); p.add_argument('--manifest'); p.add_argument('--archive-dir'); p.add_argument('--discover-only',action='store_true'); p.add_argument('--group-file'); p.add_argument('--from-group-file')
a=p.parse_args()
base=os.environ['BBS_BASE_URL'].rstrip('/')
pat=os.getenv('BBS_PAT','')
user=os.getenv('BBS_USERNAME',''); password=os.getenv('BBS_PASSWORD','')
if not pat and (not user or not password): raise SystemExit('Provide BBS_PAT or BBS_USERNAME/BBS_PASSWORD')
headers={'Authorization': 'Bearer '+pat if pat else 'Basic '+base64.b64encode((user+':'+password).encode()).decode()}
ctx=None
if os.getenv('BBS_DISABLE_SSL_VERIFY','').lower() in ('true','1','yes'):
    import ssl
    ctx=ssl._create_unverified_context()
def get(pk,slug):
    url=f"{base}/rest/api/1.0/projects/{urllib.parse.quote(pk,safe='')}/repos/{urllib.parse.quote(slug,safe='')}"
    with urllib.request.urlopen(urllib.request.Request(url,headers=headers),timeout=60,context=ctx) as r:
        return json.load(r)
def origin(pk,slug):
    seen=set()
    while True:
        if (pk,slug) in seen: raise RuntimeError('Fork origin cycle')
        seen.add((pk,slug)); data=get(pk,slug)
        parent=data.get('origin')
        if not parent: return pk,slug
        proj=parent.get('project') or {}
        pk2=proj.get('key'); slug2=parent.get('slug')
        if not pk2 or not slug2: raise RuntimeError(f'Incomplete fork origin for {pk}/{slug}')
        pk,slug=pk2,slug2
with open(a.csv,newline='',encoding='utf-8-sig') as f:
    rows=list(csv.DictReader(f))
if not rows: raise SystemExit('No eligible rows')
groups={}
if a.from_group_file:
    with open(a.from_group_file,newline='') as f:
        for rootpk,rootslug,pk,slug in csv.reader(f,delimiter='\t'):
            groups.setdefault((rootpk,rootslug),[]).append((pk,slug))
    selected={(r['project-key'],r['repo']) for r in rows}
    recorded={member for members in groups.values() for member in members}
    if not selected.issubset(recorded): raise RuntimeError('Precheck grouping missing selected repositories; rerun prechecks')
    groups={root:[m for m in members if m in selected] for root,members in groups.items()}
    groups={root:members for root,members in groups.items() if members}
else:
    for row in rows:
        pk,slug=row['project-key'],row['repo']
        root=origin(pk,slug)
        groups.setdefault(root,[]).append((pk,slug))
if a.group_file:
    with open(a.group_file,'w',newline='') as f:
        w=csv.writer(f,delimiter='\t')
        for (rootpk,rootslug),members in groups.items():
            for pk,slug in members: w.writerow((rootpk,rootslug,pk,slug))
print(f'[INFO] {len(rows)} selected repositories in {len(groups)} fork hierarchies',flush=True)
print('| Fork root | Selected CSV repositories | Strategy |')
print('| --- | ---: | --- |')
for root,members in groups.items():
    print(f'| {root[0]}/{root[1]} | {len(members)} | '+('shared archive POC' if len(members)>1 else 'original migration')+' |')
if a.discover_only: sys.exit(0)
if not a.manifest or not a.archive_dir: raise SystemExit('--manifest and --archive-dir required for preparation')
folder=pathlib.Path(a.archive_dir).resolve(); folder.mkdir(parents=True,exist_ok=True)
manifest=[]
for i,((rootpk,rootslug),members) in enumerate(groups.items(),1):
    if len(members)==1: continue
    print(f'[INFO] Exporting hierarchy {i}/{len(groups)} root {rootpk}/{rootslug}',flush=True)
    cmd=['gh','bbs2gh','migrate-repo','--bbs-server-url',base,'--bbs-project',rootpk,'--bbs-repo',rootslug]
    if os.getenv('BBS_DISABLE_SSL_VERIFY','').lower() in ('true','1','yes'): cmd+=['--no-ssl-verify']
    if os.getenv('BBS_SHARED_HOME'): cmd += ['--bbs-shared-home',os.environ['BBS_SHARED_HOME']]
    result=subprocess.run(cmd,text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
    # Avoid logging raw command output: it may contain customer data or signed URLs.
    if result.returncode: raise RuntimeError(f'Export failed for {rootpk}/{rootslug}; exit {result.returncode}')
    # Capture a normal absolute Unix archive path, or a path with a shared-home variable.
    matches = re.findall(
        r'(?:/[^\s\'"]*|\$BITBUCKET_SHARED_HOME|\$BITBUCKET_HOME/shared)/data/migration/export/Bitbucket_export_\d+\.tar',
        result.stdout
    )
    if not matches:
        # Do not print raw CLI output: it may contain signed URLs or secrets.
        print('[DEBUG] Archive path not recognized. Sanitized export-related messages:', flush=True)
        for line in result.stdout.splitlines():
            if 'archive' in line.lower() or 'export' in line.lower():
                line = re.sub(r'https?://\S+', '[URL redacted]', line)
                line = re.sub(r'(?i)(token|password|secret|authorization)\s*[:=]\s*\S+', r'\1=[REDACTED]', line)
                line = re.sub(r'/(?:[^\s]+/)*Bitbucket_export_\d+\.tar', '[ARCHIVE PATH redacted]', line)
                print(line[:250], flush=True)
        raise RuntimeError(f'Export returned success but archive path not recognized for {rootpk}/{rootslug}')
    remote=matches[-1]
    if remote.startswith('$BITBUCKET_SHARED_HOME'):
        shared=os.getenv('BBS_SHARED_HOME','')
        if not shared: raise RuntimeError('Archive uses $BITBUCKET_SHARED_HOME; set BBS_SHARED_HOME to verified remote shared home')
        remote=remote.replace('$BITBUCKET_SHARED_HOME',shared,1)
    elif remote.startswith('$BITBUCKET_HOME'):
        home=os.getenv('BITBUCKET_HOME','')
        if not home: raise RuntimeError('Archive uses $BITBUCKET_HOME; set BBS_SHARED_HOME to verified remote shared home')
        remote=remote.replace('$BITBUCKET_HOME',home,1)
    host=os.getenv('BBS_ARCHIVE_DOWNLOAD_HOST') or urllib.parse.urlparse(base).hostname
    sshuser=os.environ['SSH_USER']; port=os.getenv('BBS_SSH_PORT','22')
    key=os.getenv('SSH_PRIVATE_KEY_PATH','')
    if not key:
        value=os.getenv('SSH_PRIVATE_KEY','')
        if 'PRIVATE KEY' not in value: raise RuntimeError('Provide SSH_PRIVATE_KEY contents or SSH_PRIVATE_KEY_PATH')
        keyfile=folder/'.poc-key'; keyfile.write_text(value+'\n'); keyfile.chmod(0o600); key=str(keyfile)
    target=folder/f'hierarchy-{i}.tar'
    cmd=['scp','-P',port,'-i',key,'-o','BatchMode=yes','-o','StrictHostKeyChecking=yes',f'{sshuser}@{host}:{remote}',str(target)]
    subprocess.run(cmd,check=True)
    if not target.is_file() or target.stat().st_size==0: raise RuntimeError('Downloaded archive is empty')
    for pk,slug in members: manifest.append((pk,slug,str(target)))
with open(a.manifest,'w',newline='') as f:
    writer=csv.writer(f,delimiter='\t');writer.writerows(manifest)
print(f'[OK] Prepared {len(set(x[2] for x in manifest))} shared archives for {len(manifest)} selected imports',flush=True)
