import asyncio
from contextlib import redirect_stderr
from io import StringIO
import math
import re
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from govee_h5075 import govee_h5075 as govee


class MeasurementTests(unittest.TestCase):
    def test_measurement_dashboard_scopes(self):
        dashboard = govee.MeasurementDashboard()

        self.assertEqual(dashboard.scope_name, "1m")
        self.assertTrue(dashboard.set_scope("1h"))
        self.assertEqual(dashboard.scope_minutes, 60)
        self.assertFalse(dashboard.set_scope("1h"))
        with self.assertRaises(govee.argparse.ArgumentTypeError):
            dashboard.set_scope("2h")
        self.assertTrue(dashboard.set_scope("20d"))
        self.assertEqual(dashboard.scope_minutes, 20 * 24 * 60)
        self.assertEqual(govee.MEASUREMENT_SCOPES[-1], ("20d", 20 * 24 * 60))

    def test_dashboard_retains_the_full_supported_history(self):
        device = govee.DashboardDevice("A4:C1:38:00:00:01", "Bedroom", 1)
        now = govee.datetime.now()
        retained = govee.Measurement(
            now - govee.timedelta(days=19), 20.0, 50.0)
        expired = govee.Measurement(
            now - govee.timedelta(days=21), 19.0, 49.0)
        recent = govee.Measurement(now, 21.0, 51.0)

        device.add(retained)
        device.add(expired)
        device.add(recent)

        self.assertEqual(device.measurements, [retained, recent])

    def test_expected_recorded_data_messages(self):
        self.assertEqual(
            govee.expected_recorded_data_messages(60, 0, "H5075"), 11)
        self.assertEqual(
            govee.expected_recorded_data_messages(60, 0, "H5179"), 16)

    def test_dashboard_history_retry_delays_are_capped(self):
        dashboard = govee.MeasurementDashboard()

        async def schedule_retries():
            return [
                dashboard.schedule_history_retry("A4:C1:38:00:00:01")
                for _ in range(10)
            ]

        self.assertEqual(
            asyncio.run(schedule_retries()),
            [1, 1, 2, 3, 5, 8, 13, 20, 20, 20])

    def test_sampled_recorded_data_ranges(self):
        self.assertEqual(
            govee.sampled_recorded_data_ranges(60, 0, 1), [(60, 0)])
        self.assertEqual(
            govee.sampled_recorded_data_ranges(60, 0, 15),
            [(60, 60), (45, 45), (30, 30), (15, 15), (0, 0)])
        self.assertEqual(
            govee.sampled_recorded_data_ranges(62, 0, 15),
            [(62, 62), (47, 47), (32, 32), (17, 17), (2, 2), (0, 0)])

    def test_graph_scale_uses_readable_ticks(self):
        lower, upper, ticks = govee._graph_scale(20.1, 23.7, 8)

        self.assertEqual((lower, upper), (20, 24))
        self.assertEqual(
            ticks, [(0, 24), (2, 23), (4, 22), (5, 21), (7, 20)])

    def test_dashboard_history_uses_sampled_requests_when_needed(self):
        dashboard = govee.MeasurementDashboard()
        dashboard.graph_width = 4
        dashboard.sample_minutes = 15
        dashboard.add(
            "A4:C1:38:00:00:01", "Bedroom", 90,
            govee.Measurement(govee.datetime.now(), 20.0, 50.0))

        client = SimpleNamespace(
            is_connected=True,
            model="H5075",
            connect=AsyncMock(),
            disconnect=AsyncMock(),
            requestDeviceName=AsyncMock(),
            requestHumidityOffset=AsyncMock(),
            requestTemperatureOffset=AsyncMock(),
            requestRecordedData=AsyncMock(return_value=[]),
        )
        with patch.object(
                govee, "GoveeThermometerHygrometer",
                return_value=client):
            asyncio.run(govee._load_dashboard_history(
                dashboard, scope_minutes=60))

        self.assertEqual(client.requestRecordedData.await_count, 5)
        self.assertEqual(
            [(call.kwargs["start"], call.kwargs["end"])
             for call in client.requestRecordedData.await_args_list],
            [(60, 60), (45, 45), (30, 30), (15, 15), (0, 0)])
        self.assertEqual(
            dashboard.devices["A4:C1:38:00:00:01"].history_progress,
            "complete")

    def test_dashboard_history_loads_only_requested_addresses(self):
        dashboard = govee.MeasurementDashboard()
        first_address = "A4:C1:38:00:00:01"
        second_address = "A4:C1:38:00:00:02"
        measurement = govee.Measurement(
            govee.datetime.now(), 20.0, 50.0)
        dashboard.add(first_address, "First", 90, measurement)
        dashboard.add(second_address, "Second", 90, measurement)

        clients = {}
        for address in (first_address, second_address):
            clients[address] = SimpleNamespace(
                is_connected=True,
                model="H5075",
                connect=AsyncMock(),
                disconnect=AsyncMock(),
                requestDeviceName=AsyncMock(),
                requestHumidityOffset=AsyncMock(),
                requestTemperatureOffset=AsyncMock(),
                requestRecordedData=AsyncMock(return_value=[]),
            )

        with patch.object(
                govee, "GoveeThermometerHygrometer",
                side_effect=lambda address: clients[address]):
            asyncio.run(govee._load_dashboard_history(
                dashboard, scope_minutes=60, addresses={second_address}))

        self.assertEqual(
            clients[first_address].requestRecordedData.await_count, 0)
        self.assertEqual(
            clients[second_address].requestRecordedData.await_count, 1)

    def test_dashboard_history_timeout_schedules_retry(self):
        dashboard = govee.MeasurementDashboard()
        address = "A4:C1:38:00:00:01"
        dashboard.add(
            address, "Bedroom", 90,
            govee.Measurement(govee.datetime.now(), 20.0, 50.0))
        client = SimpleNamespace(
            is_connected=True,
            model="H5075",
            connect=AsyncMock(),
            disconnect=AsyncMock(),
            requestDeviceName=AsyncMock(),
            requestHumidityOffset=AsyncMock(),
            requestTemperatureOffset=AsyncMock(),
            requestRecordedData=AsyncMock(
                side_effect=asyncio.TimeoutError("timed out")),
        )

        with patch.object(
                govee, "GoveeThermometerHygrometer",
                return_value=client):
            asyncio.run(govee._load_dashboard_history(
                dashboard, scope_minutes=60, addresses={address}))

        self.assertEqual(dashboard.history_retry_attempts[address], 1)
        self.assertIn(address, dashboard.history_retry_due)
        self.assertEqual(
            dashboard.devices[address].history_progress, "retry in 1m")

    def test_dashboard_history_success_clears_retry_state(self):
        dashboard = govee.MeasurementDashboard()
        address = "A4:C1:38:00:00:01"
        dashboard.add(
            address, "Bedroom", 90,
            govee.Measurement(govee.datetime.now(), 20.0, 50.0))
        client = SimpleNamespace(
            is_connected=True,
            model="H5075",
            connect=AsyncMock(),
            disconnect=AsyncMock(),
            requestDeviceName=AsyncMock(),
            requestHumidityOffset=AsyncMock(),
            requestTemperatureOffset=AsyncMock(),
            requestRecordedData=AsyncMock(return_value=[]),
        )

        async def load_after_scheduling_retry():
            dashboard.schedule_history_retry(address)
            with patch.object(
                    govee, "GoveeThermometerHygrometer",
                    return_value=client):
                await govee._load_dashboard_history(
                    dashboard, scope_minutes=60, addresses={address})

        asyncio.run(load_after_scheduling_retry())

        self.assertNotIn(address, dashboard.history_retry_attempts)
        self.assertNotIn(address, dashboard.history_retry_due)

    def test_dashboard_refreshes_graphs_when_measurements_arrive(self):
        dashboard = govee.MeasurementDashboard()
        measurement = govee.Measurement(
            govee.datetime.now(), 20.0, 50.0)

        dashboard.add("A4:C1:38:00:00:01", "Bedroom", 90, measurement)

        self.assertTrue(dashboard.graph_dirty)
        dashboard.refresh_graphs()
        self.assertFalse(dashboard.graph_dirty)
        self.assertEqual(len(dashboard.devices[
            "A4:C1:38:00:00:01"].plot_measurements), 1)

        dashboard.graph_dirty = False
        dashboard.add(
            "A4:C1:38:00:00:01", "Bedroom", 90,
            govee.Measurement(govee.datetime.now(), 21.0, 51.0))
        self.assertTrue(dashboard.graph_dirty)

    def test_graph_keeps_aggregated_bucket_at_scope_boundary(self):
        class FixedDateTime(govee.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 1, 1, 10, 4, 30)

        dashboard = govee.MeasurementDashboard()
        dashboard.sample_minutes = 5
        measurement = govee.Measurement(
            govee.datetime(2026, 1, 1, 10, 4, 20), 20.0, 50.0)

        with patch.object(govee, "datetime", FixedDateTime):
            dashboard.add("A4:C1:38:00:00:01", "Bedroom", 90, measurement)
            dashboard.refresh_graphs()
            screen = SimpleNamespace(
                getmaxyx=lambda: (10, 40),
                addnstr=lambda y, x, text, width, attributes=0: rendered.append(
                    text[:width]),
            )
            rendered = []
            with patch.object(govee.curses, "color_pair", return_value=0):
                govee._draw_graph(
                    screen, 0, 0, 30, 5, "Temperature", "temperature",
                    list(dashboard.devices.values()),
                    FixedDateTime.now() - govee.timedelta(minutes=1), "C")

        self.assertEqual(
            dashboard.devices["A4:C1:38:00:00:01"].plot_measurements[0].timestamp,
            govee.datetime(2026, 1, 1, 10, 0))
        self.assertNotIn("waiting for measurements", rendered)

    def test_graph_uses_terminal_dimensions_and_contains_all_metrics(self):
        measurements = [
            govee.Measurement(
                govee.datetime(2026, 1, 1, 10, minute), 20 + minute / 10, 40 + minute)
            for minute in range(5)
        ]

        graph = govee.render_graph(measurements, unit="F", width=60, height=18)

        self.assertIn("Temp °F", graph)
        self.assertIn("Humidity %", graph)
        self.assertIn("Dew °F", graph)
        self.assertIn("Historical data (5 records)", graph)
        visible_lines = [
            re.sub(r"\033\[[0-9;]*m", "", line)
            for line in graph.replace("\033[2J\033[H", "").splitlines()[1:-1]
        ]
        self.assertTrue(all(len(line) == 60 for line in visible_lines))

    def test_interval_accepts_only_multiples_of_five(self):
        self.assertEqual(govee.parse_interval("15"), 15)
        with self.assertRaises(govee.argparse.ArgumentTypeError):
            govee.parse_interval("7")

    def test_aggregates_measurements_on_aligned_boundaries(self):
        measurements = [
            govee.Measurement(
                govee.datetime(2026, 1, 1, 10, 14), 20.0, 40.0),
            govee.Measurement(
                govee.datetime(2026, 1, 1, 10, 16), 22.0, 50.0),
            govee.Measurement(
                govee.datetime(2026, 1, 1, 10, 29), 24.0, 60.0),
        ]

        aggregated = govee.aggregate_measurements(measurements, 15)

        self.assertEqual(
            [measurement.timestamp for measurement in aggregated],
            [
                govee.datetime(2026, 1, 1, 10, 0),
                govee.datetime(2026, 1, 1, 10, 15),
            ],
        )
        self.assertEqual(aggregated[0].temperatureC, 20.0)
        self.assertEqual(aggregated[0].relHumidity, 40.0)
        self.assertEqual(aggregated[1].temperatureC, 23.0)
        self.assertEqual(aggregated[1].relHumidity, 55.0)

    def test_aggregation_recalculates_derived_values(self):
        measurements = [
            govee.Measurement(
                govee.datetime(2026, 1, 1, 10, 1), 20.0, 40.0),
            govee.Measurement(
                govee.datetime(2026, 1, 1, 10, 2), 22.0, 50.0),
        ]

        aggregated = govee.aggregate_measurements(measurements, 15)
        expected = govee.Measurement(
            govee.datetime(2026, 1, 1, 10), 21.0, 45.0)

        self.assertEqual(aggregated[0].dewPointC, expected.dewPointC)
        self.assertEqual(aggregated[0].absHumidity, expected.absHumidity)

    def test_graph_sampling_handles_empty_and_narrow_inputs(self):
        self.assertEqual(govee._sample_values([], 10), [])
        self.assertEqual(govee._sample_values([1.0, 2.0], 1), [1.0])
        self.assertEqual(govee.render_graph([]), "No measurements available.")

    def test_decodes_four_byte_little_endian_measurement(self):
        measurement = govee.Measurement.from_bytes(
            struct.pack("<hh", 2175, 5030),
            timestamp=govee.datetime(2026, 1, 1),
            little_endian=True,
        )

        self.assertEqual(measurement.temperatureC, 21.75)
        self.assertEqual(measurement.relHumidity, 50.3)

    def test_decodes_three_byte_measurement_and_negative_temperature(self):
        measurement = govee.Measurement.from_bytes(
            bytes([0x80, 0x52, 0x83]),
            timestamp=govee.datetime(2026, 1, 1),
        )

        self.assertEqual(measurement.temperatureC, -2.1)
        self.assertEqual(measurement.relHumidity, 12.3)

    def test_applies_calibration_offsets(self):
        measurement = govee.Measurement.from_bytes(
            struct.pack("<hh", 2000, 5000),
            humidityOffset=1.5,
            temperatureOffset=-0.5,
            little_endian=True,
        )

        self.assertEqual(measurement.temperatureC, 19.5)
        self.assertEqual(measurement.relHumidity, 51.5)

    def test_zero_humidity_produces_a_finite_dew_point(self):
        measurement = govee.Measurement(
            govee.datetime(2026, 1, 1), 0.0, 0.0)

        self.assertEqual(measurement.relHumidity, 0.0)
        self.assertTrue(math.isfinite(measurement.dewPointC))


class PacketTests(unittest.TestCase):
    def setUp(self):
        self.device = govee.GoveeThermometerHygrometer.__new__(
            govee.GoveeThermometerHygrometer)
        self.key = govee.GoveeThermometerHygrometer.GOVEE_KEY

    def test_aes_rc4_packet_round_trip(self):
        payload = bytes(range(20))

        encrypted = self.device.encrypt_govee_packet(payload, self.key)

        self.assertEqual(len(encrypted), 20)
        self.assertNotEqual(encrypted, payload)
        self.assertEqual(
            self.device.decrypt_govee_packet(encrypted, self.key), payload)

    def test_packet_padding_is_applied_before_encryption(self):
        payload = b"\xaa\x01"

        encrypted = self.device.encrypt_govee_packet(payload, self.key)
        decrypted = self.device.decrypt_govee_packet(encrypted, self.key)

        self.assertEqual(decrypted, payload + bytes(18))

    def test_short_packets_are_not_decrypted(self):
        payload = b"\x01\x02"

        self.assertEqual(
            self.device.decrypt_govee_packet(payload, self.key), payload)

    def test_aes_command_is_framed_and_encrypted_with_session_key(self):
        self.device.is_aes = True
        self.device.session_key = bytes(range(16))
        self.device._backend = SimpleNamespace(address="test")
        self.device.write_gatt_char = AsyncMock()

        asyncio.run(self.device.write_gatt_char_command(
            govee.GoveeThermometerHygrometer.UUID_COMMAND,
            bytearray([0x33, 0x01]),
            params=bytearray([0, 5, 0, 0]),
        ))

        written = self.device.write_gatt_char.await_args.args[1]
        plaintext = self.device.decrypt_govee_packet(
            written, self.device.session_key)
        self.assertEqual(plaintext[:6], b"\x33\x01\x00\x05\x00\x00")
        self.assertEqual(len(written), 20)


class AuthenticationTests(unittest.TestCase):
    def test_authentication_derives_session_key_and_sends_both_packets(self):
        device = govee.GoveeThermometerHygrometer.__new__(
            govee.GoveeThermometerHygrometer)
        device.write_gatt_char = AsyncMock()
        session_key = bytes(range(16, 32))

        def authenticated_packet(command, key):
            packet = bytearray(command).ljust(20, b"\x00")
            packet[-1] = 0
            for value in packet[:-1]:
                packet[-1] ^= value
            return device.encrypt_govee_packet(bytes(packet), key)

        response = bytearray(b"\xe7\x01") + bytearray(session_key) + bytearray(2)
        response[-1] = 0
        for value in response[:-1]:
            response[-1] ^= value
        responses = asyncio.Queue()
        responses.put_nowait(
            device.decrypt_govee_packet(
                authenticated_packet(response, govee.GoveeThermometerHygrometer.GOVEE_KEY),
                govee.GoveeThermometerHygrometer.GOVEE_KEY))
        responses.put_nowait(bytes(20))

        asyncio.run(device._authenticate(responses))

        self.assertEqual(device.session_key, session_key)
        self.assertEqual(device.write_gatt_char.await_count, 2)
        self.assertEqual(
            device.write_gatt_char.await_args_list[0].args[0],
            govee.GoveeThermometerHygrometer.UUID_COMMAND_AES,
        )


class ModelTests(unittest.TestCase):
    def test_alarm_round_trip(self):
        alarm = govee.Alarm(active=True, lower=30.0, upper=70.0)

        self.assertEqual(govee.Alarm.from_bytes(alarm.to_bytes()).to_dict(), {
            "active": True,
            "lower": 30.0,
            "upper": 70.0,
        })

    def test_mac_address_is_decoded_in_normal_order(self):
        self.assertEqual(
            govee.MacAndSerial.decode_mac(
                bytearray([0x23, 0x20, 0x5A, 0x38, 0xC1, 0xA4])),
            "A4:C1:38:5A:20:23",
        )

    def test_device_categories(self):
        self.assertEqual(
            govee.DataControl.get_device_category("H5179"), "H5179")
        self.assertEqual(
            govee.DataControl.get_device_category("H5075"), "H507*")
        self.assertEqual(
            govee.DataControl.get_device_category("H5104"), "H507*")
        self.assertEqual(
            govee.DataControl.get_device_category("H5105"), "H507*")
        self.assertEqual(
            govee.DataControl.get_device_category("H5108"), "H507*")
        self.assertEqual(
            govee.DataControl.get_device_category("unknown"), "H507*")

    def test_h5104_scan_target_and_advertisement_decoding(self):
        address = "CF:35:33:35:68:1F"
        self.assertTrue(
            govee.GoveeThermometerHygrometer.is_mac_address(address))
        self.assertTrue(
            govee.GoveeThermometerHygrometer.is_supported_scan_target(
                address, "GVH5104_681F"))
        self.assertFalse(
            govee.GoveeThermometerHygrometer.is_supported_scan_target(
                address, "Unknown"))

        measurement, battery = (
            govee.GoveeThermometerHygrometer.decode_h5104_advertisement(
                bytes([0x00, 0x00, 0x80, 0x52, 0x83, 0xff])))

        self.assertEqual(measurement.temperatureC, -2.1)
        self.assertEqual(measurement.relHumidity, 12.3)
        self.assertEqual(battery, 127)
        with self.assertRaises(ValueError):
            govee.GoveeThermometerHygrometer.decode_h5104_advertisement(
                bytes(5))

    def test_h5105_and_h5108_scan_targets_are_supported(self):
        for model in ("H5105", "H5108"):
            with self.subTest(model=model):
                self.assertTrue(
                    govee.GoveeThermometerHygrometer.is_supported_scan_target(
                        "12:34:56:78:9A:BC", f"GV{model}_9ABC"))
        self.assertTrue(
            govee.GoveeThermometerHygrometer.is_supported_scan_target(
                "E7:76:41:12:34:56", "GV5108_3456"))
        self.assertTrue(
            govee.GoveeThermometerHygrometer.is_supported_scan_target(
                "D0:30:38:36:6C:79", "Unknown"))

    def test_uuid_device_addresses_are_supported(self):
        address = "12345678-1234-5678-1234-567812345678"

        self.assertTrue(
            govee.GoveeThermometerHygrometer.is_device_address(address))
        self.assertFalse(
            govee.GoveeThermometerHygrometer.is_mac_address(address))

        with tempfile.TemporaryDirectory() as home:
            with open(f"{home}/.known_govees", "w", encoding="utf-8") as known:
                known.write(f"{address} Bedroom 0.0 0.0\n")
            with patch.dict(govee.os.environ, {"HOME": home}):
                aliases = govee.Alias()

        self.assertEqual(aliases.resolve(address), address)
        self.assertEqual(aliases.resolve("Bed"), address)

    def test_h5104_device_name_uses_h507_protocol(self):
        device = govee.GoveeThermometerHygrometer("CF:35:33:35:68:1F")
        device.deviceName = None
        device.read_gatt_char_as_str = AsyncMock(
            return_value="GVH5104_681F")

        asyncio.run(device.requestDeviceName())

        self.assertEqual(device.manufacturer, "Govee")
        self.assertEqual(device.model, "H5104")

    def test_h5105_and_h5108_device_names_use_h507_protocol(self):
        for model in ("H5105", "H5108"):
            with self.subTest(model=model):
                device = govee.GoveeThermometerHygrometer(
                    "CF:35:33:35:68:1F")
                device.read_gatt_char_as_str = AsyncMock(
                    return_value=f"GV{model}_681F")

                asyncio.run(device.requestDeviceName())

                self.assertEqual(device.manufacturer, "Govee")
                self.assertEqual(device.model, model)

    def test_h5108_device_name_without_h_prefix_is_supported(self):
        device = govee.GoveeThermometerHygrometer("E7:76:41:12:34:56")
        device.read_gatt_char_as_str = AsyncMock(
            return_value="GV5108_3456")

        asyncio.run(device.requestDeviceName())

        self.assertEqual(device.manufacturer, "Govee")
        self.assertEqual(device.model, "H5108")

    def test_empty_device_name_uses_unknown_manufacturer_and_model(self):
        device = govee.GoveeThermometerHygrometer("CF:35:33:35:68:1F")
        device.read_gatt_char_as_str = AsyncMock(return_value=None)

        self.assertIsNone(asyncio.run(device.requestDeviceName()))
        self.assertEqual(device.manufacturer, "Unknown")
        self.assertEqual(device.model, "Unknown")

    def test_data_control_counts_history_messages(self):
        control = govee.DataControl(expected_msg=2)

        control.count()
        control.count()

        self.assertEqual(control.counted_msg, 2)


    def test_characteristic_lookup_prefers_required_property(self):
        device = govee.GoveeThermometerHygrometer.__new__(
            govee.GoveeThermometerHygrometer)
        uuid = "00000000-0000-0000-0000-000000000001"
        device._backend = SimpleNamespace(services=[
            SimpleNamespace(characteristics=[
                SimpleNamespace(uuid=uuid, properties=["read"]),
                SimpleNamespace(uuid=uuid, properties=["notify"]),
            ])
        ])

        characteristic = device.get_characteristic_by_uuid(uuid, "notify")

        self.assertEqual(characteristic.properties, ["notify"])


class CliTests(unittest.TestCase):
    def test_parses_optional_scan_period(self):
        self.assertEqual(govee.arg_parse(["-s"]).scan, 20)
        self.assertEqual(govee.arg_parse(["-s", "40"]).scan, 40)
        self.assertEqual(govee.arg_parse(["--scan", "60"]).scan, 60)

    def test_parses_recent_historical_data_options(self):
        parsed = govee.arg_parse([
            "-a", "Bedroom", "--data", "--start", "6:00", "--end", "0:00",
            "--aggregate", "60", "--interval", "15", "--graph", "F", "-j",
        ])

        self.assertEqual(parsed.address, "Bedroom")
        self.assertTrue(parsed.data)
        self.assertEqual(parsed.aggregate, 60)
        self.assertEqual(parsed.interval, 15)
        self.assertEqual(parsed.graph, "F")
        self.assertTrue(parsed.json)

    def test_rejects_invalid_historical_option_combinations(self):
        stderr = StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit):
            govee.arg_parse(["--aggregate", "10", "--interval", "15"])

        self.assertIn("--aggregate must be a multiple", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
