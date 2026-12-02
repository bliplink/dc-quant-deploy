import runpy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch


sys.path.insert(0, str(Path(__file__).resolve().parent))
TRAFFIC = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/mac-demo-robot-traffic.py'))
WAIT = TRAFFIC['wait_traffic']
NOW = datetime(2026, 11, 14, 1, 48, tzinfo=timezone.utc)


class RealRobotContinuityTest(unittest.TestCase):
    def lines(self, ticks=(2, 12, 22), reuse=False, tenant='ABC123', both_sides=True):
        ingress, executions = [], []
        for index, seconds in enumerate(ticks):
            identifier = 0 if reuse else index
            stamp = (NOW + timedelta(seconds=seconds)).isoformat()
            for side in (['Buy', 'Sell'] if both_sides else ['Buy']):
                row = dict(ExecType='Newing', Location=tenant, ClOrdID=f'q-{side}-{identifier}',
                           Terminal='RobotSvr', Side=side)
                ingress.append(stamp + ' INFO sid:null,' + json.dumps(row, separators=(',', ':'))
                               + ' (UpdateOrderHandler)')
            row = dict(ExecType='Newing', Location=tenant, ClOrdID=f't-{identifier}',
                       Terminal='RobotSvr-Tape', TimeInForce='IOC')
            ingress.append(stamp + ' INFO sid:null,' + json.dumps(row, separators=(',', ':'))
                           + ' (UpdateOrderHandler:123)')
            row.update(ExecType='Trade', OrdStatus='Filled', ExecID=f'e-{identifier}')
            executions.append(stamp + ' INFO publish dc.order.trade.BTCUSDT.' + tenant + ','
                              + json.dumps([row], separators=(',', ':')))
        return ingress, executions

    def observe(self, ingress, executions, seconds=30, **previous):
        function = TRAFFIC['traffic_continuity']
        # Both replicas may observe one request. This must not double its count.
        with patch.dict(function.__globals__, logs=lambda node, *_:
                        executions if node == 'order' else ingress):
            return function(['order'], ['trade-a', 'trade-b'], 'ABC123', NOW,
                            NOW + timedelta(seconds=seconds), **previous)

    def test_real_traffic_works_without_optional_robot_phase_logging(self):
        proof = self.observe(*self.lines())
        self.assertEqual(6, proof['streams']['quotes']['unique'])
        self.assertEqual(3, proof['streams']['ioc_requests']['unique'])
        self.assertEqual(3, proof['streams']['filled_executions']['unique'])
        self.assertEqual(10, proof['streams']['quotes']['max_gap_seconds'])

    def test_retries_of_one_request_cannot_manufacture_activity(self):
        with self.assertRaisesRegex(RuntimeError, 'ioc_requests continuity'):
            self.observe(*self.lines(reuse=True))

    def test_replayed_baseline_quotes_and_executions_cannot_pass_as_fresh(self):
        for previous in (dict(previous_quotes=[(side, f'q-{side}-{i}') for side in ['Buy', 'Sell']
                                              for i in range(3)]),
                         dict(previous_requests=[f't-{i}' for i in range(3)]),
                         dict(previous_executions=[f'e-{i}' for i in range(3)])):
            with self.subTest(previous=previous), self.assertRaises(RuntimeError):
                self.observe(*self.lines(), **previous)

    def test_large_silent_gap_still_rejects_real_early_trades(self):
        with self.assertRaisesRegex(RuntimeError, 'max_gap=178.0s'):
            self.observe(*self.lines(), seconds=200)

    def test_stale_or_wrong_tenant_logs_cannot_pass(self):
        for kwargs in (dict(ticks=(-30, -20, -10)), dict(tenant='OTHER')):
            with self.subTest(kwargs=kwargs), self.assertRaises(RuntimeError):
                self.observe(*self.lines(**kwargs))

    def test_loop_markers_or_requests_without_fills_cannot_pass(self):
        ingress, _ = self.lines()
        with self.assertRaisesRegex(RuntimeError, 'filled_executions continuity'):
            self.observe(ingress, [NOW.isoformat() + ' ROBOT_T420_PHASE phase=BEGIN location=ABC123'])

    def test_both_quote_sides_are_required(self):
        with self.assertRaisesRegex(RuntimeError, 'both sides'):
            self.observe(*self.lines(both_sides=False))


class RobotTrafficSelectionTest(unittest.TestCase):
    def test_fault_traffic_accepts_current_and_historical_logger_layouts(self):
        for logger in ('UpdateOrderHandler', 'UpdateOrderHandler:123'):
            with self.subTest(logger=logger):
                messages = [
                    dict(ExecType='Newing', Location='ABC123', ClOrdID='quote-1',
                         Terminal='RobotSvr', Side='Buy'),
                    dict(ExecType='Newing', Location='ABC123', ClOrdID='tape-1',
                         Terminal='RobotSvr-Tape', TimeInForce='IOC')]
                lines = ['INFO sid:null,' + json.dumps(row, separators=(',', ':'))
                         + ' (' + logger + ')' for row in messages]
                snapshot = TRAFFIC['snapshot']
                with patch.dict(snapshot.__globals__, logs=Mock(return_value=lines)):
                    quotes, requests, _, _ = snapshot([], ['trade'], NOW, NOW)
                self.assertEqual({('ABC123', 'Buy', 'quote-1')}, quotes)
                self.assertEqual({('ABC123', 'tape-1')}, requests)

    def test_other_logger_cannot_supply_trade_ingress_evidence(self):
        row = dict(ExecType='Newing', Location='ABC123', ClOrdID='quote-1',
                   Terminal='RobotSvr', Side='Buy')
        line = 'INFO sid:null,' + json.dumps(row, separators=(',', ':')) + ' (OtherHandler:123)'
        snapshot = TRAFFIC['snapshot']
        with patch.dict(snapshot.__globals__, logs=Mock(return_value=[line])):
            quotes, requests, _, _ = snapshot([], ['trade'], NOW, NOW)
        self.assertFalse(quotes)
        self.assertFalse(requests)

    @staticmethod
    def traffic():
        return ({('STOPPED', 'Buy', 'old-quote'), ('LIVE', 'Buy', 'live-quote')},
                {('STOPPED', 'old-tape'), ('LIVE', 'live-tape')}, set(),
                [('STOPPED', 'old-fill'), ('LIVE', 'live-fill')])

    def test_stopped_robot_with_recent_logs_cannot_win_fault_target_preference(self):
        with patch.dict(WAIT.__globals__, snapshot=Mock(return_value=self.traffic()),
                        running_robot_locations=Mock(return_value={'LIVE'}),
                        utc_now=Mock(return_value=NOW)):
            observed = WAIT([], [], NOW, prefer_location=lambda tenant: tenant == 'STOPPED')
        self.assertEqual('LIVE', observed['location'])
        self.assertEqual(['live-fill'], observed['tape_execution_ids'])

    def test_runtime_membership_is_refreshed_while_waiting_for_a_live_candidate(self):
        running = Mock(side_effect=[set(), {'LIVE'}])
        with patch.dict(WAIT.__globals__, snapshot=Mock(return_value=self.traffic()),
                        running_robot_locations=running, utc_now=Mock(return_value=NOW)), \
                patch.object(TRAFFIC['time'], 'sleep') as sleep:
            observed = WAIT([], [], NOW)
        self.assertEqual('LIVE', observed['location'])
        self.assertEqual(2, running.call_count)
        sleep.assert_called_once_with(4)

    def test_explicit_stopped_robot_cannot_pass_using_its_historical_fills(self):
        with patch.dict(WAIT.__globals__, snapshot=Mock(return_value=self.traffic()),
                        running_robot_locations=Mock(return_value={'LIVE'}),
                        utc_now=Mock(return_value=NOW)), \
                patch.object(TRAFFIC['time'], 'monotonic', side_effect=[0, 0, 2]), \
                patch.object(TRAFFIC['time'], 'sleep'), \
                patch.object(TRAFFIC['subprocess'], 'run', return_value=Mock(stdout='STOPPED')):
            with self.assertRaisesRegex(RuntimeError, 'did not produce fresh'):
                WAIT([], [], NOW, location='STOPPED', seconds=1)


if __name__ == '__main__':
    unittest.main()
