import unittest

from check_trial_robot_trade_e2_readonly import MATCH_GROUP, MATCH_PAIR, verify_trade_postings


def settlement(executions):
    mutations = []
    index = 0
    for side, (execution, pnl) in enumerate(executions):
        maker = side % 2 == 0
        user = f"user-{side}"
        report = {"ExecID": execution, "SecurityID": "BTCUSDT", "Location": "DEMO01",
                  "UserID": user, "LastQty": "0.01", "LastPx": "100", "Maker": maker,
                  "Side": "Buy" if maker else "Sell", "OCType": "CLOSE" if pnl else "OPEN"}
        posting = {"sourceID": execution, "type": "3", "amount": "0.01", "location": "DEMO01",
                   "userID": user, "securityID": "BTCUSDT", "source": "Trade"}
        mutations.append((index + 3, "POSTING", posting))
        if pnl:
            mutations.append((index + 4, "POSTING", dict(posting, type="4", amount=pnl)))
        result = {"code": 0, "info1": "0.01", "info2": pnl or "0"}
        mutations.append((index + 4 + bool(pnl), "DEDUPE_RESULT", {"report": report, "result": result}))
        index += 5 + bool(pnl)
    return mutations


class TradePostingAuditTest(unittest.TestCase):
    def test_multi_match_batch_accepts_variable_width_executions(self):
        rows = settlement([("m1", "0.25"), ("t1", "-0.5"), ("m2", None), ("t2", "0.125")])
        self.assertEqual(([('m1', 't1'), ('m2', 't2')], 3),
                         verify_trade_postings(MATCH_GROUP, "DEMO01", rows))

    def test_fixed_width_open_pair_still_passes(self):
        rows = settlement([("maker", None), ("taker", None)])
        self.assertEqual(([('maker', 'taker')], 0), verify_trade_postings(MATCH_PAIR, "DEMO01", rows))

    def test_missing_wrong_or_orphaned_pnl_is_rejected(self):
        rows = settlement([("maker", "-0.5"), ("taker", None)])
        position, kind, pnl = rows[1]
        invalid = [rows[:1] + rows[2:],
                   rows[:1] + [(position, kind, dict(pnl, amount="0.5"))] + rows[2:],
                   rows + [(20, kind, dict(pnl, sourceID="unknown"))]]
        for mutations in invalid:
            with self.subTest(mutations=mutations), self.assertRaises(ValueError):
                verify_trade_postings(MATCH_PAIR, "DEMO01", mutations)


if __name__ == "__main__":
    unittest.main()
