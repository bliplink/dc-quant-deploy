"""Observe the existing Demo Robot without starting or pausing its workload."""
from datetime import datetime, timedelta, timezone
import json
import re
import subprocess
import time

from check_trial_robot_trade_e2_readonly import (
    MATCH_SOURCES, POSTING_COLUMNS, POSTING_ORDER, tape_fills, trade_posting_events, verify_trade_postings,
)


ROBOT = "dc-saas-robotsvr"
SAFE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
LOCAL = re.compile(r"TRADE_LOCAL_MATCH_RECEIPT location=([A-Za-z0-9_-]+) symbol=\S+ "
                   r"coordinate=(P\d{3})/(\d+)/(\d+) quorumDurable=false rpoRisk=true")
DECODER = json.JSONDecoder()
TRADE_INGRESS_LOGGER = re.compile(r"\(UpdateOrderHandler(?::\d+)?\)")


def utc_now():
    return datetime.now(timezone.utc)


def logs(container, since, until):
    command = ["docker", "logs", "--timestamps", "--since", since.isoformat(), "--until", until.isoformat(), container]
    result = subprocess.run(command, capture_output=True, text=True, errors="replace", check=True, timeout=30)
    return (result.stdout + "\n" + result.stderr).splitlines()


def snapshot(order, trade, since, until):
    quotes, requests, local = set(), set(), set()
    for container in trade:
        for line in logs(container, since, until):
            match = LOCAL.search(line)
            if match:
                location, partition, epoch, sequence = match.groups()
                local.add((location, partition, int(epoch), int(sequence)))
            if ('"ExecType":"Newing"' not in line or "INFO sid:" not in line
                    or not TRADE_INGRESS_LOGGER.search(line)):
                continue
            try:
                report, _ = DECODER.raw_decode(line[line.index("{", line.index("INFO sid:")):])
            except ValueError:
                continue
            location, request = report.get("Location", ""), report.get("ClOrdID", "")
            if not SAFE.fullmatch(location) or not SAFE.fullmatch(request):
                continue
            if report.get("Terminal") == "RobotSvr" and report.get("Side") in {"Buy", "Sell"}:
                quotes.add((location, report["Side"], request))
            elif report.get("Terminal") == "RobotSvr-Tape" and report.get("TimeInForce") == "IOC":
                requests.add((location, request))
    fills = [event for container in order for event in tape_fills(logs(container, since, until))]
    return quotes, requests, local, fills


def timestamp(line):
    value = line.split(' ', 1)[0]
    value = re.sub(r'(\.\d{6})\d*Z$', r'\1+00:00', value).replace('Z', '+00:00')
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError('Docker business evidence needs an explicit timezone')
    return stamp


def traffic_continuity(order, trade, location, since, until, previous_quotes=(),
                       previous_requests=(), previous_executions=()):
    """Observe admitted requests and executions, not optional Robot debug logs.

    These are workload observations, never authority to change a Common role.
    Keep the existing 100-second gap ceiling independently for each stream.
    Repeated reports/retries of the same ID cannot manufacture fresh activity.
    """
    if (not order or not trade or not SAFE.fullmatch(location) or since.tzinfo is None
            or until.tzinfo is None or until <= since):
        raise ValueError('Exact voters, tenant and bounded timezone-aware interval required')
    quotes, requests, fills = {}, {}, {}
    known_quotes = {request for side, request in previous_quotes}
    known_requests, known_executions = set(previous_requests), set(previous_executions)

    def remember(target, key, stamp):
        if since <= stamp < until and (key not in target or stamp < target[key]):
            target[key] = stamp

    for node in trade:
        for line in logs(node, since, until):
            if ('"ExecType":"Newing"' not in line or 'INFO sid:' not in line
                    or not TRADE_INGRESS_LOGGER.search(line)):
                continue
            try:
                report, _ = DECODER.raw_decode(line[line.index('{', line.index('INFO sid:')):])
            except ValueError:
                continue
            if not isinstance(report, dict):
                continue
            request = report.get('ClOrdID', '')
            if report.get('Location') != location or not SAFE.fullmatch(request):
                continue
            if report.get('Terminal') == 'RobotSvr' and report.get('Side') in {'Buy', 'Sell'}:
                if request not in known_quotes:
                    remember(quotes, (report['Side'], request), timestamp(line))
            elif report.get('Terminal') == 'RobotSvr-Tape' and report.get('TimeInForce') == 'IOC':
                if request not in known_requests:
                    remember(requests, request, timestamp(line))
    for node in order:
        for line in logs(node, since, until):
            for tenant, execution in tape_fills([line]):
                if tenant == location and execution not in known_executions:
                    remember(fills, execution, timestamp(line))
    result = dict(scope='REAL_BUSINESS_TRAFFIC_NOT_COMMON_AUTHORITY', location=location,
                  since=since.isoformat(), until=until.isoformat(), streams={})
    for name, events in [('quotes', quotes), ('ioc_requests', requests), ('filled_executions', fills)]:
        ticks = sorted(events.values())
        points = [since, *ticks, until]
        gap = max((b - a).total_seconds() for a, b in zip(points, points[1:]))
        if len(events) < 2 or gap > 100:
            raise RuntimeError(f'Robot {location} lost real {name} continuity '
                               f'(unique={len(events)}, max_gap={gap:.1f}s)')
        result['streams'][name] = dict(unique=len(events), max_gap_seconds=round(gap, 3))
    if {side for side, request in quotes} != {'Buy', 'Sell'}:
        raise RuntimeError('Robot continuity requires actual new quotes on both sides')
    result['tape_execution_ids'] = sorted(fills)
    return result


def running_robot_locations():
    sql = ("SELECT DISTINCT location FROM dc_tenant_robot WHERE enabled=1 "
           "AND runtime_status='RUNNING' AND COALESCE(runtime_owner,'')<>'' "
           "AND last_heartbeat_time>=DATE_SUB(NOW(3),INTERVAL 30 SECOND)")
    command = ["docker", "exec", "dc-saas-mysql", "sh", "-c",
               'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -uroot -N dc -e "$1"', "--", sql]
    result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=25)
    return {row.strip() for row in result.stdout.splitlines() if SAFE.fullmatch(row.strip())}


def wait_traffic(order, trade, since, location=None, local_routes=None, previous_quotes=(), seconds=160,
                 prefer_location=None):
    deadline = time.monotonic() + seconds
    known = {request for _, request in previous_quotes}
    while time.monotonic() < deadline:
        now = utc_now()
        begin = since if location else now - timedelta(seconds=180)
        quotes, requests, local, fills = snapshot(order, trade, begin, now)
        running = running_robot_locations()
        candidates = [location] if location else sorted(
            {tenant for tenant, _ in fills if tenant in running},
            key=lambda tenant: (prefer_location is not None and not prefer_location(tenant), tenant))
        for tenant in candidates:
            if tenant not in running:
                continue
            fresh_quotes = sorted((side, request) for t, side, request in quotes if t == tenant and request not in known)
            fresh_requests = sorted(r for t, r in requests if t == tenant)
            tape = [exec_id for t, exec_id in fills if t == tenant]
            if len(tape) != len(set(tape)):
                raise RuntimeError(f"Duplicate Tape execution for Robot {tenant}")
            commits = sorted((part, epoch, seq) for t, part, epoch, seq in local
                             if t == tenant and local_routes and local_routes.get(part, {}).get("epoch") == epoch)
            if fresh_quotes and tape and (commits and fresh_requests if local_routes else True):
                return {"location": tenant, "since": begin.isoformat(), "until": now.isoformat(),
                        "quote_requests": fresh_quotes, "tape_requests": fresh_requests,
                        "tape_execution_ids": tape, "local_trade_commits": commits}
        time.sleep(4)
    message = "Robot did not produce fresh quote requests and certified execution evidence in this phase"
    if location and SAFE.fullmatch(location):
        sql = ("SELECT runtime_status,COALESCE(last_error_code,''),open_order_count,"
               "CASE WHEN last_error_message LIKE '%ORDER_COMMON_CERTIFIED_PARTITION_BUSINESS_DENIED%' "
               "THEN 'ORDER_COMMON_CERTIFIED_PARTITION_BUSINESS_DENIED' ELSE '' END "
               f"FROM dc_tenant_robot WHERE location='{location}' AND security_id='BTCUSDT' ORDER BY robot_id")
        try:
            result = subprocess.run(["docker", "exec", "dc-saas-mysql", "sh", "-c",
                'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -uroot -N dc -e "$1"', "--", sql],
                capture_output=True, text=True, timeout=8, check=True)
            message += f" for {location} (status, code, open orders, Common denial: {result.stdout.strip()!r})"
        except (OSError, subprocess.SubprocessError):
            pass
    raise RuntimeError(message)


def require_posting_pairs(traffic):
    location = traffic["location"]
    execution_ids = traffic["tape_execution_ids"]
    commits = {tuple(row) for row in traffic["local_trade_commits"]}
    if not SAFE.fullmatch(location) or not all(SAFE.fullmatch(exec_id) for exec_id in execution_ids):
        raise RuntimeError("Unexpected Robot settlement identity")
    requested = ",".join("'" + value + "'" for value in execution_ids) or "''"
    if not all(re.fullmatch(r"P[0-9]{3}", part) and type(epoch) is int and type(seq) is int
               and epoch >= 2 and seq > 0 for part, epoch, seq in commits):
        raise RuntimeError("Unexpected Robot settlement WAL position")
    positions = ",".join(f"('{part}',{epoch},{seq})" for part, epoch, seq in sorted(commits)) or "('',0,0)"
    sql = ("WITH selected AS (SELECT DISTINCT partition_id,source_epoch,journal_seq "
           "FROM dc_trade_projection_mutation "
           f"WHERE location='{location}' AND entity_type='POSTING' AND source_type IN {MATCH_SOURCES} "
           f"AND (JSON_UNQUOTE(JSON_EXTRACT(payload,'$.sourceID')) IN ({requested}) "
           f"OR (partition_id,source_epoch,journal_seq) IN ({positions}))) "
           f"SELECT {POSTING_COLUMNS} FROM dc_trade_projection_mutation m JOIN selected "
           "USING (partition_id,source_epoch,journal_seq) "
           f"WHERE m.entity_type IN ('POSTING','DEDUPE_RESULT') AND m.source_type IN {MATCH_SOURCES} "
           f"ORDER BY {POSTING_ORDER}")
    command = ["docker", "exec", "dc-saas-mysql", "sh", "-c",
               'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -uroot -N dc -e "$1"', "--", sql]
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=25)
        coordinates, ids, events = set(), [], []
        for (part, epoch, seq, event, source, tenant), mutations in trade_posting_events(result.stdout.splitlines()):
            if tenant != location:
                raise RuntimeError("Robot settlement belongs to a different tenant")
            pairs, _ = verify_trade_postings(source, tenant, mutations)
            for pair in pairs:
                requested_ids = [execution for execution in pair if execution in execution_ids]
                if requested_ids or (part, epoch, seq) in commits:
                    coordinates.add((part, epoch, seq))
                    ids.extend(requested_ids)
                    events.append(event)
        if commits <= coordinates and sorted(execution_ids) == sorted(ids):
            return sorted(events)
        time.sleep(3)
    raise RuntimeError("Robot executions did not converge to complete postings at their original Trade coordinates")
