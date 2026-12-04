from __future__ import annotations

import csv
import io
import os
from pathlib import Path
import re
import unittest
from unittest.mock import patch
from typing import Any, Iterable, List, Sequence, TextIO
from uuid import uuid4

from paginated_price_data import PaginatedPriceData


def csv_text(records: Iterable[Sequence[str]]) -> str:
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["source"])
    writer.writerow(["unix", "date", "symbol", "open", "high", "low", "close"])
    writer.writerows(records)
    return output.getvalue()


def row(
    date: str, symbol: str = "asset", prices: Sequence[str] = ("1", "3", "0.5", "2")
) -> List[str]:
    return ["0", date + " 00:00:00", symbol, *prices]


def dates(page: Iterable[Sequence[Any]]) -> List[str]:
    return ["-".join(record[0]) for record in page]


# A file that ends on 2026-11-25, and what a price update hands over for it: more days than the
# file is missing, oldest first, as date, open, high, low, close and volume.
NVDA_TEXT = (
    "NVDA/USD\n"
    "date,open,high,low,close,volume\n"
    "2026-11-23,1,3,0.5,2,10\n"
    "2026-11-24,1,3,0.5,2,10\n"
    "2026-11-25,1,3,0.5,2,10\n"
)
FETCHED = [
    "2026-11-24,150.5,152.25,149.75,151,1000",
    "2026-11-25,151,153.5,150,152.5,1100",
    "2026-11-27,152.5,154,151.25,153,1200",
    "2026-11-30,153,155.75,152,154.5,1300",
    "2026-12-01,154.5,156,153.5,155,1400",
]
MISSING = ["2026-11-27", "2026-11-30", "2026-12-01"]


class PaginatedPriceDataTests(unittest.TestCase):
    def make_file(self, text: str) -> Path:
        path = Path("tests") / f".pagination-test-{uuid4().hex}.csv"
        path.write_text(text, encoding="utf-8", newline="")
        self.addCleanup(path.unlink, missing_ok=True)
        return path

    def source_for(self, records: Iterable[Sequence[str]]) -> PaginatedPriceData:
        return PaginatedPriceData(self.make_file(csv_text(records)))

    def test_calendar_boundaries_gaps_and_final_partial_page(self) -> None:
        source = self.source_for([
            row("2025-03-31"), row("2024-10-31"), row("2024-08-01"),
            row("2024-07-31"), row("2024-04-30"), row("2024-01-31"),
            row("2024-01-30"), row("2023-02-01"), row("2023-01-31"),
        ])
        self.assertTrue(source.has_more)
        first = source.load_initial()
        self.assertEqual(dates(first), ["2023-01-31", "2023-02-01", "2024-01-30"])
        self.assertEqual(dates(source.load_next()), ["2024-01-31"])
        self.assertEqual(dates(source.load_next()), ["2024-04-30"])
        self.assertEqual(dates(source.load_next()), ["2024-07-31", "2024-08-01"])
        self.assertEqual(dates(source.load_next()), ["2024-10-31"])
        self.assertEqual(dates(source.load_next()), ["2025-03-31"])
        self.assertFalse(source.has_more)
        self.assertEqual(source.load_next(), [])
        self.assertEqual(first[0], [["2023", "01", "31"], 1.0, 3.0, 0.5, 2.0,
                                    {"rsi": None, "ema": None, "sma": None}])
        first[0][-1]["rsi"] = 20
        self.assertIsNone(first[1][-1]["rsi"])

    def test_leap_day_anchor_and_exclusive_timestamp_boundaries(self) -> None:
        source = self.source_for([
            ["0", "2025-05-29 12:30:01", "x", "1", "2", "0", "1"],
            ["0", "2025-05-29 12:30:00", "x", "1", "2", "0", "1"],
            ["0", "2025-02-28 12:30:00", "x", "1", "2", "0", "1"],
            ["0", "2025-02-28 12:29:59", "x", "1", "2", "0", "1"],
            ["0", "2024-02-29 12:30:00", "x", "1", "2", "0", "1"],
        ])
        self.assertEqual(dates(source.load_initial()), ["2024-02-29", "2025-02-28"])
        self.assertEqual(dates(source.load_next()), ["2025-02-28"])
        self.assertEqual(dates(source.load_next()), ["2025-05-29", "2025-05-29"])
        self.assertFalse(source.has_more)

    def test_quoted_fields_and_multiline_records(self) -> None:
        source = self.source_for([
            row("2021-01-01", 'quoted, "asset"\nline'),
            row("2020-01-01", "another, asset"),
        ])
        self.assertEqual(dates(source.load_initial()), ["2020-01-01"])
        self.assertEqual(dates(source.load_next()), ["2021-01-01"])

    def test_state_and_empty_data(self) -> None:
        with self.assertRaisesRegex(ValueError, "no price records"):
            self.source_for([])
        source = self.source_for([row("2020-01-01")])
        with self.assertRaisesRegex(RuntimeError, "initial"):
            source.load_next()
        self.assertEqual(dates(source.load_initial()), ["2020-01-01"])
        self.assertEqual(source.load_next(), [])
        with self.assertRaisesRegex(RuntimeError, "already"):
            source.load_initial()

    def test_validation_of_order_dates_headers_and_csv(self) -> None:
        with self.assertRaisesRegex(ValueError, "duplicate date"):
            self.source_for([row("2020-01-01"), row("2020-01-01")])
        for bad_date in ("2020-02-30", "not-a-date", "01/02/2020", "2020-01-01T25:00:00"):
            with self.subTest(date=bad_date), self.assertRaisesRegex(ValueError, "invalid date"):
                self.source_for([row(bad_date)])
        for text, message in (
            ("one header\n", "2 header"),
            ("one\ntwo\nx\n", "missing date"),
            ('one\ntwo\n"unterminated', "Malformed CSV"),
        ):
            with self.subTest(text=text):
                with self.assertRaisesRegex(ValueError, message):
                    PaginatedPriceData(self.make_file(text))

    def test_custom_header_count(self) -> None:
        for count in (0, 1, 3):
            output = io.StringIO(newline="")
            writer = csv.writer(output)
            for _ in range(count):
                writer.writerow(["header"])
            writer.writerow(row("2020-01-01"))
            with self.subTest(count=count):
                source = PaginatedPriceData(self.make_file(output.getvalue()), skip_lines=count)
                self.assertEqual(dates(source.load_initial()), ["2020-01-01"])
        for count in (-1, 1.5, True, "2"):
            with self.subTest(count=count), self.assertRaisesRegex(ValueError, "skip_lines"):
                PaginatedPriceData("unused.csv", skip_lines=count)

    def test_lazy_ohlc_validation_and_transactional_retry(self) -> None:
        for bad_prices in (("bad", "1", "1", "1"), ("nan", "1", "1", "1"), ("1",)):
            with self.subTest(prices=bad_prices):
                source = self.source_for([row("2022-01-01", prices=bad_prices), row("2020-01-01")])
                self.assertEqual(dates(source.load_initial()), ["2020-01-01"])
                for _ in range(2):
                    with self.assertRaisesRegex(ValueError, "OHLC"):
                        source.load_next()
                    self.assertTrue(source.has_more)

    def test_initial_failure_does_not_consume_or_start(self) -> None:
        source = self.source_for([row("2020-01-01", prices=("bad", "1", "1", "1"))])
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "OHLC"):
                source.load_initial()
            self.assertTrue(source.has_more)
        with self.assertRaisesRegex(RuntimeError, "initial"):
            source.load_next()

    def test_failed_page_does_not_consume_valid_rows_or_skip_interval(self) -> None:
        path = self.make_file(csv_text([
            row("2022-01-03", prices=("bad", "3", "0.5", "2")),
            row("2022-01-02"),
            row("2020-01-01"),
        ]))
        source = PaginatedPriceData(path)
        self.assertEqual(dates(source.load_initial()), ["2020-01-01"])
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "invalid OHLC"):
                source.load_next()
            self.assertTrue(source.has_more)
        path.write_bytes(path.read_bytes().replace(b",bad,", b",1.0,"))
        self.assertEqual(dates(source.load_next()), ["2022-01-02", "2022-01-03"])
        self.assertFalse(source.has_more)

    def test_path_input_and_page_reads(self) -> None:
        path = self.make_file(csv_text([row("2022-01-01"), row("2020-01-01")]))
        import builtins
        with patch("builtins.open", wraps=builtins.open) as opened:
            source = PaginatedPriceData(path)
            opened.assert_called_once_with(path, encoding="utf-8-sig", newline="")
            self.assertEqual(dates(source.load_initial()), ["2020-01-01"])
            self.assertEqual(dates(source.load_next()), ["2022-01-01"])
            self.assertEqual(opened.call_count, 3)
            self.assertEqual(source.load_next(), [])
            self.assertEqual(opened.call_count, 3)

    def test_read_failure_mid_page_is_retryable(self) -> None:
        path = self.make_file(csv_text([
            row("2022-01-03"), row("2022-01-02"), row("2020-01-01"),
        ]))
        source = PaginatedPriceData(path)
        source.load_initial()

        class FailingRead:
            def __init__(self) -> None:
                self.file: TextIO = path.open(encoding="utf-8-sig", newline="")
                self.reads = 0

            def __enter__(self) -> FailingRead:
                return self

            def __exit__(self, *args: object) -> None:
                self.file.close()

            def seek(self, offset: int) -> int:
                return self.file.seek(offset)

            def readline(self) -> str:
                self.reads += 1
                if self.reads == 2:
                    raise OSError("read failed")
                return self.file.readline()

        with patch("paginated_price_data.open", return_value=FailingRead()):
            with self.assertRaisesRegex(OSError, "read failed"):
                source.load_next()
        self.assertTrue(source.has_more)
        self.assertEqual(dates(source.load_next()), ["2022-01-02", "2022-01-03"])

    def test_changed_timestamp_and_truncated_file_are_retryable(self) -> None:
        original = csv_text([row("2022-01-01"), row("2020-01-01")])
        path = self.make_file(original)
        source = PaginatedPriceData(path)
        source.load_initial()
        path.write_text(original.replace("2022-01-01", "2022-01-02"), newline="")
        with self.assertRaisesRegex(ValueError, "timestamp changed"):
            source.load_next()
        path.write_text("", newline="")
        with self.assertRaisesRegex(ValueError, "missing"):
            source.load_next()
        self.assertTrue(source.has_more)
        path.write_text(original, newline="")
        self.assertEqual(dates(source.load_next()), ["2022-01-01"])

    def test_datetime_max_boundary(self) -> None:
        source = self.source_for([row("9999-12-31"), row("9999-01-31")])
        self.assertEqual(dates(source.load_initial()), ["9999-01-31", "9999-12-31"])
        self.assertFalse(source.has_more)

    def test_real_sample_is_complete_and_chronological(self) -> None:
        path = Path(__file__).resolve().parents[1] / "data" / "XRP_9_year_OHLCV.csv"
        with path.open(newline="") as file:
            reader = csv.reader(file)
            next(reader)
            next(reader)
            expected = [record[0][:10] for record in reader]
        source = PaginatedPriceData(path, skip_lines=0)
        actual = dates(source.load_initial())
        while source.has_more:
            page = source.load_next()
            self.assertTrue(page)
            actual.extend(dates(page))
        self.assertEqual(actual, expected)

    def test_ticker_comes_from_the_symbol_column(self) -> None:
        text = (
            "Date,Symbol,Open,High,Low,Close\n"
            "2024-01-01,XRP/USDT,1,3,0.5,2\n"
            "2024-01-02,XRP/USDT,1,3,0.5,2\n"
        )
        self.assertEqual(PaginatedPriceData(self.make_file(text), require_named_columns=True).ticker,
                         "XRP/USDT")

    def test_ticker_comes_from_a_lone_record_above_the_header(self) -> None:
        text = (
            "AMZN\n"
            "Date,Volume,Open,High,Low,Close\n"
            "2024-01-01,10,$1,$3,$0.5,$2\n"
        )
        self.assertEqual(PaginatedPriceData(self.make_file(text), require_named_columns=True).ticker,
                         "AMZN")

    def test_symbol_column_takes_priority_over_a_lone_record(self) -> None:
        text = (
            "AMZN\n"
            "Date,Symbol,Open,High,Low,Close\n"
            "2024-01-01,XRP/USDT,1,3,0.5,2\n"
        )
        self.assertEqual(PaginatedPriceData(self.make_file(text), require_named_columns=True).ticker,
                         "XRP/USDT")

    def test_source_url_above_the_header_is_not_a_ticker(self) -> None:
        text = (
            "https://www.example.com\n"
            "Date,Open,High,Low,Close\n"
            "2024-01-01,1,3,0.5,2\n"
        )
        self.assertIsNone(PaginatedPriceData(self.make_file(text), require_named_columns=True).ticker)

    def test_ticker_is_none_when_the_file_names_none(self) -> None:
        text = "Date,Open,High,Low,Close\n2024-01-01,1,3,0.5,2\n"
        self.assertIsNone(PaginatedPriceData(self.make_file(text), require_named_columns=True).ticker)

    def test_positional_fallback_has_no_ticker(self) -> None:
        text = "Source line\nAMZN\n0,2024-01-01 00:00:00,asset,1,3,0.5,2\n"
        self.assertIsNone(PaginatedPriceData(self.make_file(text)).ticker)

    def test_named_columns_are_found_case_insensitively_in_any_order(self) -> None:
        text = (
            "Source line\n"
            "Volume,CLOSE,Symbol,Date,Low,OPEN,High,tradecount\n"
            "10,2,asset,2024-01-02 00:00:00,0.5,1,3,7\n"
            "20,1.5,asset,2024-01-01 00:00:00,0.25,0.75,2,8\n"
        )
        source = PaginatedPriceData(self.make_file(text), require_named_columns=True)
        page = source.load_initial()
        self.assertEqual(dates(page), ["2024-01-01", "2024-01-02"])
        self.assertEqual(page[0][1:5], [0.75, 2.0, 0.25, 1.5])
        self.assertEqual(page[1][1:5], [1.0, 3.0, 0.5, 2.0])

    def test_datetime_column_name_is_accepted(self) -> None:
        text = (
            "datetime,open,high,low,close\n"
            "2024-01-02 00:00:00,1,3,0.5,2\n"
            "2024-01-01 00:00:00,1,3,0.5,2\n"
        )
        source = PaginatedPriceData(self.make_file(text), require_named_columns=True)
        self.assertEqual(dates(source.load_initial()), ["2024-01-01", "2024-01-02"])

    def test_named_header_after_leading_records_is_used(self) -> None:
        text = (
            "https://example.com\n"
            "unix,date,open,high,low,close\n"
            "0,2024-01-02 00:00:00,1,3,0.5,2\n"
            "0,2024-01-01 00:00:00,4,6,3.5,5\n"
        )
        source = PaginatedPriceData(self.make_file(text), require_named_columns=True)
        page = source.load_initial()
        self.assertEqual(page[0][1:5], [4.0, 6.0, 3.5, 5.0])

    def test_require_named_columns_rejects_unnamed_headers(self) -> None:
        text = "a,b,c,d,e,f,g\n0,2024-01-01 00:00:00,x,1,3,0.5,2\n"
        with self.assertRaisesRegex(ValueError, "must name a date column"):
            PaginatedPriceData(self.make_file(text), require_named_columns=True)

    def test_named_header_missing_one_ohlc_column_is_rejected_when_required(self) -> None:
        text = "date,open,high,low\n2024-01-01 00:00:00,1,3,0.5\n"
        with self.assertRaisesRegex(ValueError, "must name a date column"):
            PaginatedPriceData(self.make_file(text), require_named_columns=True)

    def test_positional_fallback_still_applies_without_named_header(self) -> None:
        text = "a\nb\n" + "0,2024-01-01 00:00:00,x,1,3,0.5,2\n"
        source = PaginatedPriceData(self.make_file(text))
        self.assertEqual(dates(source.load_initial()), ["2024-01-01"])


    def test_ascending_and_descending_files_load_oldest_first(self) -> None:
        ascending = self.source_for([row("2020-01-01"), row("2020-06-01")])
        descending = self.source_for([row("2020-06-01"), row("2020-01-01")])
        self.assertEqual(dates(ascending.load_initial()), ["2020-01-01", "2020-06-01"])
        self.assertEqual(dates(descending.load_initial()), ["2020-01-01", "2020-06-01"])

    def test_common_date_formats_are_accepted(self) -> None:
        for date_text in (
            "2020-01-02", "2020-01-02 10:30", "2020-01-02 10:30:00",
            "2020-01-02T10:30:00", "2020/01/02", "2020/01/02 10:30:00", "2020-1-2",
        ):
            with self.subTest(date=date_text):
                text = "date,open,high,low,close\n" + f"{date_text},1,3,0.5,2\n"
                source = PaginatedPriceData(self.make_file(text), require_named_columns=True)
                self.assertEqual(dates(source.load_initial()), ["2020-01-02"])

    def test_date_only_and_time_rows_are_compared_by_timestamp(self) -> None:
        text = (
            "date,open,high,low,close\n"
            "2020-01-02 09:00,1,3,0.5,2\n"
            "2020-01-02 15:00,1,3,0.5,2\n"
        )
        source = PaginatedPriceData(self.make_file(text), require_named_columns=True)
        self.assertEqual(len(source.load_initial()), 2)

    def test_dollar_prefixed_prices_are_accepted(self) -> None:
        text = (
            "Date,Volume,Open,High,Low,Close\n"
            "2020-01-02,10,$38.58,$39.39,$38.55,$39.25\n"
        )
        source = PaginatedPriceData(self.make_file(text), require_named_columns=True)
        self.assertEqual(source.load_initial()[0][1:5], [38.58, 39.39, 38.55, 39.25])

    def test_real_ascending_dollar_samples_page_completely(self) -> None:
        root = Path(__file__).resolve().parent.parent / "data"
        for name, first in (
            ("AMZN_29_year_OHLCV.csv", "1997-05-15"), ("APPL_10_year_OHLC.csv", "2016-11-07"),
        ):
            with self.subTest(file=name):
                source = PaginatedPriceData(root / name, require_named_columns=True)
                actual = dates(source.load_initial())
                while source.has_more:
                    page = source.load_next()
                    self.assertTrue(page)
                    actual.extend(dates(page))
                self.assertEqual(actual[0], first)
                self.assertEqual(actual, sorted(actual))
                self.assertEqual(len(actual), len(set(actual)))

    def named_source(self, text: str) -> PaginatedPriceData:
        self.path = self.make_file(text)
        return PaginatedPriceData(self.path, require_named_columns=True)

    def file_text(self) -> str:
        return self.path.read_bytes().decode("utf-8")

    def test_append_adds_only_the_records_after_the_latest_date(self) -> None:
        source = self.named_source(NVDA_TEXT)
        self.assertEqual(source.append_records(FETCHED), 3)
        # The days that the file had keep the prices that it had for them.
        self.assertEqual(self.file_text(), NVDA_TEXT + (
            "2026-11-27,152.5,154,151.25,153,1200\n"
            "2026-11-30,153,155.75,152,154.5,1300\n"
            "2026-12-01,154.5,156,153.5,155,1400\n"
        ))

    def test_append_leaves_a_file_that_misses_nothing_untouched(self) -> None:
        self.path = self.make_file(NVDA_TEXT)
        # A time of change long ago, which any write would replace.
        os.utime(self.path, ns=(1_000_000_000, 1_000_000_000))
        source = PaginatedPriceData(self.path, require_named_columns=True)
        self.assertEqual(source.append_records(FETCHED[:2]), 0)
        self.assertEqual(source.append_records([]), 0)
        self.assertEqual(self.file_text(), NVDA_TEXT)
        self.assertEqual(self.path.stat().st_mtime_ns, 1_000_000_000)
        self.assertEqual(dates(source.load_initial()), ["2026-11-23", "2026-11-24", "2026-11-25"])
        self.assertFalse(source.has_more)

    def test_appended_records_are_the_next_page(self) -> None:
        source = self.named_source(NVDA_TEXT)
        self.assertEqual(dates(source.load_initial()), ["2026-11-23", "2026-11-24", "2026-11-25"])
        self.assertFalse(source.has_more)
        self.assertEqual(source.append_records(FETCHED), 3)
        self.assertTrue(source.has_more)
        page = source.load_next()
        self.assertEqual(dates(page), MISSING)
        self.assertEqual(page[0][1:5], [152.5, 154.0, 151.25, 153.0])
        self.assertEqual([record[5]["volume"] for record in page], [1200.0, 1300.0, 1400.0])
        self.assertFalse(source.has_more)
        self.assertEqual(source.load_next(), [])

    def test_append_before_the_first_page_and_between_pages(self) -> None:
        source = self.named_source(NVDA_TEXT)
        self.assertEqual(source.append_records(FETCHED), 3)
        self.assertEqual(
            dates(source.load_initial()), ["2026-11-23", "2026-11-24", "2026-11-25"] + MISSING)
        # The first record is older than a year, so the others wait for the next page.
        source = self.named_source(NVDA_TEXT.replace("2026-11-23", "2024-01-02"))
        self.assertEqual(dates(source.load_initial()), ["2024-01-02"])
        self.assertEqual(source.append_records(FETCHED), 3)
        self.assertEqual(dates(source.load_next()), ["2026-11-24", "2026-11-25"] + MISSING)
        self.assertFalse(source.has_more)

    def test_second_append_adds_only_what_is_still_missing(self) -> None:
        source = self.named_source(NVDA_TEXT)
        source.load_initial()
        self.assertEqual(source.append_records(FETCHED[:4]), 2)
        self.assertEqual(source.append_records(FETCHED[:4]), 0)
        self.assertEqual(source.append_records(FETCHED), 1)
        self.assertEqual(self.file_text(), NVDA_TEXT + (
            "2026-11-27,152.5,154,151.25,153,1200\n"
            "2026-11-30,153,155.75,152,154.5,1300\n"
            "2026-12-01,154.5,156,153.5,155,1400\n"
        ))
        self.assertEqual(dates(source.load_next()), MISSING)
        # The file is as good as one that was written in one go.
        again = PaginatedPriceData(self.path, require_named_columns=True)
        self.assertEqual(
            dates(again.load_initial()), ["2026-11-23", "2026-11-24", "2026-11-25"] + MISSING)

    def test_append_writes_each_value_in_its_column_of_the_file(self) -> None:
        text = (
            "APPL/USD\n"
            "Date,Volume,Open,High,Low,Close,3-Day CSMA,3-Day HSMA\n"
            "2026-11-24,10,$1.50,$3.00,$0.50,$2.00,,\n"
            "2026-11-25,10,$1.50,$3.00,$0.50,$2.00,$2.10,$3.10\n"
        )
        source = self.named_source(text)
        self.assertEqual(source.append_records(FETCHED), 3)
        # A price has the dollar sign that the file gives it. What is not a price is left empty.
        self.assertEqual(self.file_text(), text + (
            "2026-11-27,1200,$152.5,$154,$151.25,$153,,\n"
            "2026-11-30,1300,$153,$155.75,$152,$154.5,,\n"
            "2026-12-01,1400,$154.5,$156,$153.5,$155,,\n"
        ))
        page = source.load_initial()
        self.assertEqual(page[-1][1:5], [154.5, 156.0, 153.5, 155.0])
        self.assertEqual(page[-1][5]["volume"], 1400.0)

    def test_append_leaves_the_volume_out_of_a_file_without_a_volume_column(self) -> None:
        text = "date,open,high,low,close\n2026-11-25,1,3,0.5,2\n"
        source = self.named_source(text)
        # Nor does such a file need a volume.
        self.assertEqual(source.append_records(FETCHED[:3] + ["2026-11-30,153,155.75,152,154.5,"]), 2)
        self.assertEqual(self.file_text(), text + (
            "2026-11-27,152.5,154,151.25,153\n"
            "2026-11-30,153,155.75,152,154.5\n"
        ))
        self.assertEqual(dates(source.load_initial()), ["2026-11-25", "2026-11-27", "2026-11-30"])

    def test_append_writes_dates_the_way_the_file_writes_them(self) -> None:
        for latest, added in (
            ("2026-11-25 00:00:00", "2026-11-27 00:00:00"),
            ("2026-11-25T00:00:00", "2026-11-27T00:00:00"),
            # A time of the day does not make the day newer than the file's.
            ("2026-11-25 16:30", "2026-11-27 00:00"),
            ("2026/11/25", "2026/11/27"),
            ("2026/11/25 00:00:00", "2026/11/27 00:00:00"),
        ):
            with self.subTest(latest=latest):
                text = f"date,open,high,low,close,volume\n{latest},1,3,0.5,2,10\n"
                source = self.named_source(text)
                self.assertEqual(source.append_records(FETCHED[:3]), 1)
                self.assertEqual(self.file_text(), text + f"{added},152.5,154,151.25,153,1200\n")
                self.assertEqual(dates(source.load_initial()), ["2026-11-25", "2026-11-27"])

    def test_append_takes_the_latest_date_of_the_whole_file(self) -> None:
        # Newest first, and in no order at all: the last line does not hold the latest day.
        for order in ((2, 1, 0), (1, 2, 0)):
            with self.subTest(order=order):
                records = NVDA_TEXT.splitlines(keepends=True)
                text = "".join(records[:2] + [records[2 + index] for index in order])
                source = self.named_source(text)
                self.assertEqual(source.append_records(FETCHED), 3)
                self.assertTrue(self.file_text().startswith(text + "2026-11-27,"))
                self.assertEqual(
                    dates(source.load_initial()), ["2026-11-23", "2026-11-24", "2026-11-25"] + MISSING)

    def test_append_starts_a_new_line_in_a_file_that_ends_without_one(self) -> None:
        source = self.named_source(NVDA_TEXT[:-1])
        self.assertEqual(source.append_records(FETCHED[:3]), 1)
        self.assertEqual(self.file_text(), NVDA_TEXT + "2026-11-27,152.5,154,151.25,153,1200\n")
        self.assertEqual(
            dates(source.load_initial()), ["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-27"])

    def test_append_keeps_the_line_endings_and_finds_its_records_again(self) -> None:
        # A byte order mark, letters of two bytes and a record of two lines come before the
        # records that are added, and Windows line endings throughout.
        text = (
            "\ufeffNestlé/CHF\r\n"
            "date,open,high,low,close,volume,note\r\n"
            '2026-11-24,1,3,0.5,2,10,"two\r\nlines"\r\n'
            "2026-11-25,1,3,0.5,2,10,é\r\n"
        )
        source = self.named_source(text)
        self.assertEqual(source.ticker, "Nestlé/CHF")
        self.assertEqual(source.append_records(FETCHED), 3)
        self.assertEqual(self.file_text(), text + (
            "2026-11-27,152.5,154,151.25,153,1200,\r\n"
            "2026-11-30,153,155.75,152,154.5,1300,\r\n"
            "2026-12-01,154.5,156,153.5,155,1400,\r\n"
        ))
        page = source.load_initial()
        self.assertEqual(dates(page), ["2026-11-24", "2026-11-25"] + MISSING)
        self.assertEqual([record[4] for record in page[2:]], [153.0, 154.5, 155.0])
        # A second round starts from the records of the first.
        self.assertEqual(source.append_records(FETCHED + ["2026-12-02,155,157,154,156,1500"]), 1)
        self.assertEqual(dates(source.load_next()), ["2026-12-02"])
        self.assertTrue(self.file_text().endswith("1400,\r\n2026-12-02,155,157,154,156,1500,\r\n"))

    def test_append_puts_the_records_in_order_and_keeps_a_date_once(self) -> None:
        source = self.named_source(NVDA_TEXT)
        mixed = [FETCHED[4], FETCHED[2], "2026-11-27,9,9,9,9,9", FETCHED[3], FETCHED[0]]
        self.assertEqual(source.append_records(mixed), 3)
        self.assertEqual(self.file_text(), NVDA_TEXT + (
            "2026-11-27,152.5,154,151.25,153,1200\n"
            "2026-11-30,153,155.75,152,154.5,1300\n"
            "2026-12-01,154.5,156,153.5,155,1400\n"
        ))

    def test_append_stops_at_a_record_without_a_volume_that_the_file_needs(self) -> None:
        source = self.named_source(NVDA_TEXT)
        fetched = FETCHED[:3] + ["2026-11-30,153,155.75,152,154.5,", FETCHED[4]]
        # A later day is not added either, or the day without a volume would be missing for good.
        self.assertEqual(source.append_records(fetched), 1)
        self.assertEqual(self.file_text(), NVDA_TEXT + "2026-11-27,152.5,154,151.25,153,1200\n")
        # With that day as the first one to add, there is nothing that can be added.
        with self.assertRaisesRegex(ValueError, "2026-11-30.*volume"):
            source.append_records(fetched)
        self.assertEqual(self.file_text(), NVDA_TEXT + "2026-11-27,152.5,154,151.25,153,1200\n")

    def test_append_checks_every_line_before_it_writes(self) -> None:
        for bad_line, message in (
            ("2026-12-02,155,157,154,156", "New record 4: expected"),
            ("2026-12-02,155,157,154,156,1500,7", "New record 4: expected"),
            ("", "New record 4: expected"),
            ("Dec 2, 2026,155,157,154,156", "New record 4: invalid date"),
            ("2026-13-02,155,157,154,156,1500", "New record 4: invalid date"),
            ("2026-12-02,155,,154,156,1500", "New record 4: invalid OHLC"),
            ("2026-12-02,155,nan,154,156,1500", "New record 4: invalid OHLC"),
            ("2026-12-02,155,157,154,156,many", "New record 4: invalid volume"),
            ("2026-12-02,155,157,154,156,-5", "New record 4: invalid volume"),
            # One that would not be added is checked as well.
            ("2026-11-20,155,-,154,156,1500", "New record 4: invalid OHLC"),
        ):
            with self.subTest(line=bad_line):
                source = self.named_source(NVDA_TEXT)
                with self.assertRaisesRegex(ValueError, message):
                    source.append_records(FETCHED[:3] + [bad_line])
                self.assertEqual(self.file_text(), NVDA_TEXT)

    def test_append_refuses_a_file_that_was_changed_after_it_was_opened(self) -> None:
        source = self.named_source(NVDA_TEXT)
        # Somebody else adds a day that the fetched prices hold too.
        changed = NVDA_TEXT + "2026-11-27,1,3,0.5,2,10\n"
        self.path.write_text(changed, newline="")
        with self.assertRaisesRegex(ValueError, re.escape(self.path.name) + " has changed"):
            source.append_records(FETCHED)
        self.assertEqual(self.file_text(), changed)
        # The same number of bytes at another time is a change as well.
        source = PaginatedPriceData(self.path, require_named_columns=True)
        self.path.write_text(changed.replace("2026-11-27,1,", "2026-11-27,2,"), newline="")
        os.utime(self.path, ns=(1_000_000_000, 1_000_000_000))
        with self.assertRaisesRegex(ValueError, "has changed"):
            source.append_records(FETCHED)
        # Opened again, the file is added to, from the day after its own latest one.
        source = PaginatedPriceData(self.path, require_named_columns=True)
        self.assertEqual(source.append_records(FETCHED), 2)
        self.assertEqual(
            dates(source.load_initial()), ["2026-11-23", "2026-11-24", "2026-11-25"] + MISSING)

    def test_append_does_not_make_a_file_that_is_gone(self) -> None:
        source = self.named_source(NVDA_TEXT)
        self.path.unlink()
        with self.assertRaises(OSError):
            source.append_records(FETCHED)
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
