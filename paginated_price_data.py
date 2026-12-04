"""Chronological, calendar-based pagination of price CSV files.

The header row is located by name: a record that names a date column (``date``
or ``datetime``) and ``open``, ``high``, ``low`` and ``close``, matched without
regard to case. The asset ticker is the first value of a ``symbol`` column, or else
a lone record above the header that is not a URL. A ``volume`` column is kept when present
(thousands separators are allowed) and stored as ``volume`` in each row's indicators dictionary; other columns are ignored. Records may be in ascending or
descending order and must not repeat a timestamp. Dates may be written as
``YYYY-MM-DD``, ``YYYY-MM-DD HH:MM[:SS]`` (with a space or ``T`` separator) or
``YYYY/MM/DD``. OHLC values may carry a leading ``$``. When no header names the
columns, the file is read by position instead: the first ``skip_lines`` records
are skipped, the date is in column 1 and OHLC values are in columns 3 through 6. Timestamps and record offsets, including those of
quoted multiline records, are indexed at construction; rows are reread and
OHLC values converted only when a page is requested.

Call ``load_initial()`` once, then ``load_next()`` while ``has_more`` is true.
Rows are compatible with PriceDataPrepper: ``[date_parts, open, high, low,
close, indicators]``. Date parts are zero-padded strings and each indicators
dictionary is independent. A failed page conversion does not advance the
cursor. Input paths may be strings or pathlib.Path objects. An empty data
section raises ValueError.

``append_records()`` writes daily records of the days after the file's latest
date at the end of the file, laid out like the file's latest record, and
indexes them, so that they load as the next page. It writes only to a file
that is as it was when it was indexed.
"""

from __future__ import annotations

import calendar
import csv
import os
from bisect import bisect_left
from datetime import datetime
from math import isfinite
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

DATE_COLUMN_NAMES = ("date", "datetime")
DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M",
    "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y/%m/%d",
)
OHLC_COLUMN_NAMES = ("open", "high", "low", "close")
VOLUME_COLUMN_NAME = "volume"
# Positional layout used when no header record names the columns.
POSITIONAL_COLUMNS: Dict[str, int] = {"date": 1, "open": 3, "high": 4, "low": 5, "close": 6}
HEADER_SEARCH_RECORDS = 10


def _named_columns(row: List[str]) -> Optional[Dict[str, int]]:
    """Return the column index of each required field, or None if the row lacks any."""
    positions: Dict[str, int] = {}
    for index, name in enumerate(row):
        positions.setdefault(name.strip().lower(), index)
    date_name = next((name for name in DATE_COLUMN_NAMES if name in positions), None)
    if date_name is None or any(name not in positions for name in OHLC_COLUMN_NAMES):
        return None
    columns = {"date": positions[date_name]}
    columns.update({name: positions[name] for name in OHLC_COLUMN_NAMES})
    if "symbol" in positions:
        columns["symbol"] = positions["symbol"]
    if VOLUME_COLUMN_NAME in positions:
        columns[VOLUME_COLUMN_NAME] = positions[VOLUME_COLUMN_NAME]
    return columns


def _ticker_from_leading(rows: List[List[str]]) -> Optional[str]:
    """Return the first record above the header that holds a single value, unless it is a URL."""
    for row in rows:
        fields = [field.strip() for field in row if field.strip()]
        if len(fields) == 1 and "://" not in fields[0]:
            return fields[0]
    return None


def _add_months(anchor: datetime, months: int) -> Optional[datetime]:
    """Return an anchored calendar boundary, or None beyond datetime's range."""
    year, month = divmod(anchor.year * 12 + anchor.month - 1 + months, 12)
    if year > datetime.max.year:
        return None
    month += 1
    day = min(anchor.day, calendar.monthrange(year, month)[1])
    return anchor.replace(year=year, month=month, day=day)


def _parse_date(row: List[str], line: int, column: int = 1) -> datetime:
    if len(row) <= column:
        raise ValueError(f"CSV record ending on line {line}: missing date")
    value = row[column].strip()
    for date_format in DATE_FORMATS:
        try:
            return datetime.strptime(value, date_format)
        except ValueError:
            continue
    raise ValueError(f"CSV record ending on line {line}: invalid date {row[column]!r}")


def _date_format(text: str) -> str:
    """Return the first of DATE_FORMATS that reads a date."""
    for date_format in DATE_FORMATS:
        try:
            datetime.strptime(text, date_format)
        except ValueError:
            continue
        return date_format
    raise ValueError(f"invalid date {text!r}")


def _file_stamp(file: Any) -> Tuple[int, int]:
    """Return the size of an open file and the time of its last change."""
    status = os.fstat(file.fileno())
    return status.st_size, status.st_mtime_ns


def _parse_price(text: str) -> float:
    """Convert an OHLC field to float, accepting a leading dollar sign."""
    return float(text.strip().replace("$", ""))


def _parse_volume(text: str) -> float:
    """Convert a volume field to a non-negative float, accepting thousands separators."""
    value = float(text.strip().replace(",", ""))
    if not isfinite(value) or value < 0:
        raise ValueError("volume must be a finite, non-negative number")
    return value


class PaginatedPriceData:
    """Page oldest-first, with an initial year followed by three-month windows.

    All boundaries are exclusive and calculated from the oldest timestamp,
    avoiding drift after short months. Empty windows are skipped by load_next.
    Duplicate timestamps and malformed CSV dates raise ValueError during
    indexing. Malformed OHLC values raise ValueError
    when their page is loaded; filesystem errors propagate unchanged.
    """

    def __init__(
        self, file_path: Union[str, os.PathLike], skip_lines: int = 2,
        require_named_columns: bool = False,
    ) -> None:
        if isinstance(skip_lines, bool) or not isinstance(skip_lines, int) or skip_lines < 0:
            raise ValueError("skip_lines must be a non-negative integer")
        self._file_path = file_path
        records: List[Tuple[datetime, int, int]] = []
        with open(file_path, encoding="utf-8-sig", newline="") as file:
            # What append_records() knows the indexed file by.
            self._stamp = _file_stamp(file)
            reader = csv.reader(iter(file.readline, ""), strict=True)
            try:
                columns, leading = self._find_named_header(reader)
                if columns is None:
                    if require_named_columns:
                        raise ValueError(
                            "CSV header must name a date column (date or datetime) "
                            "and open, high, low and close columns"
                        )
                    file.seek(0)
                    reader = csv.reader(iter(file.readline, ""), strict=True)
                    for _ in range(skip_lines):
                        if next(reader, None) is None:
                            raise ValueError(
                                f"CSV must contain {skip_lines} header records to skip"
                            )
                    columns = POSITIONAL_COLUMNS
                    leading = []
                self._date_column = columns["date"]
                self._ohlc_columns = tuple(columns[name] for name in OHLC_COLUMN_NAMES)
                self._volume_column: Optional[int] = columns.get(VOLUME_COLUMN_NAME)
                symbol_column = columns.get("symbol")
                symbol: Optional[str] = None
                while True:
                    offset = file.tell()
                    row = next(reader, None)
                    if row is None:
                        break
                    line = reader.line_num
                    date = _parse_date(row, line, self._date_column)
                    records.append((date, offset, line))
                    if symbol is None and symbol_column is not None and len(row) > symbol_column:
                        symbol = row[symbol_column].strip() or None
            except csv.Error as exc:
                raise ValueError(f"Malformed CSV near line {reader.line_num}: {exc}") from exc

        if not records:
            raise ValueError("CSV contains no price records")
        self._ticker = symbol or _ticker_from_leading(leading)
        records.sort(key=lambda record: record[0])
        for earlier, later in zip(records, records[1:]):
            if earlier[0] == later[0]:
                raise ValueError(
                    f"CSV record ending on line {later[2]}: duplicate date "
                    f"{later[0].strftime('%Y-%m-%d %H:%M:%S')}"
                )
        self._records = records
        self._dates = [record[0] for record in self._records]
        self._cursor = 0
        self._interval = 0
        self._started = False

    @property
    def ticker(self) -> Optional[str]:
        """The asset ticker named by the file, or None when the file names none."""
        return self._ticker

    @property
    def has_volume(self) -> bool:
        """Whether the file has a volume column. When it does, each row's indicators dict holds ``volume``."""
        return self._volume_column is not None

    @staticmethod
    def _find_named_header(
        reader: Any,
    ) -> Tuple[Optional[Dict[str, int]], List[List[str]]]:
        """Return the columns of the first record that names them, and the records before it."""
        leading: List[List[str]] = []
        for _ in range(HEADER_SEARCH_RECORDS):
            row = next(reader, None)
            if row is None:
                break
            columns = _named_columns(row)
            if columns is not None:
                return columns, leading
            leading.append(row)
        return None, leading

    @property
    def has_more(self) -> bool:
        """Whether any records remain, including before the initial load."""
        return self._cursor < len(self._records)

    def _read_record(self, file: Any, date: datetime, offset: int, line: int) -> List[str]:
        """Reread an indexed record, which must still hold its date."""
        file.seek(offset)
        reader = csv.reader(iter(file.readline, ""), strict=True)
        try:
            row = next(reader, None)
        except csv.Error as exc:
            raise ValueError(f"Malformed CSV near indexed line {line}: {exc}") from exc
        if row is None:
            raise ValueError(f"CSV record at indexed line {line} is missing")
        if _parse_date(row, line, self._date_column) != date:
            raise ValueError(f"CSV timestamp changed at indexed line {line}")
        return row

    def _load_until(
        self, boundary: Optional[datetime], interval: int
    ) -> List[List[Any]]:
        end = len(self._records) if boundary is None else bisect_left(self._dates, boundary)
        page: List[List[Any]] = []
        with open(self._file_path, encoding="utf-8-sig", newline="") as file:
            for date, offset, line in self._records[self._cursor:end]:
                row = self._read_record(file, date, offset, line)
                if len(row) <= max(self._ohlc_columns):
                    raise ValueError(f"CSV record ending on line {line}: missing OHLC values")
                try:
                    prices = [_parse_price(row[column]) for column in self._ohlc_columns]
                    if not all(isfinite(value) for value in prices):
                        raise ValueError("non-finite price")
                except ValueError as exc:
                    raise ValueError(f"CSV record ending on line {line}: invalid OHLC values") from exc
                indicators: Dict[str, Any] = {"rsi": None, "ema": None, "sma": None}
                if self._volume_column is not None:
                    if len(row) <= self._volume_column:
                        raise ValueError(f"CSV record ending on line {line}: missing volume")
                    try:
                        indicators["volume"] = _parse_volume(row[self._volume_column])
                    except ValueError as exc:
                        raise ValueError(f"CSV record ending on line {line}: invalid volume") from exc
                page.append([
                    [f"{date.year:04d}", f"{date.month:02d}", f"{date.day:02d}"],
                    *prices,
                    indicators,
                ])
        self._cursor = end
        self._interval = interval
        return page

    def load_initial(self) -> List[List[Any]]:
        """Load the oldest year's records; calling this more than once is an error."""
        if self._started:
            raise RuntimeError("Initial page has already been loaded")
        page = self._load_until(_add_months(self._dates[0], 12), 0)
        self._started = True
        return page

    def load_next(self) -> List[List[Any]]:
        """Load the next nonempty three-month window, or [] when exhausted."""
        if not self._started:
            raise RuntimeError("Load the initial page first")
        if not self.has_more:
            return []
        anchor = self._dates[0]
        next_date = self._dates[self._cursor]
        months = (next_date.year - anchor.year) * 12 + next_date.month - anchor.month
        interval = max(self._interval + 1, (months - 12) // 3 + 1)
        boundary = _add_months(anchor, 12 + interval * 3)
        while boundary is not None and boundary <= next_date:
            interval += 1
            boundary = _add_months(anchor, 12 + interval * 3)
        return self._load_until(boundary, interval)

    def append_records(self, lines: Sequence[str]) -> int:
        """Add the records of the days after the latest date to the file, and return how many.

        Each line is ``date,open,high,low,close,volume``, with the date as ``YYYY-MM-DD`` and
        the volume empty where there is none. Lines may come in any order. Those for days up
        to the file's latest date are left out, and of two lines for one day the first counts.
        A record is written like the file's latest one: its date in that format, a ``$``
        before a price that has one there, each value in its column and the other columns
        empty. Where the file has a volume column, records are added only up to the first one
        without a volume.

        Raises ValueError before anything is written: for a line that is no such record, when
        the first record to add lacks the volume that the file has, and when the file is not
        as it was when it was indexed. Filesystem errors propagate unchanged.
        """
        days: Dict[datetime, List[str]] = {}
        for number, text in enumerate(lines, start=1):
            fields = [field.strip() for field in text.split(",")]
            if len(fields) != 6:
                raise ValueError(
                    f"New record {number}: expected date, open, high, low, close and volume"
                )
            try:
                day = datetime.strptime(fields[0], "%Y-%m-%d")
            except ValueError as exc:
                raise ValueError(f"New record {number}: invalid date {fields[0]!r}") from exc
            try:
                if not all(isfinite(float(field)) for field in fields[1:5]):
                    raise ValueError("non-finite price")
            except ValueError as exc:
                raise ValueError(f"New record {number}: invalid OHLC values") from exc
            if fields[5]:
                try:
                    _parse_volume(fields[5])
                except ValueError as exc:
                    raise ValueError(f"New record {number}: invalid volume") from exc
            days.setdefault(day, fields)

        latest = self._dates[-1].date()
        new_days = sorted(day for day in days if day.date() > latest)
        if self._volume_column is not None:
            for position, day in enumerate(new_days):
                if days[day][5]:
                    continue
                if position == 0:
                    raise ValueError(
                        f"The new record of {day:%Y-%m-%d} has no volume, and the file keeps "
                        "a volume for each record"
                    )
                # A later day is not added either, or this one would be missing for good.
                del new_days[position:]
                break
        if not new_days:
            return 0

        with open(self._file_path, "r+b") as file:
            if _file_stamp(file) != self._stamp:
                raise ValueError(
                    f"{os.path.basename(os.fspath(self._file_path))} has changed since it was "
                    "opened. Open it again to add records to it."
                )
            with open(self._file_path, encoding="utf-8-sig", newline="") as text_file:
                terminator = "\r\n" if text_file.readline().endswith("\r\n") else "\n"
                latest_row = self._read_record(text_file, *self._records[-1])
            date_format = _date_format(latest_row[self._date_column].strip())
            dollar = [
                column < len(latest_row) and latest_row[column].strip().startswith("$")
                for column in self._ohlc_columns
            ]
            columns = [self._date_column, *self._ohlc_columns]
            if self._volume_column is not None:
                columns.append(self._volume_column)
            width = max(len(latest_row), max(columns) + 1)
            chunks: List[bytes] = []
            for day in new_days:
                row = [""] * width
                row[self._date_column] = day.strftime(date_format)
                for column, price, sign in zip(self._ohlc_columns, days[day][1:5], dollar):
                    row[column] = ("$" if sign else "") + price
                if self._volume_column is not None:
                    row[self._volume_column] = days[day][5]
                chunks.append((",".join(row) + terminator).encode("utf-8"))
            # The last line of the file may end without a line ending.
            file.seek(-1, os.SEEK_END)
            start = b"" if file.read(1) in (b"\n", b"\r") else terminator.encode("utf-8")
            offset = file.seek(0, os.SEEK_END) + len(start)
            file.write(start + b"".join(chunks))
            file.flush()
            self._stamp = _file_stamp(file)

        # A record's offset is where its bytes start, which is what tell() gives for a line.
        line = max(record[2] for record in self._records)
        for day, chunk in zip(new_days, chunks):
            line += 1
            self._records.append((day, offset, line))
            self._dates.append(day)
            offset += len(chunk)
        return len(new_days)
