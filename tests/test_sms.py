import json
import unittest
from unittest.mock import MagicMock,patch
import requests
import sms
import app as application
import storage
from test_monitor import Tests as BaseTests

class SmsTests(BaseTests):
    # Reuse database / authenticated API fixtures without rerunning the HTTP suite.
    def sms_settings(self):
        return dict(api_key=storage.protect('key-test-only'),signature='测试公司',
                    alert_template=sms.DEFAULT_ALERT,recovery_template=sms.DEFAULT_RECOVERY,mobiles=['13800138000'])
    def payload(self):
        return dict(name='测试站点',status='故障',reason='内容不匹配',time='2026-11-26 18:00',http_status=200,cert_days=10)
    def test_template_validation_and_render(self):
        for template in ('{unknown}','{name.__class__}','{name!r}','{name:>10000}','{name'):
            with self.assertRaises(ValueError):sms.validate_template(template)
        content=sms.render(self.sms_settings(),self.payload())
        self.assertTrue(content.endswith('〖测试公司〗'))
        self.assertIn('内容不匹配',content)
        self.assertIn('已恢复',sms.render(self.sms_settings(),{**self.payload(),'status':'恢复'}))
    def test_phone_validation(self):
        self.assertEqual(sms.phones('13800138000,13800138000;13900139000'),['13800138000','13900139000'])
        with self.assertRaises(ValueError):sms.phones('123')
    def test_provider_contract_and_success(self):
        client=MagicMock();client.__enter__.return_value=client
        response=client.post.return_value;response.status_code=200;response.json.return_value=dict(error=0,batch_id='batch-1')
        with patch('sms.requests.Session',return_value=client):
            result=sms.send(self.sms_settings(),'13800138000','测试〖签名〗')
        self.assertEqual(result['state'],'sent');self.assertEqual(result['batch_id'],'batch-1')
        args=client.post.call_args
        self.assertEqual(args.args[0],'https://sms-api.luosimao.com/v1/send.json')
        self.assertEqual(args.kwargs['auth'],('api','key-test-only'))
        self.assertEqual(args.kwargs['data'],dict(mobile='13800138000',message='测试〖签名〗'))
        self.assertFalse(args.kwargs['allow_redirects'])
    def test_provider_errors_and_ambiguous_timeout(self):
        client=MagicMock();client.__enter__.return_value=client
        response=client.post.return_value;response.status_code=200
        with patch('sms.requests.Session',return_value=client):
            for code,state in [(-10,'failed'),(-20,'failed'),(-34,'failed'),(-42,'pending'),(-99,'pending')]:
                response.json.return_value=dict(error=code,msg='untrusted provider detail')
                self.assertEqual(sms.send(self.sms_settings(),'13800138000','x')['state'],state)
            client.post.side_effect=requests.Timeout('should not leak credentials')
            result=sms.send(self.sms_settings(),'13800138000','x')
            self.assertEqual(result['state'],'unknown');self.assertNotIn('credentials',result['error'])
    def test_sms_config_masks_key_and_preserves_blank(self):
        data=dict(api_key='key-test-only',signature='测试公司',mobiles='13800138000',alert_template=sms.DEFAULT_ALERT,recovery_template=sms.DEFAULT_RECOVERY)
        self.assertEqual(self.post('sms',data).status_code,200)
        old=storage.get_setting('sms')['api_key']
        data['api_key']=''
        self.assertEqual(self.post('sms',data).status_code,200)
        self.assertEqual(storage.get_setting('sms')['api_key'],old)
        r=self.client.get('/api/sms',base_url='http://127.0.0.1:8866')
        self.assertEqual(r.json['api_key'],'');self.assertTrue(r.json['has_api_key'])
        self.assertNotIn('key-test-only',r.text)
    def test_independent_site_channels_and_recipients(self):
        storage.set_setting('sms',self.sms_settings())
        storage.set_setting('smtp',{'recipients':['global@example.com']})
        ids=[self.add(channels=['email'],recipients='site-a@example.com'),
             self.add(channels=['sms'],mobiles='13900139000'),
             self.add(channels=['email','sms'],recipients='site-c@example.com',mobiles='13700137000，13600136000；13700137000')]
        storage.set_setting('channels',['sms'])
        bad=dict(ok=False,status=503,elapsed=10,cert_days=None,reason='bad')
        with patch('app.bounded_probe',return_value=bad):
            for site_id in ids:application.run_check(site_id)
        with storage.connect() as db:
            mail=db.execute('SELECT * FROM mail ORDER BY id').fetchall()
            messages=db.execute('SELECT * FROM sms ORDER BY id').fetchall()
            self.assertEqual([json.loads(r['recipients']) for r in mail],[['site-a@example.com'],['site-c@example.com']])
            self.assertEqual([r['mobile'] for r in messages],['13900139000','13700137000','13600136000'])
        good=dict(bad,ok=True,status=200,reason='ok')
        with patch('app.bounded_probe',return_value=good):
            for site_id in ids:application.run_check(site_id)
        with storage.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM mail').fetchone()[0],4)
            self.assertEqual(db.execute('SELECT count(*) FROM sms').fetchone()[0],6)
        response=self.client.get('/api/sites',base_url='http://127.0.0.1:8866')
        self.assertEqual(response.json['sites'][-1]['notifications']['recipients'],['site-a@example.com'])
    def test_site_requires_selected_recipients(self):
        storage.set_setting('sms',self.sms_settings())
        for options in [dict(channels=['email'],recipients=''),dict(channels=['sms'],mobiles=''),dict(channels=[])]:
            response=self.post('sites',dict(name='x',url=self.url,**options))
            self.assertEqual(response.status_code,400,response.json)
        self.assertEqual(self.client.get('/api/channels',base_url='http://127.0.0.1:8866').status_code,404)
    def test_legacy_notification_migration(self):
        storage.set_setting('channels',['email','sms'])
        storage.set_setting('smtp',{'recipients':['old@example.com']})
        storage.set_setting('sms',self.sms_settings())
        config=self.config()
        with storage.connect() as db:db.execute('INSERT INTO sites(config) VALUES(?)',(json.dumps(config),))
        application.create_app()
        storage.set_setting('channels',['sms'])
        storage.set_setting('smtp',{'recipients':['changed@example.com']})
        with storage.connect() as db:config=json.loads(db.execute('SELECT config FROM sites').fetchone()[0])
        self.assertEqual(application.notification_targets(config),dict(channels=['email','sms'],recipients=['old@example.com'],mobiles=['13800138000']))
    def test_sms_worker_limits_and_restart_ambiguity(self):
        storage.set_setting('sms',self.sms_settings())
        with storage.connect() as db:
            application.queue_sms(db,None,'13800138000',self.payload())
            db.execute('UPDATE sms SET attempts=2')
        class Stop:
            done=False
            def is_set(self):return self.done
            def wait(self,n):self.done=True
        with patch('sms.send',return_value=dict(state='pending',error='频率限制',batch_id='')):
            application.sms_loop(Stop())
        with storage.connect() as db:
            self.assertEqual(db.execute('SELECT state FROM sms').fetchone()[0],'failed')
            db.execute("UPDATE sms SET state='sending'")
        with patch('sms.send') as sender:
            application.sms_loop(Stop())
        sender.assert_not_called()
        with storage.connect() as db:self.assertEqual(db.execute('SELECT state FROM sms').fetchone()[0],'unknown')
    def test_sms_test_queues_one_and_preview_does_not_send(self):
        settings=self.sms_settings();settings['mobiles'].append('13900139000');storage.set_setting('sms',settings)
        self.assertEqual(self.post('sms/preview',settings).status_code,200)
        with storage.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM sms').fetchone()[0],0)
        self.assertEqual(self.post('sms/test',{}).status_code,200)
        with storage.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM sms').fetchone()[0],1)

# Only inherited fixtures, not inherited test methods, are used by this suite.
for name in list(BaseTests.__dict__):
    if name.startswith('test_') and name not in SmsTests.__dict__:
        setattr(SmsTests,name,None)
del BaseTests
