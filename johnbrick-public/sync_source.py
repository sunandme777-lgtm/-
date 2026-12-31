#!/usr/bin/env python3
"""Download a release snapshot, verify every published SHA256, and emit a receipt."""
import concurrent.futures, datetime, hashlib, json, os, pathlib, re, time, urllib.request

ROOT = pathlib.Path(__file__).resolve().parent
API = 'https://api.github.com/repos/Johnbrick123/sp500-data/releases/tags/data'

# Required inputs are exactly the core files and the inputs read by prepare_data.
REQUIRED = frozenset({
    'prices.parquet', 'raw.tar.zst', 'membership_intervals.parquet', 'members.parquet',
    'renames.csv', 'wiki_changes.csv', 'no_trade_days.csv', 'exit_gaps.csv',
    'verification_report.txt', 'nightly_guard.txt', 'nightly_alert.txt',
})
ORIGIN = 'https://github.com/Johnbrick123/sp500-data/releases/download/data/'


class IncompleteRelease(ValueError):
    pass


def validate_release(release):
    """Reject a partial upload before installing tools or downloading any asset."""
    if release.get('tag_name') != 'data' or release.get('draft') is not False:
        raise ValueError('Unexpected source release')
    names = set()
    for asset in release['assets']:
        name = asset['name']
        if not re.fullmatch(r'[a-zA-Z0-9_-][a-zA-Z0-9_.-]*', name) or name in names:
            raise ValueError('Invalid or duplicate filename')
        names.add(name)
        if asset['browser_download_url'] != ORIGIN + name:
            raise ValueError('Unexpected source download location')
        if asset.get('state') != 'uploaded' or not re.fullmatch(r'sha256:[0-9a-f]{64}', asset.get('digest') or ''):
            raise IncompleteRelease('Source upload unfinished: '+name)
        if type(asset.get('size')) is not int or asset['size'] < 0 or (name in REQUIRED and asset['size'] == 0):
            raise IncompleteRelease('Invalid source length: '+name)
    missing = sorted(REQUIRED - names)
    if missing:
        raise IncompleteRelease('Required upstream files absent: '+', '.join(missing))


def fetch_json(url):
    req = urllib.request.Request(url, headers={'User-Agent': 'JohnbrickDriveSync/1.0'})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)

def download_asset(a):
    name = a['name']
    if pathlib.Path(name).name != name:
        raise ValueError('Unsafe filename')
    path = ROOT / 'assets' / name
    expected = a.get('digest') or ''
    if path.exists() and path.stat().st_size == a['size']:
        with path.open('rb') as f:
            digest = 'sha256:' + hashlib.file_digest(f, 'sha256').hexdigest()
        if digest == expected:
            return {**{k:a.get(k) for k in ('id','name','size','updated_at','browser_download_url')},'sha256':digest[7:],'status':'UNCHANGED'}
    part = path.with_name(path.name + '.part')
    for attempt in range(3):
        try:
            req=urllib.request.Request(a['browser_download_url'],headers={'User-Agent':'JohnbrickDriveSync/1.0'})
            h=hashlib.sha256(); size=0
            with urllib.request.urlopen(req,timeout=90) as r,part.open('wb') as f:
                while True:
                    b=r.read(1024*1024)
                    if not b: break
                    f.write(b);h.update(b);size+=len(b)
            digest='sha256:'+h.hexdigest()
            if size != a['size']: raise ValueError(f'Size mismatch: {name}')
            if digest != expected: raise ValueError(f'Digest mismatch: {name}')
            os.replace(part,path)
            return {**{k:a.get(k) for k in ('id','name','size','updated_at','browser_download_url')},'sha256':h.hexdigest(),'status':'DOWNLOADED'}
        except Exception:
            if attempt == 2: raise
            time.sleep(2*(attempt+1))

def main(release=None):
    started=datetime.datetime.now(datetime.timezone.utc).isoformat()
    if release is None:
        release=fetch_json(API)
    validate_release(release)
    (ROOT/'assets').mkdir(parents=True,exist_ok=True)
    (ROOT/'release.json').write_text(json.dumps(release,ensure_ascii=False),encoding='utf-8')
    rows=[]
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures={pool.submit(download_asset,a):a for a in release['assets']}
        for f in concurrent.futures.as_completed(futures):
            rows.append(f.result())
            if len(rows)%25==0: print(f'downloaded/verified {len(rows)}/{len(futures)}',flush=True)
    rows.sort(key=lambda a:a['name'])
    receipt={'repository':'Johnbrick123/sp500-data','release_id':release['id'],'release_url':release['html_url'],'started_at':started,'completed_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'asset_count':len(rows),'total_bytes':sum(a['size'] for a in rows),'assets':rows}
    (ROOT/'receipt.json').write_text(json.dumps(receipt,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in receipt.items() if k!='assets'}),flush=True)

if __name__=='__main__': main()
