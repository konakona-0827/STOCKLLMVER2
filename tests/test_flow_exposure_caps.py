"""Exposure caps limit NEW AI entries only; existing holdings, sells and manual positions are untouched."""
import json
from pathlib import Path
import tempfile
import unittest

from opportunity_flow.exposure_caps import CONFIG,check,load,open_symbols


MASTER={'2352':dict(industry='25'),'2371':dict(industry='05'),'2354':dict(industry='31'),
        '2328':dict(industry='28'),'2317':dict(industry='31'),'2353':dict(industry='25'),
        '2357':dict(industry='25'),'8112':dict(industry='29')}


def snap(*symbols,pending=()):
    return dict(ai_committed_positions=[dict(symbol=s,qty=10) for s in symbols],
        broker_order_reconciliation=[dict(symbol=s,side='BUY',unconfirmed_qty=5) for s in pending])


class ExposureCapTests(unittest.TestCase):
    def setUp(self):
        self.cfg=load()

    def test_live_config_is_valid_and_conservative(self):
        self.assertEqual((self.cfg['max_open_positions'],self.cfg['max_per_business_group'],self.cfg['max_per_industry']),(3,1,2))
        self.assertEqual(self.cfg['symbol_group']['2354'],self.cfg['symbol_group']['2328'])

    def test_open_position_count_blocks_a_fourth_new_symbol(self):
        self.assertIsNone(check(self.cfg,'2354',snap('2352','2371'),MASTER))
        with self.assertRaisesRegex(ValueError,'EXPOSURE_MAX_OPEN_POSITIONS'):
            check(self.cfg,'8112',snap('2352','2371','2354'),MASTER)

    def test_adding_to_an_existing_ai_position_is_not_capped(self):
        self.assertIsNone(check(self.cfg,'2352',snap('2352','2371','2354','2328'),MASTER))

    def test_same_business_group_is_blocked(self):
        with self.assertRaisesRegex(ValueError,'EXPOSURE_SAME_BUSINESS_GROUP'):
            check(self.cfg,'2328',snap('2354'),MASTER)

    def test_same_industry_limit(self):
        self.assertIsNone(check(self.cfg,'2353',snap('2357'),MASTER))
        with self.assertRaisesRegex(ValueError,'EXPOSURE_SAME_INDUSTRY'):
            check(self.cfg,'2353',snap('2357','2352'),MASTER)

    def test_unconfirmed_buy_orders_count_as_open(self):
        self.assertEqual(open_symbols(snap('2352',pending=['2371'])),{'2352','2371'})
        with self.assertRaisesRegex(ValueError,'EXPOSURE_MAX_OPEN_POSITIONS'):
            check(self.cfg,'8112',snap('2352','2354',pending=['2371']),MASTER)

    def test_zero_quantity_rows_are_not_open(self):
        s=dict(ai_committed_positions=[dict(symbol='2352',qty=0)])
        self.assertEqual(open_symbols(s),set())

    def test_missing_position_list_fails_closed(self):
        with self.assertRaisesRegex(ValueError,'EXPOSURE_POSITIONS_UNVERIFIED'):
            check(self.cfg,'2352',dict(),MASTER)

    def test_unknown_industry_still_obeys_count_cap(self):
        self.assertIsNone(check(self.cfg,'9999',snap('2352'),MASTER))
        with self.assertRaisesRegex(ValueError,'EXPOSURE_MAX_OPEN_POSITIONS'):
            check(self.cfg,'9999',snap('2352','2371','2354'),MASTER)

    def test_disabled_or_missing_config_applies_no_cap(self):
        with tempfile.TemporaryDirectory() as t:
            self.assertIsNone(load(Path(t)/'missing.json'))
            c=json.loads(CONFIG.read_text(encoding='utf8'));c['enabled']=False
            p=Path(t)/'c.json';p.write_text(json.dumps(c),encoding='utf8')
            self.assertIsNone(load(p))

    def test_invalid_config_is_rejected(self):
        with tempfile.TemporaryDirectory() as t:
            c=json.loads(CONFIG.read_text(encoding='utf8'));c['business_groups']['DUP']=['2317']
            p=Path(t)/'c.json';p.write_text(json.dumps(c),encoding='utf8')
            with self.assertRaisesRegex(ValueError,'INVALID_EXPOSURE_CAPS_CONFIG'):load(p)


if __name__=='__main__':
    unittest.main()
