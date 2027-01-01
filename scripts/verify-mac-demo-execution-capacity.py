#!/usr/bin/env python3
"""Measure fixed-rate signed Demo orders through authenticated execution push."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import sys
from threading import Event, Lock, Thread
import time


HERE = Path(__file__).resolve().parent
CANCEL = runpy.run_path(str(HERE / 'verify-mac-demo-order-cancel-capacity.py'))
CAPACITY, MEASURE = CANCEL['CAPACITY'], CANCEL['MEASURE']
SYMBOL, QUANTITY, PRICE = 'BTC004USDT', Decimal('0.001'), '90010'
FUNDING = Decimal('100000')


def execution_reports(payload):
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return []
    if isinstance(payload, list):
        return [report for item in payload for report in execution_reports(item)]
    if isinstance(payload, dict) and payload.get('ExecType') == 'Trade' and payload.get('ExecID'):
        return [payload]
    return []


def signed_trader(location, run, index, accounts, symbol=SYMBOL):
    from opentradingcore import OpenTradingCoreClient
    trader = CANCEL['new_trader'](location, symbol, 'TRADE', run, index, funding_amount=FUNDING)
    issued = CANCEL['api']('LoginSvr', 'updateApiKey', {
        'cid': 'EXEC_KEY_' + run + str(index), 'label': 'execution-capacity-' + run,
        'type': 'trade'}, trader[2])
    # Keep credentials only in this process, never in reports or console output.
    account = {'trader': trader, 'key': issued['api_key'], 'client': None, 'order_attempted': False, 'symbol': symbol}
    accounts.append(account)
    client = OpenTradingCoreClient.from_api_key(
        base_url=CANCEL['URL'].rsplit('/httpapi/', 1)[0], location=location,
        api_key=issued['api_key'], api_secret=issued['secret_key'], timeout=8)
    account['client'] = client
    session = client.login(mode='trader')
    if session.user_id != trader[1] or session.client_type != 'API':
        raise RuntimeError('Signed benchmark identity mismatch')
    return client


def receipt_accounting(rows):
    # A pre-admission refusal must have neither a fill nor an order in SQL.
    busy = {r['client_order_id'] for r in rows if r.get('outcome') == 'ORDER_BUSY_RETRYABLE'}
    return {
        'pre_admission_busy': len(busy),
        'busy_client_ids_with_fills': [r['client_order_id'] for r in rows
                                       if r['client_order_id'] in busy and r.get('execution_id')],
        'missing_final_client_ids': [r['client_order_id'] for r in rows
                                     if r['client_order_id'] not in busy and not r.get('execution_id')],
    }


def projected_orders(location, run):
    # The execution table has no order_id index. Aggregate this tenant once
    # before joining, including orders with zero executions (e.g. cancel probes).
    if not re.fullmatch(r'[A-Z0-9]{6}', location) or not re.fullmatch(r'[A-Za-z0-9]{1,32}', run):
        raise ValueError('Unexpected execution benchmark scope')
    return CANCEL['PRODUCT']['readonly_sql'](
        'SELECT o.clord_id,o.ord_status,COALESCE(e.fills,0),COALESCE(e.qty,0),o.security_id,o.market_indicator '
        'FROM dc_orders o LEFT JOIN ('
        'SELECT location,order_id,COUNT(exec_id) fills,SUM(last_qty) qty FROM dc_orders_execorders '
        f"WHERE location='{location}' GROUP BY location,order_id) e "
        'ON e.location=o.location AND e.order_id=o.order_id '
        f"WHERE o.location='{location}' AND o.clord_id LIKE 'T554EXEC-{run}-%' "
        f"AND o.clord_id<>'T554EXEC-{run}-MAKER'")


def summary_ms(records, field):
    values = sorted(row[field] for row in records if field in row)
    return {'samples': len(values), **{label: MEASURE['percentile'](values, fraction)
            for label, fraction in [('p50', .5), ('p95', .95), ('p99', .99), ('p99_9', .999)]}}


def error_status(error):
    code = re.search(r'code=([A-Za-z0-9_-]+)', str(error))
    return {'type': type(error).__name__, 'code': code[1] if code else None}


def cancel_remaining_benchmark_orders(client, trader, symbol, run):
    deadline = time.monotonic() + 90
    prefix = 'T554EXEC-' + run + '-'
    while True:
        try:
            rows = CANCEL['open_orders'](trader, symbol)
            if not rows:
                return
            orders = [(row.get('ClOrdID') or row.get('ClOrderID') or row.get('clOrdID'), row)
                      for row in rows]
            if any(not isinstance(key, str) or not key.startswith(prefix) for key, row in orders):
                raise ValueError('Unexpected order outside this benchmark run')
            for key, row in orders:
                if row.get('OrdStatus') != 'Pending_Cancel':
                    client.cancel_order(symbol, row['OrderID'], clord_id=key + '-CANCEL')
                CANCEL['await_order'](trader, symbol, key, False)
        except ValueError:
            raise
        except Exception:
            if time.monotonic() >= deadline:
                raise
            # A timeout may follow a durable cancellation. Read the live book before resubmitting.
            time.sleep(1)
            continue
        if time.monotonic() >= deadline:
            if CANCEL['open_orders'](trader, symbol):
                raise RuntimeError('Remaining own orders after normal cancellation')
            return


def cleanup_accounts(accounts, location, run, report, refresh_credentials=False):
    for account in accounts:
        client, trader = account['client'], account['trader']
        symbol = account.get('symbol', SYMBOL)
        if client is not None:
            if refresh_credentials:
                try:
                    client.login(mode='trader')
                except Exception as error:
                    report.setdefault('cleanup_errors', []).append(error_status(error))
            try:
                client.close_stream(channel='private')
            except Exception as error:
                report.setdefault('cleanup_errors', []).append(error_status(error))
            if account['order_attempted']:
                try:
                    scoped_trader = (location, trader[1], client.session.token)
                    cancel_remaining_benchmark_orders(client, scoped_trader, symbol, run)
                except Exception as error:
                    report.setdefault('cleanup_errors', []).append(error_status(error))
        try:
            removed = CANCEL['PRODUCT']['call'](CANCEL['URL'], 'LoginSvr', 'deleteApiKey', {
                'cid': 'EXEC_KEY_DELETE_' + run, 'api_key': account['key']}, trader[2])
            if removed.get('code') != 0:
                report.setdefault('cleanup_errors', []).append('TRADER_KEY_REVOKE_UNCONFIRMED')
        except Exception as error:
            report.setdefault('cleanup_errors', []).append(error_status(error))


def run_window(root, rate, seconds, run, report, *, qualified_common_images=None):
    gate = {"qualified_common_images": qualified_common_images} if qualified_common_images else {}
    stop, changed = Event(), Event()
    guard = Lock()
    accounts, records, seen, stream_errors = [], {}, set(), []
    receiver = None
    with CANCEL['controlled_products'](run, report) as (location, products):
        if ('TRADE', SYMBOL) not in products:
            raise RuntimeError('Expected the funded controlled-price product')
        report.update(location=location, symbol=SYMBOL, quantity=str(QUANTITY), price=PRICE,
                      funding_per_account=str(FUNDING))
        try:
            report['background_robots_at_admission'] = CAPACITY['demo_tenants']()
            report['stage'] = 'SIGNED_MAKER_LOGIN'
            maker = signed_trader(location, run, 0, accounts)
            report['stage'] = 'SIGNED_TAKER_LOGIN'
            taker = signed_trader(location, run, 1, accounts)
            websocket_port = CAPACITY['FRESH']['env_pairs'](root / 'demo.env')['GW_WEBSOCKET_PORT']
            report['stage'] = 'PRIVATE_STREAM_CONNECT'
            taker.connect_stream('private', gateway_base_url='http://127.0.0.1:' + websocket_port)
            report['stage'] = 'PRIVATE_STREAM_SUBSCRIBE'
            taker.subscribe_executions(SYMBOL)

            def receive():
                from websocket import WebSocketTimeoutException
                while not stop.is_set():
                    try:
                        for event in taker.events(channel='private'):
                            received = time.monotonic_ns()
                            if stop.is_set():
                                return
                            for execution in execution_reports(event['data']):
                                client_id = execution.get('ClOrdID')
                                with guard:
                                    row = records.get(client_id)
                                    if row is None or execution.get('OrdStatus') != 'Filled':
                                        continue
                                    if execution.get('Location') != location or Decimal(str(execution.get('LastQty', '0'))) != QUANTITY:
                                        stream_errors.append('EXECUTION_IDENTITY_OR_QUANTITY_MISMATCH')
                                        continue
                                    identity = (client_id, execution['ExecID'])
                                    if identity in seen or 'execution_id' in row:
                                        stream_errors.append('DUPLICATE_FINAL_EXECUTION')
                                        continue
                                    seen.add(identity)
                                    row.update(execution_id=execution['ExecID'],
                                               received_ns=received,
                                               client_fill_ms=round((received - row['started_ns']) / 1e6, 3),
                                               scheduled_fill_ms=round((received - row['scheduled_ns']) / 1e6, 3),
                                               settlement_durability=execution.get('TradeSettlementDurability'),
                                               settlement_rpo_risk=execution.get('TradeSettlementRpoRisk'))
                                changed.set()
                    except WebSocketTimeoutException:
                        continue
                    except Exception as error:
                        if not stop.is_set():
                            stream_errors.append(type(error).__name__)
                        return

            receiver = Thread(target=receive, name='demo-execution-push', daemon=True)
            receiver.start()
            planned = int(rate * seconds)
            maker_id = 'T554EXEC-' + run + '-MAKER'
            report['stage'] = 'MAKER_PLACEMENT'
            accounts[0]['order_attempted'] = True
            maker.place_limit_order(SYMBOL, 'SELL', str(QUANTITY * (planned + 1)), PRICE, clord_id=maker_id)
            maker_trader = (location, maker.session.user_id, maker.session.token)
            CANCEL['await_order'](maker_trader, SYMBOL, maker_id, True)
            control_before = CAPACITY['require_strict_demo'](root, **gate)
            report['control_generation_before'] = control_before
            report['from'] = datetime.now(timezone.utc).isoformat()
            report['stage'] = 'FIXED_RATE_WINDOW'
            accounts[1]['order_attempted'] = True
            report['offered_until'] = (datetime.fromisoformat(report['from'])
                                       + timedelta(seconds=seconds)).isoformat()
            begun = time.monotonic_ns()
            pending = set()
            dropped = 0

            def submit(client_id, scheduled):
                started = time.monotonic_ns()
                with guard:
                    records[client_id] = {'client_order_id': client_id, 'scheduled_ns': scheduled,
                                          'started_ns': started,
                                          'dispatch_delay_ms': round((started - scheduled) / 1e6, 3)}
                outcome = 'ACKNOWLEDGED'
                error_code = None
                try:
                    taker.call('OrderSvr', 'placeOrder', {
                        'Location': location, 'UserID': taker.session.user_id, 'SecurityID': SYMBOL,
                        'MarketIndicator': '4', 'OCType': 'OPEN', 'Side': 'Buy', 'OrdType': 'Limit',
                        'TimeInForce': 'IOC', 'OrderQty': str(QUANTITY), 'Price': PRICE,
                        'ClOrdID': client_id, 'Terminal': 'API', 'AlgoName': 'cross', 'Demo': '0'},
                        routing_key=location + '\x1f4\x1f' + SYMBOL)
                except Exception as error:
                    outcome = type(error).__name__
                    error_code = error_status(error)['code']
                finished = time.monotonic_ns()
                with guard:
                    records[client_id].update(outcome=outcome, error_code=error_code,
                                              ack_ms=round((finished - started) / 1e6, 3))

            with MEASURE['sample_resources'](root.name) as samples, ThreadPoolExecutor(max_workers=16) as clients:
                for index in range(planned):
                    scheduled = begun + round(index / rate * 1e9)
                    time.sleep(max(0, (scheduled - time.monotonic_ns()) / 1e9))
                    completed = {future for future in pending if future.done()}
                    for future in completed:
                        future.result()
                    pending.difference_update(completed)
                    if len(pending) == 16 or time.monotonic_ns() >= begun + seconds * 1e9:
                        dropped += 1
                        continue
                    client_id = 'T554EXEC-' + run + '-' + str(index)
                    pending.add(clients.submit(submit, client_id, scheduled))
                for future in pending:
                    future.result()
                time.sleep(max(0, (begun + seconds * 1e9 - time.monotonic_ns()) / 1e9))
                report['until'] = datetime.now(timezone.utc).isoformat()
                report['load_duration_seconds'] = round((time.monotonic_ns() - begun) / 1e9, 6)
                report['resource_samples'] = samples
            # Drain a bounded tail separately from the fixed offered-load window.
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                with guard:
                    complete = len(seen) == len(records)
                if complete or stream_errors:
                    break
                changed.wait(.1)
                changed.clear()
            with guard:
                report['orders'] = [dict(row) for row in records.values()]
            report['fills_inside_offered_window'] = sum(
                row.get('received_ns', float('inf')) <= begun + seconds * 1e9
                for row in report['orders'])
            report.update(scheduler_drops=dropped, stream_errors=list(stream_errors),
                          planned_orders=planned, measurement_complete=True)
            report['control_generation_after'] = CAPACITY['require_strict_demo'](root, check_space=False, **gate)
            report['control_stable'] = report['control_generation_after'] == control_before
        finally:
            stop.set()
            cleanup_accounts(accounts, location, run, report)
            if receiver is not None:
                receiver.join(timeout=5)
            if records and 'orders' not in report:
                with guard:
                    report['orders'] = [dict(row) for row in records.values()]


def run_tcp_window(root, rate, seconds, run, report, *, qualified_common_images=None):
    gate = {"qualified_common_images": qualified_common_images} if qualified_common_images else {}
    native = runpy.run_path(str(HERE / 'mac-demo-native-tcp.py'))
    accounts = []
    with CANCEL['controlled_products'](run, report) as (location, products):
        if ('TRADE', SYMBOL) not in products:
            raise RuntimeError('Expected the funded controlled-price product')
        report.update(location=location, symbol=SYMBOL, quantity=str(QUANTITY), price=PRICE,
                      funding_per_account=str(FUNDING))
        try:
            report['background_robots_at_admission'] = CAPACITY['demo_tenants']()
            maker = signed_trader(location, run, 0, accounts)
            taker = signed_trader(location, run, 1, accounts)
            planned = int(rate * seconds)
            maker_id = 'T554EXEC-' + run + '-MAKER'
            report['stage'] = 'MAKER_PLACEMENT'
            accounts[0]['order_attempted'] = True
            maker.place_limit_order(SYMBOL, 'SELL', str(QUANTITY * (planned + 1)), PRICE, clord_id=maker_id)
            CANCEL['await_order']((location, maker.session.user_id, maker.session.token), SYMBOL, maker_id, True)
            control_before = CAPACITY['require_strict_demo'](root, **gate)
            report['control_generation_before'] = control_before
            report['stage'] = 'NATIVE_TCP_FIXED_RATE_WINDOW'
            accounts[1]['order_attempted'] = True
            config = {'location': location, 'user_id': taker.session.user_id, 'token': taker.session.token,
                      'symbol': SYMBOL, 'quantity': str(QUANTITY), 'price': PRICE,
                      'port': int(CAPACITY['FRESH']['env_pairs'](root / 'demo.env')['GW_TCP_PORT']),
                      'run': run, 'rate': rate, 'seconds': seconds}
            work = Path(report['native_client_artifact'])
            with MEASURE['sample_resources'](root.name) as samples:
                measured = native['run'](work, config)
            report.update(measured)
            report['resource_samples'] = samples
            report['resource_sampling_scope'] = 'Native connection, offered window and bounded tail. Native timestamps delimit the offered window.'
            report['control_generation_after'] = CAPACITY['require_strict_demo'](root, check_space=False, **gate)
            report['control_stable'] = report['control_generation_after'] == control_before
        finally:
            cleanup_accounts(accounts, location, run, report, refresh_credentials=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('generation', type=Path)
    parser.add_argument('--rate', type=float, default=1)
    parser.add_argument('--seconds', type=int, default=60)
    parser.add_argument('--transport', choices=('http', 'tcp'), default='http')
    parser.add_argument("--qualified-common-images", type=Path,
                        help="Exact fully qualified Common-only overlay inventory for the current four voters")
    args = parser.parse_args()
    gate = {"qualified_common_images": args.qualified_common_images} if args.qualified_common_images else {}
    if not 0 < args.rate <= 100 or not 60 <= args.seconds <= 300 or args.rate * args.seconds > 6000:
        parser.error('Use more than 0 and at most 100 orders/s, 60–300 seconds, at most 6000 planned orders')
    os.umask(0o077)
    root = args.generation.resolve(strict=True)
    sdk = Path(os.environ.get('MAC_DEMO_SDK_ROOT', str(HERE.parent / '.work/fresh-fullflow-20261021/sdk019/deployed-install')))
    sys.path.insert(0, str(sdk))
    try:
        from websocket import WebSocketTimeoutException  # noqa: F401
    except ImportError:
        parser.error('Install the deployed SDK realtime extra before creating benchmark tenants')
    CAPACITY['require_strict_demo'](root, **gate)
    settlement_admission=CAPACITY['require_robot_settlements_ready'](root)
    run = secrets.token_hex(4)
    output = root / ('execution-capacity-' + run + '.json')
    report = {'generation': root.name, 'common_release': CAPACITY['common_release_identity'](root, **gate),
              'measurement_source_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              'scope': 'Single tenant/product hotspot, signed HTTP submission to authenticated WebSocket final execution receipt',
              'arrival_model': 'Fixed scheduled rate, at most 16 outstanding HTTP requests, no mutation retries',
              'target_orders_per_second': args.rate, 'target_seconds': args.seconds, 'passed': False}
    report['transport'] = args.transport
    report['background_settlement_admission']=settlement_admission
    if args.transport == 'tcp':
        native = runpy.run_path(str(HERE / 'mac-demo-native-tcp.py'))
        native_work = native['prepare'](root)
        report.update(scope='Single tenant/product hotspot, native GateWayApi TCP submission and authenticated native TCP final execution receipt',
                      arrival_model='Fixed scheduled rate, at most 16 outstanding native TCP requests, no mutation retries',
                      native_client_artifact=str(native_work),
                      native_wrapper_sha256=hashlib.sha256((HERE / 'mac-demo-native-tcp.py').read_bytes()).hexdigest(),
                      native_client_identity=json.loads((native_work / 'identity.json').read_text()),
                      setup_transport='Account creation, signed login and maker setup use existing HTTP API outside the measured window')
    try:
        with (root.parent / '.mac-demo-fresh.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            window = run_tcp_window if args.transport == 'tcp' else run_window
            window(root, args.rate, args.seconds, run, report, **gate)
            rows = report.get('orders', [])
            report['responses'] = dict(Counter(row.get('outcome', 'NO_RESPONSE') for row in rows))
            for field in ['ack_ms', 'client_fill_ms', 'scheduled_fill_ms', 'dispatch_delay_ms']:
                report[field] = summary_ms(rows, field)
            report.update(receipt_accounting(rows))
            expected = {row['client_order_id'] for row in rows if row.get('outcome') != 'ORDER_BUSY_RETRYABLE'}
            deadline = time.monotonic() + 30
            while True:
                projected = projected_orders(report['location'], run)
                consistent = (len(projected) == len(expected)
                              and {row[0] for row in projected} == expected
                              and all(row[1] == 'Filled' and int(row[2]) == 1
                                      and Decimal(row[3]) == QUANTITY and row[4:] == [SYMBOL, '4']
                                      for row in projected))
                if consistent or time.monotonic() >= deadline:
                    break
                time.sleep(.5)
            report['projection'] = {'consistent': consistent, 'rows': [row[:4] for row in projected]}
            financial_code, financial, checks = CAPACITY['reconcile_financial_cursor']()
            report.update(financial_cursor=financial, financial_cursor_checks=checks)
            report['passed'] = (report.get('measurement_complete') is True and report['control_stable']
                                and len(rows) == report['planned_orders'] and report['scheduler_drops'] == 0
                                and report['responses'] == {'ACKNOWLEDGED': len(rows)}
                                and not report['missing_final_client_ids'] and not report['busy_client_ids_with_fills']
                                and not report['stream_errors']
                                and not report.get('cleanup_errors') and consistent and financial_code == 0)
    except Exception as error:
        report['failure_type'] = type(error).__name__
        report['failure_status'] = error_status(error)
    finally:
        report['finished_at'] = datetime.now(timezone.utc).isoformat()
        with output.open('x') as evidence:
            json.dump(report, evidence, indent=2)
            evidence.write('\n')
    print(('PASS' if report['passed'] else 'NO_GO') + ' ' + str(output), flush=True)
    if not report['passed']:
        sys.exit(2)


if __name__ == '__main__':
    main()
