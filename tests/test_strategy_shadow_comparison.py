"""Paired shadow inputs, frozen profiles and explicit missing-data outcomes."""
from copy import deepcopy
from datetime import timedelta
import csv
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from opportunity_flow.common import ROOT,read,stamp
from opportunity_flow.demo import create
from opportunity_flow.modular_strategy import LiveStrategy
from research.strategy_skills.comparison import Comparison,register


class ShadowComparisonTests(unittest.TestCase):
    def setUp(self):
        (ROOT/'research-runs').mkdir(exist_ok=True)
        self.temp=tempfile.TemporaryDirectory(dir=ROOT/'research-runs',prefix='comparison-test-')
        self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.at=stamp(create(self.root/'input')).replace(hour=10)
        path=self.root/'input/bars.csv'
        with path.open(encoding='utf-8-sig',newline='') as stream:
            reader=csv.DictReader(stream);columns=reader.fieldnames;rows=list(reader)
        for row in rows:row['retrieved_at']=row['date']+'T18:00:00+08:00'
        with path.open('w',encoding='utf-8',newline='') as stream:
            writer=csv.DictWriter(stream,fieldnames=columns);writer.writeheader();writer.writerows(rows)
        manifest_path=self.root/'input/manifest.json';manifest=read(manifest_path)
        manifest['files']['bars.csv']=hashlib.sha256(path.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest),encoding='utf-8')
        config=read(ROOT/'config/modular_strategy_live.json');config['watchlist']=['1111']
        self.cfg=self.root/'base.json';self.cfg.write_text(json.dumps(config),encoding='utf-8')
        self.enterContext(patch('research.strategy_skills.comparison.CONFIG',self.cfg))

    def study(self):
        record=register(self.root/'input',self.root/'study',self.at)
        return record,Comparison(self.root/'study')

    def test_three_arms_share_inputs_policy_and_zero_order_rights(self):
        record,study=self.study();result=study.observe({},self.at+timedelta(seconds=1))
        self.assertEqual(set(result['arms']),{'fixed_common','dynamic_common','fixed_profiles'})
        self.assertEqual({r['shared_input_id'] for r in result['arms'].values()},{result['shared_input_id']})
        self.assertEqual(result['orders_sent'],0);self.assertEqual(result['fills'],[])
        self.assertEqual(result['outcome_status'],'UNMATURED_NO_FILL_MODEL')
        self.assertTrue(all(row['research_opinion']=='WATCH' and row['order_permission'] is False
                            for arm in result['arms'].values() for row in arm['rows']))
        for name in ('fixed_common','fixed_profiles'):
            self.assertEqual(result['arms'][name]['watchlist'],['1111'])
        self.assertEqual(record['arms']['fixed_common']['profiles'],{})
        self.assertIn('1111',record['arms']['fixed_profiles']['profiles'])

    def test_no_overwrite_backdating_or_profile_mutation(self):
        record,study=self.study();study.observe({},self.at+timedelta(seconds=1))
        with self.assertRaises(FileExistsError):study.observe({},self.at+timedelta(seconds=1))
        with self.assertRaisesRegex(ValueError,'PRECEDES_REGISTRATION'):study.observe({},self.at-timedelta(seconds=1))
        p=self.root/'study/fixed_profiles.json';cfg=read(p);cfg['profiles']={};p.write_text(json.dumps(cfg),encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'ARM_CHANGED'):Comparison(self.root/'study')

    def test_paper_config_is_refused_by_the_live_default(self):
        self.study()
        with self.assertRaisesRegex(ValueError,'INVALID_MODULAR_LIVE_CONFIG'):
            LiveStrategy(self.root/'study/fixed_common.json')

    def test_changed_source_requires_new_registration(self):
        _,study=self.study()
        with patch('research.strategy_skills.comparison.sources',return_value={}):
            with self.assertRaisesRegex(ValueError,'SOURCE_CHANGED'):study.observe({},self.at+timedelta(seconds=1))

    def test_future_price_does_not_change_frozen_profile_calibration(self):
        original,_=self.study()
        path=self.root/'input/bars.csv'
        with path.open(encoding='utf-8',newline='') as stream:
            reader=csv.DictReader(stream);columns=reader.fieldnames;rows=list(reader)
        future=dict(rows[-1],symbol='1111',date=(self.at+timedelta(days=2)).date().isoformat(),
                    open='10000',high='10001',low='1',close='9999',
                    retrieved_at=(self.at+timedelta(days=2)).isoformat())
        rows.append(future)
        with path.open('w',encoding='utf-8',newline='') as stream:
            writer=csv.DictWriter(stream,fieldnames=columns);writer.writeheader();writer.writerows(rows)
        m=self.root/'input/manifest.json';manifest=read(m)
        manifest['files']['bars.csv']=hashlib.sha256(path.read_bytes()).hexdigest();m.write_text(json.dumps(manifest),encoding='utf-8')
        revised=register(self.root/'input',self.root/'future-study',self.at)
        self.assertEqual(original['arms']['fixed_profiles']['profiles'],revised['arms']['fixed_profiles']['profiles'])
