#!/usr/bin/env python3
"""Fresh Jiangxi public tariffs -> durable, item-level DingTalk notifications.

The broad national summary stays independent. Only this module's three Jiangxi
collectors and its own confirmed snapshots participate in comparisons.
"""
import argparse
import base64
import collections
import copy
import csv
import datetime as dt
import hashlib
import hmac
import html
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'pipelines'))
CARRIERS = {'mobile': '江西移动', 'unicom': '江西联通', 'telecom': '江西电信'}
CST = dt.timezone(dt.timedelta(hours=8))
STATE_BRANCH = 'jiangxi-notify-state'
MAX_BYTES = 12000
LABELS = {
    'reportNo': '方案编号', 'feesStandard': '资费标准', 'feeUnit': '收费单位',
    'minute': '国内通话', 'commonData': '国内通用流量', 'dataUnit': '流量单位',
    'sms': '短信', 'orientTraffic': '定向流量', 'orientTrafficUnit': '定向流量单位',
    'iptv': '电视业务', 'broadBand': '宽带', 'extraFees': '超出资费说明',
    'otherFees': '其他费用', 'serviceContent': '服务内容', 'useScope': '适用范围',
    'validPeriod': '有效期限', 'onlinePeriod': '在网要求', 'inNetReq': '在网要求',
    'saleChnl': '销售渠道', 'onDate': '上线日期', 'offDate': '下线日期',
    'unsubscribe': '退订方式', 'responsibility': '违约责任', 'otherNotes': '其他说明',
    'equityCoupon': '权益',
}
IGNORED = {'timestamp', 'firstConfirmTimeStr', 'responseContent', 'data',
           'firstLevelType', 'secondLevelType', 'name', 'codeType'}


def stamp():
    return dt.datetime.now(CST).isoformat(timespec='seconds')


def read(path, default=None):
    return json.loads(Path(path).read_text(encoding='utf-8')) if Path(path).exists() else copy.deepcopy(default)


def write(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, sort_keys=True), encoding='utf-8')
    tmp.replace(path)


def digest(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':')).encode()).hexdigest()


def text(value):
    s = '' if value is None else str(value)
    s = re.sub(r'<br\s*/?>|</p>', ' ', s, flags=re.I)
    s = re.sub(r'<[^>]+>', '', s)
    return re.sub(r'\s+', ' ', html.unescape(s)).strip()


def md(value):
    return re.sub(r'([\\`*_\[\]<>#|])', r'\\\1', text(value)) or '未公示'


def normalize(item):
    f = item.get('fields')
    if isinstance(f, dict):
        fields = {k: text(v) for k, v in f.items() if k not in IGNORED}
        name = text(item.get('name'))
        category = ' / '.join(filter(None, [fields.get('归属'), fields.get('资费类型')]))
    else:
        d = item.get('detail') or {}
        fields = {LABELS.get(k, k): text(v) for k, v in d.items() if k not in IGNORED}
        name = text(item.get('title') or d.get('name'))
        category = ' / '.join(filter(None, [text(item.get('firstLevel')), text(item.get('secondLevel'))]))
        fields['资费标准'] = text(d.get('feesStandard') if d.get('feesStandard') not in (None, '') else item.get('fee'))
        unit = fields.pop('收费单位', '')
        if unit and unit not in fields['资费标准']:
            fields['资费标准'] += unit
        unit = fields.pop('流量单位', '')
        if unit and fields.get('国内通用流量') and not fields['国内通用流量'].endswith(unit):
            fields['国内通用流量'] += unit
        unit = fields.pop('定向流量单位', '')
        if unit and fields.get('定向流量') and not fields['定向流量'].endswith(unit):
            fields['定向流量'] += unit
    fields['适用地区'] = fields.get('适用地区') or '江西（省级公示板块，具体限制见适用范围）'
    fields = {k: v for k, v in fields.items() if v != ''}
    if not name:
        raise ValueError('资费名称为空')
    return {'id': text(item.get('id')), 'name': name, 'category': category, 'fields': fields}


def match_items(old, new):
    """One-to-one matches; duplicate names never overwrite one another."""
    used_old, used_new, pairs = set(), set(), []

    def match(key_fn, unique=True):
        om, nm = collections.defaultdict(list), collections.defaultdict(list)
        for i, row in enumerate(old):
            if i not in used_old and (key := key_fn(row)):
                om[key].append(i)
        for i, row in enumerate(new):
            if i not in used_new and (key := key_fn(row)):
                nm[key].append(i)
        for key in sorted(om.keys() & nm.keys()):
            if unique and (len(om[key]) != 1 or len(nm[key]) != 1):
                continue
            for a, b in zip(om[key], nm[key]):
                used_old.add(a)
                used_new.add(b)
                pairs.append((old[a], new[b]))

    match(lambda x: x.get('id'))
    # Equal full records are safe to pair even when a title occurs several times.
    match(lambda x: digest({k: v for k, v in x.items() if k != 'id'}), unique=False)
    match(lambda x: x['fields'].get('方案编号'))
    match(lambda x: x['name'] + '\0' + x['category'])
    return pairs, [x for i, x in enumerate(old) if i not in used_old], [x for i, x in enumerate(new) if i not in used_new]


def business_changes(old, new):
    before = {'业务名称': old['name'], '业务分类': old['category'], **old['fields']}
    after = {'业务名称': new['name'], '业务分类': new['category'], **new['fields']}
    return [{'field': k, 'before': before.get(k, ''), 'after': after.get(k, '')}
            for k in sorted(before.keys() | after.keys()) if before.get(k, '') != after.get(k, '')]


def compare(old, current, carrier, misses, capture_id):
    """A missing row must survive two separate complete collections before removal."""
    pairs, removed, added = match_items(old, current)
    events, retained, next_misses = [], [], {}
    for before, after in pairs:
        delta = business_changes(before, after)
        if delta:
            kind = '停售' if not before['category'].startswith('停售套餐') and after['category'].startswith('停售套餐') else '修改'
            events.append({'kind': kind, 'item': after, 'changes': delta})
    for row in added:
        # Newly observed does not assert an official launch date.
        events.append({'kind': '新增公示', 'item': row, 'changes': []})
    for row in removed:
        key = digest(row)
        prior = misses.get(key, {})
        count = int(prior.get('count', 0)) + (prior.get('capture_id') != capture_id)
        if count >= 2:
            events.append({'kind': '列表移除', 'item': row, 'changes': [],
                           'note': '连续两次完整分类采集未检出；表示官网公示列表移除，不等同于已办理业务失效。'})
        else:
            retained.append(row)
            next_misses[key] = {'count': count, 'capture_id': capture_id}
    events.sort(key=lambda e: ({'新增公示': 0, '修改': 1, '停售': 2, '列表移除': 3}[e['kind']],
                               e['item']['category'], e['item']['name'], e['item']['fields'].get('方案编号', '')))
    return events, current + retained, next_misses


def validate_snapshot(result, previous):
    if result.get('carrier') not in CARRIERS or result.get('region') != 'jiangxi':
        raise ValueError('非江西或未授权运营商数据')
    if result.get('status') != 'ok' or not result.get('items') or not result.get('categories'):
        raise ValueError(result.get('error') or '本轮采集不完整')
    if result.get('missing_details'):
        raise ValueError('本轮有资费详情缺失，保留上轮基线')
    captured = dt.datetime.fromisoformat(result['captured_at'])
    age = (dt.datetime.now(CST) - captured).total_seconds()
    if age < -300 or age > 10800:
        raise ValueError('非本轮新采集数据')
    if previous:
        old = previous['observed_count']
        if len(result['items']) < old * .7:
            raise ValueError('条数骤降超过30%，等待核验，不推送批量下架')
        for key, count in previous.get('categories', {}).items():
            if count and not result['categories'].get(key):
                raise ValueError('原有分类本轮变为空，等待核验：' + key)


def collect_mobile():
    sys.path.insert(0, str(ROOT / 'pipelines/mobile'))
    import fetcher
    data = fetcher.fetch_section('jiangxi', '791')
    if data.get('error'):
        raise ValueError('移动分类请求失败')
    return data['items'], {}


def unicom_details(module, catalogue):
    """Match batch responses by actual names; never attach details by list order."""
    out = []
    ids = list(catalogue)
    for start in range(0, len(ids), 10):
        chunk = ids[start:start + 10]
        response = module.api('operateData/' + '_'.join(chunk))
        if response.get('code') != '0000':
            raise ValueError('联通资费详情接口失败')
        rows = (response.get('data') or {}).get('dataList')
        if not isinstance(rows, list):
            raise ValueError('联通资费详情结构异常')
        names = collections.Counter(text(catalogue[c]['name']) for c in chunk)
        by_name = collections.defaultdict(list)
        for row in rows:
            by_name[text(row.get('name'))].append(row)
        for cid in chunk:
            meta = catalogue[cid]
            candidates = by_name[text(meta['name'])]
            if names[text(meta['name'])] == 1 and len(candidates) == 1:
                outer = candidates[0]
            else:
                one = module.api('operateData/' + cid)
                single = (one.get('data') or {}).get('dataList') or []
                if one.get('code') != '0000' or len(single) != 1 or text(single[0].get('name')) != text(meta['name']):
                    raise ValueError('联通详情身份核对失败')
                outer = single[0]
            variants = outer.get('detailsList')
            if not isinstance(variants, list) or not variants or not all(isinstance(x, dict) and x for x in variants):
                raise ValueError('联通资费详情缺失')
            for detail in variants:
                fields = module._extract(detail, outer)
                fields['其他费用'] = text(detail.get('extraFees'))
                fields['权益'] = text(detail.get('equityCoupon'))
                fields['定向流量单位'] = text(detail.get('orientTrafficUnit'))
                out.append({'id': cid if len(variants) == 1 else '',
                            'title': detail.get('name') or meta['name'],
                            'firstLevel': meta['firstLevel'], 'secondLevel': meta['secondLevel'],
                            'detail': fields})
        print('联通详情', min(start + 10, len(ids)), '/', len(ids), flush=True)
        time.sleep(.2)
    return out


def collect_unicom():
    import unicom_pipeline as module
    d = module.api('indexData')
    if d.get('code') != '0000':
        raise ValueError('联通分类目录接口失败')
    data = d.get('data') or {}
    province = next(x for x in data['provinceList'] if x['provName'] == '江西')
    if str(province['provCode']) != '075':
        raise ValueError('联通江西省编码变更，需核验')
    catalogue, counts = {}, {}
    for level in data['levelList']:
        for sub in level['secondLevels']:
            query = urllib.parse.urlencode(dict(provinceId=province['provCode'], cityId=province['cityCode'],
                tariffAttributes=2, firstLevel=level['firstLevel'], secondLevel=sub['secondLevel']))
            response = module.api('threeLevelName', query)
            empty = response.get('code') == '0001' and response.get('msg') == '当前目录下暂无资费信息'
            if response.get('code') != '0000' and not empty:
                raise ValueError('联通某分类目录查询失败')
            rows = (response.get('data') or {}).get('dataList') or []
            if not isinstance(rows, list) or len(rows) == 500:
                raise ValueError('联通目录结构异常或疑似截断，等待核验')
            cat = level['firstLevelName'] + '/' + sub['secondLevelName']
            counts[cat] = len(rows)
            for row in rows:
                if not row.get('id') or not row.get('name'):
                    raise ValueError('联通目录身份缺失')
                if row['id'] in catalogue and catalogue[row['id']]['firstLevel'] != level['firstLevelName']:
                    raise ValueError('联通同一业务同时属于冲突状态，等待下一轮')
                catalogue[row['id']] = dict(row, firstLevel=level['firstLevelName'], secondLevel=sub['secondLevelName'])
            time.sleep(.15)
    return unicom_details(module, catalogue), counts


def collect_telecom():
    import telecom_pipeline as module
    # Verified against the official rateZone Index JS province directory.
    # https://www.189.cn/wapportalweb/rateZone/index.html#/ (江西=600305)
    home = module.home('600305')
    if str(home.get('provCode')) != '600305' or not home.get('sessionid') or not home.get('lableOneList'):
        raise ValueError('电信江西省接口身份核验失败')
    items, counts = [], {}
    for board in home['lableOneList']:
        response = module.query(home['sessionid'], '600305', board['id'])
        if str(response.get('serviceCode')) != '0':
            raise ValueError('电信江西分类接口失败')
        rows = response.get('zoneTitleList')
        expected = response.get('zoneTitleListCount')
        if not isinstance(rows, list) or not str(expected).isdigit() or int(expected) != len(rows):
            raise ValueError('电信江西分类未完整返回')
        counts[text(board['name'])] = len(rows)
        for row in rows:
            item = module.parse_item(row)
            # The source-provided ID is preferred; do not use the old price-derived fallback.
            item['id'] = text(row.get('id'))
            items.append(item)
        time.sleep(.3)
    return items, counts


def collect(carrier, output):
    from pipeline_common import filter_test_items
    result = {'version': 1, 'carrier': carrier, 'region': 'jiangxi', 'started_at': stamp()}
    try:
        raw, counts = {'mobile': collect_mobile, 'unicom': collect_unicom, 'telecom': collect_telecom}[carrier]()
        raw = filter_test_items(raw)
        items = [normalize(x) for x in raw]
        if not counts:
            counts = dict(collections.Counter(x['category'] for x in items))
        result.update(status='ok', items=items, categories=counts, captured_at=stamp(), missing_details=0)
        validate_snapshot(result, None)
    except Exception as exc:
        # Do not log request URLs or credentials even on an HTTP failure.
        result.update(status='failed', captured_at=stamp(), error='采集未通过完整性校验：' + type(exc).__name__,
                      diagnostic=text(str(exc))[:180] if isinstance(exc, (ValueError, StopIteration)) else type(exc).__name__)
    write(output, result)
    print(carrier, result['status'], len(result.get('items', [])), result.get('diagnostic', ''), flush=True)
    return result['status'] == 'ok'


def item_block(event, carrier, example=False):
    row = event['item']
    label = '当前公示样例（非新增通知）' if example else event['kind']
    lines = ['### ' + CARRIERS[carrier] + ' · ' + label, '**' + md(row['name']) + '**',
             '- 分类：' + md(row['category'])]
    for field in ['方案编号', '资费标准', '适用地区', '适用范围', '国内通话', '国内通用流量',
                  '宽带', '服务内容', '其他服务内容', '上线日期', '下线日期', '在网要求', '销售渠道']:
        if field in row['fields']:
            lines.append('- ' + field + '：' + md(row['fields'][field]))
    if event.get('changes'):
        lines.append('**具体修改**')
        for change in event['changes']:
            lines += ['- **' + md(change['field']) + '**',
                      '  - 原：' + md(change['before']), '  - 现：' + md(change['after'])]
    if event.get('note'):
        lines.append('> ' + md(event['note']))
    return '\n\n'.join(lines)


def pages(header, blocks, limit=MAX_BYTES):
    """Split at logical lines, including an unusually long single field, without dropping text."""
    chunks, current = [], header
    budget = limit - len((header + '\n\n（续）\n\n').encode('utf-8')) - 300
    for block in blocks:
        parts, buf = [], ''
        for ch in block:
            if len((buf + ch).encode('utf-8')) > budget:
                parts.append(buf)
                buf = ''
            buf += ch
        if buf:
            parts.append(buf)
        for index, part in enumerate(parts):
            piece = ('（上一条内容续）\n\n' if index else '') + part
            if len((current + '\n\n---\n\n' + piece).encode('utf-8')) > limit - 160:
                chunks.append(current)
                current = header
            current += '\n\n---\n\n' + piece
    if current != header or not chunks:
        chunks.append(current)
    return [body + '\n\n第 %d / %d 条' % (i + 1, len(chunks)) for i, body in enumerate(chunks)]


def plan(state_dir, incoming, run_id, output):
    state_dir, incoming, output = map(Path, (state_dir, incoming, output))
    state = read(state_dir / 'state.json', {'version': 1, 'carriers': {}})
    if state.get('outbox'):
        return state  # Finish already-committed delivery before planning another batch.
    if state.get('version') != 1:
        raise ValueError('未知发送状态版本')
    blocks, statuses, all_events, next_carriers = [], [], [], copy.deepcopy(state['carriers'])
    for carrier in CARRIERS:
        result = read(incoming / (carrier + '.json'), {})
        prior = state['carriers'].get(carrier)
        try:
            if result.get('carrier') != carrier:
                raise ValueError('来源文件与运营商不一致')
            validate_snapshot(result, prior)
        except Exception as exc:
            statuses.append(CARRIERS[carrier] + '：采集失败，保留上次基线，本次不判定有无变动。')
            print(carrier, 'RETAINED', type(exc).__name__)
            continue
        capture_id = digest({'timestamp': result['captured_at'], 'items': result['items']})
        if prior:
            events, items, misses = compare(prior['items'], result['items'], carrier, prior.get('misses', {}), capture_id)
            statuses.append(CARRIERS[carrier] + '：新增公示%d、修改%d、停售%d、列表移除%d' % tuple(
                sum(e['kind'] == kind for e in events) for kind in ['新增公示', '修改', '停售', '列表移除']))
            blocks.extend(item_block(e, carrier) for e in events)
            all_events.extend(dict(e, carrier=carrier) for e in events)
        else:
            events, items, misses = [], result['items'], {}
            statuses.append(CARRIERS[carrier] + '：已建立基线，%d条公示资费。' % len(items))
            example = max(items, key=lambda x: (x['fields'].get('上线日期', ''), x['name']))
            blocks.append(item_block({'kind': '', 'item': example}, carrier, example=True))
        next_carriers[carrier] = {'items': items, 'misses': misses, 'captured_at': result['captured_at'],
                                  'observed_count': len(result['items']), 'categories': result['categories']}
    initialized = not state['carriers']
    failed = any('采集失败' in line for line in statuses)
    output.mkdir(parents=True, exist_ok=True)
    write(output / 'changes.json', {'run_id': run_id, 'timestamp': stamp(), 'statuses': statuses, 'events': all_events})
    with (output / 'changes.csv').open('w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(['运营商', '变动', '业务名称', '分类', '方案编号', '字段', '原值', '现值'])
        for event in all_events:
            row = event['item']
            for change in event.get('changes') or [{'field': k, 'before': '' if event['kind'] != '列表移除' else v,
                         'after': v if event['kind'] != '列表移除' else ''} for k, v in row['fields'].items()]:
                cells = [CARRIERS[event['carrier']], event['kind'], row['name'], row['category'],
                         row['fields'].get('方案编号', ''), change['field'], change['before'], change['after']]
                writer.writerow(["'" + str(v) if str(v).startswith(('=', '+', '-', '@')) else v for v in cells])
    header = '## 江西资费精准提醒\n\n检查时间：' + stamp() + '\n\n' + '\n\n'.join('- ' + s for s in statuses)
    header += '\n\n范围：江西移动、江西联通、江西电信。首次建立基线不算新增；以后只推具体变动。'
    header += '\n\n“列表移除”需连续两次完整采集未检出；官方日期以条目原文为准。'
    if initialized:
        header += '\n\n**下面是当前真实公示的展示样例，不代表本轮新增。**'
    if failed:
        blocks.insert(0, '> 部分来源未取得本轮有效数据，详见上方状态；不以全国或旧快照代替江西新数据。')
    if all_events or initialized or blocks or (failed and not state.get('last_failed')):
        messages = pages(header, blocks)
    else:
        messages = []  # Successful, unchanged polls are quiet.
    (output / 'preview.md').write_text('\n\n\n'.join(messages) or header + '\n\n本轮无新增变动，不发送通知。', encoding='utf-8')
    state['outbox'] = {'run_id': run_id, 'created_at': stamp(), 'messages': [
        {'body': body, 'status': 'pending'} for body in messages],
        'next_carriers': next_carriers, 'failed': failed}
    write(state_dir / 'state.json', state)
    write(state_dir / 'history' / (run_id + '.json'), {'timestamp': stamp(), 'statuses': statuses, 'events': all_events})
    return state


def persist(state_dir):
    """Persist each delivery checkpoint before allowing the next network send."""
    def git(*args):
        return subprocess.run(['git', '-C', str(state_dir), *args], check=True, capture_output=True, text=True).stdout.strip()
    git('add', 'state.json', 'history')
    if git('status', '--porcelain'):
        git('commit', '-m', 'state: Jiangxi detail notifications ' + stamp())
    git('push', 'origin', 'HEAD:' + STATE_BRANCH)


def send_markdown(body):
    webhook = os.environ.get('DINGTALK_WEBHOOK', '').strip()
    secret = os.environ.get('DINGTALK_SECRET', '').strip()
    parts = urllib.parse.urlsplit(webhook)
    if parts.scheme != 'https' or parts.hostname != 'oapi.dingtalk.com' or parts.path != '/robot/send':
        raise ValueError('未配置有效钉钉机器人地址')
    query = dict(urllib.parse.parse_qsl(parts.query))
    if not query.get('access_token') or not secret:
        raise ValueError('缺少钉钉凭据')
    ts = str(int(time.time() * 1000))
    query.update(timestamp=ts, sign=base64.b64encode(hmac.new(secret.encode(),
                    (ts + '\n' + secret).encode(), hashlib.sha256).digest()).decode())
    url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query), ''))
    body = json.dumps({'msgtype': 'markdown', 'markdown': {'title': '江西资费精准提醒', 'text': body}}, ensure_ascii=False).encode()
    request = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json;charset=utf-8'})
    with urllib.request.urlopen(request, timeout=30) as response:
        result = json.load(response)
    if result.get('errcode') != 0:
        raise RuntimeError('钉钉拒绝消息，错误码：' + str(result.get('errcode')))


def deliver(state_dir, save=persist, sender=send_markdown, pause=time.sleep):
    state_dir = Path(state_dir)
    state = read(state_dir / 'state.json')
    queue = state.get('outbox')
    if not queue:
        return
    save(state_dir)  # Never send unless the plan has been durably stored.
    for index, message in enumerate(queue['messages']):
        if message['status'] == 'sent':
            continue
        if message['status'] != 'pending':
            raise RuntimeError('有发送结果不确定的消息，已停止重发；请先核对钉钉与发送记录。')
        message['status'] = 'sending'
        write(state_dir / 'state.json', state)
        save(state_dir)
        try:
            sender(message['body'])
        except Exception:
            message['status'] = 'uncertain'
            write(state_dir / 'state.json', state)
            save(state_dir)
            raise RuntimeError('发送未确认，已保存进度并停止；不自动重发以免重复。') from None
        message['status'] = 'sent'
        write(state_dir / 'state.json', state)
        save(state_dir)
        print('钉钉明细发送成功', index + 1, '/', len(queue['messages']), flush=True)
        pause(3.2)
    state['carriers'] = queue['next_carriers']
    state['last_failed'] = queue['failed']
    state['last_completed_at'] = stamp()
    state.pop('outbox')
    write(state_dir / 'state.json', state)
    save(state_dir)


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('collect')
    p.add_argument('--carrier', choices=list(CARRIERS), required=True)
    p.add_argument('--output', type=Path, required=True)
    p = sub.add_parser('plan')
    p.add_argument('--state', type=Path, required=True)
    p.add_argument('--incoming', type=Path, required=True)
    p.add_argument('--run-id', required=True)
    p.add_argument('--output', type=Path, required=True)
    p = sub.add_parser('send')
    p.add_argument('--state', type=Path, required=True)
    args = parser.parse_args()
    if args.command == 'collect':
        return 0 if collect(args.carrier, args.output) else 2
    if args.command == 'plan':
        if not re.fullmatch(r'[A-Za-z0-9_-]+', args.run_id):
            raise ValueError('非法批次编号')
        plan(args.state, args.incoming, args.run_id, args.output)
    else:
        deliver(args.state)
    return 0


if __name__ == '__main__':
    sys.exit(main())
