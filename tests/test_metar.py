import unittest
from datetime import datetime, timezone

from weather_edge.metar import (
    parse_iem_routine_maxima,
    parse_metar_temperature_c,
    summarize_awc_metar,
)
from weather_edge.utils import iso_z


class MetarParsingTests(unittest.TestCase):
    def test_temperature_remark(self):
        raw = (
            "METAR KLGA 251151Z COR 29014G22KT 10SM FEW018 BKN050 06/02 "
            "A2968 RMK AO2 SLP049 T00610017"
        )
        self.assertAlmostEqual(parse_metar_temperature_c(raw), 6.1)

    def test_negative_temperature_remark(self):
        self.assertAlmostEqual(parse_metar_temperature_c("... T10171022"), -1.7)

    def test_body_fallback_when_t_group_missing(self):
        self.assertAlmostEqual(parse_metar_temperature_c("METAR XXX 251200Z 00000KT 18/12"), 18.0)
        self.assertAlmostEqual(parse_metar_temperature_c("METAR XXX 251200Z 00000KT M11/M17"), -11.0)

    def test_no_temperature(self):
        self.assertIsNone(parse_metar_temperature_c("METAR XXX 251200Z 00000KT CAVOK"))
        self.assertIsNone(parse_metar_temperature_c(""))

    def test_speci_and_previous_local_day_are_handled(self):
        def epoch(iso):
            return int(datetime.fromisoformat(iso).timestamp())

        reports = [
            # 01:00 EST on Dec 25 -> counts for Dec 25
            {"rawOb": "METAR KLGA 250600Z ... T01000000", "metarType": "METAR", "obsTime": epoch("2026-12-25T06:00:00+00:00")},
            # 12:00 UTC = 07:00 EST, a SPECI report -> must not count
            {"rawOb": "SPECI KLGA 251200Z ... T02000000", "metarType": "SPECI", "obsTime": epoch("2026-12-25T12:00:00+00:00")},
            # 11:51 UTC = 06:51 EST routine, new daily max
            {"rawOb": "METAR KLGA 251151Z ... T01100000", "metarType": "METAR", "obsTime": epoch("2026-12-25T11:51:00+00:00")},
            # 23:00 EST on Dec 24 (04:00Z Dec 25) belongs to Dec 24
            {"rawOb": "METAR KLGA 250400Z ... T01500000", "metarType": "METAR", "obsTime": epoch("2026-12-25T04:00:00+00:00")},
        ]
        summary = summarize_awc_metar(reports, "America/New_York")
        self.assertEqual(summary.maxima_c_by_date["2026-12-25"], 11.0)
        self.assertEqual(summary.maxima_c_by_date["2026-12-24"], 15.0)
        self.assertEqual(summary.routine_reports, 3)
        self.assertEqual(summary.total_reports, 4)
        self.assertEqual(summary.latest_obs_utc, iso_z(datetime.fromisoformat("2026-12-25T11:51:00+00:00")))
        self.assertEqual(summary.latest_temp_c, 11.0)

    def test_iem_csv_ignores_speci_and_uses_tenths(self):
        csv_text = "\n".join(
            [
                "station,valid,metar",
                "LGA,2026-12-24 10:51,KLGA 241551Z 00000KT 10SM CLR T01000000",
                "LGA,2026-12-24 11:51,SPECI LGA 241651Z 00000KT T02000000",
                "LGA,2026-12-24 12:51,KLGA 241751Z 00000KT 10SM CLR T01100000",
                "LGA,2026-12-23 23:51,KLGA 240451Z 00000KT 10SM CLR T00900000",
            ]
        )
        maxima = parse_iem_routine_maxima(csv_text)
        self.assertEqual(maxima["2026-12-24"], 11.0)
        self.assertEqual(maxima["2026-12-23"], 9.0)


if __name__ == "__main__":
    unittest.main()

