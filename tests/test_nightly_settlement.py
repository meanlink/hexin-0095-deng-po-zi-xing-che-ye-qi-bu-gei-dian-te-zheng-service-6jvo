"""Nightly advice must be independent of packet arrival order and registration unit.

The same physical night, replayed in a different order or with lux swapped for
foot-candle, must produce the same recommended stops. Withdrawn devices never supply
evidence, and a full corridor pass over the nightly volume stays well inside the
handover budget.
"""
from datetime import timedelta
from time import perf_counter

from domain import advice, samples, seed, stops
from tests.support import PatrolTest

LIGHT_DEVICE = {
    "device": "LUX-BRIGHT", "partner": "NIGHT-PATROL", "metric": "light",
    "valid_from": "2030-10-01T00:00:00Z", "expires": "2030-11-01T00:00:00Z", "max_error": 2.0,
}


class EvidencePoolTests(PatrolTest):
    def setUp(self):
        super().setUp()
        # Isolate each case: drop seeded light readings for PINE-SLUICE so the pool only
        # contains the packets inserted by the test.
        self.conn.execute(
            "DELETE FROM field_samples WHERE stop='PINE-SLUICE' AND monument='LUX-RANGER'",
        )
        self.conn.execute("DELETE FROM survey_heads WHERE stop='PINE-SLUICE'")

    def bright_device(self):
        samples.add_device(self.conn, LIGHT_DEVICE, "admin")

    def packet(self, device, sequence, measured, value, unit):
        return {"device": device, "partner": "NIGHT-PATROL", "stop": "PINE-SLUICE",
                "sequence": sequence, "measured": measured, "value": value, "unit": unit}

    def evidence(self):
        return samples.interval(self.conn, "PINE-SLUICE", "light", stops.moment(seed.AS_OF))

    def test_order_of_arrival_does_not_change_the_conclusion(self):
        self.bright_device()
        early = self.packet("LUX-RANGER", 3101, "2030-10-10T19:30:00+08:00", 14, "lux")
        late = self.packet("LUX-BRIGHT", 3102, "2030-10-10T19:31:00+08:00", 2, "foot-candle")
        winners = []
        for first, second in ((early, late), (late, early)):
            self.conn.execute("DELETE FROM field_samples WHERE stop='PINE-SLUICE'")
            samples.receive(self.conn, first, "operator")
            samples.receive(self.conn, second, "operator")
            winners.append(self.evidence()["source"])
        # LUX-BRIGHT: 2 fc ≈ 21.53 lux, conservative ≈ 19.53; beats 14 lux - 1.2 = 12.8,
        # no matter which packet physically arrived at the desk first.
        self.assertEqual(winners, ["LUX-BRIGHT", "LUX-BRIGHT"])

    def test_lux_and_foot_candle_registrations_choose_the_same_record(self):
        self.bright_device()
        variants = (
            self.packet("LUX-BRIGHT", 3201, "2030-10-10T19:31:00+08:00", 21.5278208334, "lux"),
            self.packet("LUX-BRIGHT", 3202, "2030-10-10T19:31:00+08:00", 2, "foot-candle"),
        )
        values = []
        for packet in variants:
            self.conn.execute("DELETE FROM field_samples WHERE stop='PINE-SLUICE'")
            samples.receive(self.conn, packet, "operator")
            reading = self.evidence()
            self.assertEqual(reading["quality"], "valid")
            values.append(reading["value"])
        # Normalized canonical lux is identical regardless of the registered unit.
        self.assertAlmostEqual(values[0], values[1], places=9)
        self.assertAlmostEqual(values[0], 21.5278208334, places=6)

    def test_high_error_early_report_does_not_lose_a_qualified_stop(self):
        # A dim, high-error packet arrives first; a brighter, tighter packet follows.
        # Both stay within their TTL, so the conservative winner qualifies the stop.
        self.bright_device()
        samples.receive(self.conn, self.packet("LUX-RANGER", 3301, "2030-10-10T18:00:00+08:00", 9, "lux"),
                        "operator")
        samples.receive(self.conn, self.packet("LUX-BRIGHT", 3302, "2030-10-10T19:00:00+08:00", 3, "foot-candle"),
                        "operator")
        result = advice.route_advice(self.conn, seed.route(min_lux=20), "viewer")
        self.assertIn("PINE-SLUICE", [row["stop"] for row in result["stops"]])
        winner = self.evidence()
        self.assertEqual(winner["source"], "LUX-BRIGHT")
        self.assertGreaterEqual(winner["value"] - winner["error_bound"], 20)

    def test_withdrawn_device_readings_never_participate(self):
        self.bright_device()
        samples.receive(self.conn, self.packet("LUX-BRIGHT", 3401, "2030-10-10T19:31:00+08:00", 5,
                                               "foot-candle"), "operator")
        samples.receive(self.conn, self.packet("LUX-RANGER", 3402, "2030-10-10T19:00:00+08:00", 26,
                                               "lux"), "operator")
        self.assertEqual(self.evidence()["source"], "LUX-BRIGHT")
        samples.quarantine_device(self.conn, {"device": "LUX-BRIGHT", "partner": "NIGHT-PATROL"}, "admin")
        # After withdrawal the bright record is gone; the surviving LUX-RANGER record wins.
        reading = self.evidence()
        self.assertEqual((reading["source"], reading["quality"]), ("LUX-RANGER", "valid"))

    def test_tie_on_conservative_value_breaks_deterministically(self):
        # Two devices report the same conservative lux; the later measured time wins,
        # and replaying in reverse ingestion order gives the identical winner.
        self.bright_device()
        # LUX-RANGER error 1.2: value 26.2 -> conservative 25.0
        a = self.packet("LUX-RANGER", 3701, "2030-10-10T19:00:00+08:00", 26.2, "lux")
        # LUX-BRIGHT error 2.0: value 27.0 -> conservative 25.0, measured later
        b = self.packet("LUX-BRIGHT", 3702, "2030-10-10T19:30:00+08:00", 27.0, "lux")
        winners = []
        for first, second in ((a, b), (b, a)):
            self.conn.execute("DELETE FROM field_samples WHERE stop='PINE-SLUICE'")
            samples.receive(self.conn, first, "operator")
            samples.receive(self.conn, second, "operator")
            winners.append(self.evidence()["source"])
        self.assertEqual(winners, ["LUX-BRIGHT", "LUX-BRIGHT"])

    def test_withdrawn_source_plus_rejected_packet_reports_withdrawal(self):
        self.bright_device()
        samples.receive(self.conn, self.packet("LUX-BRIGHT", 3801, "2030-10-10T19:31:00+08:00", 5,
                                               "foot-candle"), "operator")
        # A bad-unit packet from the still-registered LUX-RANGER.
        bad = {**self.packet("LUX-RANGER", 3802, "2030-10-10T19:33:00+08:00", 9, "lumen")}
        samples.receive(self.conn, bad, "operator")
        samples.quarantine_device(self.conn, {"device": "LUX-BRIGHT", "partner": "NIGHT-PATROL"}, "admin")
        reading = self.evidence()
        # Withdrawal outranks the rejected packet as the blocking trust state, while the
        # lumen packet's trust warning is still attached; nothing can qualify the stop.
        self.assertEqual(reading["quality"], "source_withdrawn")
        self.assertIsNone(reading["value"])
        self.assertEqual(reading["rejected"]["reason"], "unit_incompatible")

    def test_retry_returns_identical_advice_list(self):
        self.bright_device()
        samples.receive(self.conn, self.packet("LUX-BRIGHT", 3501, "2030-10-10T19:31:00+08:00", 2,
                                               "foot-candle"), "operator")
        first = advice.route_advice(self.conn, seed.route(), "viewer")
        second = advice.route_advice(self.conn, seed.route(), "viewer")
        # The recommendation list and scores stay identical; only the cache marker changes.
        self.assertEqual([row["stop"] for row in first["stops"]],
                         [row["stop"] for row in second["stops"]])
        self.assertEqual([{k: v for k, v in row.items() if k != "cache"} for row in first["stops"]],
                         [{k: v for k, v in row.items() if k != "cache"} for row in second["stops"]])

    def test_late_out_of_order_packet_changes_next_query_deterministically(self):
        samples.receive(self.conn, self.packet("LUX-RANGER", 3601, "2030-10-10T19:00:00+08:00", 27,
                                               "lux"), "operator")
        before = advice.route_advice(self.conn, seed.route(), "viewer")
        self.assertEqual([row["stop"] for row in before["stops"]], ["PINE-SLUICE"])
        # A packet measured at 19:40 but ingested last (out of order) is brighter.
        self.bright_device()
        samples.receive(self.conn, self.packet("LUX-BRIGHT", 3602, "2030-10-10T19:40:00+08:00", 4,
                                               "foot-candle"), "operator")
        after = advice.route_advice(self.conn, seed.route(), "viewer")
        pine = next(row for row in after["stops"] if row["stop"] == "PINE-SLUICE")
        self.assertEqual(pine["evidence"]["light"]["source"], "LUX-BRIGHT")
        # Re-querying the same as_of keeps the identical conclusion.
        again = advice.route_advice(self.conn, seed.route(), "viewer")
        self.assertEqual([row["stop"] for row in again["stops"]],
                         [row["stop"] for row in after["stops"]])


class ArrivalExpiryTests(PatrolTest):
    def test_reading_expiring_before_arrival_cannot_qualify_on_brightness(self):
        # Only the seeded 19:00 light reading exists (TTL ends 07:00 next day).
        request = seed.route(pace_kmh=12, as_of="2030-10-11T06:59:00+08:00")
        result = advice.arrival_advice(self.conn, request, "viewer")
        pine = next(row for row in result["excluded"] if row["stop"] == "PINE-SLUICE")
        self.assertIn("light_expires_before_arrival", pine["flags"])
        self.assertNotIn("PINE-SLUICE", [row["stop"] for row in result["stops"]])


class CorridorPerformanceTests(PatrolTest):
    def test_full_corridor_night_pass_stays_under_two_seconds(self):
        stops_count, readings_per_stop = 180, 134  # 180 * 134 ≈ 24,120 nightly readings
        registered = [row["code"] for row in self.conn.execute("SELECT code FROM trail_stops")]
        devices = {row["medium"]: dict(row)
                   for row in self.conn.execute("SELECT reference,medium,calibration_error FROM survey_devices")}
        extra = [code for code in (f"STOP-{index:03d}" for index in range(stops_count))
                 if code not in registered]
        for offset, code in enumerate(extra):
            self.conn.execute(
                """INSERT INTO trail_stops(code,title,corridor,chainage_m,reach,route_offset_m,
                   staff_dusk,water,blocked,condition_revision)
                   VALUES (?,?, 'EAST-LEVEE', ?, 'both', 20, 0, 0, 0, 1)""",
                (code, f"Benchmark stop {offset}", 3000 + offset * 50),
            )
        all_stops = [row["code"] for row in self.conn.execute(
            "SELECT code FROM trail_stops WHERE corridor='EAST-LEVEE'")]
        seq = 900000
        query_at = stops.moment(seed.AS_OF)
        for code in all_stops[:stops_count]:
            for metric in ("light", "slope"):
                device = devices[metric]
                unit = "lux" if metric == "light" else "%"
                base_value = 40.0 if metric == "light" else 2.0
                for index in range(readings_per_stop // 2):
                    seq += 1
                    # Spread readings across the two hours before the 20:00 query, all fresh.
                    measured = stops.iso(query_at - timedelta(minutes=120 - index))
                    raw = round(base_value + index * 0.05, 4)
                    self.conn.execute(
                        """INSERT INTO field_samples(monument,sequence,stop,measured,value,observed_unit,
                           canonical,source_revision,classification,checksum)
                           VALUES (?,?,?,?,?,?,?,1,'valid',?)""",
                        (device["reference"], seq, code, measured, raw, unit, raw, f"sum-{seq}"),
                    )
        self.assertGreaterEqual(
            self.conn.execute("SELECT COUNT(*) AS n FROM field_samples").fetchone()["n"], 24000,
        )
        request = seed.route(at_m=0, max_ahead_m=50000, max_detour_m=2000)
        reachable = len(stops.Route.from_body(request).candidates(self.conn))
        self.assertGreaterEqual(reachable, stops_count)
        started = perf_counter()
        result = advice.route_advice(self.conn, request, "viewer")
        elapsed = perf_counter() - started
        evaluated = sum(result["matched"].values())
        self.assertEqual(evaluated, reachable)
        self.assertLess(elapsed, 2.0, f"corridor pass took {elapsed:.3f}s")
        print(f"\n{evaluated} stops over {24000}+ readings settled in {elapsed:.3f}s")
