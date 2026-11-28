import concurrent.futures
import json
import logging
import math
import zlib
from logging.handlers import RotatingFileHandler
import os
import re
import secrets
import smtplib
import ssl
import threading
import time
from datetime import timedelta
from email.message import EmailMessage
from urllib.parse import urlsplit

from flask import Flask, jsonify, render_template, request, session
from werkzeug.security import generate_password_hash, check_password_hash
from waitress import serve
import storage as store
from monitor import bounded_probe
import sms
import assertions

PORT = 8866
work_lock = threading.Lock()
active = set()
log = logging.getLogger('monitor')

def recipients(value):
    values = list(dict.fromkeys(x.strip() for x in re.split(r'[,;，；\s]+',value) if x.strip()))
    if len(values)>30 or any(not re.fullmatch(r'[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+',x) for x in values):
        raise ValueError('请填写有效邮箱，多个地址用逗号分隔（最多 30 个）')
    return values

def number(data,key,default,minimum,maximum):
    try:
        value = int(data.get(key,default))
    except (ValueError,TypeError):
        raise ValueError(key+' 必须为整数')
    if not minimum <= value <= maximum:
        raise ValueError('%s 应为 %s–%s' % (key,minimum,maximum))
    return value

def validate_site(data):
    name = str(data.get('name','')).strip()
    url = str(data.get('url','')).strip()
    u = urlsplit(url)
    if not name or len(name)>100 or '\r' in name or '\n' in name:
        raise ValueError('任务名称不能为空，最多 100 字')
    if u.scheme not in ('http','https') or not u.hostname or u.username or u.password or len(url)>4096:
        raise ValueError('请输入有效 HTTP(S) 地址；认证信息请使用请求头')
    try:
        u.port
    except ValueError:
        raise ValueError('URL 端口无效')
    method = data.get('method','GET')
    if method not in ('GET','POST','HEAD','PUT','PATCH','DELETE','OPTIONS'):
        raise ValueError('请求方法无效')
    headers = {}
    for line in str(data.get('headers','')).splitlines():
        if not line.strip():
            continue
        key, sep, value = line.partition(':')
        if not sep or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9a-zA-Z-]+",key.strip()):
            raise ValueError('请求头格式为 名称: 值，每行一个')
        if key.lower().strip() in ('content-length','transfer-encoding','connection','host'):
            raise ValueError('不能手动设置 Host、Content-Length、Transfer-Encoding 或 Connection')
        try:
            value.strip().encode('latin-1')
        except UnicodeEncodeError:
            raise ValueError('请求头值应使用 HTTP 支持的 Latin-1 字符，中文请先编码')
        headers[key.strip()] = value.strip()
    cookie = str(data.get('cookie',''))
    if '\r' in cookie or '\n' in cookie:
        raise ValueError('Cookie 不能换行')
    keywords = [x.strip() for x in str(data.get('keywords','')).splitlines() if x.strip()]
    if method == 'HEAD' and keywords:
        raise ValueError('HEAD 没有正文，请使用 GET 检查正文')
    days = None if data.get('cert_days') in ('',None) else number(data,'cert_days',14,0,3650)
    if days is not None and u.scheme!='https':
        raise ValueError('检查证书剩余天数需要 HTTPS 地址')
    low, high = number(data,'status_min',200,100,599),number(data,'status_max',299,100,599)
    if low>high:
        raise ValueError('状态码下限不能大于上限')
    encoding = data.get('encoding','')
    if encoding not in ('','utf-8','gb18030','big5','iso-8859-1'):
        raise ValueError('字符编码无效')
    channels=data.get('channels')
    site_notifications=data.get('notification_mode')=='site'
    site_emails=recipients(str(data.get('recipients','')))
    site_phones=sms.phones(data.get('mobiles',''))
    if site_notifications:
        channels=validate_channels(channels)
        if 'email' in channels and not site_emails:
            raise ValueError('已选择邮件通知，请填写该站点的收件邮箱')
        if 'sms' in channels and not site_phones:
            raise ValueError('已选择短信通知，请填写该站点的接收手机号')
    if channels is not None:
        channels=validate_channels(channels)
        if 'sms' in channels and not store.get_setting('sms',{}).get('api_key'):
            raise ValueError('请先配置短信 API 密钥、签名和模板')
    rules=assertions.validate(data['assertions'],url,method) if 'assertions' in data else None
    result=dict(name=name,url=url,method=method,headers=headers,cookie=cookie,
                body=str(data.get('body','')),keywords=keywords,cert_days=days,
                status_min=low,status_max=high,encoding=encoding,
                follow_redirects=bool(data.get('follow_redirects',True)),
                interval=number(data,'interval',900,15,86400),timeout=number(data,'timeout',30,1,120),
                retry_interval=number(data,'retry_interval',60,15,900),
                threshold=number(data,'threshold',3,1,20),repeat=number(data,'repeat',86400,60,604800),
                recovery=bool(data.get('recovery',True)),recipients=site_emails,
                channels=channels,mobiles=site_phones,notification_mode='site' if site_notifications else 'legacy')
    if rules is not None:result['assertions']=rules
    return result

def validate_channels(channels):
    if not isinstance(channels,list) or not channels or any(x not in ('email','sms') for x in channels):
        raise ValueError('请至少选择 SMTP 邮件或短信其中一种通知渠道')
    return list(dict.fromkeys(channels))

def effective_channels(config):
    return config.get('channels') or store.get_setting('channels',['email'])

def notification_targets(config):
    if config.get('notification_mode')=='site':
        return dict(channels=config['channels'],recipients=config['recipients'],mobiles=config['mobiles'])
    return dict(channels=effective_channels(config),
                recipients=config.get('recipients') or store.get_setting('smtp',{}).get('recipients',[]),
                mobiles=config.get('mobiles') or store.get_setting('sms',{}).get('mobiles',[]))

def public_site(row):
    item = dict(row)
    item['config'] = json.loads(item['config'])
    item['config']['assertions']=assertions.legacy(item['config'])
    item['config'].setdefault('retry_interval',60)
    item['notifications'] = notification_targets(item['config'])
    item['last_result'] = json.loads(item['last_result']) if item['last_result'] else None
    with work_lock:
        item['running'] = row['id'] in active
    return item

def queue_mail(db,site_id,subject,body,to):
    return db.execute('INSERT INTO mail(site_id,created,subject,body,recipients) VALUES(?,?,?,?,?)',
               (site_id,time.time(),subject,body,json.dumps(to))).lastrowid

def run_check(site_id):
    try:
        with store.connect() as db:
            row = db.execute('SELECT * FROM sites WHERE id=?',(site_id,)).fetchone()
        if not row:
            return
        config = json.loads(row['config'])
        result = bounded_probe(config)
        now = time.time()
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT * FROM sites WHERE id=?',(site_id,)).fetchone()
            if not current or current['version']!=row['version']:
                return
            failures = 0 if result['ok'] else current['failures']+1
            incident, last_alert = current['incident'],current['last_alert']
            targets = notification_targets(config)
            to = targets['recipients']
            # Paused tasks may be tested manually but never create notifications.
            if current['enabled']:
                kind = None
                if not result['ok'] and failures>=config['threshold']:
                    if not incident or now-last_alert>=max(60,config.get('repeat',86400)):
                        kind = '故障告警'
                        incident, last_alert = 1,now
                elif result['ok'] and incident:
                    if config['recovery']:
                        kind = '恢复通知'
                    incident, last_alert = 0,0
                if kind:
                    body = '站点：%s\n时间：%s\n结果：%s\nHTTP 状态：%s\n耗时：%s ms\n证书剩余：%s 天\n连续失败：%s 次' % (
                        config['name'],time.strftime('%Y-%m-%d %H:%M:%S'),result['reason'],result['status'],result['elapsed'],math.floor(result['cert_days']) if result['cert_days'] is not None else '未知',failures)
                    channels=targets['channels']
                    if 'email' in channels:
                        queue_mail(db,site_id,'[站点监控] '+kind+' - '+config['name'],body,to)
                    if 'sms' in channels:
                        payload=dict(name=config['name'],status='恢复' if result['ok'] else '故障',reason=result['reason'],
                                     time=time.strftime('%Y-%m-%d %H:%M:%S'),http_status=result['status'],
                                     cert_days=round(result['cert_days'],1) if result['cert_days'] is not None else '未知')
                        for mobile in targets['mobiles']:
                            queue_sms(db,site_id,mobile,payload)
            snapshot=result.pop('snapshot',None)
            if snapshot is not None and not result['ok']:result['has_snapshot']=True
            db.execute('UPDATE sites SET failures=?,incident=?,last_alert=?,last_result=?,checked=?,next_run=? WHERE id=?',
                       (failures,incident,last_alert,json.dumps(result),now,now+(config['interval'] if result['ok'] else min(config['interval'],config.get('retry_interval',60))),site_id))
            check_id=db.execute('INSERT INTO checks(site_id,time,result) VALUES(?,?,?)',(site_id,now,json.dumps(result))).lastrowid
            if result.get('has_snapshot'):
                db.execute('INSERT INTO failure_snapshots(check_id,payload) VALUES(?,?)',(check_id,zlib.compress(json.dumps(snapshot,ensure_ascii=False).encode('utf-8'))))
            store.record_outage(db,site_id,now,result)
    except Exception:
        log.exception('Probe worker failed for site %s',site_id)
    finally:
        with work_lock:
            active.discard(site_id)

def send_mail(settings, subject, body, to):
    if not settings.get('host') or not to:
        raise ValueError('请配置 SMTP 和收件邮箱')
    message = EmailMessage()
    to=list(dict.fromkeys(to))
    message['Subject'],message['From'],message['To'] = subject,settings['sender'],to[0]
    if len(to)>1:
        message['Cc']=', '.join(to[1:])
    message.set_content(body)
    context = ssl.create_default_context()
    cls = smtplib.SMTP_SSL if settings['security']=='ssl' else smtplib.SMTP
    args = dict(host=settings['host'],port=settings['port'],timeout=20)
    if cls is smtplib.SMTP_SSL:
        args['context'] = context
    with cls(**args) as client:
        if settings['security']=='starttls':
            client.starttls(context=context)
        if settings.get('username'):
            client.login(settings['username'],store.protect(settings.get('password',''),decrypt=True))
        return client.send_message(message)

def mail_loop(stop):
    while not stop.is_set():
        try:
            with store.connect() as db:
                row = db.execute("SELECT * FROM mail WHERE state='pending' AND next_try<=? ORDER BY id LIMIT 1",(time.time(),)).fetchone()
            if row:
                settings = store.get_setting('smtp',{})
                pending = json.loads(row['recipients']) or settings.get('recipients',[])
                error = ''
                try:
                    refused = send_mail(settings,row['subject'],row['body'],pending)
                    pending = list(refused)
                    if pending:
                        error = '部分邮箱被 SMTP 拒收'
                except Exception as exc:
                    error = str(exc) if isinstance(exc,ValueError) else 'SMTP 发送失败：'+type(exc).__name__
                attempts = row['attempts']+1
                with store.connect() as db:
                    db.execute('UPDATE mail SET state=?, attempts=?,next_try=?,error=?,recipients=? WHERE id=?',
                               ('pending' if error else 'sent',attempts,time.time()+min(3600,60*2**min(attempts,6)),error,json.dumps(pending),row['id']))
        except Exception:
            log.exception('Mail queue failed')
        stop.wait(2)

def queue_sms(db,site_id,mobile,payload):
    return db.execute('INSERT INTO sms(site_id,created,mobile,payload) VALUES(?,?,?,?)',
               (site_id,time.time(),mobile,json.dumps(payload))).lastrowid

def sms_loop(stop):
    # A crash during an API call has ambiguous outcome. Never silently send it again.
    with store.connect() as db:
        db.execute("UPDATE sms SET state='unknown',error='发送时进程中断，请在服务商后台核实后重试' WHERE state='sending'")
    while not stop.is_set():
        try:
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                row=db.execute("SELECT * FROM sms WHERE state='pending' AND next_try<=? ORDER BY id LIMIT 1",(time.time(),)).fetchone()
                if row:
                    db.execute("UPDATE sms SET state='sending',attempts=attempts+1 WHERE id=?",(row['id'],))
            if row:
                settings=store.get_setting('sms',{})
                content=row['message']
                try:
                    content=content or sms.render(settings,json.loads(row['payload']))
                    result=sms.send(settings,row['mobile'],content)
                except ValueError as exc:
                    result=dict(state='failed',error=str(exc),batch_id='')
                if result['state']=='pending' and row['attempts']>=2:
                    result.update(state='failed',error=result['error']+'（已达 3 次尝试）')
                with store.connect() as db:
                    db.execute('UPDATE sms SET message=?,state=?,error=?,batch_id=?,next_try=? WHERE id=?',
                               (content,result['state'],result['error'],result['batch_id'],time.time()+120,row['id']))
        except Exception:
            log.exception('SMS queue failed')
        stop.wait(2)

def create_app():
    store.init()
    # Freeze old inherited settings into each site once, before removing the global UI.
    with store.connect() as db:
        rows=db.execute('SELECT id,config FROM sites').fetchall()
        for row in rows:
            config=json.loads(row['config'])
            if config.get('repeat',0)<60:
                config['repeat']=60
                db.execute('UPDATE sites SET config=?,version=version+1 WHERE id=?',(json.dumps(config),row['id']))
            if config.get('notification_mode')!='site':
                config.update(notification_targets(config))
                config['notification_mode']='site'
                db.execute('UPDATE sites SET config=?,version=version+1 WHERE id=?',(json.dumps(config),row['id']))
    app = Flask(__name__)
    secret = store.get_setting('session_secret')
    if not secret:
        secret = secrets.token_hex(32)
        store.set_setting('session_secret',secret)
    app.secret_key = secret
    app.config.update(MAX_CONTENT_LENGTH=128*1024,SESSION_COOKIE_HTTPONLY=True,SESSION_COOKIE_SAMESITE='Strict',PERMANENT_SESSION_LIFETIME=timedelta(hours=8))
    attempts = []

    @app.before_request
    def guard():
        if request.remote_addr not in ('127.0.0.1','::1') or request.host not in ('127.0.0.1:8866','localhost:8866'):
            return jsonify(error='仅允许服务器本机访问'),403
        if request.method not in ('GET','HEAD','OPTIONS'):
            if not secrets.compare_digest(request.headers.get('X-CSRF-Token',''),session.get('csrf','invalid')):
                return jsonify(error='页面已过期，请刷新后重试'),403
            if request.headers.get('Origin') and request.headers['Origin'] != request.host_url.rstrip('/'):
                return jsonify(error='不允许跨站请求'),403
        if request.path.startswith('/api/') and request.path not in ('/api/auth','/api/login','/api/setup'):
            if not session.get('logged_in') or session.get('auth_version')!=store.get_setting('auth_version',0):
                return jsonify(error='请先登录'),401

    @app.after_request
    def security(response):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Content-Security-Policy'] = "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        return response

    @app.errorhandler(ValueError)
    def validation(exc):
        return jsonify(error=str(exc)),400

    @app.get('/')
    def index():
        session.setdefault('csrf',secrets.token_hex(32))
        return render_template('index.html',csrf=session['csrf'])

    @app.get('/api/auth')
    def auth():
        return jsonify(setup=not bool(store.get_setting('password')),logged_in=bool(session.get('logged_in')) and session.get('auth_version')==store.get_setting('auth_version',0))

    @app.post('/api/setup')
    def setup():
        password = str(request.json.get('password',''))
        if len(password)<1 or len(password)>200:
            raise ValueError('管理密码不能为空，最多 200 个字符')
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM settings WHERE key='password'").fetchone():
                return jsonify(error='管理员已设置'),409
            db.execute('INSERT INTO settings VALUES(?,?)',('password',json.dumps(generate_password_hash(password))))
        session.update(logged_in=True,auth_version=store.get_setting('auth_version',0))
        session.permanent = True
        return jsonify(ok=True)

    @app.post('/api/login')
    def login():
        now = time.time()
        attempts[:] = [x for x in attempts if x>now-300]
        if len(attempts)>=10:
            return jsonify(error='尝试过多，请 5 分钟后重试'),429
        attempts.append(now)
        password = store.get_setting('password','')
        if not password or not check_password_hash(password,str(request.json.get('password',''))):
            return jsonify(error='密码不正确'),401
        attempts.clear()
        session.update(logged_in=True,auth_version=store.get_setting('auth_version',0))
        session.permanent=True
        return jsonify(ok=True)

    @app.post('/api/logout')
    def logout():
        session.clear()
        return jsonify(ok=True)

    @app.post('/api/password')
    def password_change():
        data=request.json
        if not check_password_hash(store.get_setting('password',''),str(data.get('old',''))):
            raise ValueError('原密码不正确')
        new=str(data.get('new',''))
        if not 1<=len(new)<=200:
            raise ValueError('新密码不能为空，最多 200 个字符')
        store.set_setting('password',generate_password_hash(new))
        store.set_setting('auth_version',store.get_setting('auth_version',0)+1)
        session.clear()
        return jsonify(ok=True)

    @app.get('/api/sites')
    def sites():
        with store.connect() as db:
            rows=db.execute('SELECT * FROM sites ORDER BY id DESC').fetchall()
            count=db.execute('SELECT count(*) FROM checks WHERE time>?',(time.time()-86400,)).fetchone()[0]
        return jsonify(sites=[public_site(r) for r in rows],checks_today=count)

    @app.post('/api/sites')
    def save():
        data=request.json
        data={**data,'notification_mode':'site'}
        data.setdefault('channels',['email'])
        config=validate_site(data)
        with store.connect() as db:
            if data.get('id'):
                cursor=db.execute('UPDATE sites SET config=?,version=version+1,next_run=0,failures=0 WHERE id=?',(json.dumps(config),int(data['id'])))
                if not cursor.rowcount:
                    return jsonify(error='任务不存在'),404
                site_id=int(data['id'])
            else:
                site_id=db.execute('INSERT INTO sites(config) VALUES(?)',(json.dumps(config),)).lastrowid
        return jsonify(ok=True,id=site_id)

    @app.post('/api/sites/<int:site_id>/<action>')
    def site_action(site_id,action):
        with store.connect() as db:
            row=db.execute('SELECT * FROM sites WHERE id=?',(site_id,)).fetchone()
            if not row:
                return jsonify(error='任务不存在'),404
            if action=='toggle':
                db.execute('UPDATE sites SET enabled=1-enabled,version=version+1,next_run=0,failures=0 WHERE id=?',(site_id,))
            elif action=='delete':
                db.execute('DELETE FROM sites WHERE id=?',(site_id,))
            elif action=='check':
                if not app.config.get('SUBMIT_CHECK'):
                    return jsonify(error='探测服务未启动'),503
                if not app.config['SUBMIT_CHECK'](site_id):
                    return jsonify(error='正在检测或探测队列已满，请稍后重试'),409
            else:
                return jsonify(error='未知操作'),404
        return jsonify(ok=True)

    @app.get('/api/history/<int:site_id>')
    def history(site_id):
        with store.connect() as db:
            rows=db.execute('SELECT * FROM checks WHERE site_id=? ORDER BY id DESC LIMIT 200',(site_id,)).fetchall()
        return jsonify(rows=[dict(r,result=json.loads(r['result'])) for r in rows])

    @app.get('/api/sites/<int:site_id>/snapshots/<int:check_id>')
    def snapshot_detail(site_id,check_id):
        with store.connect() as db:
            row=db.execute('SELECT c.result,s.payload FROM checks c LEFT JOIN failure_snapshots s ON s.check_id=c.id WHERE c.id=? AND c.site_id=?',(check_id,site_id)).fetchone()
        if not row:return jsonify(error='快照不存在或已过期'),404
        result=json.loads(row['result'])
        snapshot=json.loads(zlib.decompress(row['payload'])) if row['payload'] is not None else result.get('snapshot')
        if snapshot is None:return jsonify(error='该记录没有故障快照'),404
        return jsonify(snapshot=snapshot,assertions=result.get('assertions',[]))

    @app.get('/api/statistics/<int:site_id>')
    def statistics(site_id):
        from reporting import report
        return jsonify(report(site_id,request.args))

    @app.post('/api/probe-draft')
    def probe_draft():
        # Probe current editor fields without saving a task or notifying anyone.
        data={**request.json,'notification_mode':'legacy','channels':None,'recipients':'','mobiles':''}
        config=validate_site(data)
        token=object()
        with work_lock:
            if len(active)>=4:return jsonify(error='探测队列已满，请稍后重试'),409
            active.add(token)
        try:return jsonify(result=bounded_probe(config))
        finally:
            with work_lock:active.discard(token)

    @app.post('/api/sites/<int:site_id>/test-probe')
    def test_site_probe(site_id):
        with store.connect() as db:
            row=db.execute('SELECT config FROM sites WHERE id=?',(site_id,)).fetchone()
        if not row:
            return jsonify(error='任务不存在'),404
        with work_lock:
            if site_id in active or len(active)>=4:
                return jsonify(error='该站点正在检测或队列已满，请稍后重试'),409
            active.add(site_id)
        try:
            return jsonify(result=bounded_probe(json.loads(row['config'])))
        finally:
            with work_lock:
                active.discard(site_id)

    @app.post('/api/sites/<int:site_id>/test-notify')
    def test_site_notifications(site_id):
        with store.connect() as db:
            row=db.execute('SELECT config,version FROM sites WHERE id=?',(site_id,)).fetchone()
            if not row:
                return jsonify(error='任务不存在'),404
            if request.json.get('version')!=row['version']:
                return jsonify(error='站点配置已更改，请关闭测试窗口并重新打开确认接收人'),409
            config=json.loads(row['config'])
            targets=notification_targets(config)
            if 'email' in targets['channels'] and (not targets['recipients'] or not store.get_setting('smtp',{}).get('host')):
                raise ValueError('请配置 SMTP 服务器和该站点的收件邮箱')
            if 'sms' in targets['channels'] and (not targets['mobiles'] or not store.get_setting('sms',{}).get('api_key')):
                raise ValueError('请配置短信密钥和该站点的手机号')
            mail_ids,sms_ids=[],[]
            kind=request.json.get('kind','故障')
            if kind not in ('故障','恢复'):
                raise ValueError('测试类型无效')
            payload=dict(name='测试通知-'+config['name'][:30],status=kind,reason='手动测试通知，并非实际故障',
                         time=time.strftime('%Y-%m-%d %H:%M:%S'),http_status='测试',cert_days='测试')
            if 'sms' in targets['channels']:
                settings=store.get_setting('sms',{})
                content=sms.render(settings,payload)
                # Always label a test, even when a custom template has no name/reason variable.
                content='测试通知：'+content
                if len(content)>300:
                    raise ValueError('测试短信加上测试标记后超过 300 字，请缩短模板')
            if 'email' in targets['channels']:
                mail_ids.append(queue_mail(db,site_id,'[站点监控][测试] '+kind+'通知 - '+config['name'],
                    '这是手动发送的'+kind+'测试通知，并非实际故障或恢复。\n站点：'+config['name']+'\n时间：'+payload['time'],targets['recipients']))
            if 'sms' in targets['channels']:
                for mobile in targets['mobiles']:
                    message_id=queue_sms(db,site_id,mobile,payload)
                    db.execute('UPDATE sms SET message=? WHERE id=?',(content,message_id))
                    sms_ids.append(message_id)
        return jsonify(mail_ids=mail_ids,sms_ids=sms_ids)

    @app.post('/api/test-notification-status')
    def test_notification_status():
        result={}
        with store.connect() as db:
            for table,key in [('mail','mail_ids'),('sms','sms_ids')]:
                ids=request.json.get(key,[])
                if not isinstance(ids,list) or len(ids)>30 or any(type(i) is not int for i in ids):
                    raise ValueError('通知编号无效')
                result[table]=[dict(r) for r in db.execute('SELECT * FROM '+table+' WHERE id IN ('+','.join('?' for _ in ids)+')',ids).fetchall()] if ids else []
        return jsonify(result)

    @app.route('/api/smtp',methods=['GET','POST'])
    def smtp():
        previous=store.get_setting('smtp',{})
        if request.method=='GET':
            return jsonify({**previous,'password':'','has_password':bool(previous.get('password'))})
        data=request.json
        host=str(data.get('host','')).strip()
        if not host or any(c.isspace() for c in host) or '/' in host:
            raise ValueError('请填写 SMTP 主机名')
        mode=data.get('security','ssl')
        if mode not in ('ssl','starttls'):
            raise ValueError('请选择 SSL/TLS 或 STARTTLS')
        sender=recipients(str(data.get('sender','')))
        if len(sender)!=1:
            raise ValueError('请填写一个发件邮箱')
        to=recipients(str(data.get('recipients','')))
        settings=dict(host=host,port=number(data,'port',465,1,65535),security=mode,sender=sender[0],recipients=to,
                      username=str(data.get('username','')).strip(),password=previous.get('password',''))
        if data.get('password'):
            settings['password']=store.protect(str(data['password']))
        store.set_setting('smtp',settings)
        with store.connect() as db:
            db.execute("UPDATE mail SET next_try=0 WHERE state='pending'")
        return jsonify(ok=True)

    @app.post('/api/smtp/test')
    def test_mail():
        smtp=store.get_setting('smtp',{})
        if not smtp.get('host') or not smtp.get('recipients'):
            raise ValueError('请先保存 SMTP 配置并填写测试收件邮箱')
        with store.connect() as db:
            queue_mail(db,None,'[站点监控] 测试邮件','这是一封测试邮件。收到此邮件表示 SMTP 配置正常。',smtp['recipients'])
        return jsonify(ok=True)

    @app.get('/api/mail')
    def mail_history():
        with store.connect() as db:
            rows=db.execute('SELECT * FROM mail ORDER BY id DESC LIMIT 200').fetchall()
        return jsonify(rows=[dict(r) for r in rows])

    @app.post('/api/mail/<int:mail_id>/retry')
    def retry(mail_id):
        with store.connect() as db:
            db.execute("UPDATE mail SET next_try=0 WHERE id=? AND state='pending'",(mail_id,))
        return jsonify(ok=True)

    @app.route('/api/sms',methods=['GET','POST'])
    def sms_config():
        previous=store.get_setting('sms',dict(alert_template=sms.DEFAULT_ALERT,recovery_template=sms.DEFAULT_RECOVERY))
        if request.method=='GET':
            return jsonify({**previous,'api_key':'','has_api_key':bool(previous.get('api_key'))})
        data=request.json
        settings=dict(api_key=previous.get('api_key',''),signature=str(data.get('signature','')).strip(),
                      alert_template=sms.validate_template(data.get('alert_template','')),
                      recovery_template=sms.validate_template(data.get('recovery_template','')),
                      mobiles=sms.phones(data.get('mobiles','')))
        if data.get('api_key'):
            key=str(data['api_key']).strip()
            if not key.isascii() or len(key)>200 or any(c.isspace() for c in key):
                raise ValueError('API 密钥格式无效')
            settings['api_key']=store.protect(key)
        if not settings['api_key']:
            raise ValueError('请填写 API 密钥')
        sample=dict(name='示例站点',status='故障',reason='正文内容不匹配',time='2026-01-01 12:00:00',http_status=200,cert_days=14)
        sms.render(settings,sample)
        sms.render(settings,{**sample,'status':'恢复'})
        store.set_setting('sms',settings)
        return jsonify(ok=True)

    @app.post('/api/sms/preview')
    def preview_sms():
        data=request.json
        payload=dict(name='示例站点',status=data.get('status','故障'),reason='正文内容不匹配',time=time.strftime('%Y-%m-%d %H:%M:%S'),http_status=200,cert_days=14)
        message=sms.render(data,payload)
        return jsonify(message=message,length=len(message))

    @app.post('/api/sms/test')
    def sms_test():
        settings=store.get_setting('sms',{})
        if not settings.get('api_key') or not settings.get('mobiles'):
            raise ValueError('请先保存短信配置')
        # Test sends one SMS to the first configured number, avoiding accidental multi-send.
        with store.connect() as db:
            queue_sms(db,None,settings['mobiles'][0],dict(name='测试站点',status='故障',reason='这是一条测试通知',time=time.strftime('%Y-%m-%d %H:%M:%S'),http_status=200,cert_days=30))
        return jsonify(ok=True)

    @app.get('/api/sms/history')
    def sms_history():
        with store.connect() as db:
            rows=db.execute('SELECT * FROM sms ORDER BY id DESC LIMIT 200').fetchall()
        return jsonify(rows=[dict(r) for r in rows])

    @app.post('/api/sms/<int:sms_id>/retry')
    def sms_retry(sms_id):
        with store.connect() as db:
            db.execute("UPDATE sms SET state='pending',next_try=0,attempts=0,message='',error='' WHERE id=? AND state IN ('failed','unknown')",(sms_id,))
        return jsonify(ok=True)
    return app

def start_workers(app):
    stop=threading.Event()
    pool=concurrent.futures.ThreadPoolExecutor(max_workers=4)
    def submit(site_id):
        with work_lock:
            if site_id in active or len(active)>=4:
                return False
            active.add(site_id)
        pool.submit(run_check,site_id)
        return True
    app.config['SUBMIT_CHECK']=submit
    def scheduler():
        cleaned=0
        while not stop.is_set():
            try:
                with store.connect() as db:
                    rows=db.execute('SELECT id FROM sites WHERE enabled=1 AND next_run<=? ORDER BY next_run,id LIMIT 100',(time.time(),)).fetchall()
                    if time.time()-cleaned>3600:
                        db.execute('DELETE FROM checks WHERE time<?',(time.time()-730*86400,))
                        db.execute("DELETE FROM mail WHERE state='sent' AND created<?",(time.time()-730*86400,))
                        db.execute("DELETE FROM sms WHERE state IN ('sent','failed','unknown') AND created<?",(time.time()-730*86400,))
                        cleaned=time.time()
                for row in rows:
                    submit(row['id'])
            except Exception:
                log.exception('Scheduler failed')
            stop.wait(1)
    threading.Thread(target=scheduler,daemon=True).start()
    threading.Thread(target=mail_loop,args=(stop,),daemon=True).start()
    threading.Thread(target=sms_loop,args=(stop,),daemon=True).start()
    return stop,pool

if __name__=='__main__':
    import multiprocessing
    multiprocessing.freeze_support()
    store.init()
    # Retain an OS file lock for the lifetime of the process to prevent duplicate schedulers.
    import msvcrt
    lockfile=open(store.DATA/'instance.lock','a+b')
    lockfile.seek(0)
    if not lockfile.read(1):
        lockfile.write(b'0'); lockfile.flush()
    lockfile.seek(0)
    try:
        msvcrt.locking(lockfile.fileno(),msvcrt.LK_NBLCK,1)
    except OSError:
        raise SystemExit('Site monitor is already running with this data directory.')
    logging.basicConfig(level=logging.INFO,handlers=[RotatingFileHandler(store.DATA/'service.log',maxBytes=2_000_000,backupCount=3,encoding='utf-8')])
    app=create_app()
    stop,pool=start_workers(app)
    try:
        serve(app,host='127.0.0.1',port=PORT,threads=8,clear_untrusted_proxy_headers=True)
    finally:
        stop.set()
        pool.shutdown(wait=True)
