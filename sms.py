"""Luosimao form API. An accepted request is not a handset delivery receipt."""
import re
import string
import requests
import storage

ENDPOINT = 'https://sms-api.luosimao.com/v1/send.json'
DEFAULT_ALERT = '{name}发生故障：{reason}。时间：{time}'
DEFAULT_RECOVERY = '{name}已恢复正常。时间：{time}'
FIELDS = {'name','status','reason','time','http_status','cert_days'}
ERRORS = {-10:'API 密钥验证失败',-11:'接口被禁用',-12:'余额冻结',-20:'短信余额不足',
          -30:'短信内容为空',-31:'短信包含敏感词',-32:'缺少签名',-33:'短信超过 300 字',
          -34:'签名不可用或未审核',-35:'测试签名达到上限',-40:'手机号错误',-41:'手机号在黑名单中',
          -42:'发送频率过快',-50:'请求 IP 不在白名单',-99:'服务商内部错误'}

def phones(value):
    numbers=list(dict.fromkeys(x.strip() for x in re.split(r'[,;，；\s]+',str(value)) if x.strip()))
    if len(numbers)>20 or any(not re.fullmatch(r'1[3-9]\d{9}',x) for x in numbers):
        raise ValueError('手机号需为 11 位中国大陆手机号，多个用逗号分隔，最多 20 个')
    return numbers

def validate_template(template):
    if not isinstance(template,str) or not template.strip() or len(template)>280:
        raise ValueError('短信模板应为 1–280 个字符')
    try:
        parts=list(string.Formatter().parse(template))
    except ValueError:
        raise ValueError('模板大括号不匹配')
    for _,field,spec,conversion in parts:
        if field is not None and (field not in FIELDS or spec or conversion):
            raise ValueError('模板仅支持变量：'+', '.join(sorted(FIELDS)))
    return template.strip()

def render(settings,payload):
    template=settings.get('recovery_template' if payload['status']=='恢复' else 'alert_template','')
    validate_template(template)
    signature=settings.get('signature','').strip()
    if not signature or any(c in signature for c in '\r\n〖〗{}'):
        raise ValueError('请配置已审核的短信签名名称，不含括号')
    values={k:str(payload.get(k,'')) for k in FIELDS}
    # Bound untrusted website diagnostics while preserving the configured template and signature.
    values['name']=values['name'][:40]
    values['reason']=values['reason'].replace('\r',' ').replace('\n',' ')[:80]
    message=template.format_map(values)+'〖'+signature+'〗'
    if len(message)>300:
        raise ValueError('替换变量后的短信超过 300 字，请缩短模板')
    return message

def send(settings,mobile,message):
    if not settings.get('api_key'):
        return dict(state='failed',error='未配置短信 API 密钥',batch_id='')
    try:
        with requests.Session() as client:
            client.trust_env=False
            response=client.post(ENDPOINT,auth=('api',storage.protect(settings['api_key'],decrypt=True)),
                                 data={'mobile':mobile,'message':message},timeout=(10,20),allow_redirects=False)
        if response.status_code!=200:
            return dict(state='unknown',error='HTTP %s，提交结果不确定，请在服务商后台核实'%response.status_code,batch_id='')
        data=response.json()
        if not isinstance(data,dict) or type(data.get('error')) is not int:
            raise ValueError('Unexpected provider response')
        code=data['error']
        if code==0:
            return dict(state='sent',error='',batch_id=str(data.get('batch_id',''))[:200])
        return dict(state='pending' if code in (-42,-99) else 'failed',
                    error='错误 %s：%s'%(code,ERRORS.get(code,'服务商拒绝请求，请查阅接口错误码')),batch_id='')
    except (requests.RequestException,ValueError):
        return dict(state='unknown',error='网络或响应异常，提交结果不确定，请核实后手动重试',batch_id='')
    except Exception:
        return dict(state='failed',error='无法解密 API 密钥，请重新保存配置',batch_id='')
