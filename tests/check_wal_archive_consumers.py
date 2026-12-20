#!/usr/bin/env python3
"""Run the pinned services' read-only SQL against isolated projection fixtures."""
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import sys


def verify(root, service):
    trade = service == "trade"
    source = root / service / "src/main/java/com/app/dc/service/state" / (service.title() + "ArchiveConsumers.java")
    expression = source.read_text().split("static final String SQL =", 1)[1].split(";", 1)[0]
    sql = "".join(json.loads(token) for token in re.findall(r'"[^"]*"', expression))
    parameters = ("P017", 2, 4) + ((2,) if trade else ()) + (2, 3, 3)
    events = "dc_" + service + "_projection_event"
    mark = "dc_" + service + "_projection_watermark"
    funds = "dc_trade_financial_readmodel_cursor"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(f"""
            CREATE TABLE {events}(partition_id TEXT,source_epoch INT,journal_seq INT,event_id TEXT,
                UNIQUE(partition_id,source_epoch,journal_seq));
            CREATE TABLE {mark}(partition_id TEXT PRIMARY KEY,source_epoch INT,journal_seq INT,event_id TEXT);
            CREATE TABLE {funds}(partition_id TEXT PRIMARY KEY,source_epoch INT,journal_seq INT);
            INSERT INTO {events} VALUES ('P017',2,1,'a'),('P017',2,2,'b'),('P017',2,3,'c'),
                ('P017',4,1,'d'),('P017',4,2,'e'),('P018',2,2,'b2');
            INSERT INTO {mark} VALUES('P017',4,2,'e');
            INSERT INTO {funds} VALUES('P017',4,1);
        """)
        invalid = [
            f"DELETE FROM {events} WHERE journal_seq=2 AND source_epoch=2 AND partition_id='P017'",
            f"DELETE FROM {mark}",
            f"UPDATE {mark} SET event_id='wrong'",
            f"UPDATE {mark} SET source_epoch=2,journal_seq=3,event_id='c'",
            f"DELETE FROM {events} WHERE event_id='e'",
            f"INSERT INTO {events} VALUES('P017',6,1,'g'); UPDATE {mark} SET source_epoch=6,journal_seq=1,event_id='g'",
            f"INSERT INTO {events} VALUES ('P017',2,4,'extra')",
            f"DELETE FROM {events} WHERE event_id='a'; INSERT INTO {events} VALUES ('P017',2,0,'bad')",
        ]
        if trade:
            invalid.extend([
                f"DELETE FROM {funds}",
                f"UPDATE {funds} SET source_epoch=2,journal_seq=3",
                f"UPDATE {mark} SET journal_seq=1,event_id='d'; UPDATE {funds} SET journal_seq=2",
                f"DELETE FROM {events} WHERE event_id='d'",
            ])
        if db.execute(sql, parameters).fetchall() != [(4,)]:
            raise ValueError(f"{service} did not confirm the complete retired prefix and later cursor")
        for change in invalid:
            db.execute("BEGIN")
            for statement in change.split(";"):
                db.execute(statement)
            if db.execute(sql, parameters).fetchall():
                raise ValueError(f"{service} accepted an unsafe archive cursor after {change}")
            db.rollback()
        print(f"{service} WAL coverage verified, {len(invalid)} unsafe cursors withheld")


if __name__ == "__main__":
    for kind in ("order", "trade"):
        verify(Path(sys.argv[1]), kind)
