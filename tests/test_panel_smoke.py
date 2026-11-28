"""Render the whole panel on synthetic data with every network call stubbed out."""
import datetime as dt
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd
from streamlit.testing.v1 import AppTest

import panel
from tests.synthetic_db import make_concept_db, make_etf_db, make_stock_db, trade_days

DAYS = trade_days("2026-10-13", 70)


def _metric(at: AppTest, label_part: str):
    hits = [m for m in at.metric if label_part in m.label]
    assert len(hits) == 1, [m.label for m in at.metric]
    return hits[0]


class PanelSmokeTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        (base / "data").mkdir()
        make_stock_db(base / "data" / "a_share_mvp.db", DAYS)
        make_concept_db(base / "data" / "ths_concept.db", DAYS)
        make_etf_db(base / "data" / "etf_mvp.db", DAYS)

        last, prev = DAYS[-1], DAYS[-2]
        bundle = {
            "calendar_last_trade_day": last,
            "remote_latest_stock_close_day": last,
            "remote_latest_concept_close_day": last,
            "remote_latest_etf_close_day": last,
            "t1_close_day": last,
            "t2_close_day": prev,
        }
        calendar = pd.Series(pd.to_datetime(DAYS + ["2026-10-14"]))

        def fake_backfill(stock_db, concept_db, etf_db, force=False):
            return panel.get_local_last_dates(stock_db, concept_db, etf_db), ["stubbed"]

        def no_network(*args, **kwargs):
            raise RuntimeError("network disabled in tests")

        empty = pd.DataFrame()
        for name, kwargs in {
            "app_dir": {"return_value": str(base)},
            "_cn_trade_dates_sina": {"return_value": calendar},
            "discover_data_dates_bundle": {"return_value": bundle},
            "maybe_backfill_all": {"side_effect": fake_backfill},
            "validate_db_latest_day": {"return_value": {"ok": True, "expected_day": last, "issues": [], "details": {}}},
            "ak_fetch_500etf_qvix_min": {"return_value": empty},
            "ak_fetch_500etf_qvix_daily": {"return_value": empty},
            "adata_fetch_concept_current_ths": {"side_effect": no_network},
            "adata_fetch_index_current": {"side_effect": no_network},
            "ak_fetch_index_min_em": {"side_effect": no_network},
            "ak_fetch_etf_spot_em": {"side_effect": no_network},
            "em_fetch_index_pct": {"side_effect": no_network},
        }.items():
            patcher = mock.patch.object(panel, name, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _run(self, now: dt.datetime) -> AppTest:
        with mock.patch.object(panel, "_now_with_tz_offset", return_value=now):
            at = AppTest.from_string("import panel\npanel.main()", default_timeout=120)
            at.run()
        self.assertEqual(list(at.exception), [])
        self.assertEqual([e.value for e in at.error], [])
        return at

    def test_close_view_renders_scores_and_theme_table(self) -> None:
        at = self._run(dt.datetime(2026, 10, 13, 20, 0))  # after close

        self.assertEqual(at.title[0].value, "A股情绪观察面板")
        self.assertEqual(len(at.metric), 10)
        score = float(_metric(at, "情绪总分").value)
        self.assertTrue(0.0 <= score <= 100.0)

        theme = at.dataframe[-1].value
        self.assertEqual(len(theme), 30)  # default TopK
        self.assertIn("概念名称", theme.columns)

    def test_live_sample_counts_the_same_valid_fields_as_the_close_baseline(self) -> None:
        quotes = pd.DataFrame({"sec_code": [str(600000 + i) for i in range(300)],
                               "change_pct": 1.0, "amount": [1e7] * 239 + [np.nan] * 61})
        indices = pd.DataFrame({"sec_code": ["000300", "000852"], "change_pct": [0.1, 0.2]})
        with mock.patch.object(panel, "ak_fetch_a_spot_any", return_value=(quotes, "fixture")), \
             mock.patch.object(panel, "ak_fetch_index_spot_any", return_value=(indices, "fixture")):
            # 复用既有 AppTest 入口及其页面无异常断言。
            rendered = self._run(dt.datetime(2026, 10, 14, 10, 30))  # noqa: leading-underscore
        self.assertIn("有效样本 239 只（基准 300）", [caption.value for caption in rendered.caption])
        self.assertEqual(_metric(rendered, "全A等权涨跌幅").value, "—")
        self.assertEqual(_metric(rendered, "小盘-大盘相对").value, "0.10%")

    def test_partial_stock_day_labels_sample_and_withholds_all_a_metrics(self) -> None:
        with sqlite3.connect(Path(panel.app_dir()) / "data/a_share_mvp.db") as connection:
            connection.execute("DELETE FROM kline_daily WHERE trade_date=? AND sec_type='stock' AND sec_code != '600000'", (DAYS[-1],))
        # 复用既有 AppTest 入口及其页面无异常断言。
        rendered = self._run(dt.datetime(2026, 10, 13, 20))  # noqa: leading-underscore
        self.assertIn("有效样本 1 只（基准 300）", [caption.value for caption in rendered.caption])
        for label in ("全A等权涨跌幅", "涨跌家数比", "热股超额"):
            self.assertEqual(_metric(rendered, label).value, "—")
        self.assertNotEqual(_metric(rendered, "小盘-大盘相对").value, "—")
        self.assertEqual(len(rendered.dataframe[-1].value), 30)

    def test_close_share_requires_both_markets(self) -> None:
        with sqlite3.connect(Path(panel.app_dir()) / "data/a_share_mvp.db") as connection:
            connection.execute("UPDATE kline_daily SET amount=NULL WHERE trade_date=? AND sec_code='399001'", (DAYS[-1],))
        # 复用既有 AppTest 入口及其页面无异常断言。
        rendered = self._run(dt.datetime(2026, 10, 13, 20))  # noqa: leading-underscore
        theme = rendered.dataframe[-1].value
        self.assertEqual(set(theme["当日成交额占比(%)"]), {"—"})
        self.assertNotIn("—", theme["涨跌幅(%)"].tolist())
        self.assertTrue(any("深市" in caption.value and "399001" in caption.value for caption in rendered.caption))

    def test_intraday_share_requires_distinct_markets_and_preserves_live_returns(self) -> None:
        quotes = pd.DataFrame({"sec_code": ["600000"], "change_pct": [1.0], "amount": [1000]})
        concept = pd.DataFrame({"index_code": ["885000"], "change_pct": [1.25], "amount": [3e9]})
        only_shenzhen = pd.DataFrame({"sec_code": ["399001", "399001"], "amount": [5e11, 5e11]})
        with mock.patch.object(panel, "ak_fetch_a_spot_any", return_value=(quotes, "fixture")), \
             mock.patch.object(panel, "ak_fetch_index_spot_any", return_value=(pd.DataFrame({"sec_code": ["000300", "000852"], "change_pct": [1, 1]}), "fixture")), \
             mock.patch.object(panel, "adata_fetch_index_current", return_value=only_shenzhen), \
             mock.patch.object(panel, "adata_fetch_concept_current_ths", return_value=concept):
            # 复用既有 AppTest 入口及其页面无异常断言。
            rendered = self._run(dt.datetime(2026, 10, 14, 10, 30))  # noqa: leading-underscore
        theme = rendered.dataframe[-1].value
        self.assertEqual(theme["当日成交额占比(%)"].tolist(), ["—"])
        self.assertEqual(theme["涨跌幅(%)"].tolist(), ["1.25"])
        self.assertTrue(any("沪市" in caption.value and "000001" in caption.value for caption in rendered.caption))

    def test_calm_intraday_theme_percent_points_reach_the_table(self) -> None:
        codes = ["885000", "885001", "885002"]
        concept = pd.DataFrame({"index_code": codes, "change_pct": ["0.10%", -0.05, 0], "amount": [3e9] * 3})
        indices = pd.DataFrame({"sec_code": ["399001", "000001"], "amount": [5e11, 5e11]})
        with mock.patch.object(panel, "ak_fetch_a_spot_any", side_effect=RuntimeError("offline")), \
             mock.patch.object(panel, "adata_fetch_index_current", return_value=indices), \
             mock.patch.object(panel, "adata_fetch_concept_current_ths", return_value=concept):
            # 复用既有 AppTest 入口及其页面无异常断言。
            rendered = self._run(dt.datetime(2026, 10, 14, 10, 30))  # noqa: leading-underscore
        theme = rendered.dataframe[-1].value.set_index("概念代码")
        self.assertEqual(theme.loc[codes, "涨跌幅(%)"].tolist(), ["0.10", "-0.05", "0.00"])
        self.assertEqual(set(theme["当日成交额占比(%)"]), {"0.30"})

    def test_diagnostics_hidden_until_debug_is_on(self) -> None:
        now = dt.datetime(2026, 10, 13, 20, 0)
        at = self._run(now)
        main_expanders = [e.label for e in at.main.expander]
        self.assertNotIn("QVIX 调试", main_expanders)
        self.assertNotIn("数据核验（成交额/索引）", main_expanders)

        debug = [c for c in at.checkbox if c.label == "显示调试信息"]
        self.assertEqual(len(debug), 1)
        # Keep the clock fixed on the rerun too; the real clock can be in trading hours.
        with mock.patch.object(panel, "_now_with_tz_offset", return_value=now):
            debug[0].check().run()
        self.assertEqual(list(at.exception), [])
        main_expanders = [e.label for e in at.main.expander]
        self.assertIn("QVIX 调试", main_expanders)
        self.assertIn("数据核验（成交额/索引）", main_expanders)

    def test_snapshot_view_keeps_small_spread_small(self) -> None:
        rng = np.random.default_rng(7)
        spot = pd.DataFrame({
            "sec_code": [f"{600000 + i:06d}" for i in range(300)],
            "change_pct": rng.normal(0, 2, 300),
            "amount": rng.lognormal(19, 1, 300),
        })
        index_spot = pd.DataFrame({"sec_code": ["000300", "000852"], "change_pct": [0.50, 0.53]})

        with mock.patch.object(panel, "ak_fetch_a_spot_any", return_value=(spot, "synthetic")), \
             mock.patch.object(panel, "ak_fetch_index_spot_any", return_value=(index_spot, "synthetic")):
            at = self._run(dt.datetime(2026, 10, 14, 10, 30))  # trading hours

        # CSI 1000 +0.53% vs CSI 300 +0.50%: the spread is 0.03%, not 3%.
        self.assertEqual(_metric(at, "小盘-大盘相对").value, "0.03%")
        self.assertIn("🟢", _metric(at, "动量Z").label)

    def test_close_view_qvix_is_the_selected_day_close(self) -> None:
        # During trading hours the minute series is today's live value. T-1 must show T-1's daily close.
        rng = np.random.default_rng(7)
        spot = pd.DataFrame({
            "sec_code": [f"{600000 + i:06d}" for i in range(300)],
            "change_pct": rng.normal(0, 2, 300),
            "amount": rng.lognormal(19, 1, 300),
        })
        index_spot = pd.DataFrame({"sec_code": ["000300", "000852"], "change_pct": [0.50, 0.53]})
        qdaily = pd.DataFrame({"date": ["2026-10-09", "2026-10-12", "2026-10-13", "2026-10-14"],
                               "close": [30.0, 25.0, 27.79, 10.0]})
        qmin = pd.DataFrame({"time": ["14:20:21"], "qvix": [99.0]})

        with mock.patch.object(panel, "ak_fetch_a_spot_any", return_value=(spot, "synthetic")), \
             mock.patch.object(panel, "ak_fetch_index_spot_any", return_value=(index_spot, "synthetic")), \
             mock.patch.object(panel, "ak_fetch_500etf_qvix_daily", return_value=qdaily), \
             mock.patch.object(panel, "ak_fetch_500etf_qvix_min", return_value=qmin), \
             mock.patch.object(panel, "_now_with_tz_offset", return_value=dt.datetime(2026, 10, 14, 14, 20)):
            at = AppTest.from_string("import panel\npanel.main()", default_timeout=120)
            at.run()
            self.assertEqual(_metric(at, "QVIX").value, "99.00  (100%)")  # snapshot keeps the live value

            day_radio = [r for r in at.radio if r.label == "查看数据日期"][0]
            day_radio.set_value([o for o in day_radio.options if o.startswith("T-1")][0]).run()

        self.assertEqual(list(at.exception), [])
        self.assertEqual([e.value for e in at.error], [])
        # Closes up to 2026-10-13 are 30.0, 25.0, 27.79: two of three are <= 27.79.
        self.assertEqual(_metric(at, "QVIX").value, "27.79  (67%)")
        self.assertNotIn("🟢", _metric(at, "QVIX").label)


if __name__ == "__main__":
    unittest.main()
