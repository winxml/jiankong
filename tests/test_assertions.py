import hashlib
import unittest
import assertions as a

class AssertionTests(unittest.TestCase):
    def evaluate(self,rules,text='hello',**kw):
        args=dict(status=200,headers={'Content-Type':'text/html'},content=text.encode(),text=text,elapsed=100,dns_ms=20,cert_days=10.1)
        args.update(kw)
        rules=a.validate(rules,'https://example.test','GET')
        return a.evaluate(rules,**args)
    def rule(self,kind,op,value,**extra):return dict(type=kind,op=op,value=value,**extra)
    def test_numeric_boundaries(self):
        for op,value,passed in [('eq','200',True),('lt','200',False),('lt','201',True),('gt','200',False),('gt','199',True)]:
            self.assertEqual(self.evaluate([self.rule('status',op,value)])[0]['ok'],passed)
        self.assertFalse(self.evaluate([self.rule('cert_days','gt','10.1')])[0]['ok'])
        self.assertTrue(self.evaluate([self.rule('cert_days','gt','10')])[0]['ok'])
        self.assertFalse(self.evaluate([self.rule('elapsed','lt','90',include_dns=True)])[0]['ok'])
        self.assertTrue(self.evaluate([self.rule('elapsed','lt','90',include_dns=False)])[0]['ok'])
    def test_text_options(self):
        for op,value in [('eq','hello'),('ne','bye'),('contains','ell'),('not_contains','bye'),('regex','^h.*o$'),('not_regex','^bye$')]:
            self.assertTrue(self.evaluate([self.rule('body',op,value)])[0]['ok'])
        self.assertTrue(self.evaluate([self.rule('header','contains','html',field='content-type')])[0]['ok'])
        self.assertFalse(self.evaluate([self.rule('header','ne','x',field='missing')])[0]['ok'])
    def test_json_xml_paths_and_numbers(self):
        rules=[self.rule('json','eq','true',field='$.ready'),self.rule('json','lt','5',field='$.items[*].n')]
        self.assertTrue(all(r['ok'] for r in self.evaluate(rules,'{"ready":true,"items":[{"n":2},{"n":4}]}')))
        self.assertFalse(self.evaluate(rules,'{"ready":true,"items":[{"n":2},{"n":6}]}')[1]['ok'])
        self.assertFalse(self.evaluate([self.rule('json','ne','x',field='$.absent')],'{}')[0]['ok'])
        self.assertFalse(self.evaluate(rules,'not json')[0]['ok'])
        xml='<root><item code="ok">2</item></root>'
        self.assertTrue(self.evaluate([self.rule('xml','eq','ok',field='/root/item/@code')],xml)[0]['ok'])
        self.assertTrue(self.evaluate([self.rule('xml','lt','3',field='.//item')],xml)[0]['ok'])
        self.assertFalse(self.evaluate([self.rule('xml','ne','x',field='/wrong/item')],xml)[0]['ok'])
        self.assertFalse(self.evaluate([self.rule('xml','eq','x',field='.')],'<!DOCTYPE root><root>x</root>')[0]['ok'])
    def test_hash_and_validation(self):
        for algorithm in ['md5','sha1','sha256']:
            digest=hashlib.new(algorithm,b'hello').hexdigest()
            self.assertTrue(self.evaluate([self.rule('hash',algorithm,digest.upper())])[0]['ok'])
            self.assertFalse(self.evaluate([self.rule('hash',algorithm,'0'*len(digest))])[0]['ok'])
        for rules in [[],[self.rule('status','contains','200')],[self.rule('body','regex','[')],
                      [self.rule('elapsed','gt','nan')],[self.rule('hash','md5','x')],
                      [self.rule('json','eq','x',field='$.items[?(@.x)]')]]:
            with self.assertRaises(ValueError):a.validate(rules,'https://example.test','GET')
        with self.assertRaises(ValueError):a.validate([self.rule('body','eq','x')],'https://example.test','HEAD')
        with self.assertRaises(ValueError):a.validate([self.rule('cert_days','gt','10')],'http://example.test','GET')
    def test_legacy_exact_conversion(self):
        rules=a.legacy(dict(status_min=100,status_max=200,keywords=['<title>Lenovo Capital</title>'],cert_days=10))
        self.assertEqual([(r['type'],r['op'],r['value']) for r in rules],[('status','lt','201'),('body','contains','<title>Lenovo Capital</title>'),('cert_days','gt','10')])
