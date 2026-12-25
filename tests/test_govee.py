import asyncio
import re
import struct
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from govee_h5075 import govee_h5075 as govee


class MeasurementTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
