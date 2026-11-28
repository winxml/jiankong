"""HTTP probe in an isolated process: even DNS and slow streaming have a deadline."""
import multiprocessing as mp
import socket
import ssl
import time
from urllib.parse import urlsplit, urljoin
import requests
import assertions
from contextvars import ContextVar

_dns_meter = ContextVar('dns_meter',default=None)
_original_getaddrinfo = socket.getaddrinfo

def _timed_getaddrinfo(*args,**kwargs):
    meter=_dns_meter.get()
    started=time.monotonic()
    try:return _original_getaddrinfo(*args,**kwargs)
    finally:
        if meter is not None:meter[0]+=(time.monotonic()-started)*1000

socket.getaddrinfo=_timed_getaddrinfo

MAX_BODY = 2 * 1024 * 1024
SNAPSHOT_BYTES = MAX_BODY

def safe_url(url):
    u=urlsplit(url)
    return u._replace(netloc=u.netloc.rsplit('@',1)[-1],query='',fragment='').geturl()

def failure_snapshot(config,stage='请求未完成'):
    return dict(stage=stage,url=safe_url(config['url']),method=config['method'],
                headers={},body='',body_bytes=0,truncated=False,complete=False,
                note='未取得响应正文；未记录请求凭据，URL 查询参数已省略。')


def certificate_days(url, timeout):
    u = urlsplit(url)
    context = ssl.create_default_context()
    with socket.create_connection((u.hostname, u.port or 443), timeout) as sock:
        with context.wrap_socket(sock, server_hostname=u.hostname) as tls:
            return (ssl.cert_time_to_seconds(tls.getpeercert()['notAfter']) - time.time()) / 86400

def probe(config):
    started = time.monotonic()
    result = dict(ok=False, status=None, elapsed=0, cert_days=None, reason='')
    rules=assertions.legacy(config)
    snapshot=failure_snapshot(config)
    captured=bytearray()
    request_ms=0
    dns_meter=[0]
    try:
        url = config['url']
        headers = dict(config['headers'])
        if config.get('cookie'):
            headers['Cookie'] = config['cookie']
        method, body = config['method'], config.get('body', '')
        with requests.Session() as client:
            client.trust_env = False
            for hop in range(6):
                if urlsplit(url).scheme not in ('http', 'https'):
                    raise ValueError('重定向地址必须为 HTTP(S)')
                if any(r['type']=='cert_days' for r in rules) and urlsplit(url).scheme == 'https':
                    snapshot['stage']='证书检查'
                    days = certificate_days(url, config['timeout'])
                    result['cert_days'] = min(days, result['cert_days']) if result['cert_days'] is not None else days
                snapshot.update(stage='连接与响应头',url=safe_url(url),method=method)
                request_started=time.monotonic()
                _dns_meter.set(dns_meter)
                with client.request(method, url, headers=headers, data=body.encode('utf-8'),
                                    timeout=config['timeout'], allow_redirects=False, stream=True) as response:
                    result['status'] = response.status_code
                    captured.clear()
                    snapshot.update(stage='读取响应正文',body_bytes=0,headers={k:v[:1024] for k,v in response.headers.items() if k.lower() in ('content-type','content-length','server','date','retry-after','cache-control','x-request-id','x-correlation-id')})
                    encoding = config.get('encoding') or response.encoding or 'utf-8'
                    if not config.get('encoding') and 'charset=' not in response.headers.get('Content-Type','').lower():encoding='utf-8'
                    snapshot['encoding']=encoding
                    if config['follow_redirects'] and response.is_redirect:
                        if hop == 5:
                            raise ValueError('重定向超过 5 次')
                        target = urljoin(url, response.headers['Location'])
                        if urlsplit(target).netloc != urlsplit(url).netloc:
                            headers = {k:v for k,v in headers.items() if k.lower() not in ('authorization','cookie','proxy-authorization','host')}
                        if response.status_code == 303 or (response.status_code in (301,302) and method == 'POST'):
                            method, body = 'GET', ''
                        url = target
                        request_ms+=(time.monotonic()-request_started)*1000
                        _dns_meter.set(None)
                        continue
                    chunks, size = [], 0
                    for chunk in response.iter_content(65536):
                        size += len(chunk)
                        captured.extend(chunk[:max(0,SNAPSHOT_BYTES-len(captured))])
                        snapshot['body_bytes']=size
                        if size > MAX_BODY:
                            raise ValueError('响应正文超过 2 MB，无法完整校验')
                        chunks.append(chunk)
                    content = b''.join(chunks)
                    encoding = config.get('encoding') or response.encoding or 'utf-8'
                    if not config.get('encoding') and 'charset=' not in response.headers.get('Content-Type','').lower():
                        encoding = 'utf-8'
                    text = content.decode(encoding, errors='replace')
                    request_ms+=(time.monotonic()-request_started)*1000
                    _dns_meter.set(None)
                    snapshot.update(stage='断言校验',complete=True)
                    details=assertions.evaluate(rules,response.status_code,response.headers,content,text,request_ms,dns_meter[0],result['cert_days'])
                    failures=[r['description']+'：'+r['reason'] for r in details if not r['ok']]
                    result.update(ok=not failures, reason='；'.join(failures) or '所有可用条件均满足',assertions=details,
                                  response_ms=round(request_ms,2),dns_ms=round(dns_meter[0],2))
                    break
    except requests.exceptions.SSLError:
        result['reason'] = 'HTTPS 证书无效、过期、域名不匹配或证书链不受信任'
    except Exception as exc:
        # Never include request headers, body, URLs with secrets, or SMTP credentials in logs.
        result['reason'] = str(exc) if isinstance(exc, ValueError) else '请求失败：' + type(exc).__name__
    _dns_meter.set(None)
    result['elapsed'] = round((time.monotonic()-started)*1000)
    if not result['ok']:
        try:snapshot['body']=bytes(captured).decode(snapshot.get('encoding','utf-8'),errors='replace')
        except LookupError:snapshot['body']=bytes(captured).decode('utf-8',errors='replace')
        snapshot['truncated']=snapshot['body_bytes']>len(captured)
        snapshot['note']='保存已抓取的完整响应正文；抓取上限 2 MiB，超过上限或请求中断时仅保存已取得的内容并标记。URL 查询参数已省略。' if snapshot['headers'] else snapshot['note']
        result['snapshot']=snapshot
    return result

def _child(config, pipe):
    try:
        pipe.send(probe(config))
    finally:
        pipe.close()

def bounded_probe(config):
    context = mp.get_context('spawn')
    receive, send = context.Pipe(duplex=False)
    process = context.Process(target=_child, args=(config,send), daemon=True)
    process.start()
    send.close()
    try:
        if receive.poll(config['timeout'] + 2):
            try:
                return receive.recv()
            except EOFError:
                return dict(ok=False,status=None,elapsed=0,cert_days=None,reason='探测进程异常退出',snapshot=failure_snapshot(config,'探测进程异常退出'))
        return dict(ok=False,status=None,elapsed=config['timeout']*1000,cert_days=None,reason='请求超时（包含 DNS、连接、跳转和正文读取）',snapshot=failure_snapshot(config,'总超时，子进程终止；无法取得中途响应'))
    finally:
        if process.is_alive():
            process.terminate()
        process.join(5)
        receive.close()
