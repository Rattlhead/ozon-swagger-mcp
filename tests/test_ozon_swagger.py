import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from ozon_swagger import Swagger, bounded, pointer, call

SCRIPT = str(Path(__file__).resolve().parents[1] / 'ozon_swagger.py')

class Checks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/'source.json'
        self.doc = {'openapi':'3.0.0','paths':{'/a':{'post':{'operationId':'A','summary':'Отправления FBO','responses':{'200':{'$ref':'#/components/schemas/A'}}}}},'components':{'schemas':{'A':{'properties':{'next':{'$ref':'#/components/schemas/A'}}},'a/b':{'type':'string'}}}}
        self.path.write_text(json.dumps(self.doc))
        self.core = Swagger(str(self.path),str(Path(self.tmp.name)/'notes'))

    def test_refs_and_limits(self):
        self.assertEqual(pointer(self.doc,'#/components/schemas/a~1b')['type'],'string')
        result = self.core.show(operation_id='A',sections=['responses'],depth=3)
        self.assertIn('cycle',json.dumps(result))
        self.assertEqual(self.core.search('отправления FBO')['total'],1)
        text = bounded({'description':'"\\'*5000},500)
        self.assertLessEqual(len(text),500)
        self.assertTrue(json.loads(text)['truncated'])
        with self.assertRaises(ValueError):
            self.core.show(schema_ref='#/')
        with self.assertRaises(ValueError):
            self.core.search(limit=31)

    def test_feedback_concurrency_without_source(self):
        self.path.unlink()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            receipts = list(pool.map(lambda n:self.core.feedback('feature',str(n)),range(20)))
        self.assertEqual(len({n['receipt_id'] for n in receipts}),20)
        self.assertEqual(self.core.feedback_list(30)['total'],20)
        for path in Path(self.core.feedback_dir).glob('*.json'):
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
        with self.assertRaises(ValueError):
            self.core.feedback('feature','x'*201)

    def test_summary_ranking_preserves_exact_selectors(self):
        self.doc['paths']['/a']['post']['summary'] = 'Причины отмены отправлений FBO'
        self.doc['paths']['/a']['post']['description'] = 'список причин'
        self.doc['paths']['/z'] = {'post':{'operationId':'Z','summary':'Список отправлений','description':'FBO'}}
        self.path.write_text(json.dumps(self.doc))
        self.assertEqual(self.core.search('список отправлений FBO')['results'][0]['operation_id'],'Z')
        self.assertEqual(self.core.search('/a')['results'][0]['operation_id'],'A')
        self.assertEqual(self.core.search('A')['results'][0]['operation_id'],'A')

    def test_invalid_cap_does_not_write_feedback(self):
        with self.assertRaises(ValueError):
            call(self.core, 'swagger_feedback', {'category':'feature','summary':'test','max_chars':1})
        self.assertEqual(self.core.feedback_list()['total'],0)
        result = subprocess.run([sys.executable,SCRIPT,'--source',str(self.path),
            '--feedback-dir',self.core.feedback_dir,'feedback','--category','feature',
            '--summary','test','--max-chars','1'],capture_output=True,text=True)
        self.assertEqual(result.returncode,1)
        self.assertEqual(result.stdout,'')
        self.assertEqual(self.core.feedback_list()['total'],0)
        with self.assertRaises(ValueError):
            self.core.show(operation_id='A',method='POST',path='/a')
        with self.assertRaises(ValueError):
            self.core.show(operation_id='A',schema_ref='#/components/schemas/A')

    def test_running_stdio_atomic_replacement(self):
        proc = subprocess.Popen([sys.executable,SCRIPT,'--source',str(self.path),'serve'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        def request(value):
            proc.stdin.write(json.dumps(value)+'\n'); proc.stdin.flush()
            return json.loads(proc.stdout.readline())
        try:
            self.assertIn('result',request({'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-11-25'}}))
            tools=request({'jsonrpc':'2.0','id':2,'method':'tools/list'})['result']['tools']
            self.assertEqual(len(tools),4)
            self.assertFalse(tools[-1]['annotations']['readOnlyHint'])
            def search():
                return json.loads(request({'jsonrpc':'2.0','id':3,'method':'tools/call','params':{'name':'swagger_search','arguments':{'query':'FBO'}}})['result']['content'][0]['text'])
            self.assertEqual(search()['total'],1)
            self.doc['paths']['/a']['post']['summary']='FBS'
            replacement=self.path.with_suffix('.new')
            replacement.write_text(json.dumps(self.doc)); os.replace(replacement,self.path)
            self.assertEqual(search()['total'],0)
            self.assertIn('error',request({'jsonrpc':'2.0','id':4,'method':'nope'}))
            self.assertTrue(request({'jsonrpc':'2.0','id':5,'method':'tools/call','params':{'name':'swagger_show','arguments':{'operation_id':'missing'}}})['result']['isError'])
        finally:
            proc.stdin.close(); proc.wait(timeout=5)
            self.assertEqual(proc.stderr.read(),'')
            proc.stdout.close(); proc.stderr.close()

if __name__ == '__main__':
    unittest.main()
