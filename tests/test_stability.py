"""Offline regressions for disconnected rendering and incremental recovery."""
import datetime as dt
import sqlite3
import socket
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

import pandas as pd
import requests
from streamlit.testing.v1 import AppTest

import panel
from tests.synthetic_db import make_concept_db, make_etf_db, make_stock_db, trade_days


class OfflineQuoteTests(unittest.TestCase):
    def setUp(self):
        # A probe that hits the deadline or finds the server unreachable marks baostock down for a while.
        patcher = mock.patch.object(panel, "_baostock_down_until", 0.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_baostock_probes_bound_reads_and_restore_socket_defaults(self):
        import baostock as bs
        original = socket.getdefaulttimeout()
        self.addCleanup(socket.setdefaulttimeout, original)
        socket.setdefaulttimeout(0.25)
        for name, args, unavailable in (
            ("try_get_last_trade_day_baostock", (False,), None),
            ("try_get_trade_dates_baostock", ("2026-10-01", "2026-10-13"), []),
            ("try_get_latest_kline_day_baostock", ("sh.000001",), None),
        ):
            with self.subTest(probe=name):
                observed = []
                def stalled_login():
                    reader, writer = socket.socketpair()
                    try:
                        observed.append(reader.gettimeout())
                        reader.recv(1)  # peer sends nothing; uses a real local socket deadline
                    finally:
                        reader.close()
                        writer.close()
                with mock.patch.object(panel, "BAOSTOCK_PROBE_SOCKET_TIMEOUT", 0.01, create=True), \
                     mock.patch.object(panel.socket, "create_connection") as reach, \
                     mock.patch.object(bs, "login", side_effect=stalled_login), \
                     mock.patch.object(bs, "logout"):
                    started = time.monotonic()
                    self.assertEqual(getattr(panel, name)(*args), unavailable)
                    self.assertEqual(reach.call_args.kwargs["timeout"], 0.01)
                    self.assertEqual(observed, [0.01])
                    self.assertLess(time.monotonic() - started, 0.2)
                    self.assertEqual(socket.getdefaulttimeout(), 0.25)

    def test_unreachable_baostock_skips_the_sdk(self):
        # After a failed connect the SDK still sends login/logout on the dead socket; with a
        # timeout set each send waits it out (offline first screen went from ~11s to ~51s).
        import baostock as bs
        for name, args, unavailable in (
            ("try_get_last_trade_day_baostock", (False,), None),
            ("try_get_trade_dates_baostock", ("2026-10-01", "2026-10-13"), []),
            ("try_get_latest_kline_day_baostock", ("sh.000001",), None),
        ):
            with self.subTest(probe=name), \
                 mock.patch.object(panel, "_baostock_down_until", 0.0), \
                 mock.patch.object(panel.socket, "create_connection", side_effect=OSError("unreachable")) as reach, \
                 mock.patch.object(bs, "login") as login, \
                 mock.patch.object(bs, "logout") as logout:
                before = socket.getdefaulttimeout()
                self.assertEqual(getattr(panel, name)(*args), unavailable)
                login.assert_not_called()
                logout.assert_not_called()
                self.assertEqual(socket.getdefaulttimeout(), before)
                # The next probe in the same render does not try again.
                self.assertEqual(getattr(panel, name)(*args), unavailable)
                self.assertEqual(reach.call_count, 1)

    def test_server_closing_without_reply_is_cut_off_by_the_deadline(self):
        # The SDK's recv loop spins on b"" forever when the server closes without replying
        # (seen live on 2026-10-14: 6.25M recv calls in 6s); the socket timeout cannot stop it.
        from baostock.common import contants as bs_cons
        import threading

        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(8)
        self.addCleanup(server.close)
        accepted = []

        def serve():
            while True:
                try:
                    conn, _ = server.accept()
                except OSError:
                    return
                accepted.append(1)
                try:
                    conn.settimeout(1)
                    conn.recv(65536)
                except OSError:
                    pass
                conn.close()  # FIN, no reply

        threading.Thread(target=serve, daemon=True).start()
        result = []
        with mock.patch.object(bs_cons, "BAOSTOCK_SERVER_IP", "127.0.0.1"), \
             mock.patch.object(bs_cons, "BAOSTOCK_SERVER_PORT", server.getsockname()[1]), \
             mock.patch.object(panel, "BAOSTOCK_PROBE_DEADLINE", 0.3):
            probe = threading.Thread(
                target=lambda: result.append(panel.try_get_trade_dates_baostock("2026-10-01", "2026-10-13")),
                daemon=True)
            started = time.monotonic()
            probe.start()
            probe.join(5)
            self.assertFalse(probe.is_alive(), "probe still spinning after 5s")
            self.assertLess(time.monotonic() - started, 3)
            self.assertEqual(result, [[]])

            seen = len(accepted)
            self.assertIsNone(panel.try_get_last_trade_day_baostock(False))
            self.assertEqual(len(accepted), seen)  # marked down: no new connection

    def test_failed_eastmoney_quote_is_cached_and_other_sources_still_work(self):
        panel._ak_fetch_a_spot_em_result.clear()
        self.addCleanup(panel._ak_fetch_a_spot_em_result.clear)
        ak = mock.Mock()
        ak.stock_zh_a_spot_em.side_effect = requests.ConnectionError("offline")
        # Enough rows to satisfy the existing all-A quote quality gate.
        fallback = pd.DataFrame({"代码": [f"{600000+i:06d}" for i in range(1000)],
                                 "涨跌幅": [1.0] * 1000})
        with mock.patch.object(panel, "try_import_akshare", return_value=(ak, None)), \
             mock.patch.object(panel, "ak_fetch_a_spot_sina", return_value=fallback):
            for _ in range(2):
                quotes, source = panel.ak_fetch_a_spot_any()
                self.assertEqual(len(quotes), 1000)
                self.assertIn("stock_zh_a_spot|", source)
            with self.assertRaisesRegex(RuntimeError, "offline"):
                panel.ak_fetch_a_spot_em()
        ak.stock_zh_a_spot_em.assert_called_once_with()


class IncrementalRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        (self.base / "data").mkdir()
        self.days = trade_days("2026-10-13", 70)
        self.paths = {
            "stock": self.base / "data/a_share_mvp.db",
            "concept": self.base / "data/ths_concept.db",
            "etf": self.base / "data/etf_mvp.db",
        }
        make_stock_db(self.paths["stock"], self.days)
        make_concept_db(self.paths["concept"], self.days, n_concepts=120)
        make_etf_db(self.paths["etf"], self.days)
        with sqlite3.connect(self.paths["etf"]) as con:
            con.execute("CREATE TABLE etf_scale AS SELECT trade_date, '510500' AS sec_code, total_share AS shares FROM etf_total")
        self.saved = {}
        for kind, path in self.paths.items():
            with sqlite3.connect(path) as con:
                tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                self.saved[kind] = {
                    table: con.execute(f'SELECT * FROM "{table}"').fetchall()
                    for table in tables
                    if "trade_date" in [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]
                }
        self.commands = []
        stack = ExitStack()
        self.addCleanup(stack.close)
        last = self.days[-1]
        bundle = {"calendar_last_trade_day": last, "remote_latest_stock_close_day": last,
                  "remote_latest_concept_close_day": last, "remote_latest_etf_close_day": last,
                  "t1_close_day": last, "t2_close_day": self.days[-2]}
        patches = {
            "app_dir": {"return_value": str(self.base)},
            "_now_with_tz_offset": {"return_value": dt.datetime(2026, 10, 14, 8)},
            "_cn_trade_dates_sina": {"return_value": pd.Series(pd.to_datetime(self.days + ["2026-10-14"]))},
            "discover_data_dates_bundle": {"return_value": bundle},
            "get_source_last_trade_day": {"return_value": last},
            "get_remote_latest_close_day_stock_indexes": {"return_value": last},
            "get_remote_latest_close_day_concept": {"return_value": last},
            "ak_fetch_500etf_qvix_daily": {"return_value": pd.DataFrame()},
            "run_cmd": {"side_effect": self._backfill},
        }
        for name, kwargs in patches.items():
            stack.enter_context(mock.patch.object(panel, name, **kwargs))

    def _backfill(self, cmd, **kwargs):
        self.commands.append(cmd)
        path = Path(cmd[cmd.index("--db") + 1])
        kind = next(k for k, p in self.paths.items() if p.resolve() == path.resolve())
        n = int(cmd[cmd.index("--days") + 1])
        asof = pd.Timestamp(cmd[cmd.index("--asof") + 1]).strftime("%Y-%m-%d")
        window = set([d for d in self.days if d <= asof][-n:])
        with sqlite3.connect(path) as con:
            for table, rows in self.saved[kind].items():
                cols = [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]
                pos = cols.index("trade_date")
                restored = [r for r in rows if r[pos].replace("/", "-") in window]
                con.execute(f'DELETE FROM "{table}" WHERE replace(trade_date, "/", "-") IN ({",".join("?" * len(window))})', sorted(window))
                con.executemany(f'INSERT INTO "{table}" VALUES ({",".join("?" * len(cols))})', restored)
        return 0, "synthetic daily backfill"

    def _assert_complete(self):
        for kind, path in self.paths.items():
            with sqlite3.connect(path) as con:
                for table in self.saved[kind]:
                    dates = [r[0] for r in con.execute(f'SELECT DISTINCT replace(trade_date, "/", "-") FROM "{table}" ORDER BY 1')]
                    self.assertEqual(dates, self.days, (kind, table))
        with sqlite3.connect(self.paths["stock"]) as con:
            counts = con.execute("SELECT trade_date, COUNT(*) FROM kline_daily WHERE sec_type='stock' GROUP BY trade_date ORDER BY trade_date").fetchall()
            self.assertEqual(counts, [(d, 300) for d in self.days])
            for day in self.days:
                codes = {r[0] for r in con.execute("SELECT sec_code FROM kline_daily WHERE sec_type='index' AND trade_date=?", (day,))}
                self.assertTrue(set(panel.REQUIRED_INDEX_CODES) <= codes)

    def test_auto_catchup_restores_last_25_trade_days_in_all_databases(self):
        missing = self.days[-25:]
        for kind, path in self.paths.items():
            with sqlite3.connect(path) as con:
                for table in self.saved[kind]:
                    con.execute(f'DELETE FROM "{table}" WHERE replace(trade_date, "/", "-") IN ({",".join("?" * len(missing))})', missing)
        at = AppTest.from_string("import panel\npanel.main()", default_timeout=120).run()
        self.assertEqual(list(at.exception), [])
        self.assertEqual([e.value for e in at.error], [])
        self.assertTrue(at.session_state["auto_catchup_state"]["ok"])
        self.assertEqual(len(self.commands), 3)
        for cmd in self.commands:
            n = int(cmd[cmd.index("--days") + 1])
            self.assertGreaterEqual(n, 25)
            self.assertLessEqual(self.days[-n], missing[0])
        self._assert_complete()

    def test_repair_rolls_back_on_etf_child_failure_and_older_remote_day(self) -> None:
        day = self.days[-1]
        previous = self.days[-2]
        for failure in ("etf", "earlier close"):
            with self.subTest(failure=failure), ExitStack() as stack:
                if failure == "etf":
                    with sqlite3.connect(self.paths["etf"]) as connection:
                        connection.execute("DELETE FROM etf_total WHERE trade_date=?", (day,))
                    def backfill(command: list[str]) -> tuple[int, str]:
                        if str(self.paths["etf"]) in command:
                            return 7, "failed"
                        else:
                            # 复用合成补数子进程替身，只让 ETF 分支失败。
                            return self._backfill(command)  # noqa: leading-underscore
                    stack.enter_context(mock.patch.object(panel, "run_cmd", side_effect=backfill))
                else:
                    for source in ("get_remote_latest_close_day_stock_indexes", "get_remote_latest_close_day_concept"):
                        stack.enter_context(mock.patch.object(panel, source, return_value=previous))
                    with sqlite3.connect(self.paths["stock"]) as connection:
                        connection.execute("DELETE FROM kline_daily WHERE trade_date=? AND sec_type='index'", (previous,))
                    with sqlite3.connect(self.paths["concept"]) as connection:
                        connection.execute("DELETE FROM concept_kline WHERE trade_date=?", (previous.replace("-", "/"),))
                success, logs, validation = panel.repair_latest_trade_day_daily(*map(str, self.paths.values()))
                self.assertFalse(success, failure)
                self.assertTrue(any("已回滚 424 行" in line for line in logs), logs)
                self.assertFalse(validation["ok"])
                with sqlite3.connect(self.paths["concept"]) as connection:
                    count = connection.execute("SELECT COUNT(*) FROM concept_kline WHERE trade_date=?", (day.replace("-", "/"),)).fetchone()[0]
                self.assertEqual(count, 120)

    def test_success_exit_with_partial_target_day_restores_original_codes(self) -> None:
        day = self.days[-1]
        def write_one(command: list[str]) -> tuple[int, str]:
            path = Path(command[command.index("--db") + 1])
            if path == self.paths["stock"]:
                table = "kline_daily"
                row = next(row for row in self.saved["stock"][table] if row[0] == "index" and row[2] == day)
            else:
                table = "concept_kline"
                row = next(row for row in self.saved["concept"][table] if row[0] == day.replace("-", "/"))
            with sqlite3.connect(path) as connection:
                connection.execute(f"INSERT INTO {table} VALUES ({','.join('?' for column in row)})", row)
            return 0, "one code saved"
        with mock.patch.object(panel, "run_cmd", side_effect=write_one):
            success, logs, validation = panel.repair_latest_trade_day_daily(*map(str, self.paths.values()))
        self.assertFalse(success)
        self.assertTrue(any("已回滚 424 行" in line for line in logs), logs)
        with sqlite3.connect(self.paths["concept"]) as connection:
            self.assertEqual(set(connection.execute("SELECT * FROM concept_kline")), set(self.saved["concept"]["concept_kline"]))

    def test_one_blocked_restore_still_restores_other_database_and_returns_log(self) -> None:
        def failed_child(command: list[str]) -> tuple[int, str]:
            with sqlite3.connect(self.paths["stock"]) as connection:
                connection.execute("CREATE TRIGGER IF NOT EXISTS block_restore BEFORE INSERT ON kline_daily "
                                   "BEGIN SELECT RAISE(ABORT, 'fixture denied insert'); END")
            return 9, "child failed"
        with mock.patch.object(panel, "run_cmd", side_effect=failed_child):
            success, logs, validation = panel.repair_latest_trade_day_daily(*map(str, self.paths.values()))
        self.assertFalse(success)
        self.assertIn("fixture denied insert", " ".join(validation["issues"]))
        self.assertTrue(any("已回滚 120 行" in line for line in logs), logs)
        with sqlite3.connect(self.paths["concept"]) as connection:
            self.assertEqual(set(connection.execute("SELECT * FROM concept_kline")), set(self.saved["concept"]["concept_kline"]))

    def test_failed_repair_restores_original_rows_after_partial_child_writes(self) -> None:
        day = self.days[-1]
        def failed_child(command: list[str]) -> tuple[int, str]:
            with sqlite3.connect(self.paths["stock"]) as connection:
                connection.execute("UPDATE kline_daily SET close=-7 WHERE trade_date=?", (day,))
            with sqlite3.connect(self.paths["concept"]) as connection:
                connection.execute("INSERT OR REPLACE INTO concept_kline VALUES (?, '999999', 4, NULL, 1, NULL, 3)", (day.replace("-", "/"),))
            return 9, "partial write"

        with mock.patch.object(panel, "run_cmd", side_effect=failed_child):
            success, logs, validation = panel.repair_latest_trade_day_daily(*map(str, self.paths.values()))
        for kind, table in [("stock", "kline_daily"), ("concept", "concept_kline")]:
            with sqlite3.connect(self.paths[kind]) as connection:
                restored = connection.execute(f"SELECT * FROM {table}").fetchall()
            self.assertEqual(set(restored), set(self.saved[kind][table]), f"{kind} repair changed original rows")
        self.assertFalse(success)
        self.assertFalse(validation["ok"])
        self.assertTrue(any("已回滚 424 行" in line for line in logs), logs)

    def test_failed_concept_repair_clears_partial_day_with_or_without_legacy_table(self) -> None:
        day = self.days[-1].replace("-", "/")
        stock_child = panel.run_cmd
        for dual in (False, True):
            with self.subTest(dual=dual):
                path = self.base / f"concept-{dual}.db"
                make_concept_db(path, self.days[-2:], n_concepts=2)
                with sqlite3.connect(path) as con:
                    if dual:
                        con.execute("CREATE TABLE concept_kline_ths AS SELECT * FROM concept_kline")
                        legacy = con.execute("SELECT * FROM concept_kline_ths ORDER BY trade_date, concept_code").fetchall()
                    else:
                        legacy = []
                    con.execute("DELETE FROM concept_kline WHERE trade_date=?", (day,))
                    original = con.execute("SELECT * FROM concept_kline ORDER BY trade_date, concept_code").fetchall()
                self.assertEqual(len(original), 2)

                def partial_child(command: list[str]) -> tuple[int, str]:
                    if str(path) in command:
                        with sqlite3.connect(path) as writer:
                            writer.execute("INSERT OR REPLACE INTO concept_kline (trade_date, concept_code, close) "
                                           "VALUES (?, '885999', 11)", (day,))
                        return 9, "partial concept write"
                    else:
                        return stock_child(command)

                with mock.patch.object(panel, "run_cmd", side_effect=partial_child):
                    ok, logs, validation = panel.repair_latest_trade_day_daily(str(self.paths["stock"]), str(path), None)
                self.assertFalse(ok)
                self.assertIn("concept rc=9", " ".join(validation["issues"]))
                with sqlite3.connect(path) as con:
                    self.assertEqual(con.execute("SELECT * FROM concept_kline ORDER BY trade_date, concept_code").fetchall(), original)
                    if dual:
                        self.assertEqual(con.execute("SELECT * FROM concept_kline_ths ORDER BY trade_date, concept_code").fetchall(), legacy)
                    else:
                        self.assertFalse(panel.table_exists(con, "concept_kline_ths"))

    def test_dual_table_repair_refreshes_current_daily_writer(self) -> None:
        path = self.paths["concept"]
        with sqlite3.connect(path) as con:
            con.execute("CREATE TABLE concept_kline_ths AS SELECT * FROM concept_kline")
            day = self.days[-1].replace("-", "/")
            con.execute("UPDATE concept_kline SET close=-7 WHERE trade_date=?", (day,))
        ok, logs, validation = panel.repair_latest_trade_day_daily(*map(str, self.paths.values()))
        self.assertTrue(ok, logs)
        with sqlite3.connect(path) as con:
            original = set(self.saved["concept"]["concept_kline"])
            self.assertEqual(set(con.execute("SELECT * FROM concept_kline")), original)
            self.assertEqual(set(con.execute("SELECT * FROM concept_kline_ths")), original)

    def test_required_index_query_errors_reach_backfill_log(self) -> None:
        missing_table = str(self.base / "empty.sqlite")
        with mock.patch.object(panel, "run_cmd", return_value=(0, "finished")):
            dates, logs = panel.maybe_backfill_all(missing_table, None, None, force=True)
        for stage in ("补数后", "补数前"):
            self.assertTrue(any(stage in line and "必需指数核查失败" in line and self.days[-1] in line
                                and "no such table: kline_daily" in line for line in logs), logs)

    def test_latest_day_repair_uses_small_windows_and_passes_validation(self):
        path = self.paths["concept"]
        with sqlite3.connect(path) as con:
            deleted = con.execute("DELETE FROM concept_kline WHERE replace(trade_date, '/', '-')=?", (self.days[-1],)).rowcount
        self.assertEqual(deleted, 120)
        ok, logs, result = panel.repair_latest_trade_day_daily(*(str(self.paths[k]) for k in ("stock", "concept", "etf")))
        self.assertTrue(ok, (logs, result))
        self.assertTrue(result["ok"])
        self.assertEqual(len(self.commands), 2)
        for cmd in self.commands:
            self.assertEqual(cmd[cmd.index("--days") + 1], "5")
        self._assert_complete()


if __name__ == "__main__":
    unittest.main()
