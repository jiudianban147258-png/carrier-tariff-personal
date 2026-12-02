import copy
import datetime as dt
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('jiangxi_detail_notify', Path(__file__).resolve().parents[1] / 'scripts/jiangxi_detail_notify.py')
n = importlib.util.module_from_spec(spec)
spec.loader.exec_module(n)


def item(name='江西测试业务', report='JX1', fee='39元/月', ident=''):
    return {'id': ident, 'name': name, 'category': '个人资费 / 套餐',
            'fields': {'方案编号': report, '资费标准': fee, '国内通用流量': '30GB'}}


class Changes(unittest.TestCase):
    def test_price_and_traffic_change_are_modifications_not_additions(self):
        old = item()
        new = copy.deepcopy(old)
        new['fields'].update(资费标准='29元/月', 国内通用流量='50GB')
        events, _, _ = n.compare([old], [new], 'mobile', {}, 'a')
        self.assertEqual([x['kind'] for x in events], ['修改'])
        self.assertEqual({c['field']: (c['before'], c['after']) for c in events[0]['changes']},
                         {'国内通用流量': ('30GB', '50GB'), '资费标准': ('39元/月', '29元/月')})
        body = n.item_block(events[0], 'mobile')
        self.assertIn('原：39元/月', body)
        self.assertIn('现：29元/月', body)

    def test_same_name_different_plans_reordered(self):
        a, b = item(report='A'), item(report='B', fee='59元/月')
        changed = copy.deepcopy(b)
        changed['fields']['国内通用流量'] = '100GB'
        events, _, _ = n.compare([a, b], [changed, a], 'mobile', {}, 'a')
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['item']['fields']['方案编号'], 'B')

    def test_id_drift_and_confirmation_html_noise_do_not_create_changes(self):
        old = n.normalize({'name': '江西套餐', 'fields': {'资费标准': '<p>39元/月</p>', 'firstConfirmTimeStr': 'old'}})
        new = n.normalize({'name': '江西套餐', 'fields': {'资费标准': '39元/月', 'firstConfirmTimeStr': 'new'}})
        events, _, _ = n.compare([dict(old, id='old')], [dict(new, id='new')], 'mobile', {}, 'a')
        self.assertEqual(events, [])

    def test_one_miss_or_same_capture_retry_never_reports_removal(self):
        old = item()
        events, kept, misses = n.compare([old], [], 'unicom', {}, 'a')
        self.assertFalse(events)
        self.assertEqual(kept, [old])
        events, kept, same = n.compare(kept, [], 'unicom', misses, 'a')
        self.assertFalse(events)
        events, _, _ = n.compare(kept, [], 'unicom', same, 'b')
        self.assertEqual(events[0]['kind'], '列表移除')

    def test_explicit_offsale_is_distinct_from_missing(self):
        old = item(ident='1')
        new = copy.deepcopy(old)
        new['category'] = '停售套餐 / 套餐'
        events, _, _ = n.compare([old], [new], 'unicom', {}, 'a')
        self.assertEqual(events[0]['kind'], '停售')

    def test_scope_freshness_and_partial_guards(self):
        result = {'carrier': 'mobile', 'region': 'jiangxi', 'status': 'ok', 'items': [item()],
                  'categories': {'套餐': 1}, 'captured_at': n.stamp()}
        n.validate_snapshot(result, None)
        for replacement in [{'region': 'quanguo'}, {'status': 'failed'}, {'missing_details': 1},
                            {'captured_at': (dt.datetime.now(n.CST) - dt.timedelta(days=1)).isoformat()}]:
            with self.assertRaises(ValueError):
                n.validate_snapshot({**result, **replacement}, None)
        with self.assertRaises(ValueError):
            n.validate_snapshot(result, {'observed_count': 10, 'categories': {'套餐': 10}})

    def test_first_run_is_baseline_and_examples_not_mass_additions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for carrier in n.CARRIERS:
                n.write(root / 'in' / (carrier + '.json'), {'carrier': carrier, 'region': 'jiangxi', 'status': 'ok',
                    'items': [item()], 'categories': {'套餐': 1}, 'captured_at': n.stamp()})
            state = n.plan(root / 'state', root / 'in', 'one', root / 'out')
            changes = n.read(root / 'out/changes.json')
            self.assertEqual(changes['events'], [])
            body = '\n'.join(m['body'] for m in state['outbox']['messages'])
            self.assertIn('非新增通知', body)
            self.assertNotIn('广电', body)

    def test_failed_source_keeps_old_snapshot_and_is_not_no_change(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            prior = {'items': [item()], 'observed_count': 1, 'categories': {'套餐': 1}}
            n.write(root / 'state/state.json', {'version': 1, 'carriers': {'telecom': prior}})
            state = n.plan(root / 'state', root / 'missing', 'one', root / 'out')
            self.assertEqual(state['outbox']['next_carriers']['telecom'], prior)
            self.assertIn('江西电信：采集失败', state['outbox']['messages'][0]['body'])

    def test_long_chinese_fields_are_split_without_dropped_changes(self):
        raw = '费用详情甲乙丙' * 8000
        pages = n.pages('## 江西提醒', [raw, '最后一个业务'])
        self.assertGreater(len(pages), 1)
        self.assertTrue(all(len(p.encode()) <= n.MAX_BYTES for p in pages))
        flattened = ''.join(p.split('\n\n---\n\n', 1)[1].rsplit('\n\n第 ', 1)[0]
                            .replace('（上一条内容续）\n\n', '').replace('\n\n---\n\n', '') for p in pages)
        self.assertEqual(flattened, raw + '最后一个业务')

    def test_delivery_retries_skip_sent_and_stop_on_uncertain(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state = {'carriers': {}, 'outbox': {'messages': [{'body': 'one', 'status': 'sent'},
                {'body': 'two', 'status': 'pending'}], 'next_carriers': {'mobile': {}}, 'failed': False}}
            n.write(root / 'state.json', state)
            sent = []
            n.deliver(root, save=lambda _: None, sender=sent.append, pause=lambda _: None)
            self.assertEqual(sent, ['two'])
            self.assertNotIn('outbox', n.read(root / 'state.json'))
            state['outbox']['messages'][1]['status'] = 'sending'
            n.write(root / 'state.json', state)
            with self.assertRaises(RuntimeError):
                n.deliver(root, save=lambda _: None, sender=sent.append, pause=lambda _: None)
            self.assertEqual(sent, ['two'])

    def test_failed_checkpoint_prevents_send(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            n.write(root / 'state.json', {'outbox': {'messages': [{'body': 'x', 'status': 'pending'}]}})
            sent = []
            def failure(_):
                raise RuntimeError('push failed')
            with self.assertRaises(RuntimeError):
                n.deliver(root, save=failure, sender=sent.append)
            self.assertFalse(sent)

    def test_detail_batch_order_is_not_used_for_identity(self):
        class Module:
            def api(self, *_):
                return {'code': '0000', 'data': {'dataList': [
                    {'name': 'B', 'detailsList': [{'name': 'B', 'feesStandard': '59'}]},
                    {'name': 'A', 'detailsList': [{'name': 'A', 'feesStandard': '39'}]}]}}
            def _extract(self, detail, outer):
                return detail
        rows = n.unicom_details(Module(), {'a': {'name': 'A', 'firstLevel': '套餐', 'secondLevel': '移网'},
                                          'b': {'name': 'B', 'firstLevel': '套餐', 'secondLevel': '移网'}})
        self.assertEqual({x['id']: x['detail']['feesStandard'] for x in rows}, {'a': '39', 'b': '59'})


if __name__ == '__main__':
    unittest.main()
