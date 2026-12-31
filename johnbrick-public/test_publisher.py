"""Offline publication checks. All release and file writes use in-memory fakes."""
import base64
from copy import deepcopy
from hashlib import sha256
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import publish as pub
import sync_source as src


REPO = "example/data"
PREFIX = f"https://github.com/{REPO}/releases/download/{pub.TAG}/"


def metadata(name):
    data = name.encode()
    return dict(name=name, size=len(data), digest="sha256:"+sha256(data).hexdigest(),
                state="uploaded", browser_download_url=src.ORIGIN+name)


def upstream():
    return dict(tag_name="data", draft=False, assets=[metadata(k) for k in sorted(src.REQUIRED)])


def artifact(name, data):
    return dict(name=name, size=len(data), digest="sha256:"+sha256(data).hexdigest(),
                state="uploaded", browser_download_url=PREFIX+name)


def snapshot():
    release = upstream()
    fp = pub.fingerprint(release)
    entries = []
    for a in release["assets"]:
        entries.append(dict(name=a["name"], size=a["size"], sha256=a["digest"][7:]))
    stats = dict(last_date="2020-10-12", duplicate_keys=0, null_keys=0, price_rows=25,
                 current_members=10, verification_summary="PASS 2 / FAIL 0 / UNVERIFIED 3")
    archive = artifact(f"supporting-{fp[:24]}.zip",b"abc")
    table = artifact(f"tables-{fp[:24]}.json.gz",b"xyz")
    def descriptor(a):
        return dict(sha256=a["digest"][7:], size=a["size"], download_url=a["browser_download_url"])
    manifest = dict(stats=stats, storage=[dict(name="supporting_data.zip",**descriptor(archive))],
                    tables=descriptor(table), source_receipt=dict(assets=entries),
                    fingerprint=fp, publisher_repository=REPO, schema_version=2, upstream_api=pub.UPSTREAM)
    data = json.dumps(manifest).encode()
    meta = artifact(f"manifest-{fp[:24]}.json",data)
    pointer = dict(manifest_url=meta["browser_download_url"], manifest_sha256=meta["digest"][7:],
                   manifest_size=meta["size"], price_rows=stats["price_rows"],
                   price_last_date=stats["last_date"], fingerprint=fp, schema_version=2)
    destination = dict(id=5,assets=[meta,archive,table],body=json.dumps(pointer))
    return release,destination,pointer,data


class Contract(unittest.TestCase):
    def setUp(self):
        self.release,self.remote,self.ptr,self.data = snapshot()
        self.files = []
        self.existing = deepcopy(self.ptr)
        self.head = '5'*40

    def test_source_required(self):
        src.validate_release(self.release)
        for asset in sorted(src.REQUIRED):
            with self.subTest(asset=asset):
                broken = deepcopy(self.release)
                broken['assets'] = [a for a in broken['assets'] if a['name']!=asset]
                with self.assertRaisesRegex(src.IncompleteRelease,asset):
                    src.validate_release(broken)

    def test_partial_no_io(self):
        self.release['assets'] = self.release['assets'][1:]
        with patch.object(pub,'api',return_value=self.release) as http, \
             patch.object(pub,'ensure_duckdb') as install, patch.object(src,'main') as download, \
             patch.object(sys,'argv',['publish.py']), self.assertRaises(src.IncompleteRelease):
            try:
                pub.main()
            finally:
                http.assert_called_once_with(pub.UPSTREAM)
                install.assert_not_called()
                download.assert_not_called()

    def test_duplicate(self):
        self.release['assets'].append(self.release['assets'][0])
        with self.assertRaisesRegex(ValueError,'duplicate'):
            src.validate_release(self.release)

    def test_incomplete(self):
        for key,bad in (('state','new'),('digest',''),('digest','0'*64),('digest','sha256:'+'z'*64),
                        ('size',0),('name','../data'),('browser_download_url','https://example.invalid/source')):
            with self.subTest(issue=key):
                broken = deepcopy(self.release)
                broken['assets'][0][key] = bad
                with self.assertRaises(ValueError):
                    src.validate_release(broken)

    def test_reordered(self):
        self.release['assets'].reverse()
        self.assertEqual(pub.fingerprint(self.release),self.ptr['fingerprint'])

    def test_date_regression(self):
        with self.assertRaisesRegex(ValueError,'backward'):
            pub.check_date("2020-10-11",self.ptr)
        pub.check_date(self.ptr['price_last_date'],self.ptr)

    def test_date_future(self):
        with self.assertRaisesRegex(ValueError,'future'):
            pub.check_date("9999-10-11",None)

    def test_failed_quality(self):
        for report in ['PASS 1 / FAIL 1 / UNVERIFIED 0','inconclusive','PASS 0 / FAIL 0 / UNVERIFIED 12']:
            with self.assertRaises(ValueError):
                pub.require_verified(dict(verification_summary=report))

    def test_digest_on_download(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(src,'ROOT',Path(folder)), \
             patch.object(src.urllib.request,'urlopen',side_effect=lambda *a,**k:io.BytesIO(b'fake')), \
             patch.object(src.time,'sleep'):
            name = 'real'
            dest = Path(folder)/'assets'
            dest.mkdir()
            with self.assertRaisesRegex(ValueError,'Digest mismatch'):
                src.download_asset(metadata(name))
            self.assertFalse((dest/name).exists())

    def api(self,path,method='GET',body=None):
        if path == pub.UPSTREAM:
            return self.release
        if path.endswith('/releases/tags/'+pub.TAG):
            return self.remote
        if method=='GET' and path.endswith('/latest.json?ref=main'):
            return dict(type='file',encoding='base64',sha=self.head,
                        content=base64.b64encode(json.dumps(self.existing).encode()).decode())
        if method=='PUT' and path.endswith('/latest.json'):
            self.assertEqual(body['sha'],self.head)
            self.assertEqual(body['branch'],'main')
            self.files.append(path)
            self.existing=json.loads(base64.b64decode(body['content']))
            return {}
        self.fail('Unexpected API call')

    def run_existing(self):
        with patch.object(pub,'api',side_effect=self.api), \
             patch.object(pub.urllib.request,'urlopen',side_effect=lambda *a,**k:io.BytesIO(self.data)), \
             patch.object(sys,'argv',['publish.py','--repo',REPO]), \
             patch.object(pub,'ensure_duckdb',side_effect=AssertionError('unexpected rebuild')):
            pub.main()

    def test_verified_noop(self):
        self.run_existing()
        self.assertEqual(self.files,[])

    def test_interrupted_commit_and_retry(self):
        self.existing['price_last_date']='2019-10-12'
        self.existing['fingerprint']='0'*64
        self.run_existing()
        self.assertEqual(self.existing,self.ptr)
        self.run_existing()
        self.assertEqual(len(self.files),1)

    def test_refuse_collision(self):
        self.existing['price_last_date']='2020-10-13'
        with self.assertRaisesRegex(ValueError,'backward'):
            self.run_existing()
        self.assertEqual(self.files,[])

    def test_no_repair_when_metadata_tampered(self):
        for idx in range(3):
            released=deepcopy(self.remote)
            released['assets'][idx]['digest']='sha256:'+'0'*64
            with patch.object(self,'remote',released), self.assertRaisesRegex(ValueError,'read-back'):
                self.run_existing()
        self.assertEqual(self.files,[])

    def test_no_repair_corrupt_body(self):
        self.existing['fingerprint']='0'*64
        self.data=b'x'+self.data[1:]
        with self.assertRaisesRegex(ValueError,'Manifest verification'):
            self.run_existing()
        self.assertEqual(self.files,[])

    def test_generation_race(self):
        fp=pub.fingerprint(self.release)
        self.release['assets'][0]['size']+=1
        with patch.object(pub,'api',side_effect=self.api),self.assertRaisesRegex(ValueError,'changed'):
            pub.verify_current(fp)

    def test_pointer_race(self):
        old=(dict(price_last_date="2020-10-11"),self.head)
        with patch.object(pub,'api',side_effect=self.api), self.assertRaisesRegex(ValueError,'Concurrent'):
            pub.commit_pointer(REPO,self.ptr,old)
        self.assertEqual(self.files,[])

    def test_pointer_write_readback(self):
        old=(dict(price_last_date="2020-10-11"),self.head)
        with patch.object(pub,'read_pointer',return_value=old),patch.object(pub,'api') as api, \
             self.assertRaisesRegex(ValueError,'read-back'):
            pub.commit_pointer(REPO,self.ptr,old)
        self.assertEqual(api.call_count,1)

if __name__ == "__main__":
    unittest.main()
