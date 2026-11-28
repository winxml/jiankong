"""Validated AND assertions for HTTP responses."""
import hashlib
import json
import math
import re
import xml.etree.ElementTree as ET

NUMERIC = ['eq','lt','gt']
TEXT = ['eq','ne','contains','not_contains','regex','not_regex']
OPTIONS = {'elapsed':NUMERIC,'status':NUMERIC,'header':TEXT,'xml':TEXT+['lt','gt'],
           'json':TEXT+['lt','gt'],'hash':['md5','sha1','sha256'],'body':TEXT,'cert_days':['gt']}
LABELS = {'elapsed':'响应时间 (ms)','status':'状态码','header':'Header','xml':'body的xml字段',
          'json':'body的json字段','hash':'body的hash','body':'Body','cert_days':'证书距离过期时间'}
OPS = {'eq':'等于','ne':'不等于','lt':'小于','gt':'大于','contains':'包含','not_contains':'不包含',
       'regex':'正则匹配','not_regex':'正则不匹配','md5':'md5','sha1':'sha1','sha256':'sha256'}


def legacy(config):
    if 'assertions' in config:
        return config['assertions']
    low,high=config.get('status_min',200),config.get('status_max',299)
    rules=[]
    if low==high:rules.append(dict(type='status',op='eq',value=str(low)))
    else:
        if low>100:rules.append(dict(type='status',op='gt',value=str(low-1)))
        if high<599:rules.append(dict(type='status',op='lt',value=str(high+1)))
    for word in config.get('keywords',[]):rules.append(dict(type='body',op='contains',value=word))
    if config.get('cert_days') is not None:rules.append(dict(type='cert_days',op='gt',value=str(config['cert_days'])))
    return rules


def json_tokens(path):
    # Explicit simple JSONPath grammar; reject unsupported expressions rather than misread them.
    if path.startswith('$'):path=path[1:]
    elif not path.startswith('['):path='.'+path
    tokens=[]
    while path:
        m=re.match(r'^(?:\.([^.[\]]+)|\[(\d+|\*)\]|\["([^"\\]+)"\]|\[\x27([^\x27\\]+)\x27\])',path)
        if not m:raise ValueError('JSON 路径支持 $.data.name、$.items[0].id、[*]，不支持过滤表达式')
        tokens.append(m.group(1) if m.group(1) is not None else int(m.group(2)) if m.group(2) and m.group(2).isdigit() else m.group(2) or m.group(3) or m.group(4))
        path=path[m.end():]
    return tokens


def validate(rules,url,method):
    if not isinstance(rules,list) or not 1<=len(rules)<=30:raise ValueError('请设置 1–30 个可用条件')
    clean=[]
    for rule in rules:
        if not isinstance(rule,dict):raise ValueError('断言格式无效')
        kind,op=rule.get('type'),rule.get('op')
        if kind not in OPTIONS or op not in OPTIONS[kind]:raise ValueError('断言类型或比较选项无效')
        value=rule.get('value','');field=rule.get('field','')
        if not isinstance(value,(str,int,float)) or isinstance(value,bool):raise ValueError('断言比较值无效')
        value=str(value)
        if len(value)>8192:raise ValueError('断言比较内容最多 8192 字')
        if kind in ('elapsed','status','cert_days') or op in ('lt','gt'):
            try:n=float(value)
            except ValueError:raise ValueError('数字断言需填写有效数字')
            if not math.isfinite(n):raise ValueError('数字断言需填写有限数值')
            if kind=='status' and (not n.is_integer() or not 100<=n<=599):raise ValueError('状态码应为 100–599 的整数')
            if kind in ('elapsed','cert_days') and n<0:raise ValueError('时间不能小于 0')
        if kind in ('header','xml','json'):
            if not isinstance(field,str) or not field.strip() or len(field)>500:raise ValueError('请填写字段名或路径（最多 500 字）')
            field=field.strip()
            if kind=='header' and not re.fullmatch(r"[!#$%&'*+.^_`|~0-9a-zA-Z-]+",field):raise ValueError('Header 名称无效')
            if kind=='json':json_tokens(field)
            if kind=='xml':
                if '(' in field or '|' in field:raise ValueError('XML 路径支持元素路径、索引和属性，不支持 XPath 函数或联合表达式')
                try:ET.Element('root').findall(xml_path(field,'root')[0])
                except (SyntaxError,KeyError):raise ValueError('XML 路径无效')
        if kind=='cert_days' and not url.startswith('https://'):raise ValueError('证书断言需要 HTTPS 地址')
        if kind in ('body','json','xml','hash') and method=='HEAD':raise ValueError('HEAD 没有正文，不能设置正文断言')
        if op in ('regex','not_regex'):
            try:re.compile(value)
            except re.error:raise ValueError('正则表达式语法无效')
        if kind=='hash' and not re.fullmatch('[0-9a-fA-F]{%d}'%{'md5':32,'sha1':40,'sha256':64}[op],value):raise ValueError('Hash 值长度或格式无效')
        if kind in ('body','header','json','xml') and op in ('contains','not_contains','regex','not_regex') and not value:raise ValueError('匹配内容不能为空')
        dns=rule.get('include_dns',True)
        if type(dns) is not bool:raise ValueError('DNS 时间选项无效')
        clean.append(dict(type=kind,op=op,value=value,field=field,include_dns=dns))
    return clean


def xml_path(path,root):
    attr=None
    if '/@' in path:path,attr=path.rsplit('/@',1)
    if path.startswith('//'):path='.'+path
    elif path.startswith('/'):
        parts=path[1:].split('/')
        if parts[0]!=root:return './__root_does_not_match__',attr
        path='./'+'/'.join(parts[1:]) if len(parts)>1 else '.'
    return path,attr


def scalar(value):
    if isinstance(value,str):return value
    return json.dumps(value,ensure_ascii=False,separators=(',',':'))


def matches(actual,op,expected):
    if op in ('lt','gt'):
        try:a,b=float(actual),float(expected)
        except (ValueError,TypeError):return False
        return math.isfinite(a) and (a<b if op=='lt' else a>b)
    actual=str(actual)
    if op=='eq':return actual==expected
    if op=='ne':return actual!=expected
    if op=='contains':return expected in actual
    if op=='not_contains':return expected not in actual
    found=re.search(expected,actual) is not None
    return found if op=='regex' else not found


def evaluate(rules,status,headers,content,text,elapsed,dns_ms,cert_days):
    results=[]
    for rule in rules:
        kind,op,value=rule['type'],rule['op'],rule['value']
        label=LABELS[kind];error='';values=[]
        try:
            if kind=='status':values=[status]
            elif kind=='elapsed':values=[elapsed if rule.get('include_dns',True) else max(0,elapsed-dns_ms)]
            elif kind=='cert_days':values=[] if cert_days is None else [cert_days]
            elif kind=='body':values=[text]
            elif kind=='hash':values=[hashlib.new(op,content).hexdigest()]
            elif kind=='header':values=[v for k,v in headers.items() if k.lower()==rule['field'].lower()]
            elif kind=='json':
                values=[json.loads(text)]
                for token in json_tokens(rule['field']):
                    following=[]
                    for obj in values:
                        if token=='*' and isinstance(obj,(dict,list)):following.extend(obj.values() if isinstance(obj,dict) else obj)
                        elif isinstance(token,int) and isinstance(obj,list) and token<len(obj):following.append(obj[token])
                        elif isinstance(token,str) and isinstance(obj,dict) and token in obj:following.append(obj[token])
                    values=following
                values=[scalar(v) for v in values]
            elif kind=='xml':
                if '<!DOCTYPE' in text.upper() or '<!ENTITY' in text.upper():raise ValueError('XML 不支持 DTD 或实体声明')
                root=ET.fromstring(text);path,attr=xml_path(rule['field'],root.tag)
                values=[element.get(attr) if attr else ''.join(element.itertext()) for element in root.findall(path)]
                values=[v for v in values if v is not None]
            if not values:error='字段不存在或无法获取检测值'
            if kind=='hash':passed=bool(values) and values[0].lower()==value.lower()
            elif kind in ('status','elapsed','cert_days') and op=='eq':passed=bool(values) and float(values[0])==float(value)
            else:passed=bool(values) and all(matches(v,op,value) for v in values)
        except (ValueError,TypeError,KeyError,IndexError,ET.ParseError,SyntaxError):
            passed=False;error='响应格式或字段路径不匹配'
        # Do not store response bodies, headers, field values or credentials in history/notifications.
        reason=label+' '+OPS[op]+' '+(value[:120] if kind in ('status','elapsed','cert_days','body') else '设定值')
        results.append(dict(type=kind,ok=passed,description=reason,reason=error or ('满足条件' if passed else '不满足条件')))
    return results
