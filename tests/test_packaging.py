import hashlib
import json
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from scripts.package_project import PUBLIC_REPORTS, audit_payload, build_archive, export_public_reports, payload_files
from scripts.analyze_benchmark import analyze
from server.app import experiment_reports

class PackagingTests(unittest.TestCase):
    def fixture(self,root):
        for name in ('README.md','NOTICE.md','.gitignore','run.py'):
            (root/name).write_text('public content',encoding='utf-8')
        (root/'.env.example').write_text('LLM_API_KEY=\n',encoding='utf-8')
        (root/'agent').mkdir();(root/'agent'/'example.py').write_text('value = 1',encoding='utf-8')
        for name in PUBLIC_REPORTS:
            directory=root/'examples'/'experiments'/name;directory.mkdir(parents=True)
            for filename in ('results.json','analysis.json','analysis.html','results.csv'):
                (directory/filename).write_text('{}',encoding='utf-8')

    def test_white_list_archive_omits_local_files_and_manifest_matches(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)/'project';root.mkdir();self.fixture(root)
            secret='sk-'+'A'*40
            (root/'.env').write_text('LLM_API_KEY='+secret,encoding='utf-8')
            for folder,name in (('data','memory.sqlite3'),('.git','config'),('output','old.docx')):
                (root/folder).mkdir();(root/folder/name).write_text(secret,encoding='utf-8')
            archive=Path(directory)/'share.zip';manifest=build_archive(root,archive)
            with zipfile.ZipFile(archive) as z:
                files=z.namelist()
                self.assertFalse(any('/data/' in n or '/.git/' in n or n.endswith('/.env') or '/output/' in n for n in files))
                for name,expected in manifest['files'].items():
                    value=z.read('Warehouse_Agent_Sim/'+name)
                    self.assertEqual(hashlib.sha256(value).hexdigest(),expected['sha256'])
                    self.assertNotIn(secret.encode(),value)

    def test_known_secret_is_rejected_without_echoing_value(self):
        secret='private-value-'+'B'*32
        with self.assertRaises(ValueError) as error:
            audit_payload({'README.md':secret.encode()},[secret])
        self.assertNotIn(secret,str(error.exception))

    def test_template_key_and_personal_path_are_rejected(self):
        with self.assertRaises(ValueError):audit_payload({'.env.example':b'LLM_API_KEY=not-empty'})
        personal='C:'+chr(92)+'Users'+chr(92)+'example_user'+chr(92)+'config.json'
        with self.assertRaises(ValueError):audit_payload({'README.md':personal.encode()})

    def test_export_removes_private_metadata_and_request_traces(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            group={'case':'simple','variant':'rule','n':1,'full_success_rate':1,'delivery_ratio':1,
                   'sim_seconds':30,'wall_seconds':.1,'tokens':0,'estimate_mae_s':60}
            for name in PUBLIC_REPORTS:
                src=root/'data'/'experiments'/name;src.mkdir(parents=True)
                row={'seed':7,'case':'simple','variant':'rule','run_id':'private-run-id','requests':[{'private':'trace'}]}
                data={'metadata':{'complete':True,'protocol':'barrier','base':'private-endpoint','started_at':'private-time',
                                  'requested_model':'private-deployment'},'runs':[row],'aggregate':[group]}
                (src/'results.json').write_text(json.dumps(data),encoding='utf-8')
                (src/'analysis.json').write_text(json.dumps({'groups':[group],'memory_audit':{'history_references':0,'strategy_references':0,'violations':[]}}),encoding='utf-8')
            export_public_reports(root)
            for path in (root/'examples').rglob('*'):
                if path.is_file():
                    text=path.read_text(encoding='utf-8-sig')
                    for secret in ('private-run-id','private-endpoint','private-time','private-deployment','trace'):
                        self.assertNotIn(secret,text)
            shared=root/'shared'
            shutil.copytree(root/'examples',shared/'examples')
            with patch('server.app.ROOT',shared):
                found=experiment_reports()
                self.assertEqual(len(found),3)
                self.assertTrue(all(r['metadata']['public_summary'] for r in found))

    def test_analyzer_explains_summary_has_no_original_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);(root/'results.json').write_text(json.dumps({'metadata':{'public_summary':True}}),encoding='utf-8')
            with self.assertRaisesRegex(ValueError,'脱敏汇总'):analyze(root)

if __name__=='__main__':unittest.main()
