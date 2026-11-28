import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch, MagicMock
import app as application
import storage
import monitor

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass
    def do_GET(self):
        if self.path=='/slow':
            time.sleep(5)
        if self.path=='/redirect':
            self.send_response(302); self.send_header('Location','/ok'); self.end_headers(); return
        self.send_response(503 if self.path=='/bad' else 200)
        self.send_header('Content-Type','text/html; charset=utf-8'); self.end_headers()
        try:
            self.wfile.write('服务正常 <title>Example</title>'.encode())
        except (ConnectionError,OSError):
            pass
    def do_POST(self):
        data=self.rfile.read(int(self.headers.get('Content-Length',0)))
        self.send_response(200); self.end_headers()
        self.wfile.write(data+b'|'+self.headers.get('X-Probe','').encode()+b'|'+self.headers.get('Cookie','').encode())

class Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        threading.Thread(target=cls.server.serve_forever,daemon=True).start()
        cls.url='http://127.0.0.1:'+str(cls.server.server_port)
    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown();cls.server.server_close()
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.old=storage.DATA
        storage.DATA=Path(self.temp.name)
        self.app=application.create_app()
        self.client=self.app.test_client()
        self.client.get('/',base_url='http://127.0.0.1:8866')
        with self.client.session_transaction(base_url='http://127.0.0.1:8866') as s:
            s['csrf']='test-token'
            s['logged_in']=True
            s['auth_version']=0
    def tearDown(self):
        storage.DATA=self.old
        self.temp.cleanup()
    def post(self,path,data):
        return self.client.post('/api/'+path,json=data,base_url='http://127.0.0.1:8866',headers={'X-CSRF-Token':'test-token'})
    def config(self,**values):
        return application.validate_site(dict(name='测试站点',url=self.url+'/ok',**values))
    def add(self,**values):
        data=dict(name='测试站点',url=self.url+'/ok',recipients='default@example.com',threshold=1)
        data.update(values)
        response=self.post('sites',data)
        self.assertEqual(response.status_code,200,response.json)
        return response.json['id']
    def stats(self,site_id,query='start=100&end=1000'):
        return self.client.get('/api/statistics/'+str(site_id)+'?'+query,base_url='http://127.0.0.1:8866')
    def test_statistics_outage_and_range(self):
        site_id=self.add(threshold=3)
        bad=dict(ok=False,status=503,elapsed=20,cert_days=None,reason='unavailable')
        good=dict(bad,ok=True,status=200)
        for timestamp,result in [(200,good),(300,bad),(400,bad),(500,good),(600,bad)]:
            with patch('app.bounded_probe',return_value=result),patch('app.time.time',return_value=timestamp):
                application.run_check(site_id)
        d=self.stats(site_id).json
        self.assertEqual(d['summary']['availability'],40)
        self.assertEqual(len(d['outages']),2)
        self.assertEqual(d['outages'][1]['started'],300)
        self.assertEqual(d['outages'][1]['ended'],500)
        self.assertEqual(d['outages'][1]['duration'],200)
        d=self.stats(site_id,'start=350&end=550&status=bad').json
        self.assertEqual(d['count'],1)
        self.assertEqual(d['summary']['availability'],50)
        self.assertEqual(d['outages'][0]['started'],300)
        self.assertEqual(self.stats(site_id,'start=nan&end=1000').status_code,400)
        self.assertEqual(self.stats(site_id,'start=1&end=3000000').status_code,400)
        other=self.add()
        self.assertIsNone(self.stats(other).json['summary']['availability'])
        self.assertEqual(self.stats(other).json['outages'],[])
    def test_statistics_pagination_and_backfill(self):
        site_id=self.add()
        with storage.connect() as db:
            for n in range(120):
                db.execute('INSERT INTO checks(site_id,time,result) VALUES(?,?,?)',(site_id,200+n,json.dumps(dict(ok=n>=80,elapsed=10,reason='bad'))))
            db.execute("DELETE FROM settings WHERE key='outages_migrated'")
        storage.init();storage.init()
        d=self.stats(site_id,'start=100&end=1000&page=2').json
        self.assertEqual(d['count'],120)
        self.assertEqual(len(d['rows']),50)
        self.assertEqual(len(d['outages']),1)
        self.assertEqual(d['outages'][0]['ended'],280)
    def test_site_probe_isolated_from_statistics(self):
        site_id=self.add()
        with patch('app.bounded_probe',return_value=dict(ok=False,reason='test')):
            r=self.post('sites/'+str(site_id)+'/test-probe',{})
        self.assertEqual(r.status_code,200)
        d=self.stats(site_id).json
        self.assertEqual(d['summary']['total'],0)
        self.assertEqual(d['outages'],[])
        with storage.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM mail').fetchone()[0],0)
    def test_site_notification_test_targets_and_version(self):
        storage.set_setting('smtp',dict(host='smtp.example.com'))
        storage.set_setting('sms',dict(api_key=storage.protect('fake'),signature='测试',alert_template='{name} {status}',recovery_template='{name} {status}'))
        site_id=self.add(channels=['email','sms'],recipients='only@example.com',mobiles='13800138000')
        self.assertEqual(self.post('sites/'+str(site_id)+'/test-notify',dict(version=999)).status_code,409)
        r=self.post('sites/'+str(site_id)+'/test-notify',dict(version=1,kind='恢复'))
        self.assertEqual(r.status_code,200,r.json)
        d=self.post('test-notification-status',r.json).json
        self.assertEqual(json.loads(d['mail'][0]['recipients']),['only@example.com'])
        self.assertEqual(d['sms'][0]['mobile'],'13800138000')
        self.assertIn('测试通知',d['sms'][0]['message'])
        self.assertIn('恢复',d['mail'][0]['subject'])
        self.assertEqual(self.stats(site_id).json['outages'],[])
    def test_draft_assertions_and_saved_probe(self):
        rules=[dict(type='status',op='eq',value='200'),dict(type='body',op='contains',value='Example'),dict(type='header',field='content-type',op='contains',value='text/html')]
        payload=dict(name='draft',url=self.url+'/ok',assertions=rules)
        response=self.post('probe-draft',payload)
        self.assertEqual(response.status_code,200,response.json)
        self.assertTrue(response.json['result']['ok'])
        self.assertEqual(len(response.json['result']['assertions']),3)
        with storage.connect() as db:
            for table in ['sites','checks','mail','sms','outages']:
                self.assertEqual(db.execute('SELECT count(*) FROM '+table).fetchone()[0],0)
        rules[1]['op']='not_contains'
        self.assertFalse(self.post('probe-draft',payload).json['result']['ok'])
        site_id=self.add(assertions=rules,interval=3600)
        application.run_check(site_id)
        with storage.connect() as db:
            self.assertFalse(json.loads(db.execute('SELECT last_result FROM sites WHERE id=?',(site_id,)).fetchone()[0])['ok'])
        for interval in [15,60,300,900,1800,3600]:
            self.assertEqual(application.validate_site(dict(payload,interval=interval))['interval'],interval)
    def test_http_content_success(self):
        self.assertTrue(monitor.bounded_probe(self.config(keywords='服务正常\n<title>Example</title>'))['ok'])
    def test_missing_content(self):
        r=monitor.probe(self.config(keywords='MISSING'))
        self.assertFalse(r['ok']);self.assertIn('MISSING',r['reason'])
    def test_bad_status(self):
        c=self.config();c['url']=self.url+'/bad'
        self.assertFalse(monitor.probe(c)['ok'])
    def test_redirect_switch(self):
        c=self.config();c['url']=self.url+'/redirect'
        self.assertTrue(monitor.probe(c)['ok'])
        c['follow_redirects']=False
        self.assertEqual(monitor.probe(c)['status'],302)
    def test_post_headers_cookie(self):
        c=self.config(method='POST',body='hello',headers='X-Probe: yes',cookie='a=b',keywords='hello|yes|a=b')
        self.assertTrue(monitor.probe(c)['ok'])
    def test_hard_timeout(self):
        c=self.config(timeout=1);c['url']=self.url+'/slow'
        t=time.monotonic();r=monitor.bounded_probe(c)
        self.assertFalse(r['ok']);self.assertLess(time.monotonic()-t,4.5)
    def test_cert_threshold_boundary(self):
        c=self.config(cert_days=None);c['url']='https://example.test';c['cert_days']=14
        response=MagicMock();response.status_code=200;response.is_redirect=False;response.headers={};response.encoding='utf-8';response.iter_content.return_value=[b'ok']
        response.__enter__.return_value=response
        client=MagicMock();client.__enter__.return_value=client;client.request.return_value=response
        with patch('monitor.requests.Session',return_value=client),patch('monitor.certificate_days',return_value=14):
            self.assertFalse(monitor.probe(c)['ok'])
        with patch('monitor.requests.Session',return_value=client),patch('monitor.certificate_days',return_value=14.01):
            self.assertTrue(monitor.probe(c)['ok'])
    def test_cert_validation_error(self):
        c=self.config();c['url']='https://example.test';c['cert_days']=10
        with patch('monitor.certificate_days',side_effect=__import__('ssl').SSLError()):
            self.assertFalse(monitor.probe(c)['ok'])
    def test_validation(self):
        for data in [dict(url='file:///etc/passwd'),dict(cert_days='10'),dict(status_min=500,status_max=200),dict(interval=1),dict(method='HEAD',keywords='x'),dict(headers='Host: evil'),dict(recipients='bad')]:
            payload=dict(name='x',url=self.url);payload.update(data)
            self.assertEqual(self.post('sites',payload).status_code,400,data)
    def test_loopback_host_csrf_and_auth(self):
        r=self.client.get('/api/sites',base_url='http://evil.test:8866')
        self.assertEqual(r.status_code,403)
        r=self.client.get('/',base_url='http://127.0.0.1:8866',environ_overrides={'REMOTE_ADDR':'192.168.1.2'})
        self.assertEqual(r.status_code,403)
        r=self.client.post('/api/sites',json={},base_url='http://127.0.0.1:8866')
        self.assertEqual(r.status_code,403)
        with self.client.session_transaction(base_url='http://127.0.0.1:8866') as s:s.pop('logged_in')
        self.assertEqual(self.client.get('/api/sites',base_url='http://127.0.0.1:8866').status_code,401)
    def test_setup_password_logout_login(self):
        self.assertEqual(self.post('setup',{'password':''}).status_code,400)
        self.assertEqual(self.post('setup',{'password':'1234'}).status_code,200)
        self.assertEqual(self.post('setup',{'password':'1234'}).status_code,409)
        self.assertEqual(self.post('login',{'password':'wrong'}).status_code,401)
        self.assertEqual(self.post('login',{'password':'1234'}).status_code,200)
    def test_crud_and_pause(self):
        site_id=self.add()
        self.assertEqual(self.post('sites/'+str(site_id)+'/toggle',{}).status_code,200)
        with storage.connect() as db:self.assertEqual(db.execute('SELECT enabled FROM sites').fetchone()[0],0)
        self.assertEqual(self.post('sites/'+str(site_id)+'/delete',{}).status_code,200)
        with storage.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM sites').fetchone()[0],0)
    def test_configurable_recheck_and_threshold_roundtrip(self):
        site_id=self.add(interval=900,retry_interval=120,threshold=2)
        response=self.client.get('/api/sites',base_url='http://127.0.0.1:8866')
        cfg=response.json['sites'][0]['config']
        self.assertEqual((cfg['retry_interval'],cfg['threshold']),(120,2))
        bad=dict(ok=False,status=503,elapsed=1,cert_days=None,reason='failure')
        for at,count in [(100000,0),(100120,1)]:
            with patch('app.time.time',return_value=at),patch('app.bounded_probe',return_value=bad):
                application.run_check(site_id)
            with storage.connect() as db:
                self.assertEqual(db.execute('SELECT next_run FROM sites').fetchone()[0],at+120)
                self.assertEqual(db.execute('SELECT count(*) FROM mail').fetchone()[0],count)
        for value in [0,21,'bad']:
            self.assertEqual(self.post('sites',dict(name='x',url=self.url,threshold=value)).status_code,400)

    def test_fast_failure_rechecks_and_transient_recovery(self):
        site_id=self.add(interval=900,retry_interval=60,threshold=3)
        bad=dict(ok=False,status=503,elapsed=20,cert_days=None,reason='failure')
        good=dict(bad,ok=True,status=200,reason='ok')
        def check(at,result,failures,next_run,mails):
            with patch('app.time.time',return_value=at),patch('app.bounded_probe',return_value=result):
                application.run_check(site_id)
            with storage.connect() as db:
                row=db.execute('SELECT * FROM sites WHERE id=?',(site_id,)).fetchone()
                self.assertEqual(row['failures'],failures)
                self.assertEqual(row['next_run'],next_run)
                self.assertEqual(db.execute('SELECT count(*) FROM mail').fetchone()[0],mails)
        check(100000,bad,1,100060,0)
        check(100060,good,0,100960,0)  # transient failure: no alert or recovery mail
        check(100960,bad,1,101020,0)
        check(101020,bad,2,101080,0)
        application.create_app()  # restart preserves consecutive failure count and due time
        check(101080,bad,3,101140,1)
        check(101140,bad,4,101200,1)  # fast checks do not bypass notification cooldown
        check(101200,good,0,102100,2)
        with storage.connect() as db:
            cfg=json.loads(db.execute('SELECT config FROM sites WHERE id=?',(site_id,)).fetchone()[0])
            cfg['interval']=15;cfg.pop('retry_interval')  # legacy and already fast tasks
            db.execute('UPDATE sites SET config=? WHERE id=?',(json.dumps(cfg),site_id))
        check(102100,bad,1,102115,2)
        for value in [0,14,901,'bad']:
            self.assertEqual(self.post('sites',dict(name='x',url=self.url,retry_interval=value)).status_code,400)

    def test_snapshot_truncation_and_persistence(self):
        config=self.config()
        response=MagicMock();response.__enter__.return_value=response
        response.status_code=503;response.is_redirect=False;response.encoding='utf-8'
        response.headers={'Content-Type':'text/html','Set-Cookie':'secret-cookie'}
        response.iter_content.return_value=[b'<script>alert(1)</script>'+b'x'*20000]
        session=MagicMock();session.__enter__.return_value=session;session.request.return_value=response
        with patch('monitor.requests.Session',return_value=session):result=monitor.probe(config)
        snapshot=result['snapshot']
        self.assertEqual(snapshot['body'],'<script>alert(1)</script>'+'x'*20000)
        self.assertFalse(snapshot['truncated'])
        self.assertNotIn('Set-Cookie',snapshot['headers'])
        site=self.add()
        with patch('app.bounded_probe',return_value=result):application.run_check(site)
        with storage.connect() as db:
            saved=json.loads(db.execute('SELECT result FROM checks WHERE site_id=?',(site,)).fetchone()[0])
            self.assertNotIn('snapshot',saved)
            self.assertTrue(saved['has_snapshot'])
        response=self.client.get('/api/statistics/'+str(site),base_url='http://127.0.0.1:8866')
        record=response.json['rows'][0]
        self.assertNotIn('snapshot',record['result'])
        response=self.client.get('/api/sites/'+str(site)+'/snapshots/'+str(record['id']),base_url='http://127.0.0.1:8866')
        self.assertEqual(response.json['snapshot'],snapshot)
        other=self.add()
        response=self.client.get('/api/sites/'+str(other)+'/snapshots/'+str(record['id']),base_url='http://127.0.0.1:8866')
        self.assertEqual(response.status_code,404)
        with storage.connect() as db:
            db.execute('DELETE FROM checks WHERE id=?',(record['id'],))
            self.assertEqual(db.execute('SELECT count(*) FROM failure_snapshots').fetchone()[0],0)

    def test_snapshot_over_capture_limit_is_explicit(self):
        response=MagicMock();response.__enter__.return_value=response
        response.status_code=200;response.is_redirect=False;response.encoding='utf-8'
        response.headers={'Content-Type':'text/plain'}
        response.iter_content.return_value=[b'x'*65536]*33
        session=MagicMock();session.__enter__.return_value=session;session.request.return_value=response
        with patch('monitor.requests.Session',return_value=session):result=monitor.probe(self.config())
        self.assertFalse(result['ok'])
        self.assertEqual(len(result['snapshot']['body']),2*1024*1024)
        self.assertTrue(result['snapshot']['truncated'])
        self.assertFalse(result['snapshot']['complete'])

    def test_failure_snapshot_only_on_failure(self):
        config=self.config()
        self.assertNotIn('snapshot',monitor.probe(config))
        config['url']=self.url+'/bad?secret=hidden'
        config['assertions']=[dict(type='status',op='eq',value='503')]
        result=monitor.probe(config)
        self.assertFalse(result['ok'])
        self.assertIn('Example',result['snapshot']['body'])
        self.assertNotIn('secret',result['snapshot']['url'])
        self.assertTrue(result['snapshot']['complete'])
        self.assertEqual(result['snapshot']['stage'],'断言校验')
        config['assertions']=[dict(type='body',op='contains',value='missing')]
        config['url']=self.url+'/ok'
        result=monitor.probe(config)
        self.assertEqual(result['status'],200)
        self.assertIn('snapshot',result)
        self.assertLessEqual(len(result['snapshot']['body'].encode()),monitor.SNAPSHOT_BYTES*3)

    def test_alert_threshold_repeat_recovery(self):
        site_id=self.add(threshold=2,repeat=86400,recipients='a@example.com')
        bad=dict(ok=False,status=503,elapsed=20,cert_days=None,reason='故障')
        good=dict(bad,ok=True,status=200,reason='恢复')
        with patch('app.bounded_probe',return_value=bad):
            application.run_check(site_id)
            with storage.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM mail').fetchone()[0],0)
            application.run_check(site_id);application.run_check(site_id)
            with storage.connect() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM mail').fetchone()[0],1)
                db.execute('UPDATE sites SET last_alert=0')
            application.run_check(site_id)
        with patch('app.bounded_probe',return_value=good):
            application.run_check(site_id);application.run_check(site_id)
        with storage.connect() as db:
            rows=db.execute('SELECT * FROM mail').fetchall()
            self.assertEqual(len(rows),3)
            self.assertIn('恢复通知',rows[-1]['subject'])
            self.assertEqual(db.execute('SELECT incident FROM sites').fetchone()[0],0)
    def test_minute_repeat_boundary_restart_and_recovery(self):
        site_id=self.add(repeat=60)
        bad=dict(ok=False,status=503,elapsed=1,cert_days=None,reason='bad')
        good=dict(bad,ok=True,status=200,reason='ok')
        def check(at,result):
            with patch('app.time.time',return_value=at),patch('app.bounded_probe',return_value=result):
                application.run_check(site_id)
        check(100000,bad)
        application.create_app()
        with storage.connect() as db:
            row=db.execute('SELECT * FROM sites WHERE id=?',(site_id,)).fetchone()
            self.assertEqual(json.loads(row['config'])['repeat'],60)
            self.assertEqual(row['last_alert'],100000)
        check(100059,bad)
        with storage.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM mail').fetchone()[0],1)
        check(100060,bad)
        check(100061,bad)
        with storage.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM mail').fetchone()[0],2)
        check(100062,good)
        check(100200,good)
        with storage.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM mail').fetchone()[0],3)
            self.assertEqual(db.execute('SELECT incident FROM sites').fetchone()[0],0)
        for seconds in [60,300,3600,86400,604800]:
            self.assertEqual(self.post('sites',dict(name='x',url=self.url,recipients='a@example.com',repeat=seconds)).status_code,200)
        for seconds in [0,59,604801]:
            self.assertEqual(self.post('sites',dict(name='x',url=self.url,recipients='a@example.com',repeat=seconds)).status_code,400)

    def test_paused_no_mail(self):
        site_id=self.add();self.post('sites/'+str(site_id)+'/toggle',{})
        with patch('app.bounded_probe',return_value=dict(ok=False,status=503,elapsed=1,cert_days=None,reason='bad')):
            application.run_check(site_id)
        with storage.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM mail').fetchone()[0],0)
    def test_stale_result_discarded(self):
        site_id=self.add()
        def change(config):
            with storage.connect() as db:db.execute('UPDATE sites SET version=version+1')
            return dict(ok=True)
        with patch('app.bounded_probe',side_effect=change):application.run_check(site_id)
        with storage.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM checks').fetchone()[0],0)
    def test_dpapi_and_smtp_secret_not_returned(self):
        secret='not-a-real-password'
        encrypted=storage.protect(secret)
        self.assertNotIn(secret,encrypted)
        self.assertEqual(storage.protect(encrypted,decrypt=True),secret)
        self.assertEqual(self.post('smtp',dict(host='smtp.example.com',port=465,security='ssl',sender='a@example.com',username='a@example.com',password=secret,recipients='b@example.com')).status_code,200)
        r=self.client.get('/api/smtp',base_url='http://127.0.0.1:8866')
        self.assertEqual(r.json['password'],'');self.assertTrue(r.json['has_password'])
        self.assertNotIn(secret,r.text)
    def test_mail_retry_persistence_and_partial_recipients(self):
        storage.set_setting('smtp',dict(host='smtp.example.com',recipients=['a@example.com','b@example.com']))
        with storage.connect() as db:application.queue_mail(db,None,'test','body',['a@example.com','b@example.com'])
        class Stop:
            done=False
            def is_set(self):return self.done
            def wait(self,n):self.done=True
        with patch('app.send_mail',return_value={'b@example.com':(550,b'refused')}):application.mail_loop(Stop())
        with storage.connect() as db:
            row=db.execute('SELECT * FROM mail').fetchone()
            self.assertEqual(row['state'],'pending');self.assertEqual(json.loads(row['recipients']),['b@example.com'])
            db.execute('UPDATE mail SET next_try=0')
        with patch('app.send_mail',return_value={}) as send:application.mail_loop(Stop())
        self.assertEqual(send.call_args.args[-1],['b@example.com'])
        with storage.connect() as db:self.assertEqual(db.execute('SELECT state FROM mail').fetchone()[0],'sent')
    def test_multiple_recipients_one_message_cc(self):
        client=MagicMock();client.__enter__.return_value=client;client.send_message.return_value={}
        settings=dict(host='smtp.example.com',port=465,security='ssl',sender='sender@example.com')
        addresses=application.recipients('a@example.com，b@example.com；c@example.com a@example.com')
        with patch('app.smtplib.SMTP_SSL',return_value=client):
            application.send_mail(settings,'test','body',addresses)
        client.send_message.assert_called_once()
        message=client.send_message.call_args.args[0]
        self.assertEqual(str(message['To']),'a@example.com')
        self.assertEqual(str(message['Cc']),'b@example.com, c@example.com')

    def test_two_sites_failure_counters_cooldown_and_history_isolated(self):
        a=self.add(name='A',threshold=2,interval=900,retry_interval=15,repeat=60,recipients='a@example.com,b@example.com')
        b=self.add(name='B',threshold=3,interval=3600,retry_interval=60,repeat=120,recipients='c@example.com')
        bad=dict(ok=False,status=503,elapsed=1,cert_days=None,reason='bad')
        good=dict(bad,ok=True,status=200,reason='ok')
        def check(site,at,result):
            with patch('app.time.time',return_value=at),patch('app.bounded_probe',return_value=result):application.run_check(site)
        check(a,100000,bad);check(b,100001,bad);check(a,100015,bad)
        check(b,100061,good);check(a,100074,bad);check(a,100075,bad)
        with storage.connect() as db:
            rows={r['id']:r for r in db.execute('SELECT * FROM sites')}
            self.assertEqual((rows[a]['failures'],rows[a]['incident'],rows[a]['next_run']),(4,1,100090))
            self.assertEqual((rows[b]['failures'],rows[b]['incident'],rows[b]['next_run']),(0,0,103661))
            mails=db.execute('SELECT * FROM mail').fetchall()
            self.assertEqual([r['site_id'] for r in mails],[a,a])
            self.assertTrue(all(json.loads(r['recipients'])==['a@example.com','b@example.com'] for r in mails))
            self.assertEqual(db.execute('SELECT count(*) FROM checks WHERE site_id=?',(b,)).fetchone()[0],2)
        check(a,100090,good)
        check(b,100100,bad);check(b,100160,bad);check(b,100220,bad)
        with storage.connect() as db:
            mails=db.execute('SELECT * FROM mail ORDER BY id').fetchall()
            self.assertEqual([r['site_id'] for r in mails],[a,a,a,b])
            self.assertEqual(json.loads(mails[-1]['recipients']),['c@example.com'])
            self.assertEqual(db.execute('SELECT incident FROM sites WHERE id=?',(a,)).fetchone()[0],0)
            self.assertEqual(db.execute('SELECT count(*) FROM outages WHERE site_id=?',(b,)).fetchone()[0],2)

    def test_starttls_auth_and_delivery(self):
        client=MagicMock();client.__enter__.return_value=client;client.send_message.return_value={}
        settings=dict(host='smtp.example.com',port=587,security='starttls',sender='a@example.com',username='a',password=storage.protect('secret'))
        with patch('app.smtplib.SMTP',return_value=client):
            self.assertEqual(application.send_mail(settings,'test','hello',['b@example.com']),{})
        client.starttls.assert_called_once();client.login.assert_called_once_with('a','secret');client.send_message.assert_called_once()

if __name__=='__main__':unittest.main()
