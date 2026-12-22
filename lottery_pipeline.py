#!/usr/bin/env python3
"""Fail-closed RTVE ingestion and publication for the lottery JSON API."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
import warnings
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from urllib3.exceptions import InsecureRequestWarning

warnings.filterwarnings(
    "ignore",
    message=r"Unverified HTTPS request is being made to host 'www\.rtve\.es'\.",
    category=InsecureRequestWarning,
)

try:
    import truststore

    truststore.inject_into_ssl()
except ImportError:
    # GitHub-hosted runners and most Python installations already have a usable
    # CA bundle. The optional dependency makes local Python use the OS trust
    # store as well for requests that verify TLS certificates.
    pass


MADRID = ZoneInfo("Europe/Madrid")
ROOT = Path(__file__).resolve().parent
OUTPUT_DIR = ROOT / "output"
USER_AGENT = "NumerosLoteriaNavidad/2026 (+https://github.com/pclemente/NumerosLoteriaNavidad)"
PUBLIC_BASE = "https://api-loteria.pabloclementeperez.com/output/"
WEB_ORIGIN = "https://loterianavidad.pabloclementeperez.com"
YEAR_PATTERN = re.compile(r"\b20\d{2}\b")


class PipelineError(RuntimeError):
    """A source or candidate failed a publication safety check."""


class NoResultsYet(PipelineError):
    """A valid current draw is still waiting for its first award."""


class PublicationMismatch(PipelineError):
    """Pages has not published the matching checkout yet."""


class PrizeCorrection(PipelineError):
    """An already published prize is missing or smaller in the new data."""


@dataclass(frozen=True)
class SummaryGroup:
    css_class: str
    keys: tuple[str, ...]
    width: int


@dataclass(frozen=True)
class DrawConfig:
    key: str
    label: str
    year: int
    month: int
    day: int
    hour: int
    source_path: str
    numbers_file: str
    summary_file: str
    status_file: str
    current_status_file: str
    groups: tuple[SummaryGroup, ...]
    minimum_major_prizes: tuple[tuple[str, int], ...]
    expected_total: int

    @property
    def source_root(self) -> str:
        return f"https://www.rtve.es/loterias/{self.source_path}/"

    @property
    def summary_container_id(self) -> str:
        return f"viewLoteria{self.year}"

    @property
    def filenames(self) -> tuple[str, str, str]:
        return self.numbers_file, self.summary_file, self.status_file

    @property
    def publication_filenames(self) -> tuple[str, str, str, str]:
        return (*self.filenames, self.current_status_file)

    @property
    def draw_datetime(self) -> datetime:
        return datetime(self.year, self.month, self.day, self.hour, tzinfo=MADRID)

    @property
    def summary_keys(self) -> tuple[str, ...]:
        return tuple(key for group in self.groups for key in group.keys)

    @property
    def five_digit_summary_keys(self) -> tuple[str, ...]:
        return tuple(key for group in self.groups if group.width == 5 for key in group.keys)


NAVIDAD = DrawConfig(
    key="navidad",
    label="Lotería de Navidad",
    year=2026,
    month=12,
    day=22,
    hour=9,
    source_path="loteria-navidad",
    numbers_file="LoteriaNavidad.json",
    summary_file="LoteriaNavidadResumen.json",
    status_file="LoteriaNavidadStatus.json",
    current_status_file="LoteriaNavidadCurrentStatus.json",
    groups=(
        SummaryGroup("p1", ("numero1",), 5),
        SummaryGroup("p2", ("numero2",), 5),
        SummaryGroup("p3", ("numero3",), 5),
        SummaryGroup("p4", ("numero4", "numero5"), 5),
        SummaryGroup(
            "p5",
            tuple(f"numero{index}" for index in range(6, 14)),
            5,
        ),
    ),
    minimum_major_prizes=(
        ("numero1", 4_000_000),
        ("numero2", 1_250_000),
        ("numero3", 500_000),
        ("numero4", 200_000),
        ("numero5", 200_000),
        ("numero6", 60_000),
        ("numero7", 60_000),
        ("numero8", 60_000),
        ("numero9", 60_000),
        ("numero10", 60_000),
        ("numero11", 60_000),
        ("numero12", 60_000),
        ("numero13", 60_000),
    ),
    expected_total=14_000_000,
)

NINO = DrawConfig(
    key="nino",
    label="Lotería del Niño",
    year=2027,
    month=1,
    day=6,
    hour=12,
    source_path="loteria-nino",
    numbers_file="LoteriaElNino.json",
    summary_file="LoteriaElNinoResumen.json",
    status_file="LoteriaElNinoStatus.json",
    current_status_file="LoteriaElNinoCurrentStatus.json",
    groups=(
        SummaryGroup("p1", ("Primer_premio",), 5),
        SummaryGroup("p2", ("Segundo_Premio",), 5),
        SummaryGroup("p3", ("Tercer_Premio",), 5),
        SummaryGroup("p4", ("Extraccion_4_cifras_1", "Extraccion_4_cifras_2"), 4),
        SummaryGroup(
            "p5",
            tuple(f"Extraccion_3_cifras_{index}" for index in range(1, 15)),
            3,
        ),
        SummaryGroup(
            "p6",
            tuple(f"Extraccion_2_cifras_{index}" for index in range(1, 6)),
            2,
        ),
        SummaryGroup("p7", ("Reintegro_1", "Reintegro_2", "Reintegro_3"), 1),
    ),
    minimum_major_prizes=(
        ("Primer_premio", 2_000_000),
        ("Segundo_Premio", 750_000),
        ("Tercer_Premio", 250_000),
    ),
    expected_total=14_000_000,
)

CONFIGS = {config.key: config for config in (NAVIDAD, NINO)}

CURRENT_STATUS_DETAILS = {
    0: ("not_started", "El sorteo aún no ha comenzado."),
    1: ("in_progress", "El sorteo está en curso."),
    2: (
        "completed_pending_verification",
        "El sorteo ha finalizado.",
    ),
    3: ("official_list_available", "La lista oficial del sorteo está disponible."),
    4: (
        "officially_verified",
        "Los resultados del sorteo se han verificado con la lista oficial.",
    ),
}


def current_status_payload(
    config: DrawConfig, status: int, *, via_draw_tables: bool = False
) -> dict[str, Any]:
    """Return the public status contract for the configured season."""
    try:
        state, message = CURRENT_STATUS_DETAILS[status]
    except KeyError as error:
        raise PipelineError(f"unknown lottery status {status}") from error
    if via_draw_tables:
        if config.key != "navidad" or status != 4:
            raise PipelineError("draw table verification requires a completed Navidad result")
        state = "results_cross_checked"
        message = "Sorteo finalizado. Premios contrastados con las extracciones de SELAE."
    return {
        "year": config.year,
        "status": status,
        "state": state,
        "message": message,
        "drawDate": config.draw_datetime.isoformat(timespec="seconds"),
        "timezone": "Europe/Madrid",
        "error": 0,
    }


def _integer(value: Any, label: str) -> int:
    if isinstance(value, bool):
        raise PipelineError(f"{label} must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        return int(value)
    raise PipelineError(f"{label} must be an integer")


def _title(soup: BeautifulSoup, source: str) -> str:
    if soup.title is None:
        raise PipelineError(f"{source}: missing HTML title")
    return soup.title.get_text(" ", strip=True)


def _require_title_year(
    soup: BeautifulSoup,
    config: DrawConfig,
    source: str,
    *,
    allow_missing: bool = False,
) -> None:
    title = _title(soup, source)
    years = {int(match) for match in YEAR_PATTERN.findall(title)}
    if allow_missing and not years:
        draw_word = "Navidad" if config.key == "navidad" else "Niño"
        if draw_word not in title:
            raise PipelineError(f"{source}: title does not identify {config.label}")
        return
    if years != {config.year}:
        rendered = ", ".join(str(year) for year in sorted(years)) or "none"
        raise PipelineError(
            f"{source}: expected {config.year} in the source title, found {rendered}"
        )


def _number_text(value: str, width: int, label: str) -> int:
    digits = re.sub(r"[.\s]", "", value)
    if not digits.isascii() or not digits.isdigit() or len(digits) > width:
        raise PipelineError(f"{label}: invalid prize number {value!r}")
    return int(digits)


def parse_summary_html(html: str, config: DrawConfig) -> dict[str, int]:
    """Parse a year-pinned RTVE summary, leaving undrawn prizes at -1."""
    soup = BeautifulSoup(html, "html.parser")
    _require_title_year(soup, config, "summary")
    container = soup.find("ol", id=config.summary_container_id)
    if container is None:
        available = sorted(
            value
            for tag in soup.find_all("ol", id=True)
            if (value := tag.get("id", "")).startswith("viewLoteria")
        )
        raise PipelineError(
            f"summary: missing {config.summary_container_id}; available containers: "
            f"{', '.join(available) or 'none'}"
        )

    summary = {key: -1 for key in config.summary_keys}
    groups_found = 0
    for group in config.groups:
        item = container.find("li", class_=group.css_class)
        if item is None:
            continue
        groups_found += 1
        values = [span.get_text(" ", strip=True) for span in item.find_all("span")]
        populated = [
            value for value in values
            if value and not re.fullmatch(r"-1|[-–—·\s]+", value)
        ]
        if len(populated) > len(group.keys):
            raise PipelineError(
                f"summary: {group.css_class} has {len(populated)} values; "
                f"expected at most {len(group.keys)}"
            )
        for key, value in zip(group.keys, populated):
            summary[key] = _number_text(value, group.width, f"summary {key}")
    if not groups_found:
        raise PipelineError("summary: no recognized prize groups")
    return summary


def _currency_value(value: str) -> int:
    normalized = value.replace(".", "").replace("€", "").strip()
    if not normalized.isdigit():
        raise PipelineError(f"invalid prize amount {value!r}")
    amount = int(normalized)
    if amount <= 0:
        raise PipelineError(f"prize amount must be positive, got {amount}")
    return amount


def parse_numbers_html(html: str, config: DrawConfig, source: str = "numbers") -> dict[str, str]:
    """Parse one RTVE number-range page after checking its title year."""
    soup = BeautifulSoup(html, "html.parser")
    # RTVE's range-page titles currently omit the draw year. The year is
    # authoritative on the separately fetched summary title/container; a range
    # page that does declare a year must still declare the expected one.
    _require_title_year(soup, config, source, allow_missing=True)
    table = soup.find("table", id="millares")
    if table is None:
        raise PipelineError(f"{source}: missing table#millares")

    prizes: dict[str, str] = {}
    skipped_amounts = 0
    for row in table.find_all("tr"):
        cells = row.find_all("td", recursive=False)
        number_node = row.select_one(".n") if len(cells) == 1 or row.get("class") else None
        amount_node = row.select_one(".p") if len(cells) == 1 or row.get("class") else None
        if number_node is not None and amount_node is not None:
            # Main-prize rows use one colspan cell (for example 06.703 as
            # ``tr.p1``), so they must be parsed before the ordinary 3-cell
            # rows. This also preserves a leading zero until canonicalization.
            number_text = number_node.get_text(" ", strip=True).replace(".", "")
            amount_text = amount_node.get_text(" ", strip=True)
        elif len(cells) == 3:
            number_text = cells[0].get_text(" ", strip=True).replace(".", "")
            amount_text = cells[2].get_text(" ", strip=True)
        else:
            # The outer row labels the whole range and contains a nested table.
            if cells and not row.find("tr") and re.search(r"\d\s*€", row.get_text(" ", strip=True)):
                skipped_amounts += 1
            continue
        if not number_text.isdigit():
            if re.search(r"\d\s*€", amount_text):
                skipped_amounts += 1
            continue
        number = int(number_text)
        if not 0 <= number <= 99_999:
            raise PipelineError(f"{source}: number {number} is outside 00000...99999")
        amount = _currency_value(amount_text)
        key = str(number)
        rendered_amount = str(amount)
        previous = prizes.get(key)
        if previous is not None and previous != rendered_amount:
            raise PipelineError(f"{source}: conflicting amounts for number {number:05d}")
        prizes[key] = rendered_amount
    rendered_amounts = len(re.findall(r"\d\s*€", table.get_text(" ", strip=True)))
    if skipped_amounts:
        warnings.warn(f"{source}: {skipped_amounts} prize rows could not be read", RuntimeWarning)
    elif rendered_amounts and rendered_amounts != len(prizes):
        warnings.warn(f"{source}: {rendered_amounts} amounts for {len(prizes)} numbers", RuntimeWarning)
    return prizes


def fetch_text(url: str) -> str:
    if urlparse(url).scheme != "https":
        raise PipelineError(f"refusing non-HTTPS source: {url}")
    for attempt in range(3):
        try:
            response = requests.get(
                url,
                headers={"User-Agent": USER_AGENT, "Accept": "text/html", "Cache-Control": "no-cache"},
                timeout=(8, 25),
                verify=False,
            )
            if response.status_code not in {408, 429, 500, 502, 503, 504} or attempt == 2:
                response.raise_for_status()
                break
        except requests.exceptions.SSLError:
            raise
        except (requests.Timeout, requests.ConnectionError):
            if attempt == 2:
                raise
        time.sleep(2 ** attempt)
    if urlparse(response.url).scheme != "https":
        raise PipelineError(f"source redirected away from HTTPS: {response.url}")
    return response.text


def _numbers_urls(config: DrawConfig) -> list[str]:
    return [
        f"{config.source_root}Loteria_{start:05d}.shtml"
        for start in range(0, 100_000, 5_000)
    ]


def fetch_source(config: DrawConfig) -> tuple[str, list[tuple[str, str]]]:
    # RTVE's CDN can serve an older range even with Cache-Control: no-cache.
    # Use the same cache key for the summary and all twenty ranges in this pass.
    minute = int(time.time() // 60)

    def fetch_current(url: str) -> str:
        return fetch_text(f"{url}?minute={minute}")

    summary_html = fetch_current(config.source_root)
    # Don't request twenty more pages when the landing page is for a different year.
    parse_summary_html(summary_html, config)
    urls = _numbers_urls(config)
    with ThreadPoolExecutor(max_workers=5) as executor:
        pages = list(executor.map(fetch_current, urls))
    return summary_html, list(zip(urls, pages))


def _madrid_now() -> datetime:
    return datetime.now(tz=MADRID)


def _require_draw_started(config: DrawConfig, now: datetime | None = None) -> datetime:
    current = (now or _madrid_now()).astimezone(MADRID)
    if current < config.draw_datetime:
        raise PipelineError(
            f"{config.label} {config.year} has not reached its draw date and time "
            f"({config.draw_datetime.isoformat(timespec='seconds')})"
        )
    return current


def build_candidate(
    config: DrawConfig,
    summary_html: str,
    number_pages: Iterable[tuple[str, str]],
    now: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Build and validate an in-memory publication candidate."""
    observed_at = _require_draw_started(config, now)
    if observed_at.year != config.year:
        raise PipelineError(
            f"candidate timestamp year {observed_at.year} does not match {config.year}"
        )

    parsed_summary = parse_summary_html(summary_html, config)
    drawn_count = sum(value >= 0 for value in parsed_summary.values())
    prizes: dict[str, str] = {}
    pending_ranges = dict(zip(_numbers_urls(config), range(0, 100_000, 5000)))
    for source, html in number_pages:
        if source not in pending_ranges:
            raise PipelineError(f"unexpected or repeated number-range page: {source}")
        start = pending_ranges.pop(source)
        for number, amount in parse_numbers_html(html, config, source).items():
            if not start <= int(number) < start + 5000:
                raise PipelineError(f"{source}: number {int(number):05d} outside its range")
            prizes[number] = amount
    if pending_ranges:
        raise PipelineError(f"missing number-range pages: {', '.join(pending_ranges)}")
    if not prizes:
        if drawn_count == 0:
            raise NoResultsYet("source has no awards yet; preserving published history")
        raise PipelineError("source has no awarded numbers; preserving published history")

    complete = drawn_count == len(config.summary_keys)
    if config.key == "navidad":
        # The last major prize can precede dozens of pedreas. A full summary
        # alone must never turn remaining tickets into provisional losses.
        complete = complete and sum(map(int, prizes.values())) == config.expected_total
    status = 2 if complete else 1
    # The legacy UIKit controllers decode this complete object as
    # ``[String: String]``, so every value in the numbers payload (including
    # metadata) must remain a JSON string.
    numbers: dict[str, Any] = {"status": str(status), "year": str(config.year)}
    numbers.update({key: prizes[key] for key in sorted(prizes, key=int)})

    summary: dict[str, Any] = {
        "timestamp": int(observed_at.timestamp()),
        "status": status,
        "year": config.year,
    }
    summary.update(parsed_summary)
    if config.key == "navidad":
        summary.update(
            {
                "fraseSorteoPDF": "",
                "fraseListaPDF": "",
                "listaPDF": "",
                "urlAudio": "",
                "error": 0,
            }
        )

    status_payload = {"status": status, "year": config.year, "error": 0}
    if config.key == "navidad" and status >= 2:
        status_payload["message"] = current_status_payload(config, status)["message"]
    candidate = {
        config.numbers_file: numbers,
        config.summary_file: summary,
        config.status_file: status_payload,
        config.current_status_file: current_status_payload(config, status),
    }
    validate_payloads(config, candidate, config.year, require_explicit_year=True)
    return candidate


def _read_payloads(
    config: DrawConfig,
    directory: Path,
    *,
    include_current_status: bool = False,
) -> dict[str, dict[str, Any]]:
    payloads: dict[str, dict[str, Any]] = {}
    filenames = config.publication_filenames if include_current_status else config.filenames
    for filename in filenames:
        path = directory / filename
        try:
            with path.open(encoding="utf-8") as handle:
                value = json.load(handle)
        except (OSError, json.JSONDecodeError) as error:
            raise PipelineError(f"cannot read {path}: {error}") from error
        if not isinstance(value, dict):
            raise PipelineError(f"{path}: top-level JSON value must be an object")
        payloads[filename] = value
    return payloads


def _payload_years(
    config: DrawConfig,
    payloads: dict[str, dict[str, Any]],
    require_explicit_year: bool,
) -> set[int]:
    years: set[int] = set()
    # The dedicated current-season endpoint intentionally has a newer year
    # while the legacy triplet remains historical. Its year is validated
    # separately whenever it is part of a publication candidate.
    for filename in config.filenames:
        payload = payloads[filename]
        if "year" in payload:
            years.add(_integer(payload["year"], f"{filename}.year"))
        elif require_explicit_year:
            raise PipelineError(f"{filename}: missing explicit year")

    summary = payloads[config.summary_file]
    if require_explicit_year and "timestamp" not in summary:
        raise PipelineError(f"{config.summary_file}: missing timestamp")
    if "timestamp" in summary:
        timestamp = _integer(summary["timestamp"], f"{config.summary_file}.timestamp")
        if timestamp <= 0:
            raise PipelineError(f"{config.summary_file}: timestamp must be positive")
        try:
            observed = datetime.fromtimestamp(timestamp, tz=MADRID)
        except (OSError, OverflowError, ValueError) as error:
            raise PipelineError("invalid summary timestamp") from error
        if require_explicit_year and observed < config.draw_datetime and summary.get("status") != 0:
            raise PipelineError("summary timestamp precedes the draw")
        years.add(observed.year)
    if not years:
        raise PipelineError("payload set does not declare a source year")
    return years


def _summary_values(config: DrawConfig, summary: dict[str, Any]) -> dict[str, int]:
    values: dict[str, int] = {}
    for group in config.groups:
        for key in group.keys:
            if key not in summary:
                raise PipelineError(f"{config.summary_file}: missing {key}")
            value = _integer(summary[key], f"{config.summary_file}.{key}")
            if value < -1 or value >= 10**group.width:
                raise PipelineError(
                    f"{config.summary_file}.{key}: {value} does not fit {group.width} digits"
                )
            values[key] = value
    return values


def _prizes(config: DrawConfig, numbers: dict[str, Any]) -> dict[str, int]:
    prizes: dict[str, int] = {}
    for key, raw_value in numbers.items():
        if not key.isdigit():
            continue
        number = int(key)
        if not 0 <= number <= 99_999 or key != str(number):
            raise PipelineError(f"{config.numbers_file}: invalid canonical number key {key!r}")
        value = _integer(raw_value, f"{config.numbers_file}.{key}")
        if value <= 0:
            raise PipelineError(f"{config.numbers_file}.{key}: prize must be positive")
        prizes[key] = value
    return prizes


def _validate_summary_coverage(
    config: DrawConfig,
    summary_values: dict[str, int],
    prizes: dict[str, int],
) -> None:
    minimum_prizes = dict(config.minimum_major_prizes)
    for key in config.five_digit_summary_keys:
        number = summary_values[key]
        if number < 0:
            continue
        actual_prize = prizes.get(str(number), 0)
        minimum_prize = minimum_prizes[key]
        if actual_prize < minimum_prize:
            raise PipelineError(
                f"{config.summary_file}.{key}={number:05d} has prize {actual_prize}; "
                f"expected at least {minimum_prize} in {config.numbers_file}"
            )


def _validate_christmas_prizes(
    summary: dict[str, int], prizes: dict[str, int], status: int, pending_pedreas: int = 0
) -> set[int]:
    """Validate the distribution and identify the pedreas included in the totals."""
    winners = [summary[key] for key in NAVIDAD.five_digit_summary_keys]
    drawn = {n for n in winners if n >= 0}
    if len(drawn) != sum(n >= 0 for n in winners):
        raise PipelineError("duplicate Navidad major prize")
    if not drawn:
        # The first awards can all be pedreas. A stale range from a completed
        # draw would also have refunds, endings or majors, and must not pass.
        if len(prizes) > 1794 or any(value != 1000 for value in prizes.values()):
            raise PipelineError("no drawn summary prizes: expected only Navidad pedreas")
        return {int(number) for number in prizes}

    total = sum(prizes.values())
    if total > NAVIDAD.expected_total:
        raise PipelineError(f"prize fund exceeds {NAVIDAD.expected_total}")
    if status >= 2 and total + pending_pedreas * 1000 != NAVIDAD.expected_total:
        raise PipelineError(f"prize fund is {total}; expected {NAVIDAD.expected_total}")

    # Each announced major makes a set of amounts possible. Unversioned range
    # pages must not introduce refunds from another draw before the Gordo.
    components: dict[int, list[int]] = defaultdict(list)
    for index, (key, amount) in enumerate(NAVIDAD.minimum_major_prizes):
        winner = summary[key]
        if winner < 0:
            continue
        components[winner].append(amount)
        if index < 5:
            start = winner // 100 * 100
            for number in range(start, start + 100):
                if number != winner:
                    components[number].append(1000)
        if index < 3:
            for neighbour in ((winner - 1) % 100_000, (winner + 1) % 100_000):
                components[neighbour].append((20_000, 12_500, 9_600)[index])
            for number in range(winner % 100, 100_000, 100):
                if number != winner:
                    components[number].append(1000)
    if winners[0] >= 0:
        for number in range(winners[0] % 10, 100_000, 10):
            if number != winners[0]:
                components[number].append(200)
    actual = {int(key): value for key, value in prizes.items()}
    pedreas: set[int] = set()
    for number, value in actual.items():
        parts = components.get(number, ())
        extra = value - sum(parts)
        if extra == 0:
            continue
        if extra == 1000 and number not in drawn:
            pedreas.add(number)
            continue
        if extra == 1000 and status == 1:
            # In the 2025 provisional feed two main-prize rows later grew
            # by 1,000. Keep the source amount provisional without counting
            # another pedrea or accepting such a discrepancy at completion.
            continue
        if status >= 2:
            raise PipelineError(f"unexpected final amount for {number:05d}")
        # During the draw a range can still show an earlier subtotal.
        possible = {0} if number in drawn else {0, 1000}
        for part in parts:
            possible |= {subtotal + part for subtotal in possible}
        if value not in possible:
            raise PipelineError(f"unexpected Navidad prize {value} for {number:05d}")
    if len(pedreas) > 1794:
        raise PipelineError("too many Navidad pedreas")
    if status >= 2 and (len(pedreas) + pending_pedreas != 1794 or not components.keys() <= actual.keys()):
        raise PipelineError("incomplete Navidad final prize coverage")
    return pedreas


def verify_draw_tables(
    payloads: dict[str, dict[str, Any]], html: str
) -> None:
    """Compare all 1,807 direct extractions, including overlapping ticket prizes."""
    validate_payloads(NAVIDAD, payloads, NAVIDAD.year, require_explicit_year=True, strict_final=True)
    summary = _summary_values(NAVIDAD, payloads[NAVIDAD.summary_file])
    prizes = _prizes(NAVIDAD, payloads[NAVIDAD.numbers_file])
    pedreas = _validate_christmas_prizes(summary, prizes, 4)
    expected = {summary[key]: amount for key, amount in NAVIDAD.minimum_major_prizes}
    expected.update({number: 1000 for number in pedreas})
    observed: dict[int, int] = {}
    for cell in BeautifulSoup(html, "html.parser").select("table.alambres tr td"):
        number, amount = cell.find("p"), cell.find("span")
        if number is None or amount is None:
            raise PipelineError("malformed SELAE table cell")
        label = number.get_text(strip=True)
        value = amount.get_text(strip=True)
        if label == value == "--":
            continue
        if not re.fullmatch(r"[0-9]{5}", label):
            raise PipelineError("invalid number in SELAE table")
        key = int(label)
        if key in observed:
            raise PipelineError(f"duplicate SELAE extraction {label}")
        observed[key] = _currency_value(value)
    mismatches = sorted(n for n in expected.keys() | observed.keys() if expected.get(n) != observed.get(n))
    if mismatches:
        raise PipelineError(
            f"SELAE tables differ on {len(mismatches)} numbers, first {mismatches[0]:05d}"
        )


def _validate_current_status(
    config: DrawConfig,
    payload: dict[str, Any],
    status: int,
    *,
    via_draw_tables: bool = False,
) -> None:
    expected = current_status_payload(config, status, via_draw_tables=via_draw_tables)
    if set(payload) != set(expected):
        missing = sorted(set(expected) - set(payload))
        extra = sorted(set(payload) - set(expected))
        raise PipelineError(
            f"{config.current_status_file}: invalid fields; missing={missing}, extra={extra}"
        )
    for field, expected_value in expected.items():
        actual_value = payload[field]
        if type(actual_value) is not type(expected_value) or actual_value != expected_value:
            raise PipelineError(
                f"{config.current_status_file}.{field}: expected {expected_value!r}, "
                f"found {actual_value!r}"
            )


def validate_payloads(
    config: DrawConfig,
    payloads: dict[str, dict[str, Any]],
    expected_year: int,
    *,
    require_explicit_year: bool,
    strict_final: bool = False,
) -> dict[str, int]:
    """Validate the cross-file API contract and return useful counts."""
    missing = set(config.filenames) - set(payloads)
    if missing:
        raise PipelineError(f"missing payloads: {', '.join(sorted(missing))}")

    years = _payload_years(config, payloads, require_explicit_year)
    if years != {expected_year}:
        rendered = ", ".join(str(year) for year in sorted(years))
        raise PipelineError(f"expected source year {expected_year}, found {rendered}")

    numbers = payloads[config.numbers_file]
    summary = payloads[config.summary_file]
    status_payload = payloads[config.status_file]
    if require_explicit_year:
        if any(not isinstance(value, str) for value in numbers.values()):
            raise PipelineError("numbers must contain only strings for iOS")
        if any(type(payload[key]) is not int for payload in (summary, status_payload)
               for key in ("year", "status") if key in payload):
            raise PipelineError("summary and status metadata must be integers")
    statuses = {
        _integer(numbers.get("status"), f"{config.numbers_file}.status"),
        _integer(summary.get("status"), f"{config.summary_file}.status"),
        _integer(status_payload.get("status"), f"{config.status_file}.status"),
    }
    if len(statuses) != 1:
        raise PipelineError(f"payload statuses disagree: {sorted(statuses)}")
    status = statuses.pop()
    if status not in {0, 1, 2, 3, 4}:
        raise PipelineError(f"unknown lottery status {status}")
    via_draw_tables = summary.get("verificationMethod") == "draw_tables"
    expected = current_status_payload(config, status, via_draw_tables=via_draw_tables)
    if "message" in status_payload and status_payload["message"] != expected["message"]:
        raise PipelineError("status message differs from CurrentStatus")
    if config.current_status_file in payloads:
        _validate_current_status(
            config,
            payloads[config.current_status_file],
            status,
            via_draw_tables=via_draw_tables,
        )
    for filename, payload in payloads.items():
        if "error" in payload and _integer(payload["error"], f"{filename}.error") != 0:
            raise PipelineError(f"{filename}: source error is nonzero")

    summary_values = _summary_values(config, summary)
    prizes = _prizes(config, numbers)
    drawn_count = sum(value >= 0 for value in summary_values.values())
    _validate_summary_coverage(config, summary_values, prizes)

    if status == 0:
        if drawn_count or prizes:
            raise PipelineError("status 0 payload contains published prizes")
    elif status == 1 and config.key == "navidad" and drawn_count == 0:
        # A confirmed start can precede RTVE's first award. An empty list
        # keeps tickets pending and must not reset a previous publication.
        if not prizes and (
            expected_year != config.year
            or numbers.get("year") != str(config.year)
            or summary.get("year") != config.year
            or status_payload.get("year") != config.year
            or _integer(summary.get("timestamp"), "start time") < config.draw_datetime.timestamp()
        ):
            raise PipelineError("empty live draw requires a current-year start timestamp")
    elif not prizes or not drawn_count:
        raise PipelineError(f"status {status} payload has no results")
    if status >= 2 and drawn_count != len(summary_values):
        raise PipelineError(f"status {status} summary still has pending prizes")
    if strict_final:
        if status < 2:
            raise PipelineError("final validation requires a completed status")
        _validate_final_coverage(config, summary_values, prizes)
    if config.key == "navidad" and (require_explicit_year or strict_final):
        pending = summary.get("pendingPedreas", 0)
        if "pendingPedreas" in summary and (
            status != 2 or strict_final or type(pending) is not int or not 0 < pending < 1794
        ):
            raise PipelineError("pending pedreas allowed only after closing and before verification")
        _validate_christmas_prizes(summary_values, prizes, status, pending)
        if "correctedAt" in summary or "prizeTotal" in summary:
            if (
                drawn_count != len(summary_values)
                or any(type(summary.get(key)) is not int for key in ("timestamp", "correctedAt", "prizeTotal"))
                or not config.draw_datetime.timestamp() <= summary["correctedAt"] <= summary["timestamp"]
                or summary["prizeTotal"] != sum(prizes.values())
            ):
                raise PipelineError("inconsistent Navidad correction metadata")

    return {"year": expected_year, "status": status, "summary": drawn_count, "numbers": len(prizes)}


def _validate_final_coverage(
    config: DrawConfig,
    summary_values: dict[str, int],
    prizes: dict[str, int],
) -> None:
    if len(prizes) < 10_000:
        raise PipelineError("final number list has fewer than 10,000 awarded numbers")
    for group in config.groups:
        for key in group.keys:
            value = summary_values[key]
            if value < 0:
                raise PipelineError(f"final summary still has pending {key}")
            suffix = f"{value:0{group.width}d}"
            required = 10 ** (5 - group.width)
            matches = sum(f"{int(number):05d}".endswith(suffix) for number in prizes)
            if matches != required:
                raise PipelineError(
                    f"{key} suffix {suffix} covers {matches} numbers; expected {required}"
                )
    if config.key == "navidad":
        refund = str(summary_values["numero1"])[-1]
        matches = sum(str(int(number))[-1] == refund for number in prizes)
        if matches != 10_000:
            raise PipelineError(
                f"Navidad refund digit {refund} covers {matches} numbers; expected 10000"
            )
    total = sum(prizes.values())
    if total != config.expected_total:
        raise PipelineError(
            f"prize fund is {total}; expected {config.expected_total} before status 4"
        )


def write_payloads(directory: Path, payloads: dict[str, dict[str, Any]]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for filename, payload in payloads.items():
        path = directory / filename
        temporary = path.with_name(f".{path.name}.tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temporary, path)


def _report_navidad_progress(html: str, candidate: dict[str, dict[str, Any]]) -> None:
    """Explain why a full summary can still be missing prize money."""
    summary = candidate[NAVIDAD.summary_file]
    if any(summary[key] < 0 for key in NAVIDAD.summary_keys):
        return
    total = sum(_prizes(NAVIDAD, candidate[NAVIDAD.numbers_file]).values())
    print(
        f"RTVE: 13 major prizes, {total} EUR per series, "
        f"{NAVIDAD.expected_total - total} EUR pending"
    )
    # A link is a review aid only. It cannot confirm an official result.
    for link in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        target = urljoin(NAVIDAD.source_root, link["href"]).split("?", 1)[0].split("#", 1)[0]
        if not re.fullmatch(
            r"https://www\.(?:loteriasyapuestas|rtve)\.es/[-a-zA-Z0-9_./%]+", target, re.I
        ):
            continue
        label = " ".join(link.stripped_strings)
        if str(NAVIDAD.year) not in target and str(NAVIDAD.year) not in label:
            continue
        if target.lower().endswith(".pdf"):
            print(f"RTVE: PDF for review {target}")
        elif re.search(r"(?:lista(?:do)? oficial|lista(?:do)? complet[oa]|sorteo (?:ha )?(?:finalizado|terminado))", label, re.I):
            print(f"RTVE: results for review {target}")


def stage(config: DrawConfig, destination: Path) -> dict[str, int]:
    _require_draw_started(config)
    summary_html, pages = fetch_source(config)
    candidate = build_candidate(config, summary_html, pages)
    if config.key == "navidad":
        _report_navidad_progress(summary_html, candidate)
    write_payloads(destination, candidate)
    return validate_payloads(
        config,
        candidate,
        config.year,
        require_explicit_year=True,
    )


def _semantic_payloads(
    config: DrawConfig, payloads: dict[str, dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    result = json.loads(json.dumps(payloads))
    result[config.summary_file].pop("timestamp", None)
    return result


def _preserve_prize_order(
    config: DrawConfig, current: dict[str, Any], incoming: dict[str, Any]
) -> None:
    """Keep each announced fourth/fifth prize in its original client slot."""
    previous = _summary_values(config, current)
    for group in config.groups:
        if len(group.keys) == 1:
            continue
        remaining = [incoming[key] for key in group.keys if incoming[key] >= 0]
        for key in group.keys:
            if previous[key] >= 0:
                if previous[key] not in remaining:
                    raise PipelineError(f"candidate retracts or changes summary prize {key}")
                remaining.remove(previous[key])
        additions = iter(remaining)
        for key in group.keys:
            incoming[key] = previous[key] if previous[key] >= 0 else next(additions, -1)


def _ensure_monotonic(
    config: DrawConfig,
    current: dict[str, dict[str, Any]],
    candidate: dict[str, dict[str, Any]],
) -> None:
    current_status = _integer(current[config.status_file].get("status"), "current status")
    candidate_status = _integer(candidate[config.status_file].get("status"), "candidate status")
    if candidate_status < current_status:
        raise PipelineError(
            f"refusing status downgrade from {current_status} to {candidate_status}"
        )

    current_prizes = _prizes(config, current[config.numbers_file])
    candidate_prizes = _prizes(config, candidate[config.numbers_file])
    for number, amount in current_prizes.items():
        candidate_amount = candidate_prizes.get(number)
        if candidate_amount is None or candidate_amount < amount:
            raise PrizeCorrection(
                f"candidate retracts or reduces awarded number {int(number):05d}"
                f" from {amount} to {candidate_amount or 0} EUR per series"
            )

    current_summary = _summary_values(config, current[config.summary_file])
    candidate_summary = _summary_values(config, candidate[config.summary_file])
    for key, value in current_summary.items():
        if value >= 0 and candidate_summary[key] != value:
            raise PipelineError(f"candidate retracts or changes summary prize {key}")


def mark_draw_finished(payloads: dict[str, dict[str, Any]]) -> None:
    """An observed end of the draw does not certify RTVE's list as official."""
    config = NAVIDAD
    summary = payloads[config.summary_file]
    if summary["status"] != 1:
        raise PipelineError("only a live Navidad draw can be closed")
    total = sum(_prizes(config, payloads[config.numbers_file]).values())
    missing, remainder = divmod(config.expected_total - total, 1000)
    if remainder or missing < 0:
        raise PipelineError("missing amounts do not match pedreas")
    if missing:
        summary["pendingPedreas"] = missing
    summary["status"] = 2
    payloads[config.numbers_file]["status"] = "2"
    payloads[config.status_file]["status"] = 2
    payloads[config.current_status_file] = current_status_payload(config, 2)
    payloads[config.status_file]["message"] = payloads[config.current_status_file]["message"]
    validate_payloads(config, payloads, config.year, require_explicit_year=True)


def publish(
    config: DrawConfig,
    candidate_dir: Path,
    output_dir: Path,
    confirm_year: int,
    now: datetime | None = None,
) -> bool:
    _require_draw_started(config, now)
    if confirm_year != config.year:
        raise PipelineError(f"confirmation year must be {config.year}")
    candidate = _read_payloads(config, candidate_dir, include_current_status=True)
    candidate_metadata = validate_payloads(
        config,
        candidate,
        config.year,
        require_explicit_year=True,
    )
    if candidate_metadata["status"] == 0:
        raise PipelineError("refusing to replace results with an empty draw")
    if candidate_metadata["status"] >= 3:
        validate_payloads(
            config,
            candidate,
            config.year,
            require_explicit_year=True,
            strict_final=True,
        )

    if all((output_dir / filename).exists() for filename in config.filenames):
        current = _read_payloads(config, output_dir)
        current_years = _payload_years(config, current, require_explicit_year=False)
        if len(current_years) != 1:
            raise PipelineError(f"current output declares conflicting years: {sorted(current_years)}")
        current_year = next(iter(current_years))
        if current_year > config.year:
            raise PipelineError(
                f"current output year {current_year} is newer than candidate {config.year}"
            )
        if current_year == config.year:
            if (output_dir / config.current_status_file).exists():
                current = _read_payloads(
                    config,
                    output_dir,
                    include_current_status=True,
                )
            current_status = _integer(current[config.status_file].get("status"), "current status")
            candidate_status = _integer(
                candidate[config.status_file].get("status"), "candidate status"
            )
            if current_status >= 3 and candidate_status <= 2:
                expected_current_status = current_status_payload(
                    config, current_status,
                    via_draw_tables=current[config.summary_file].get("verificationMethod") == "draw_tables",
                )
                if current.get(config.current_status_file) != expected_current_status:
                    write_payloads(
                        output_dir,
                        {config.current_status_file: expected_current_status},
                    )
                    return True
                return False
            if config.key == "navidad":
                _preserve_prize_order(config, current[config.summary_file], candidate[config.summary_file])
                if current_status == 2 and candidate_status == 1 and "pendingPedreas" in current[config.summary_file]:
                    # Continue accepting delayed prizes without reopening the draw.
                    mark_draw_finished(candidate)
                # A device can miss the edition that first carried a reviewed
                # correction. Keep its date through all later live updates.
                corrected_at = current[config.summary_file].get("correctedAt")
                if corrected_at is not None:
                    candidate[config.summary_file]["correctedAt"] = corrected_at
                    candidate[config.summary_file]["prizeTotal"] = sum(
                        _prizes(config, candidate[config.numbers_file]).values()
                    )
            _ensure_monotonic(config, current, candidate)
            if _semantic_payloads(config, current) == _semantic_payloads(config, candidate):
                return False
            if _integer(candidate[config.summary_file]["timestamp"], "candidate timestamp") < _integer(
                current[config.summary_file]["timestamp"], "current timestamp"
            ):
                raise PipelineError("candidate timestamp is older than published results")

    write_payloads(output_dir, candidate)
    return True


def update(config: DrawConfig, output_dir: Path, confirm_year: int) -> bool:
    _require_draw_started(config)
    if confirm_year != config.year:
        raise PipelineError(f"confirmation year must be {config.year}")
    with tempfile.TemporaryDirectory(prefix=f"lottery-{config.key}-") as temporary:
        candidate_dir = Path(temporary)
        try:
            stage(config, candidate_dir)
        except NoResultsYet:
            existing = inspect(config, output_dir)
            if existing["year"] > config.year or (
                existing["year"] == config.year and existing["numbers"] > 0
            ):
                raise
            print("waiting for first awards; published files preserved")
            return False
        try:
            return publish(config, candidate_dir, output_dir, confirm_year)
        except PrizeCorrection:
            # Keep the rejected, validated set for comparison outside the public tree.
            if output_dir == OUTPUT_DIR:
                candidate = _read_payloads(config, candidate_dir, include_current_status=True)
                review = ROOT / ".lottery-staging" / f"{config.key}-{config.year}-review"
                write_payloads(review, candidate)
                print(f"review required: {review}", file=sys.stderr)
            raise


def inspect(config: DrawConfig, directory: Path) -> dict[str, int]:
    payloads = _read_payloads(config, directory, include_current_status=False)
    years = _payload_years(config, payloads, require_explicit_year=False)
    if len(years) != 1:
        raise PipelineError(f"published payloads declare conflicting years: {sorted(years)}")
    year = next(iter(years))
    return validate_payloads(
        config,
        payloads,
        year,
        require_explicit_year=False,
    )


def verify_public(config: DrawConfig, directory: Path, attempts: int = 1) -> None:
    """Compare the four client URLs with the validated checkout, including web access."""
    metadata = inspect(config, directory)
    payloads = _read_payloads(config, directory, include_current_status=True)
    if metadata["year"] == config.year:
        validate_payloads(config, payloads, config.year, require_explicit_year=True)
    elif metadata["year"] < config.year:
        _validate_current_status(config, payloads[config.current_status_file], 0)
    else:
        raise PipelineError("published year exceeds the configured draw year")

    def check_file(filename: str) -> None:
        response = requests.get(
            PUBLIC_BASE + filename,
            headers={"Origin": WEB_ORIGIN, "Cache-Control": "no-cache", "Accept": "application/json"},
            timeout=(5, 12),
            allow_redirects=False,
        )
        if response.status_code == 404:
            raise PublicationMismatch(f"{filename}: public HTTP status 404")
        if response.status_code != 200:
            raise PipelineError(f"{filename}: public HTTP status {response.status_code}")
        if response.headers.get("Access-Control-Allow-Origin") not in {"*", WEB_ORIGIN}:
            raise PipelineError(f"{filename}: web origin is not allowed by CORS")
        if response.content != (directory / filename).read_bytes():
            raise PublicationMismatch(f"{filename}: live content differs from the checkout")

    if not 1 <= attempts <= 5:
        raise PipelineError("verification requires 1 to 5 attempts")
    for attempt in range(attempts):
        try:
            with ThreadPoolExecutor(max_workers=4) as executor:
                list(executor.map(check_file, config.publication_filenames))
            return
        except (requests.RequestException, PipelineError) as error:
            if attempt + 1 == attempts:
                raise
            print(f"waiting for Pages ({error})", file=sys.stderr)
            time.sleep(5 * (attempt + 1))


def promote(
    config: DrawConfig,
    directory: Path,
    status: int,
    confirm_year: int,
    officially_verified: bool,
) -> None:
    if confirm_year != config.year:
        raise PipelineError(f"confirmation year must be {config.year}")
    if status == 2 and config.key == "navidad":
        now = _require_draw_started(config)
        payloads = _read_payloads(config, directory, include_current_status=True)
        validate_payloads(config, payloads, config.year, require_explicit_year=True)
        mark_draw_finished(payloads)
        payloads[config.summary_file]["timestamp"] = int(now.timestamp())
        validate_payloads(config, payloads, config.year, require_explicit_year=True)
        write_payloads(directory, payloads)
        return
    if status not in {3, 4}:
        raise PipelineError("promotion status must be 2 for Navidad or 3 or 4")
    if status == 4 and not officially_verified:
        raise PipelineError("status 4 requires --officially-verified")
    payloads = _read_payloads(config, directory, include_current_status=True)
    metadata = validate_payloads(
        config,
        payloads,
        config.year,
        require_explicit_year=True,
        strict_final=True,
    )
    summary = payloads[config.summary_file]
    if status == metadata["status"] == 4 and summary.get("verificationMethod") == "draw_tables":
        # A subsequent explicit PDF check changes provenance, not ticket payouts.
        summary.pop("verificationMethod")
        summary.pop("sourceUrl", None)
    elif status <= metadata["status"]:
        raise PipelineError(f"current status {metadata['status']} is not below {status}")
    payloads[config.numbers_file]["status"] = str(status)
    payloads[config.summary_file]["status"] = status
    payloads[config.status_file]["status"] = status
    payloads[config.current_status_file] = current_status_payload(config, status)
    if config.key == "navidad":
        payloads[config.status_file]["message"] = payloads[config.current_status_file]["message"]
    validate_payloads(
        config,
        payloads,
        config.year,
        require_explicit_year=True,
        strict_final=True,
    )
    write_payloads(directory, payloads)


def scheduled_draw(now: datetime | None = None) -> DrawConfig | None:
    current = (now or _madrid_now()).astimezone(MADRID)
    for config in CONFIGS.values():
        if (current.year, current.month, current.day) == (
            config.year,
            config.month,
            config.day,
        ):
            return config
    return None


def _metadata_line(metadata: dict[str, int]) -> str:
    return (
        f"year={metadata['year']} status={metadata['status']} "
        f"summary={metadata['summary']} numbers={metadata['numbers']}"
    )


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(description=__doc__)
    subcommands = command.add_subparsers(dest="command", required=True)

    stage_parser = subcommands.add_parser("stage", help="fetch and write a reviewable candidate")
    stage_parser.add_argument("draw", choices=CONFIGS)
    stage_parser.add_argument("--destination", type=Path, required=True)

    validate_parser = subcommands.add_parser("validate", help="validate a staged candidate")
    validate_parser.add_argument("draw", choices=CONFIGS)
    validate_parser.add_argument("--directory", type=Path, required=True)
    validate_parser.add_argument("--expected-year", type=int, required=True)
    validate_parser.add_argument("--strict-final", action="store_true")
    validate_parser.add_argument(
        "--draw-tables", type=Path, help="compare a complete Navidad result with SELAE extraction HTML"
    )

    publish_parser = subcommands.add_parser("publish", help="copy a validated candidate to output")
    publish_parser.add_argument("draw", choices=CONFIGS)
    publish_parser.add_argument("--candidate", type=Path, required=True)
    publish_parser.add_argument("--output", type=Path, default=OUTPUT_DIR)
    publish_parser.add_argument("--confirm-year", type=int, required=True)

    update_parser = subcommands.add_parser(
        "update", help="fetch and publish only after the complete candidate validates"
    )
    update_parser.add_argument("draw", choices=CONFIGS)
    update_parser.add_argument("--output", type=Path, default=OUTPUT_DIR)
    update_parser.add_argument("--confirm-year", type=int, required=True)

    inspect_parser = subcommands.add_parser("inspect", help="inspect legacy or current published files")
    inspect_parser.add_argument("draw", choices=CONFIGS)
    inspect_parser.add_argument("--directory", type=Path, default=OUTPUT_DIR)

    public_parser = subcommands.add_parser(
        "verify-public", help="check HTTPS, browser access and live files against a checkout"
    )
    public_parser.add_argument("draw", choices=CONFIGS)
    public_parser.add_argument("--directory", type=Path, default=OUTPUT_DIR)
    public_parser.add_argument("--attempts", type=int, default=1)

    promote_parser = subcommands.add_parser("promote", help="promote a complete current-year output")
    promote_parser.add_argument("draw", choices=CONFIGS)
    promote_parser.add_argument("--directory", type=Path, default=OUTPUT_DIR)
    promote_parser.add_argument("--status", type=int, required=True)
    promote_parser.add_argument("--confirm-year", type=int, required=True)
    promote_parser.add_argument("--officially-verified", action="store_true")

    subcommands.add_parser(
        "scheduled-draw",
        help="print the configured draw for today's Europe/Madrid date",
    )
    return command


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "scheduled-draw":
            config = scheduled_draw()
            if config is not None:
                print(config.key)
            return 0

        config = CONFIGS[args.draw]
        if args.command == "stage":
            metadata = stage(config, args.destination)
            print(f"staged {config.label} candidate: {_metadata_line(metadata)}")
        elif args.command == "validate":
            payloads = _read_payloads(
                config,
                args.directory,
                include_current_status=True,
            )
            metadata = validate_payloads(
                config,
                payloads,
                args.expected_year,
                require_explicit_year=True,
                strict_final=args.strict_final,
            )
            if args.draw_tables is not None:
                if config.key != "navidad":
                    raise PipelineError("draw tables are supported for Navidad only")
                try:
                    html = args.draw_tables.read_text(encoding="utf-8", errors="replace")
                except OSError as error:
                    raise PipelineError(f"cannot read draw tables: {error}") from error
                verify_draw_tables(payloads, html)
                print("all 1,807 SELAE extractions match")
            print(f"valid {config.label} candidate: {_metadata_line(metadata)}")
        elif args.command == "publish":
            changed = publish(config, args.candidate, args.output, args.confirm_year)
            print("published candidate" if changed else "published output already up to date")
            print(f"{args.output}: {_metadata_line(inspect(config, args.output))}")
        elif args.command == "update":
            changed = update(config, args.output, args.confirm_year)
            print("published source update" if changed else "published output already up to date")
            print(f"{args.output}: {_metadata_line(inspect(config, args.output))}")
        elif args.command == "inspect":
            metadata = inspect(config, args.directory)
            print(f"valid published {config.label}: {_metadata_line(metadata)}")
        elif args.command == "verify-public":
            verify_public(config, args.directory, args.attempts)
            print(f"verified all four {config.label} public files and web access")
        elif args.command == "promote":
            promote(
                config,
                args.directory,
                args.status,
                args.confirm_year,
                args.officially_verified,
            )
            print(f"promoted {config.label} {config.year} to status {args.status}")
        return 0
    except PublicationMismatch as error:
        print(f"publication mismatch: {error}", file=sys.stderr)
        return 3
    except (PipelineError, requests.RequestException) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
