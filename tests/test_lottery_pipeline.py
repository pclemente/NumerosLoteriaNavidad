import json
import runpy
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from lottery_pipeline import (
    MADRID,
    NAVIDAD,
    NINO,
    OUTPUT_DIR,
    PUBLIC_BASE,
    PipelineError,
    WEB_ORIGIN,
    _numbers_urls,
    _report_navidad_progress,
    build_candidate,
    current_status_payload,
    fetch_source,
    fetch_text,
    inspect,
    parse_numbers_html,
    parse_summary_html,
    promote,
    publish,
    scheduled_draw,
    stage,
    update,
    validate_payloads,
    verify_draw_tables,
    verify_public,
    write_payloads,
)


def summary_html(config, values):
    groups = []
    for group in config.groups:
        spans = "".join(
            f"<span>{values[key]}</span>"
            for key in group.keys
            if key in values
        )
        groups.append(f'<li class="{group.css_class}">{spans}</li>')
    return (
        f"<html><head><title>{config.label} {config.year}</title></head>"
        f'<body><ol id="{config.summary_container_id}">{"".join(groups)}</ol></body></html>'
    )


def numbers_html(config, prizes):
    rows = "".join(
        f"<tr><td>{number}</td><td>P</td><td>{amount}€</td></tr>"
        for number, amount in prizes.items()
    )
    return (
        f"<html><head><title>{config.label} {config.year}: números premiados</title></head>"
        f'<body><table id="millares"><tr><th>Número</th></tr>{rows}</table></body></html>'
    )


def pages(config, prizes):
    by_range = [{} for _ in range(20)]
    for number, prize in prizes.items():
        by_range[int(number) // 5000][number] = prize
    return [(url, numbers_html(config, entries))
            for url, entries in zip(_numbers_urls(config), by_range)]


def candidate(config, values, prizes, hour=12):
    now = datetime(config.year, config.month, config.day, hour, tzinfo=MADRID)
    return build_candidate(
        config,
        summary_html(config, values),
        pages(config, prizes),
        now=now,
    )


def draw_time(config, hour=12):
    return datetime(config.year, config.month, config.day, hour, tzinfo=MADRID)


def major_prizes(config, values):
    minimums = dict(config.minimum_major_prizes)
    return {str(value): str(minimums[key]) for key, value in values.items()}


@lru_cache(maxsize=1)
def full_christmas_draw():
    # Synthetic fixture, including wrap-around approximation, overlapping
    # endings, refunds on other major prizes, and accumulated pedreas.
    winners = [0, 2020, 3020, 4001, 4002, *range(6050, 6058)]
    values = dict(zip(NAVIDAD.summary_keys, winners))
    prizes = major_prizes(NAVIDAD, values)
    for n in range(100_000):
        amount = int(prizes.get(str(n), 0))
        amount += 1000 * (7000 <= n < 8794)
        amount += 200 * (n != 0 and n % 10 == 0)
        amount += 1000 * sum(n != w and n // 100 == w // 100 for w in winners[:5])
        amount += 1000 * sum(n != w and n % 100 == w % 100 for w in winners[:3])
        if n in (99999, 1):
            amount += 20_000
        if n in (2019, 2021):
            amount += 12_500
        if n in (3019, 3021):
            amount += 9_600
        if amount:
            prizes[str(n)] = str(amount)
    return candidate(NAVIDAD, values, prizes)


class PipelineTests(unittest.TestCase):
    def test_navidad_launchers_update_output_instead_of_only_staging(self):
        launchers = (
            "NumerosLoteriaNavidad.py", "NumerosLoteriaNavidadAuto.py",
            "LoteriaNavidadResumen.py", "LoteriaResumenNavidadAuto.py",
            "LoteriaNavidadStatus.py", "automate_script.py",
        )
        source = summary_html(NAVIDAD, {"numero6": 321}), pages(
            NAVIDAD, {"321": "60000", "60420": "1000"}
        )
        with patch("lottery_pipeline.fetch_source", return_value=source), patch(
            "lottery_pipeline._madrid_now", return_value=draw_time(NAVIDAD, 9)
        ):
            for filename in launchers:
                with self.subTest(filename=filename), tempfile.TemporaryDirectory() as temp:
                    output = Path(temp)
                    with patch("lottery_pipeline.OUTPUT_DIR", output), patch("builtins.print") as log:
                        with self.assertRaises(SystemExit) as exit_result:
                            runpy.run_path(str(OUTPUT_DIR.parent / filename), run_name="__main__")
                    self.assertEqual(exit_result.exception.code, 0)
                    self.assertEqual(inspect(NAVIDAD, output), {
                        "year": 2026, "status": 1, "summary": 1, "numbers": 2,
                    })
                    self.assertIn("summary=1 numbers=2", str(log.call_args))
                    self.assertTrue((output / NAVIDAD.current_status_file).exists())

    def test_seasons_and_scheduled_dates_are_pinned(self):
        self.assertEqual(NAVIDAD.year, 2026)
        self.assertEqual(NINO.year, 2027)
        self.assertEqual(
            scheduled_draw(datetime(2026, 12, 22, 9, tzinfo=MADRID)),
            NAVIDAD,
        )
        self.assertEqual(
            scheduled_draw(datetime(2027, 1, 6, 12, tzinfo=MADRID)),
            NINO,
        )
        self.assertIsNone(scheduled_draw(datetime(2026, 10, 22, 12, tzinfo=MADRID)))

    def test_checked_in_current_status_matches_the_published_season(self):
        expected = {
            NAVIDAD.key: ("2026-12-22T09:00:00+01:00", 2026),
            NINO.key: ("2027-01-06T12:00:00+01:00", 2027),
        }
        for config in (NAVIDAD, NINO):
            with self.subTest(draw=config.key):
                draw_date, year = expected[config.key]
                payload = json.loads(
                    (OUTPUT_DIR / config.current_status_file).read_text(encoding="utf-8")
                )
                historical = inspect(config, OUTPUT_DIR)
                if historical["year"] < config.year:
                    self.assertEqual(
                        payload,
                        {
                            "year": year,
                            "status": 0,
                            "state": "not_started",
                            "message": "El sorteo aún no ha comenzado.",
                            "drawDate": draw_date,
                            "timezone": "Europe/Madrid",
                            "error": 0,
                        },
                    )
                else:
                    self.assertEqual(historical["year"], config.year)
                    summary = json.loads((OUTPUT_DIR / config.summary_file).read_text(encoding="utf-8"))
                    self.assertEqual(
                        payload,
                        current_status_payload(
                            config, historical["status"],
                            via_draw_tables=summary.get("verificationMethod") == "draw_tables",
                        ),
                    )

    def test_not_started_payloads_have_exact_draw_timestamps(self):
        for config, year, draw_date in (
            (NAVIDAD, 2026, "2026-12-22T09:00:00+01:00"),
            (NINO, 2027, "2027-01-06T12:00:00+01:00"),
        ):
            with self.subTest(draw=config.key):
                self.assertEqual(
                    current_status_payload(config, 0),
                    {
                        "year": year,
                        "status": 0,
                        "state": "not_started",
                        "message": "El sorteo aún no ha comenzado.",
                        "drawDate": draw_date,
                        "timezone": "Europe/Madrid",
                        "error": 0,
                    },
                )

    def test_historical_triplet_remains_valid_beside_current_status_endpoint(self):
        values = {key: index for index, key in enumerate(NAVIDAD.summary_keys, start=10001)}
        payloads = candidate(NAVIDAD, values, major_prizes(NAVIDAD, values))
        historical = {
            filename: json.loads(json.dumps(payloads[filename]))
            for filename in NAVIDAD.filenames
        }
        historical[NAVIDAD.numbers_file]["status"] = "4"
        historical[NAVIDAD.summary_file]["status"] = 4
        historical[NAVIDAD.status_file]["status"] = 4
        for payload in historical.values():
            payload.pop("year", None)
        historical[NAVIDAD.summary_file]["timestamp"] = int(
            datetime(2025, 12, 22, 12, tzinfo=MADRID).timestamp()
        )
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            write_payloads(directory, historical)
            write_payloads(
                directory,
                {
                    NAVIDAD.current_status_file: current_status_payload(NAVIDAD, 0),
                },
            )
            self.assertEqual(
                inspect(NAVIDAD, directory),
                {"year": 2025, "status": 4, "summary": 13, "numbers": 13},
            )

    def test_wrong_source_year_is_rejected(self):
        html = summary_html(NAVIDAD, {"numero1": 12345}).replace("2026", "2025")
        with self.assertRaisesRegex(PipelineError, "expected 2026"):
            parse_summary_html(html, NAVIDAD)

        numbers = numbers_html(NAVIDAD, {"12345": "4000000"}).replace("2026", "2025")
        with self.assertRaisesRegex(PipelineError, "expected 2026"):
            parse_numbers_html(numbers, NAVIDAD)

    def test_missing_expected_container_is_rejected(self):
        html = summary_html(NAVIDAD, {"numero1": 12345}).replace(
            "viewLoteria2026", "viewLoteria2025"
        )
        with self.assertRaisesRegex(PipelineError, "missing viewLoteria2026"):
            parse_summary_html(html, NAVIDAD)

    def test_special_main_prize_row_preserves_leading_zero_before_canonicalization(self):
        html = (
            "<html><head><title>Lotería del Niño 2027</title></head><body>"
            '<table id="millares"><tr class="p1"><td colspan="3">'
            '<b class="n">06.703</b><br>1er. Premio<br>'
            '<b class="p">2.000.000€</b></td></tr></table></body></html>'
        )
        self.assertEqual(parse_numbers_html(html, NINO), {"6703": "2000000"})

    def test_real_shape_range_title_may_omit_year(self):
        html = numbers_html(NINO, {"6703": "2000000"}).replace(" 2027", "")
        self.assertEqual(parse_numbers_html(html, NINO), {"6703": "2000000"})

    def test_alert_on_unreadable_prize_rows_without_fabricating_numbers(self):
        html = numbers_html(NAVIDAD, {"005": "1000"}).replace(
            "</table>",
            "<tr><td>?</td><td>P</td><td>1.000 €</td></tr>"
            "<tr><td colspan='3'>Premio 1.000&#x20AC;</td></tr></table>",
        )
        with self.assertWarnsRegex(RuntimeWarning, "2 prize rows could not be read"):
            self.assertEqual(parse_numbers_html(html, NAVIDAD), {"5": "1000"})

    def test_nested_range_labels_do_not_count_as_prizes(self):
        html = numbers_html(NAVIDAD, {"33": "1000"})
        html = html.replace('<table id="millares">', '<table id="millares"><tr><td>0<table>')
        html = html.replace("</table>", "</table></td></tr></table>")
        with patch("lottery_pipeline.warnings.warn") as warn:
            self.assertEqual(parse_numbers_html(html, NAVIDAD), {"33": "1000"})
            warn.assert_not_called()

    def test_remaining_fund_and_pdf_are_diagnostic_only(self):
        data = deepcopy(full_christmas_draw())
        del data[NAVIDAD.numbers_file]["7001"]
        document = "https://www.loteriasyapuestas.es/SM_LISTAOFICIAL.A2026.pdf"
        html = f'<a href="{document}">Lista</a><a href="https://example.org/2026.pdf">Other</a>'
        with patch("builtins.print") as log:
            _report_navidad_progress(html, data)
        self.assertIn("1000 EUR pending", str(log.call_args_list))
        self.assertIn(document, str(log.call_args_list))
        self.assertNotIn("example.org", str(log.call_args_list))
        self.assertEqual(data[NAVIDAD.status_file]["status"], 2)

    def test_review_links_resolve_relative_documents_for_the_correct_draw(self):
        html = (
            '<a href="/doc/premios.pdf">Premios 2026</a>'
            '<a href="/noticias/2026/navidad/">Lista oficial de Navidad</a>'
            '<a href="//example.org/2026.pdf">Premios</a>'
            '<a href="/doc/2025.pdf">Lista oficial 2025</a>'
        )
        with patch("builtins.print") as log:
            _report_navidad_progress(html, full_christmas_draw())
        self.assertIn("https://www.rtve.es/doc/premios.pdf", str(log.call_args_list))
        self.assertIn("https://www.rtve.es/noticias/2026/navidad/", str(log.call_args_list))
        self.assertNotIn("example.org", str(log.call_args_list))
        self.assertNotIn("2025.pdf", str(log.call_args_list))

    def test_partial_candidate_has_explicit_consistent_year_and_status(self):
        payloads = candidate(NAVIDAD, {"numero1": 12345}, {"12345": "4000000"})
        metadata = validate_payloads(
            NAVIDAD,
            payloads,
            2026,
            require_explicit_year=True,
        )
        self.assertEqual(metadata, {"year": 2026, "status": 1, "summary": 1, "numbers": 1})
        self.assertEqual(payloads[NAVIDAD.numbers_file]["year"], "2026")
        self.assertTrue(
            all(isinstance(value, str) for value in payloads[NAVIDAD.numbers_file].values())
        )
        self.assertEqual(payloads[NAVIDAD.summary_file]["year"], 2026)
        self.assertEqual(payloads[NAVIDAD.status_file]["year"], 2026)
        self.assertEqual(
            payloads[NAVIDAD.current_status_file],
            current_status_payload(NAVIDAD, 1),
        )

    def test_summary_winner_requires_its_minimum_major_prize(self):
        with self.assertRaisesRegex(PipelineError, "expected at least 4000000"):
            candidate(NAVIDAD, {"numero1": 12345}, {"12345": "200"})

    def test_empty_future_results_never_become_a_candidate(self):
        with self.assertRaisesRegex(PipelineError, "no drawn summary prizes"):
            candidate(NAVIDAD, {}, {"12345": "4000000"})
        with self.assertRaisesRegex(PipelineError, "no awards yet"):
            candidate(NAVIDAD, {}, {})

    def test_only_pedreas_can_precede_first_major(self):
        payloads = candidate(NAVIDAD, {}, {"00000": "1000", "98765": "1000"})
        self.assertEqual(payloads[NAVIDAD.numbers_file]["0"], "1000")
        self.assertEqual(payloads[NAVIDAD.current_status_file], current_status_payload(NAVIDAD, 1))
        self.assertTrue(all(payloads[NAVIDAD.summary_file][k] == -1 for k in NAVIDAD.summary_keys))
        for prizes in ({"12345": "200"}, {"99999": "1000", "12345": "2000"}):
            with self.assertRaisesRegex(PipelineError, "pedreas"):
                candidate(NAVIDAD, {}, prizes)

    def test_pending_placeholders_are_not_drawn_numbers(self):
        parsed = parse_summary_html(summary_html(NAVIDAD, {
            "numero1": "-1", "numero2": "-----", "numero3": "00.000",
        }), NAVIDAD)
        self.assertEqual([parsed[key] for key in NAVIDAD.summary_keys[:3]], [-1, -1, 0])
        with self.assertRaisesRegex(PipelineError, "invalid prize number"):
            parse_summary_html(summary_html(NAVIDAD, {"numero1": "1º Premio"}), NAVIDAD)

    def test_bad_ranges_and_out_of_sync_draws_fail_closed(self):
        html = summary_html(NAVIDAD, {"numero6": "00123"})
        ranges = pages(NAVIDAD, {"123": "60000"})
        for bad_ranges, message in [
            (ranges[:-1], "missing number-range"),
            (ranges[:-1] + ranges[:1], "repeated number-range"),
            ([(ranges[0][0], numbers_html(NAVIDAD, {"5000": "1000"}))] + ranges[1:], "outside its range"),
        ]:
            with self.subTest(message=message), self.assertRaisesRegex(PipelineError, message):
                build_candidate(NAVIDAD, html, bad_ranges, now=draw_time(NAVIDAD))
        with self.assertRaisesRegex(PipelineError, "duplicate"):
            candidate(NAVIDAD, {"numero6": 123, "numero7": 123}, {"123": "60000"})
        with self.assertRaisesRegex(PipelineError, "unexpected Navidad prize"):
            candidate(NAVIDAD, {"numero6": 123}, {"123": "60000", "9999": "4000000"})

    def test_retry_transient_errors_but_not_bad_certificates(self):
        url = NAVIDAD.source_root
        success = Mock(status_code=200, text="html", url=url)
        with patch("lottery_pipeline.requests.get", side_effect=[
            requests.Timeout(), Mock(status_code=503), success
        ]) as get, patch("lottery_pipeline.time.sleep"):
            self.assertEqual(fetch_text(url), "html")
            self.assertEqual(get.call_count, 3)
            self.assertTrue(all(call.kwargs.get("verify") is False for call in get.call_args_list))
        with patch("lottery_pipeline.requests.get", side_effect=requests.exceptions.SSLError) as get:
            with self.assertRaises(requests.exceptions.SSLError):
                fetch_text(url)
            self.assertEqual(get.call_count, 1)

    def test_summary_and_ranges_share_fresh_minute_without_changing_range_ids(self):
        root = NAVIDAD.source_root
        expected = _numbers_urls(NAVIDAD)
        def source(url):
            original = url.partition("?")[0]
            if original == root:
                return summary_html(NAVIDAD, {"numero6": 42001})
            return numbers_html(NAVIDAD, {"42001": "60000"} if original == expected[8] else {})

        for minute in (100, 102):
            with self.subTest(minute=minute), patch(
                "lottery_pipeline.time.time", return_value=minute * 60 + 59
            ), patch("lottery_pipeline.fetch_text", side_effect=source) as fetch:
                summary, ranges = fetch_source(NAVIDAD)
                self.assertCountEqual(
                    [call.args[0] for call in fetch.call_args_list],
                    [f"{url}?minute={minute}" for url in [root, *expected]],
                )
                self.assertEqual([url for url, _ in ranges], expected)
                data = build_candidate(NAVIDAD, summary, ranges, now=draw_time(NAVIDAD))
                self.assertEqual(data[NAVIDAD.numbers_file]["42001"], "60000")

    def test_only_rtve_insecure_request_warning_is_suppressed(self):
        code = """
import warnings
import lottery_pipeline
from urllib3.exceptions import InsecureRequestWarning
warnings.warn("Unverified HTTPS request is being made to host 'www.rtve.es'.", InsecureRequestWarning)
warnings.warn("Unverified HTTPS request is being made to host 'example.com'.", InsecureRequestWarning)
"""
        result = subprocess.run(
            [sys.executable, "-W", "default", "-c", code],
            cwd=Path(__file__).resolve().parent.parent,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertNotIn("www.rtve.es", result.stderr)
        self.assertIn("example.com", result.stderr)

    def test_stage_never_fetches_before_draw(self):
        with patch("lottery_pipeline.fetch_source") as fetch, patch(
            "lottery_pipeline._madrid_now", return_value=draw_time(NAVIDAD, 8)
        ), tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(PipelineError, "has not reached"):
                stage(NAVIDAD, Path(temp))
            fetch.assert_not_called()

    def test_wait_for_first_award_and_reject_empty_regression(self):
        historical = candidate(NAVIDAD, {"numero6": 777}, {"777": "60000"})
        year_ago = datetime(2025, 12, 22, 10, tzinfo=MADRID)
        for filename in NAVIDAD.filenames:
            del historical[filename]["year"]
        historical[NAVIDAD.summary_file]["timestamp"] = int(year_ago.timestamp())
        historical[NAVIDAD.current_status_file] = current_status_payload(NAVIDAD, 0)
        empty = summary_html(NAVIDAD, {}), pages(NAVIDAD, {})
        first = summary_html(NAVIDAD, {}), pages(NAVIDAD, {"5": "1000"})
        with tempfile.TemporaryDirectory() as temp, patch(
            "lottery_pipeline._madrid_now", return_value=draw_time(NAVIDAD, 9)
        ), patch("lottery_pipeline.fetch_source", side_effect=[empty, first, empty]):
            output = Path(temp)
            write_payloads(output, historical)
            self.assertFalse(update(NAVIDAD, output, 2026))
            self.assertEqual(inspect(NAVIDAD, output)["year"], 2025)
            self.assertTrue(update(NAVIDAD, output, 2026))
            self.assertEqual(inspect(NAVIDAD, output), {
                "year": 2026, "status": 1, "summary": 0, "numbers": 1,
            })
            with self.assertRaisesRegex(PipelineError, "no awards yet"):
                update(NAVIDAD, output, 2026)
            self.assertEqual(inspect(NAVIDAD, output)["numbers"], 1)

    def test_empty_current_draw_can_wait_and_receive_first_pedrea(self):
        before = draw_time(NAVIDAD, 8)
        pending = {
            NAVIDAD.numbers_file: {"status": "0", "year": "2026"},
            NAVIDAD.summary_file: {
                "year": 2026, "status": 0, "timestamp": int(before.timestamp()),
                **{key: -1 for key in NAVIDAD.summary_keys},
            },
            NAVIDAD.status_file: {"year": 2026, "status": 0, "error": 0},
            NAVIDAD.current_status_file: current_status_payload(NAVIDAD, 0),
        }
        self.assertEqual(
            validate_payloads(NAVIDAD, pending, 2026, require_explicit_year=True),
            {"year": 2026, "status": 0, "summary": 0, "numbers": 0},
        )
        empty = summary_html(NAVIDAD, {}), pages(NAVIDAD, {})
        first = summary_html(NAVIDAD, {}), pages(NAVIDAD, {"88888": "1000"})
        with tempfile.TemporaryDirectory() as temp, patch(
            "lottery_pipeline._madrid_now", return_value=draw_time(NAVIDAD, 9)
        ), patch("lottery_pipeline.fetch_source", side_effect=[empty, first, first]):
            output = Path(temp)
            write_payloads(output, pending)
            self.assertFalse(update(NAVIDAD, output, 2026))
            self.assertEqual(inspect(NAVIDAD, output)["status"], 0)
            self.assertTrue(update(NAVIDAD, output, 2026))
            self.assertEqual(inspect(NAVIDAD, output)["numbers"], 1)
            self.assertFalse(update(NAVIDAD, output, 2026))
            self.assertEqual(inspect(NAVIDAD, output)["status"], 1)

    def test_fifths_keep_slots_when_the_source_reorders(self):
        old = candidate(NAVIDAD, {"numero6": 90000}, {"90000": "60000"}, hour=10)
        new = candidate(NAVIDAD, {"numero6": 23, "numero7": 90000},
                        {"23": "60000", "90000": "60000"}, hour=11)
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "output"
            staged = Path(temp) / "staged"
            write_payloads(output, old)
            write_payloads(staged, new)
            self.assertTrue(publish(NAVIDAD, staged, output, 2026, now=draw_time(NAVIDAD)))
            updated = json.loads((output / NAVIDAD.summary_file).read_text())
            self.assertEqual((updated["numero6"], updated["numero7"]), (90000, 23))
            self.assertFalse(publish(NAVIDAD, staged, output, 2026, now=draw_time(NAVIDAD)))

    def test_current_publication_requires_matching_client_types_and_draw_time(self):
        for filename, field, value, error in [
            (NAVIDAD.numbers_file, "123", 60000, "strings"),
            (NAVIDAD.status_file, "year", "2026", "integers"),
            (NAVIDAD.summary_file, "timestamp", int(draw_time(NAVIDAD, 8).timestamp()), "precedes"),
        ]:
            with self.subTest(field=field), self.assertRaisesRegex(PipelineError, error):
                payloads = candidate(NAVIDAD, {"numero6": 123}, {"123": "60000"})
                payloads[filename][field] = value
                validate_payloads(NAVIDAD, payloads, 2026, require_explicit_year=True)

    def test_public_check_accepts_pre_draw_history_and_uses_real_client_urls(self):
        def serve(url, **options):
            self.assertEqual(options["headers"]["Origin"], WEB_ORIGIN)
            self.assertFalse(options["allow_redirects"])
            self.assertNotIn("verify", options)
            filename = url.removeprefix(PUBLIC_BASE)
            self.assertIn(filename, NAVIDAD.publication_filenames)
            return Mock(status_code=200, content=(OUTPUT_DIR / filename).read_bytes(),
                        headers={"Access-Control-Allow-Origin": "*"})

        with patch("lottery_pipeline.requests.get", side_effect=serve) as get:
            verify_public(NAVIDAD, OUTPUT_DIR)
            self.assertEqual(get.call_count, 4)

    def test_public_check_rejects_stale_data_bad_origin_and_http_failures(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            write_payloads(directory, candidate(NAVIDAD, {}, {"10": "1000"}))

            def serve(url, **options):
                filename = url.removeprefix(PUBLIC_BASE)
                response = Mock(status_code=200, content=(directory / filename).read_bytes(),
                                headers={"Access-Control-Allow-Origin": WEB_ORIGIN})
                if filename == NAVIDAD.numbers_file:
                    setattr(response, field, value)
                return response

            for field, value, message in [
                ("content", b"{}", "live content differs"),
                ("headers", {}, "CORS"),
                ("status_code", 404, "HTTP status 404"),
            ]:
                with self.subTest(message=message), patch(
                    "lottery_pipeline.requests.get", side_effect=serve
                ), self.assertRaisesRegex(PipelineError, message):
                    verify_public(NAVIDAD, directory)

    def test_candidate_is_rejected_before_the_draw_date(self):
        with self.assertRaisesRegex(PipelineError, "has not reached its draw date"):
            build_candidate(
                NAVIDAD,
                summary_html(NAVIDAD, {"numero1": 12345}),
                pages(NAVIDAD, {"12345": "4000000"}),
                now=datetime(2026, 10, 22, 12, tzinfo=MADRID),
            )

    def test_candidate_is_rejected_before_the_exact_draw_time(self):
        with self.assertRaisesRegex(PipelineError, "has not reached its draw date"):
            build_candidate(
                NAVIDAD,
                summary_html(NAVIDAD, {"numero1": 12345}),
                pages(NAVIDAD, {"12345": "4000000"}),
                now=datetime(2026, 12, 22, 8, 59, tzinfo=MADRID),
            )

    def test_complete_summary_does_not_end_an_incomplete_draw(self):
        values = {key: index for index, key in enumerate(NAVIDAD.summary_keys, start=10001)}
        prizes = major_prizes(NAVIDAD, values)
        payloads = candidate(NAVIDAD, values, prizes)
        self.assertEqual(payloads[NAVIDAD.status_file]["status"], 1)

    def test_complete_draw_uses_status_two_and_validates_distribution(self):
        payloads = deepcopy(full_christmas_draw())
        self.assertEqual(payloads[NAVIDAD.status_file]["status"], 2)
        self.assertEqual(payloads[NAVIDAD.numbers_file]["status"], "2")
        self.assertEqual(
            payloads[NAVIDAD.current_status_file],
            current_status_payload(NAVIDAD, 2),
        )
        validate_payloads(NAVIDAD, payloads, 2026, require_explicit_year=True, strict_final=True)
        payloads[NAVIDAD.numbers_file]["1"] = "20000"
        payloads[NAVIDAD.numbers_file]["7001"] = "2000"
        with self.assertRaisesRegex(PipelineError, "unexpected final amount"):
            validate_payloads(NAVIDAD, payloads, 2026, require_explicit_year=True, strict_final=True)

    def test_confirmed_end_accepts_late_pedreas_without_reopening_or_certifying(self):
        with tempfile.TemporaryDirectory() as temporary:
            output, staged = Path(temporary) / "out", Path(temporary) / "in"
            current = deepcopy(full_christmas_draw())
            for file in (NAVIDAD.status_file, NAVIDAD.summary_file):
                current[file]["status"] = 1
            current[NAVIDAD.numbers_file]["status"] = "1"
            current[NAVIDAD.status_file].pop("message", None)
            current[NAVIDAD.current_status_file] = current_status_payload(NAVIDAD, 1)
            del current[NAVIDAD.numbers_file]["7001"]
            write_payloads(output, current)
            with patch("lottery_pipeline._madrid_now", return_value=draw_time(NAVIDAD)):
                promote(NAVIDAD, output, 2, 2026, officially_verified=False)
            self.assertEqual(inspect(NAVIDAD, output)["status"], 2)
            self.assertEqual(json.loads((output / NAVIDAD.status_file).read_text())["message"],
                             current_status_payload(NAVIDAD, 2)["message"])
            self.assertEqual(json.loads((output / NAVIDAD.summary_file).read_text())["pendingPedreas"], 1)
            with self.assertRaisesRegex(PipelineError, "prize fund"):
                promote(NAVIDAD, output, 4, 2026, officially_verified=True)
            write_payloads(staged, current)
            self.assertFalse(publish(NAVIDAD, staged, output, 2026, now=draw_time(NAVIDAD)))
            write_payloads(staged, full_christmas_draw())
            self.assertTrue(publish(NAVIDAD, staged, output, 2026, now=draw_time(NAVIDAD)))
            self.assertNotIn("pendingPedreas", json.loads((output / NAVIDAD.summary_file).read_text()))

    def test_cross_checked_draw_is_not_replaced_by_a_later_rtve_poll(self):
        data = deepcopy(full_christmas_draw())
        data[NAVIDAD.summary_file].update(status=4, verificationMethod="draw_tables")
        data[NAVIDAD.numbers_file]["status"] = "4"
        current = current_status_payload(NAVIDAD, 4, via_draw_tables=True)
        data[NAVIDAD.status_file].update(status=4, message=current["message"])
        data[NAVIDAD.current_status_file] = current
        validate_payloads(NAVIDAD, data, 2026, require_explicit_year=True, strict_final=True)
        self.assertEqual(current["state"], "results_cross_checked")
        with tempfile.TemporaryDirectory() as temp:
            live, staged = Path(temp) / "live", Path(temp) / "staged"
            write_payloads(live, data)
            write_payloads(staged, full_christmas_draw())
            self.assertFalse(publish(NAVIDAD, staged, live, 2026, now=draw_time(NAVIDAD)))
            self.assertEqual(json.loads((live / NAVIDAD.current_status_file).read_text()), current)
            with self.assertRaisesRegex(PipelineError, "officially-verified"):
                promote(NAVIDAD, live, 4, 2026, officially_verified=False)
            promote(NAVIDAD, live, 4, 2026, officially_verified=True)
            self.assertEqual(json.loads((live / NAVIDAD.current_status_file).read_text()),
                             current_status_payload(NAVIDAD, 4))
            self.assertEqual(json.loads((live / NAVIDAD.numbers_file).read_text()), data[NAVIDAD.numbers_file])
            with self.assertRaisesRegex(PipelineError, "not below"):
                promote(NAVIDAD, live, 4, 2026, officially_verified=True)
        data[NAVIDAD.current_status_file] = current_status_payload(NAVIDAD, 4)
        with self.assertRaisesRegex(PipelineError, "CurrentStatus"):
            validate_payloads(NAVIDAD, data, 2026, require_explicit_year=True)

    def test_selae_extractions_identify_even_an_equal_value_substitution(self):
        data = full_christmas_draw()
        summary = data[NAVIDAD.summary_file]
        direct = {summary[key]: value for key, value in NAVIDAD.minimum_major_prizes}
        direct.update({number: 1000 for number in range(7000, 8794)})
        rows = "".join(
            f"<tr><td><p>{number:05d}</p><br><span>{value:,}</span> €</td></tr>".replace(",", ".")
            for number, value in direct.items()
        )
        html = f'<table class="tablaDetalle alambres">{rows}<tr><td><p>--</p><span>--</span></td></tr></table>'
        verify_draw_tables(data, html)
        with self.assertRaisesRegex(PipelineError, "differ on 2 numbers"):
            verify_draw_tables(data, html.replace("<p>07001</p>", "<p>09876</p>"))
        with self.assertRaisesRegex(PipelineError, "duplicate SELAE"):
            verify_draw_tables(data, html.replace("<p>07001</p>", "<p>07002</p>"))
        with self.assertRaisesRegex(PipelineError, "differ on 1807 numbers"):
            verify_draw_tables(data, "<html></html>")

    def test_current_status_contract_is_validated_exactly(self):
        payloads = candidate(NAVIDAD, {"numero1": 12345}, {"12345": "4000000"})
        payloads[NAVIDAD.current_status_file]["message"] = "Otro mensaje"
        with self.assertRaisesRegex(PipelineError, "CurrentStatus.json.message"):
            validate_payloads(
                NAVIDAD,
                payloads,
                2026,
                require_explicit_year=True,
            )

    def test_promotion_updates_current_status_with_the_legacy_triplet(self):
        payloads = full_christmas_draw()
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            write_payloads(directory, payloads)
            with self.subTest("official list"):
                promote(NAVIDAD, directory, 3, 2026, officially_verified=False)
                promoted = json.loads(
                    (directory / NAVIDAD.current_status_file).read_text(encoding="utf-8")
                )
                self.assertEqual(promoted, current_status_payload(NAVIDAD, 3))

                promote(NAVIDAD, directory, 4, 2026, officially_verified=True)
                verified = json.loads(
                    (directory / NAVIDAD.current_status_file).read_text(encoding="utf-8")
                )
                self.assertEqual(verified, current_status_payload(NAVIDAD, 4))

    def test_publish_replaces_prior_year_history_only_with_valid_current_year(self):
        new_payloads = candidate(NAVIDAD, {"numero1": 12345}, {"12345": "4000000"})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staged = root / "staged"
            output = root / "output"
            write_payloads(staged, new_payloads)

            historical = {
                filename: json.loads(json.dumps(new_payloads[filename]))
                for filename in NAVIDAD.filenames
            }
            for payload in historical.values():
                payload.pop("year", None)
            historical[NAVIDAD.summary_file]["timestamp"] = int(
                datetime(2025, 12, 22, 12, tzinfo=MADRID).timestamp()
            )
            write_payloads(output, historical)
            write_payloads(
                output,
                {
                    NAVIDAD.current_status_file: current_status_payload(NAVIDAD, 0),
                },
            )

            self.assertTrue(publish(NAVIDAD, staged, output, 2026, now=draw_time(NAVIDAD)))
            published = json.loads((output / NAVIDAD.summary_file).read_text())
            self.assertEqual(published["year"], 2026)
            current_status = json.loads(
                (output / NAVIDAD.current_status_file).read_text(encoding="utf-8")
            )
            self.assertEqual(current_status["status"], 1)

    def test_same_year_output_missing_current_status_is_republished(self):
        payloads = candidate(NAVIDAD, {"numero1": 12345}, {"12345": "4000000"})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staged = root / "staged"
            output = root / "output"
            write_payloads(staged, payloads)
            write_payloads(
                output,
                {filename: payloads[filename] for filename in NAVIDAD.filenames},
            )

            self.assertTrue(publish(NAVIDAD, staged, output, 2026, now=draw_time(NAVIDAD)))
            self.assertEqual(
                json.loads(
                    (output / NAVIDAD.current_status_file).read_text(encoding="utf-8")
                )["status"],
                1,
            )

    def test_same_year_results_cannot_retract_a_published_prize(self):
        first = candidate(
            NAVIDAD,
            {"numero1": 12345, "numero2": 54321},
            {"12345": "4000000", "54321": "1250000"},
        )
        regressed = candidate(NAVIDAD, {"numero1": 12345}, {"12345": "4000000"})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staged = root / "staged"
            output = root / "output"
            write_payloads(output, first)
            write_payloads(staged, regressed)
            with self.assertRaisesRegex(PipelineError, "retracts or reduces"):
                publish(NAVIDAD, staged, output, 2026, now=draw_time(NAVIDAD))

    def test_reviewed_correction_survives_later_updates_without_timestamp_churn(self):
        values = dict(zip(NAVIDAD.summary_keys, range(10000, 10013)))
        prizes = major_prizes(NAVIDAD, values)
        current = candidate(NAVIDAD, values, prizes, hour=10)
        corrected = current[NAVIDAD.summary_file]["timestamp"]
        total = sum(map(int, prizes.values()))
        current[NAVIDAD.summary_file].update(correctedAt=corrected, prizeTotal=total)
        with tempfile.TemporaryDirectory() as temporary:
            output, staged = Path(temporary) / "out", Path(temporary) / "in"
            write_payloads(output, current)
            write_payloads(staged, candidate(NAVIDAD, values, prizes, hour=11))
            self.assertFalse(publish(NAVIDAD, staged, output, 2026, now=draw_time(NAVIDAD)))
            prizes["23456"] = "1000"
            write_payloads(staged, candidate(NAVIDAD, values, prizes, hour=12))
            self.assertTrue(publish(NAVIDAD, staged, output, 2026, now=draw_time(NAVIDAD)))
            latest = json.loads((output / NAVIDAD.summary_file).read_text())
            self.assertEqual(latest["correctedAt"], corrected)
            self.assertEqual(latest["prizeTotal"], total + 1000)
            current[NAVIDAD.summary_file]["prizeTotal"] = total + 1000
            with self.assertRaisesRegex(PipelineError, "correction metadata"):
                validate_payloads(NAVIDAD, current, 2026, require_explicit_year=True)

    def test_same_year_accumulated_prize_amount_can_increase(self):
        first = candidate(NAVIDAD, {"numero1": 12345}, {"12345": "4000000"})
        increased = candidate(NAVIDAD, {"numero1": 12345, "numero4": 12347},
                              {"12345": "4001000", "12347": "201000"})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staged = root / "staged"
            output = root / "output"
            write_payloads(output, first)
            write_payloads(staged, increased)
            self.assertTrue(
                publish(NAVIDAD, staged, output, 2026, now=draw_time(NAVIDAD))
            )
            numbers = json.loads((output / NAVIDAD.numbers_file).read_text())
            self.assertEqual(numbers["12345"], "4001000")

    def test_stale_refunds_and_impossible_winners_are_rejected(self):
        for prizes in [
            {"23456": "60000", "27": "200"},
            {"23456": "60000", "27": "1200"},
            {"23456": "4000000"},
        ]:
            with self.subTest(prizes=prizes), self.assertRaisesRegex(PipelineError, "unexpected Navidad"):
                candidate(NAVIDAD, {"numero6": 23456}, prizes)
        candidate(NAVIDAD, {"numero1": 12347}, {"12347": "4000000", "27": "1200"})

    def test_reported_provisional_increase_cannot_be_promoted_as_a_pedrea(self):
        provisional = candidate(NAVIDAD, {"numero2": 70048}, {"70048": "1251000"})
        self.assertEqual(provisional[NAVIDAD.status_file]["status"], 1)
        payloads = deepcopy(full_christmas_draw())
        numbers = payloads[NAVIDAD.numbers_file]
        numbers["2020"] = str(int(numbers["2020"]) + 1000)
        del numbers["7001"]
        with self.assertRaisesRegex(PipelineError, "unexpected final amount"):
            validate_payloads(NAVIDAD, payloads, 2026, require_explicit_year=True)

    def test_unchanged_source_does_not_churn_timestamp(self):
        first = candidate(NAVIDAD, {"numero1": 12345}, {"12345": "4000000"}, hour=10)
        later = candidate(NAVIDAD, {"numero1": 12345}, {"12345": "4000000"}, hour=11)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staged = root / "staged"
            output = root / "output"
            write_payloads(output, first)
            write_payloads(staged, later)
            original = (output / NAVIDAD.summary_file).read_bytes()
            self.assertFalse(
                publish(NAVIDAD, staged, output, 2026, now=draw_time(NAVIDAD))
            )
            self.assertEqual((output / NAVIDAD.summary_file).read_bytes(), original)

    def test_external_status_four_candidate_must_pass_strict_final_validation(self):
        values = {key: index for index, key in enumerate(NAVIDAD.summary_keys, start=10001)}
        prizes = major_prizes(NAVIDAD, values)
        payloads = candidate(NAVIDAD, values, prizes)
        payloads[NAVIDAD.numbers_file]["status"] = "4"
        payloads[NAVIDAD.summary_file]["status"] = 4
        payloads[NAVIDAD.status_file]["status"] = 4
        payloads[NAVIDAD.current_status_file] = current_status_payload(NAVIDAD, 4)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staged = root / "staged"
            write_payloads(staged, payloads)
            with self.assertRaisesRegex(PipelineError, "prize fund|fewer than 10,000"):
                publish(
                    NAVIDAD,
                    staged,
                    root / "output",
                    2026,
                    now=draw_time(NAVIDAD),
                )

    def test_confirmation_year_is_mandatory(self):
        payloads = candidate(NAVIDAD, {"numero1": 12345}, {"12345": "4000000"})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staged = root / "staged"
            write_payloads(staged, payloads)
            with self.assertRaisesRegex(PipelineError, "confirmation year must be 2026"):
                publish(
                    NAVIDAD,
                    staged,
                    root / "output",
                    2025,
                    now=draw_time(NAVIDAD),
                )


if __name__ == "__main__":
    unittest.main()
