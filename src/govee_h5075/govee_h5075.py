# Modified to add support for Govee H5179 and H5074 thermometers
import argparse
import asyncio
import curses
import json
import math
import os
import re
import shutil
import struct
import sys
from datetime import datetime, timedelta

try:
    from Crypto.Cipher import AES, ARC4
except ModuleNotFoundError:
    from Cryptodome.Cipher import AES, ARC4

from bleak import AdvertisementData, BleakClient, BleakScanner, BLEDevice


class MyLogger():
    """Small stderr logger used by the command-line interface."""

    LEVELS = {
        "DEBUG": 0,
        "INFO": 1,
        "WARN": 2,
        "ERROR": 3
    }

    NAMES = ["DEBUG", "INFO", "WARN", "ERROR"]

    def __init__(self, level: int) -> None:

        self.level = level

    def error(self, s: str):

        self.log(MyLogger.LEVELS["ERROR"], s)

    def warning(self, s: str):

        self.log(MyLogger.LEVELS["WARN"], s)

    def info(self, s: str):

        self.log(MyLogger.LEVELS["INFO"], s)

    def debug(self, s: str):

        self.log(MyLogger.LEVELS["DEBUG"], s)

    def log(self, level: int, s: str):

        if level >= self.level:
            print(f"{MyLogger.NAMES[level]}\t{s}", file=sys.stderr, flush=True)

    @staticmethod
    def hexstr(ba: bytearray) -> str:

        return " ".join([("0" + hex(b).replace("0x", ""))[-2:] for b in ba])


LOGGER = MyLogger(level=MyLogger.LEVELS["WARN"])


class Measurement():
    """A temperature and humidity reading with derived humidity values."""

    def __init__(self, timestamp: datetime, temperatureC: float, relHumidity: float, humidityOffset: float = 0, temperatureOffset: float = 0) -> None:

        self.timestamp: datetime = timestamp
        self.humidityOffset: float = humidityOffset
        self.temperatureOffset: float = temperatureOffset
        self.temperatureC: float = temperatureC + temperatureOffset
        self.relHumidity: float = relHumidity + humidityOffset

        z1 = (7.45 * self.temperatureC) / (235 + self.temperatureC)
        es = 6.1 * math.exp(z1*2.3025851)
        e = es * self.relHumidity / 100.0
        z2 = e / 6.1

        # absolute humidity / g/m3
        self.absHumidity: float = round(
            (216.7 * e) / (273.15 + self.temperatureC) * 10) / 10.0

        z3 = 0.434292289 * math.log(max(z2, 1e-6))
        self.dewPointC: float = int((235 * z3) / (7.45 - z3) * 10) / 10.0
        self.steamPressure: float = int(e * 10) / 10.0

        self.temperatureF: float = Measurement.to_fahrenheit(self.temperatureC)
        self.dewPointF: float = Measurement.to_fahrenheit(self.dewPointC)

    @staticmethod
    def to_fahrenheit(temperatureC: float) -> float:
        return temperatureC * 9.0/5.0 + 32

    @staticmethod
    def unpack_h5179_date(byte_data: bytearray):
        # Date is received as minutes since 1/1/1970
        mins_since_1970 = struct.unpack("<I", byte_data[0:4])
        h5179_date = datetime(year=1970, month=1, day=1) + \
            timedelta(minutes=mins_since_1970[0])
        return h5179_date

    @staticmethod
    def twos_complement(n: int, w: int = 16) -> int:
        """Two's complement integer conversion."""
        # Courtesy of ThrilleratPlay on Github
        # Adapted from: https://stackoverflow.com/a/33716541.
        if n & (1 << (w - 1)):
            n = n - (1 << w)
        return n

    @staticmethod
    def unpack_H5179_history_record(bytes: bytearray, timestamp: datetime = None, little_endian=True, humidityOffset: float = 0, temperatureOffset: float = 0) -> 'Measurement':

        # Decode data from Govee 5179
        # Original courtesy of ThrilleratPlay on Github
        # https://github.com/Home-Is-Where-You-Hang-Your-Hack/sensor.goveetemp_bt_hci/blob/master/custom_components/govee_ble_hci/govee_advertisement.py#L97
        temp, hum = struct.unpack_from("<HH", bytes)
        # Negative temperature stored an two's complement
        temperature = float(Measurement.twos_complement(temp) / 100.0)
        relHumidity = float(hum / 100.0)
        # model = "Govee H5179"

        return Measurement(timestamp=timestamp, temperatureC=temperature, relHumidity=relHumidity, humidityOffset=humidityOffset, temperatureOffset=temperatureOffset)

    @staticmethod
    def from_bytes(bytes: bytearray, timestamp: datetime = None, little_endian=False, humidityOffset: float = 0, temperatureOffset: float = 0) -> 'Measurement':
        """Decode a three- or four-byte Govee measurement packet."""

        if not timestamp:
            timestamp = datetime.now()

        if len(bytes) == 4:
            temperatureC, relHumidity = struct.unpack(
                "<hh", bytes) if little_endian else struct.unpack(">hh", bytes)
            temperatureC /= 100
            relHumidity /= 100

        elif len(bytes) == 3:
            raw = struct.unpack(">I", bytearray([0]) + bytes)[0]
            if raw & 0x800000:
                is_negative = True
                raw = raw ^ 0x800000
            else:
                is_negative = False

            temperatureC = int(raw / 1000) / 10.0

            if is_negative:
                temperatureC = 0 - temperatureC

            relHumidity = (raw % 1000) / 10.0

        else:
            return None

        return Measurement(timestamp=timestamp, temperatureC=temperatureC, relHumidity=relHumidity, humidityOffset=humidityOffset, temperatureOffset=temperatureOffset)

    def __str__(self) -> str:

        s: 'list[str]' = list()

        s.append(f"Timestamp:            "
                 f"{self.timestamp.strftime('%Y-%m-%d %H:%M')}")
        s.append(f"Temperature:          "
                 f"{self.temperatureC:.1f} °C / {self.temperatureF:.1f} °F")
        if self.temperatureOffset:
            s.append(f"Temperature offset:   "
                     f"{self.temperatureOffset:.1f} °C / {Measurement.to_fahrenheit(self.temperatureOffset):.1f} °F")
        s.append(f"Rel. humidity:        {self.relHumidity:.1f} %")

        if self.humidityOffset:
            s.append(f"Rel. humidity offset: {self.humidityOffset:.1f} %")

        s.append(f"Dew point:            "
                 f"{self.dewPointC:.1f} °C / {self.dewPointF:.1f} °F")
        s.append(f"Abs. humidity:        {self.absHumidity:.1f} g/m³")
        s.append(f"Steam pressure:       {self.steamPressure:.1f} mbar")

        return "\n".join(s)

    def to_dict(self) -> dict:

        return {
            "timestamp": self.timestamp.strftime("%Y-%m-%d %H:%M"),
            "temperatureC": round(self.temperatureC, 1),
            "temperatureF": round(self.temperatureF, 1),
            "temperatureOffset": round(self.temperatureOffset, 1),
            "relHumidity": round(self.relHumidity, 1),
            "humidityOffset": round(self.humidityOffset, 1),
            "absHumidity": round(self.absHumidity, 1),
            "dewPointC": round(self.dewPointC, 1),
            "dewPointF": round(self.dewPointF, 1),
            "steamPressure": round(self.steamPressure, 1)
        }


def aggregate_measurements(measurements: 'list[Measurement]', interval_minutes: int) -> 'list[Measurement]':
    """Average measurements into wall-clock-aligned time buckets.

    Temperature and relative humidity are averaged arithmetically. Derived
    values are then recalculated from those averages rather than averaged
    independently.
    """

    buckets = {}
    for measurement in measurements:
        day_start = measurement.timestamp.replace(
            hour=0, minute=0, second=0, microsecond=0)
        minutes_since_day_start = int(
            (measurement.timestamp - day_start).total_seconds() / 60)
        bucket_start = day_start + timedelta(
            minutes=(minutes_since_day_start // interval_minutes) * interval_minutes)
        buckets.setdefault(bucket_start, []).append(measurement)

    aggregated = []
    for bucket_start, bucket_measurements in sorted(buckets.items()):
        first = bucket_measurements[0]
        temperature_offset = first.temperatureOffset
        humidity_offset = first.humidityOffset
        temperature = sum(
            m.temperatureC - m.temperatureOffset for m in bucket_measurements
        ) / len(bucket_measurements)
        humidity = sum(
            m.relHumidity - m.humidityOffset for m in bucket_measurements
        ) / len(bucket_measurements)
        aggregated.append(Measurement(
            timestamp=bucket_start,
            temperatureC=temperature,
            relHumidity=humidity,
            humidityOffset=humidity_offset,
            temperatureOffset=temperature_offset,
        ))

    return aggregated


def parse_interval(value: str) -> int:
    """Parse a historical-data interval expressed in five-minute units."""

    interval = int(value)
    if interval < 5 or interval % 5:
        raise argparse.ArgumentTypeError(
            "interval must be a positive multiple of 5 minutes")
    return interval


MAX_HISTORY_DAYS = 20
MAX_HISTORY_MINUTES = MAX_HISTORY_DAYS * 24 * 60
HISTORY_RETRY_DELAYS_MINUTES = (1, 1, 2, 3, 5, 8, 13, 20)

MEASUREMENT_SCOPES = (
    ("1m", 1),
    ("5m", 5),
    ("10m", 10),
    ("15m", 15),
    ("30m", 30),
    ("1h", 60),
    ("3h", 180),
    ("6h", 360),
    ("12h", 720),
    ("24h", 1440),
    *((f"{days}d", days * 24 * 60) for days in range(2, MAX_HISTORY_DAYS + 1)),
)


def parse_measurement_scope(value: str) -> int:
    """Return a dashboard scope in minutes."""

    for name, minutes in MEASUREMENT_SCOPES:
        if value.lower() == name:
            return minutes
    raise argparse.ArgumentTypeError(
        "scope must be one of: " + ", ".join(name for name, _ in MEASUREMENT_SCOPES))


def expected_recorded_data_messages(start: int, end: int,
                                    device_type: str = "H5075") -> int:
    """Return the number of BLE messages needed for a history range."""

    records_per_msg = 4 if device_type == "H5179" else 6
    return math.ceil((start - end + 1) / records_per_msg)


def sampled_recorded_data_ranges(start: int, end: int,
                                 interval_minutes: int) -> 'list[tuple[int, int]]':
    """Return single-record ranges spaced across a historical-data range."""

    if interval_minutes <= 1:
        return [(start, end)]

    ranges = [(offset, offset)
              for offset in range(start, end - 1, -interval_minutes)]
    if ranges[-1][0] != end:
        ranges.append((end, end))
    return ranges


class DashboardDevice:
    """Measurements and display metadata for one discovered sensor."""

    def __init__(self, address: str, name: str, color: int) -> None:
        self.address = address
        self.name = name or address
        self.color = color
        self.battery = None
        self.latest = None
        self.measurements: 'list[Measurement]' = []
        self.plot_measurements: 'list[Measurement]' = []
        self.history_progress = None

    def add(self, measurement: Measurement, battery: int = None) -> None:
        self.latest = measurement
        self.battery = battery if battery is not None else self.battery
        self.measurements.append(measurement)
        cutoff = datetime.now() - timedelta(minutes=MAX_HISTORY_MINUTES)
        self.measurements = [
            item for item in self.measurements if item.timestamp >= cutoff
        ]


class MeasurementDashboard:
    """State and terminal rendering for the interactive measurement view."""

    COLORS = (1, 2, 3, 4, 5, 6, 7)
    COLOR_VALUES = (curses.COLOR_RED, curses.COLOR_GREEN, curses.COLOR_YELLOW,
                    curses.COLOR_BLUE, curses.COLOR_MAGENTA, curses.COLOR_CYAN,
                    curses.COLOR_WHITE)

    def __init__(self) -> None:
        self.devices: 'dict[str, DashboardDevice]' = {}
        self.scope_index = 0
        self.loading = False
        self.history_error = None
        self.graph_width = 80
        self.sample_minutes = 1
        self.graph_dirty = True
        self.history_retry_attempts = {}
        self.history_retry_due = {}

    @property
    def scope_name(self) -> str:
        return MEASUREMENT_SCOPES[self.scope_index][0]

    @property
    def scope_minutes(self) -> int:
        return MEASUREMENT_SCOPES[self.scope_index][1]

    def set_scope(self, value: str) -> bool:
        """Set scope and report whether it changed."""

        minutes = parse_measurement_scope(value)
        new_index = next(
            index for index, (_, candidate) in enumerate(MEASUREMENT_SCOPES)
            if candidate == minutes)
        changed = new_index != self.scope_index
        self.scope_index = new_index
        return changed

    def add(self, address: str, name: str, battery: int,
            measurement: Measurement) -> None:
        is_new_device = address not in self.devices
        if is_new_device:
            color = self.COLORS[len(self.devices) % len(self.COLORS)]
            self.devices[address] = DashboardDevice(address, name, color)
        device = self.devices[address]
        if name:
            device.name = name
        device.add(measurement, battery)
        self.graph_dirty = True

    def merge_history(self, address: str,
                      measurements: 'list[Measurement]') -> None:
        device = self.devices.get(address)
        if not device:
            return
        existing = {item.timestamp for item in device.measurements}
        device.measurements.extend(
            item for item in measurements if item.timestamp not in existing)
        device.measurements.sort(key=lambda item: item.timestamp)
        self.graph_dirty = True

    def needs_history(self) -> bool:
        cutoff = datetime.now() - timedelta(minutes=self.scope_minutes)
        return any(
            not device.measurements or device.measurements[0].timestamp > cutoff
            for device in self.devices.values())

    def schedule_history_retry(self, address: str) -> int:
        attempt = self.history_retry_attempts.get(address, 0)
        delay = HISTORY_RETRY_DELAYS_MINUTES[
            min(attempt, len(HISTORY_RETRY_DELAYS_MINUTES) - 1)]
        self.history_retry_attempts[address] = attempt + 1
        self.history_retry_due[address] = (
            asyncio.get_running_loop().time() + delay * 60)
        return delay

    def due_history_retries(self) -> 'set[str]':
        now = asyncio.get_running_loop().time()
        return {
            address for address, due in self.history_retry_due.items()
            if due <= now and address in self.devices
        }

    def clear_history_retry(self, address: str) -> None:
        self.history_retry_attempts.pop(address, None)
        self.history_retry_due.pop(address, None)

    def reset_history_retries(self, addresses: 'set[str]') -> None:
        for address in addresses:
            self.clear_history_retry(address)

    def refresh_graphs(self) -> None:
        """Freeze one-minute averages until the next graph refresh."""

        cutoff = datetime.now() - timedelta(minutes=self.scope_minutes)
        for device in self.devices.values():
            current = [item for item in device.measurements
                       if item.timestamp >= cutoff]
            device.plot_measurements = aggregate_measurements(
                current, self.sample_minutes)
        self.graph_dirty = False

    def update_resolution(self, width: int) -> None:
        """Update the number of historical samples needed by the graph."""

        left_width = min(38, max(28, width // 3))
        right_width = max(20, width - left_width - 2)
        self.graph_width = max(1, right_width - 10)
        self.sample_minutes = max(
            1, math.ceil(self.scope_minutes / self.graph_width))


def _graph_values(measurements: 'list[Measurement]', metric: str,
                  unit: str = "C") -> 'list[float]':
    if metric == "temperature":
        return [item.temperatureF if unit == "F" else item.temperatureC
                for item in measurements]
    if metric == "dew_point":
        return [item.dewPointF if unit == "F" else item.dewPointC
                for item in measurements]
    return [item.relHumidity for item in measurements]


def _sample_values(values: 'list[float]', width: int) -> 'list[float]':
    if not values:
        return []
    if width <= 1:
        return [values[0]]
    if len(values) == 1:
        return values * width
    if len(values) <= width:
        return [values[round(index * (len(values) - 1) / (width - 1))]
                for index in range(width)]
    sampled = []
    for index in range(width):
        start = index * len(values) // width
        end = max(start + 1, (index + 1) * len(values) // width)
        bucket = values[start:end]
        sampled.append(sum(bucket) / len(bucket))
    return sampled


def _graph_scale(minimum: float, maximum: float,
                 plot_height: int) -> tuple[float, float, 'list[tuple[int, float]]']:
    """Return rounded axis bounds and y-axis tick positions."""

    if minimum == maximum:
        minimum -= 1
        maximum += 1
    if plot_height <= 1:
        return minimum, maximum, [(0, maximum)]

    target_ticks = min(5, plot_height)
    raw_step = (maximum - minimum) / (target_ticks - 1)
    magnitude = 10 ** math.floor(math.log10(raw_step))
    normalized = raw_step / magnitude
    if normalized <= 1:
        step = magnitude
    elif normalized <= 2:
        step = 2 * magnitude
    elif normalized <= 5:
        step = 5 * magnitude
    else:
        step = 10 * magnitude

    lower = math.floor(minimum / step) * step
    upper = math.ceil(maximum / step) * step
    tick_count = round((upper - lower) / step) + 1
    ticks = []
    for index in range(tick_count):
        value = upper - index * step
        row = round((upper - value) / (upper - lower)
                    * (plot_height - 1))
        ticks.append((row, value))
    return lower, upper, ticks


def _draw_graph(screen, x: int, y: int, width: int, height: int,
                title: str, metric: str, devices: 'list[DashboardDevice]',
                cutoff: datetime, unit: str) -> None:
    points = []
    series = []
    for device in devices:
        measurements = device.plot_measurements
        values = _sample_values(_graph_values(measurements, metric, unit),
                                max(1, width - 10))
        if values:
            series.append((device, values))
            points.extend(values)

    _safe_addnstr(screen, y, x, title, width, curses.A_BOLD)
    start = cutoff.strftime("%H:%M")
    end = datetime.now().strftime("%H:%M")
    _safe_addnstr(screen, y + height - 1, x,
                  f"{start} " + "-" * max(1, width - 14) + f" {end}",
                  width)
    if not points:
        _safe_addnstr(screen, y + 1, x, "waiting for measurements", width)
        return

    axis_width = 9
    plot_width = max(1, width - axis_width * 2)
    plot_height = max(1, height - 3)
    minimum, maximum, ticks = _graph_scale(
        min(points), max(points), plot_height)
    canvas = [[" " for _ in range(plot_width)] for _ in range(plot_height)]
    for device, values in series:
        for index, value in enumerate(values):
            row = round((maximum - value) / (maximum - minimum)
                        * (plot_height - 1))
            canvas[row][min(index, plot_width - 1)] = "●"
    scales = dict(ticks)
    for row, cells in enumerate(canvas):
        scale = scales.get(row, "")
        _safe_addnstr(
            screen, y + 1 + row, x,
            f"{scale:7.1f} " if scale != "" else "        ", 9)
        _safe_addnstr(
            screen, y + 1 + row, x + width - axis_width,
            f"{scale:7.1f} " if scale != "" else "        ", axis_width)
        for column, cell in enumerate(cells):
            if cell == " ":
                continue
            device = series[0][0]
            for candidate, values in series:
                if column < len(values):
                    value = values[column]
                    candidate_row = round(
                        (maximum - value) / (maximum - minimum)
                        * (plot_height - 1))
                    if candidate_row == row:
                        device = candidate
                        break
            _safe_addstr(screen, y + 1 + row, x + 9 + column, cell,
                         curses.color_pair(device.color))
def _safe_addnstr(screen, y: int, x: int, text: str, width: int,
                  attributes: int = 0) -> None:
    """Write text without allowing a narrow terminal to break the UI."""

    try:
        height, columns = screen.getmaxyx()
        if y < 0 or y >= height or x >= columns:
            return
        screen.addnstr(y, max(0, x), text, max(0, min(width, columns - x)),
                       attributes)
    except curses.error:
        pass


def _safe_addstr(screen, y: int, x: int, text: str,
                 attributes: int = 0) -> None:
    try:
        height, columns = screen.getmaxyx()
        if y < 0 or y >= height or x < 0 or x >= columns:
            return
        screen.addnstr(y, x, text, columns - x, attributes)
    except curses.error:
        pass


def draw_dashboard(screen, dashboard: MeasurementDashboard, unit: str = "C") -> None:
    """Draw the complete dashboard; kept separate for terminal-independent tests."""

    height, width = screen.getmaxyx()
    screen.erase()
    left_width = min(38, max(28, width // 3))
    right_x = left_width + 1
    right_width = max(20, width - right_x - 1)
    dashboard.update_resolution(width)
    _safe_addnstr(screen, 0, 0, "Govee measurements", left_width, curses.A_BOLD)
    _safe_addnstr(screen, 1, 0, f"Scope: {dashboard.scope_name}  "
                  f"Unit: °{unit}  ←/→ scope  c/f unit  q quit", left_width)
    _safe_addnstr(screen, 2, 0, "Latest measurements", left_width,
                  curses.A_UNDERLINE)
    aliases = globals().get("alias")
    row = 3
    for device in dashboard.devices.values():
        if row >= height:
            break
        measurement = device.latest
        if not measurement:
            continue
        label = (aliases.aliases[device.address][0]
                 if aliases and device.address in aliases.aliases
                 else device.name)
        _safe_addnstr(screen, row, 0, label[:left_width - 1], left_width,
                      curses.color_pair(device.color))
        row += 1
        lines = (
            f"  {measurement.timestamp:%H:%M:%S}",
            f"  {measurement.temperatureC:.1f} °C / {measurement.temperatureF:.1f} °F",
            f"  RH {measurement.relHumidity:.1f}%  Dew {measurement.dewPointC:.1f} °C / {measurement.dewPointF:.1f} °F",
            f"  Abs {measurement.absHumidity:.1f} g/m³  Steam {measurement.steamPressure:.1f} mbar",
            f"  Battery {device.battery if device.battery is not None else '?'}%",
        )
        for line in lines:
            if row >= height:
                break
            _safe_addnstr(screen, row, 0, line, left_width)
            row += 1
    if dashboard.loading and row < height:
        _safe_addnstr(screen, row, 0, "Loading history...", left_width,
                      curses.A_BOLD)
    if dashboard.history_error and height > 0:
        _safe_addnstr(screen, height - 1, 0,
                      f"History: {dashboard.history_error}", width,
                      curses.A_BOLD)
    progress_row = max(row, 3)
    for device in dashboard.devices.values():
        if device.history_progress and progress_row < height - 1:
            label = (aliases.aliases[device.address][0]
                     if aliases and device.address in aliases.aliases
                     else device.name)
            _safe_addnstr(screen, progress_row, 0,
                          f"{label}: {device.history_progress}", left_width)
            progress_row += 1

    graph_height = max(3, (height - 1) // 3)
    cutoff = datetime.now() - timedelta(minutes=dashboard.scope_minutes)
    devices = list(dashboard.devices.values())
    for index, (title, metric) in enumerate((
            (f"Temperature (°{unit})", "temperature"),
            ("Relative humidity (%)", "humidity"),
            (f"Dew point (°{unit})", "dew_point"))):
        _draw_graph(screen, right_x, index * graph_height, right_width,
                    graph_height, title, metric, devices, cutoff, unit)
    screen.refresh()


async def _load_dashboard_history(dashboard: MeasurementDashboard,
                                  scope_minutes: int = None,
                                  addresses: 'set[str]' = None) -> None:
    """Load the selected scope from each discovered device."""

    scope_minutes = scope_minutes or dashboard.scope_minutes
    sample_minutes = max(1, dashboard.sample_minutes)
    devices = [
        device for device in dashboard.devices.values()
        if addresses is None or device.address in addresses
    ]
    dashboard.loading = True
    dashboard.history_error = None
    try:
        async def load(device: DashboardDevice) -> None:
            client = GoveeThermometerHygrometer(device.address)
            provisional_total = expected_recorded_data_messages(
                scope_minutes, 0)
            device.history_progress = f"0 of {provisional_total} (0%)"
            try:
                def progress(received: int, expected: int) -> None:
                    total = max(1, expected)
                    percent = min(100, round(received * 100 / total))
                    device.history_progress = (
                        f"{received} of {expected} ({percent}%)")

                await client.connect()
                if not client.is_connected:
                    raise RuntimeError("BLE connection failed")
                await client.requestDeviceName()
                if not client.model:
                    raise RuntimeError("device model could not be determined")
                await client.requestHumidityOffset()
                await client.requestTemperatureOffset()
                device_type = client.model or "H5075"
                if device_type == "H5179":
                    now = datetime.now()
                    start = int((now - timedelta(minutes=scope_minutes)
                                 - datetime(1970, 1, 1)).total_seconds() / 60)
                    end = int((now - datetime(1970, 1, 1)).total_seconds() / 60)
                else:
                    start, end = scope_minutes, 0
                full_range_messages = expected_recorded_data_messages(
                    start, end, device_type)
                ranges = ([(start, end)] if
                          full_range_messages <= dashboard.graph_width else
                          sampled_recorded_data_ranges(
                              start, end, sample_minutes))
                expected = sum(
                    expected_recorded_data_messages(
                        range_start, range_end, device_type)
                    for range_start, range_end in ranges)
                progress(0, expected)
                measurements = []
                completed = 0
                for range_start, range_end in ranges:
                    batch = await client.requestRecordedData(
                        start=range_start, end=range_end,
                        device_type=device_type,
                        progress=lambda received, _expected: progress(
                            completed + received, expected))
                    measurements.extend(batch)
                    completed += 1
                measurements = aggregate_measurements(
                    measurements, interval_minutes=sample_minutes)
                dashboard.merge_history(device.address, measurements)
                dashboard.clear_history_retry(device.address)
                device.history_progress = "complete"
            except Exception as error:
                message = str(error) or type(error).__name__
                if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
                    delay = dashboard.schedule_history_retry(device.address)
                    device.history_progress = f"retry in {delay}m"
                else:
                    device.history_progress = f"failed: {message[:28]}"
                dashboard.history_error = f"{device.address}: {message[:40]}"
            finally:
                try:
                    await client.disconnect()
                except Exception as error:
                    dashboard.history_error = (
                        f"{device.address}: disconnect failed")

        for device in devices:
            await load(device)
        dashboard.refresh_graphs()
    finally:
        dashboard.loading = False


async def _measure_dashboard(screen) -> None:
    curses.curs_set(0)
    screen.nodelay(True)
    screen.keypad(True)
    if curses.has_colors():
        curses.start_color()
        for index, color in enumerate(MeasurementDashboard.COLOR_VALUES, 1):
            curses.init_pair(index, color, curses.COLOR_BLACK)
    dashboard = MeasurementDashboard()

    def consumer(address: str, name: str, battery: int,
                 measurement: Measurement) -> None:
        dashboard.add(address, name, battery, measurement)

    scan_task = asyncio.create_task(GoveeThermometerHygrometer.scan(
        unique=False, duration=0, consumer=consumer))
    try:
        last_history_scope = dashboard.scope_index
        history_device_addresses = set()
        last_graph_minute = None
        history_task = None
        unit = "C"

        async def start_history_load(addresses=None,
                                     reset_retries: bool = False) -> None:
            nonlocal history_task
            if history_task and not history_task.done():
                history_task.cancel()
                await asyncio.gather(
                    history_task, return_exceptions=True)
            scan_task.cancel()
            await asyncio.gather(scan_task, return_exceptions=True)
            await asyncio.sleep(.2)
            if addresses is None:
                addresses = set(dashboard.devices)
            if reset_retries:
                dashboard.reset_history_retries(addresses)
            history_device_addresses.update(addresses)
            history_task = asyncio.create_task(
                _load_dashboard_history(
                    dashboard, dashboard.scope_minutes, addresses))

        while True:
            if history_task and history_task.done():
                await asyncio.gather(history_task, return_exceptions=True)
                history_task = None
                scan_task = asyncio.create_task(
                    GoveeThermometerHygrometer.scan(
                        unique=False, duration=0, consumer=consumer))
            key = screen.getch()
            if key in (ord("q"), ord("Q"), 27):
                break
            if key in (ord("c"), ord("C")):
                unit = "C"
            elif key in (ord("f"), ord("F")):
                unit = "F"
            if key in (curses.KEY_RIGHT, ord("+")):
                dashboard.scope_index = min(
                    dashboard.scope_index + 1, len(MEASUREMENT_SCOPES) - 1)
            elif key in (curses.KEY_LEFT, ord("-")):
                dashboard.scope_index = max(dashboard.scope_index - 1, 0)
            scope_changed = last_history_scope != dashboard.scope_index
            if scope_changed:
                last_history_scope = dashboard.scope_index
                dashboard.update_resolution(screen.getmaxyx()[1])
                dashboard.refresh_graphs()
                if dashboard.scope_minutes == 1:
                    dashboard.reset_history_retries(
                        set(dashboard.devices))
                    dashboard.history_error = None
                    if history_task and not history_task.done():
                        history_task.cancel()
                        await asyncio.gather(
                            history_task, return_exceptions=True)
                        history_task = None
                        scan_task = asyncio.create_task(
                            GoveeThermometerHygrometer.scan(
                                unique=False, duration=0,
                                consumer=consumer))
                elif dashboard.devices and dashboard.needs_history():
                    await start_history_load(reset_retries=True)
            elif (dashboard.scope_minutes > 1
                  and history_task is None and dashboard.devices):
                new_history_addresses = (
                    set(dashboard.devices) - history_device_addresses)
                retry_addresses = dashboard.due_history_retries()
                if new_history_addresses and dashboard.needs_history():
                    await start_history_load(new_history_addresses)
                elif retry_addresses:
                    await start_history_load(retry_addresses)
            current_minute = datetime.now().replace(second=0, microsecond=0)
            if current_minute != last_graph_minute or dashboard.graph_dirty:
                last_graph_minute = current_minute
                dashboard.refresh_graphs()
            draw_dashboard(screen, dashboard, unit=unit)
            await asyncio.sleep(.2)
    finally:
        if history_task and not history_task.done():
            history_task.cancel()
            await asyncio.gather(history_task, return_exceptions=True)
        scan_task.cancel()
        await asyncio.gather(scan_task, return_exceptions=True)


def render_graph(measurements: 'list[Measurement]', unit: str = "C",
                 width: int = None, height: int = None) -> str:
    """Render historical measurements as a color terminal graph."""

    if not measurements:
        return "No measurements available."

    terminal_size = shutil.get_terminal_size((120, 30))
    width = width or terminal_size.columns
    height = height or terminal_size.lines
    plot_width = max(12, width - 18)
    panel_height = max(3, (height - 5) // 3)

    colors = {
        "temperature": "\033[31m",
        "humidity": "\033[34m",
        "dew_point": "\033[33m",
    }
    reset = "\033[0m"

    def value(measurement: Measurement, metric: str) -> float:
        if metric == "temperature":
            return measurement.temperatureF if unit == "F" else measurement.temperatureC
        if metric == "dew_point":
            return measurement.dewPointF if unit == "F" else measurement.dewPointC
        return measurement.relHumidity

    metrics = [
        ("temperature", f"Temp °{unit}", "°"),
        ("humidity", "Humidity %", "%"),
        ("dew_point", f"Dew °{unit}", "°"),
    ]

    def samples(metric: str) -> 'list[float]':
        values = [value(measurement, metric) for measurement in measurements]
        if len(values) == 1:
            return values * plot_width
        if len(values) <= plot_width:
            return [
                values[round(index * (len(values) - 1) / (plot_width - 1))]
                for index in range(plot_width)
            ]
        sampled = []
        for column in range(plot_width):
            start = column * len(values) // plot_width
            end = (column + 1) * len(values) // plot_width
            end = max(start + 1, end)
            sampled.append(sum(values[start:end]) / (end - start))
        return sampled

    output = [
        "\033[2J\033[H"
        f"Historical data ({len(measurements)} records) - "
        f"temperature in °{unit}"
    ]
    for metric, label, point in metrics:
        points = samples(metric)
        minimum = min(points)
        maximum = max(points)
        if minimum == maximum:
            minimum -= 1
            maximum += 1
        rows = [[" " for _ in points] for _ in range(panel_height)]
        for index, current in enumerate(points):
            row = round((maximum - current) / (maximum - minimum) *
                        (panel_height - 1))
            rows[row][index] = point
            if index:
                previous = points[index - 1]
                previous_row = round(
                    (maximum - previous) / (maximum - minimum) *
                    (panel_height - 1))
                low, high = sorted((previous_row, row))
                for line in range(low, high + 1):
                    rows[line][index - 1] = point

        for row_index, row in enumerate(rows):
            graph_row = "".join(
                f"{colors[metric]}{cell}{reset}" if cell != " " else cell
                for cell in row
            )
            row_label = label if row_index == 0 else ""
            scale = maximum if row_index == 0 else minimum if row_index == len(rows) - 1 else ""
            scale_text = f"{scale:6.1f}" if scale != "" else "      "
            output.append(f"{row_label:>10} {scale_text} {graph_row}")

    output.append(
        f"{measurements[0].timestamp:%Y-%m-%d %H:%M} "
        f"to {measurements[-1].timestamp:%Y-%m-%d %H:%M}")
    return "\n".join(output)


class Alarm():
    """Alarm configuration with lower and upper thresholds."""

    def __init__(self, active: bool, lower: float, upper: float, unit: str = ""):
        self.active: bool = active
        self.lower: float = lower
        self.upper: float = upper
        self.unit: str = unit

    @staticmethod
    def from_bytes(bytes: bytearray, unit: str = None) -> 'Alarm':

        active, lower, upper = struct.unpack("<?hh", bytes)
        return Alarm(active=active, lower=lower/100.0, upper=upper/100.0, unit=unit)

    def to_bytes(self) -> bytearray:

        return struct.pack("<?hh", self.active, int(self.lower * 100), int(self.upper * 100))

    def __str__(self):

        return "%s, lower threshold: %.1f%s, upper threshold: %.1f%s" % ("active" if self.active else "inactive", self.lower, self.unit, self.upper, self.unit)

    def to_dict(self) -> dict:

        return {
            "active": self.active,
            "lower": self.lower,
            "upper": self.upper
        }


class DataControl():
    """Tracks the progress and measurements of a history transfer."""

    DATA_CONTROL_IDLE = 0
    DATA_CONTROL_WAIT = 1
    DATA_CONTROL_STARTED = 2
    DATA_CONTROL_COMPLETE = 3
    DATA_CONTROL_INCOMPLETE = -1

    def __init__(self, expected_msg: int) -> None:

        self.timestamp: datetime = datetime.now()
        self.status: int = DataControl.DATA_CONTROL_IDLE
        self.expected_msg: int = expected_msg
        self.counted_msg: int = 0
        self.received_msg: int = 0
        self.measurements: 'list[Measurement]' = list()
        self.device_category: str = ""

        self.set_device_category("")

    def set_device_category(self, device_type):
        self.device_category = self.get_device_category(device_type)
        return

    @staticmethod
    def get_device_category(device_type):

        if device_type == "H5179":
            device_category = "H5179"
        elif device_type in ["H5075", "H5074", "H5104", "H5105", "H5108"]:
            device_category = "H507*"
        else:
            device_category = "H507*"

        return device_category

    def count(self) -> None:

        self.counted_msg += 1


class MacAndSerial():
    """Decoded device MAC address and serial number."""

    def __init__(self, mac: str, serial: int):

        self.mac: str = mac
        self.serial: int = serial

    @staticmethod
    def from_bytes(bytes: bytearray) -> 'MacAndSerial':

        mac = list()
        for i in range(6):
            m = "0%s" % hex(bytes[5-i]).upper().replace("0X", "")
            mac.append(m[-2:])

        return MacAndSerial(mac=MacAndSerial.decode_mac(bytes=bytes), serial=struct.unpack("<h", bytes[6:8])[0])

    @staticmethod
    def decode_mac(bytes: bytearray) -> str:

        mac = list()
        for i in range(6):
            m = "0%s" % hex(bytes[5-i]).upper().replace("0X", "")
            mac.append(m[-2:])

        return ":".join(mac)

    def __str__(self):

        return f"{self.mac}, {self.serial}"

    def to_dict(self) -> dict:

        return {
            "mac": self.mac,
            "serial": self.serial
        }


class GoveeThermometerHygrometer(BleakClient):
    """BLE client for Govee H5074, H5075, H5104, H5105, H5108, and H5179 sensors."""

    MAC_PREFIX = ["A4:C1:38:", "1C:9F:24:", "E7:76:41:", "D0:30:38:"]
    SUPPORTED_NAME_MARKERS = (
        "H5074", "H5075", "H5104", "H5105", "H5108", "5108", "H5179")

    GOVEE_KEY = b"MakingLifeSmarte"

    UUID_NAME = "00002a00-0000-1000-8000-00805f9b34fb"
    UUID_DEVICE = "494e5445-4c4c-495f-524f-434b535f2011"
    UUID_COMMAND = "494e5445-4c4c-495f-524f-434b535f2012"
    UUID_DATA = "494e5445-4c4c-495f-524f-434b535f2013"

    UUID_DEVICE_AES = "00010203-0405-0607-0809-0a0b0c0d2b12"
    UUID_COMMAND_AES = "00010203-0405-0607-0809-0a0b0c0d2b11"
    UUID_DATA_AES = "00010203-0405-0607-0809-0a0b0c0d2b10"

    REQUEST_CURRENT_MEASUREMENT = bytearray([0xaa, 0x01])
    REQUEST_CURRENT_MEASUREMENT2 = bytearray([0xaa, 0x0a])

    REQUEST_ALARM_HUMIDTY = bytearray([0xaa, 0x03])
    REQUEST_ALARM_TEMPERATURE = bytearray([0xaa, 0x04])
    REQUEST_OFFSET_HUMIDTY = bytearray([0xaa, 0x06])
    REQUEST_OFFSET_TEMPERATURE = bytearray([0xaa, 0x07])
    REQUEST_BATTERY_LEVEL = bytearray([0xaa, 0x08])
    REQUEST_MAC_AND_SERIAL = bytearray([0xaa, 0x0c])
    REQUEST_HARDWARE = bytearray([0xaa, 0x0d])
    REQUEST_FIRMWARE = bytearray([0xaa, 0x0e])
    REQUEST_MAC_ADDRESS = bytearray([0xaa, 0x0f])

    SEND_RECORDS_H5179_TX_REQUEST = bytearray([0x00, 0x00])
    SEND_RECORDS_TX_REQUEST = bytearray([0x33, 0x01])
    SEND_ALARM_HUMIDTY = bytearray([0x33, 0x03])
    SEND_ALARM_TEMPERATURE = bytearray([0x33, 0x04])
    SEND_OFFSET_HUMIDTY = bytearray([0x33, 0x06])
    SEND_OFFSET_TEMPERATURE = bytearray([0x33, 0x07])

    RECORDS_TX_COMPLETED = bytearray([0xee, 0x01])

    @staticmethod
    def is_mac_address(label: str) -> bool:
        """Return whether a label is a complete Bluetooth MAC address."""

        return bool(re.match(
            r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$", label or ""))

    @staticmethod
    def is_device_address(label: str) -> bool:
        """Return whether a label is a supported BLE device address."""

        return GoveeThermometerHygrometer.is_mac_address(label) or bool(
            re.match(
                r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-"
                r"[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$", label or ""))

    @staticmethod
    def is_supported_scan_target(address: str, name: str) -> bool:
        """Return whether an advertisement can be handled by this client."""

        if not name or not address:
            return False
        if address.upper()[0:9] in GoveeThermometerHygrometer.MAC_PREFIX:
            return True
        name = name.upper()
        return any(marker in name
                   for marker in GoveeThermometerHygrometer.SUPPORTED_NAME_MARKERS)

    @staticmethod
    def decode_h5104_advertisement(
            manufacturer_data: bytes) -> 'tuple[Measurement, int]':
        """Decode H5104 packed measurement and battery advertisement data."""

        if len(manufacturer_data) < 6:
            raise ValueError("H5104 advertisement data is too short")
        measurement = Measurement.from_bytes(
            bytes=manufacturer_data[2:5])
        battery = manufacturer_data[5] & 0x7f
        return measurement, battery

    def __init__(self, address) -> None:

        super().__init__(address, timeout=30.0)

        self.is_aes: bool = False
        self.session_key: bytes = None

        self.deviceName: str = None
        self.manufacturer: str = None
        self.model: str = None
        self.hardware: str = None
        self.firmware: str = None
        self.macAndSerial: MacAndSerial = None
        self.mac: str = None
        self.batteryLevel: int = None

        self.humidityAlarm: Alarm = None
        self.temperatureAlarm: Alarm = None
        self.humidityOffset: float = 0
        self.temperatureOffset: float = 0
        self.measurement: Measurement = None

        self._data_control: DataControl = None

    async def connect(self) -> None:
        """Connect, subscribe to notifications, and authenticate AES devices."""

        async def notification_handler_device(device: BLEDevice, bytes: bytearray) -> None:

            if self.is_aes:
                bytes = bytearray(
                    self.decrypt_govee_packet(bytes, self.session_key))

            LOGGER.debug(f"{self.address}: <<< received notification with device data("
                         f"{MyLogger.hexstr(bytes)})")

            if bytes[0:2] == GoveeThermometerHygrometer.REQUEST_ALARM_HUMIDTY:
                self.humidityAlarm = Alarm.from_bytes(bytes[2:7], unit=" %")
                LOGGER.info(f'{self.address}: received configuration for humidity alarm: '
                            f'{str(self.humidityAlarm)}')

            elif bytes[0:2] == GoveeThermometerHygrometer.REQUEST_ALARM_TEMPERATURE:
                self.temperatureAlarm = Alarm.from_bytes(
                    bytes[2:7], unit=" °C")
                LOGGER.info(f'{self.address}: received configuration for temperature alarm: '
                            f'{str(self.temperatureAlarm)}')

            elif bytes[0:2] == GoveeThermometerHygrometer.REQUEST_OFFSET_HUMIDTY:

                self.humidityOffset = struct.unpack(
                    "<h", bytes[2:4])[0] / 100.0
                LOGGER.info(f'{self.address}: received configuration for humidity offset: '
                            f'{self.humidityOffset:.1f} %')

            elif bytes[0:2] == GoveeThermometerHygrometer.REQUEST_OFFSET_TEMPERATURE:
                self.temperatureOffset = struct.unpack(
                    "<h", bytes[2:4])[0] / 100.0
                LOGGER.info(f'{self.address}: received configuration for temperature offset: '
                            f'{self.temperatureOffset:.1f} °C')

            elif bytes[0:2] == GoveeThermometerHygrometer.REQUEST_BATTERY_LEVEL:
                self.batteryLevel = bytes[2]
                LOGGER.info(f'{self.address}: received battery level: '
                            f'{self.batteryLevel} %')

            elif bytes[0:2] == GoveeThermometerHygrometer.REQUEST_CURRENT_MEASUREMENT2:

                self.measurement = Measurement.from_bytes(
                    bytes=bytes[2:6], little_endian=True, humidityOffset=self.humidityOffset or 0, temperatureOffset=self.temperatureOffset or 0)
                LOGGER.info(f'{self.address}: received current measurement:\n'
                            f'{str(self.measurement)}')

            elif bytes[0:2] == GoveeThermometerHygrometer.REQUEST_MAC_AND_SERIAL:
                self.macAndSerial = MacAndSerial.from_bytes(bytes[2:10])
                LOGGER.info(f'{self.address}: received mac address and serial: '
                            f'{str(self.macAndSerial)}')

            elif bytes[0:2] == GoveeThermometerHygrometer.REQUEST_HARDWARE:
                self.hardware = bytes[2:9].decode()
                LOGGER.info(f'{self.address}: received hardware version: '
                            f'{self.hardware}')

            elif bytes[0:2] == GoveeThermometerHygrometer.REQUEST_FIRMWARE:
                self.firmware = bytes[2:9].decode()
                LOGGER.info(f'{self.address}: received firmware version: '
                            f'{self.firmware}')

            elif bytes[0:2] == GoveeThermometerHygrometer.REQUEST_MAC_ADDRESS:
                self.mac = MacAndSerial.decode_mac(bytes[2:8])
                LOGGER.info(f'{self.address}: received mac address: '
                            f'{str(self.mac)}')

            elif bytes[0:2] == GoveeThermometerHygrometer.SEND_ALARM_HUMIDTY:

                LOGGER.info(
                    f'{self.address}: configuration for humidity alarm successful')

            elif bytes[0:2] == GoveeThermometerHygrometer.SEND_ALARM_TEMPERATURE:

                LOGGER.info(
                    f'{self.address}: configuration for temperature alarm successful')

            elif bytes[0:2] == GoveeThermometerHygrometer.SEND_OFFSET_HUMIDTY:

                LOGGER.info(
                    f'{self.address}: configuration for humidity offset successful')

            elif bytes[0:2] == GoveeThermometerHygrometer.SEND_OFFSET_TEMPERATURE:

                LOGGER.info(
                    f'{self.address}: configuration for temperature offset successful')

        async def notification_handler_data(device: BLEDevice, bytes: bytearray) -> None:

            if self.is_aes:
                bytes = bytearray(
                    self.decrypt_govee_packet(bytes, self.session_key))

            LOGGER.debug(f"{self.address}: <<< received notification with measurement data ("
                         f"{MyLogger.hexstr(bytes)})")

            if not self._data_control:
                return

            if self._data_control.device_category == "H5179":
                # Get the date of this set of measurements
                record_time = Measurement.unpack_h5179_date(bytes)
                for i in range(4):
                    # maximum 4 measurements in each message
                    spos = 4 + (i*4)
                    epos = spos + 4
                    if bytes[spos] != 0xff:
                        measurement = Measurement.unpack_H5179_history_record(
                            bytes[spos:epos], timestamp=record_time, humidityOffset=self.humidityOffset, temperatureOffset=self.temperatureOffset)
                        LOGGER.debug(
                            f"{self.address}: Time: {record_time} temperature={measurement.temperatureC} °C, humidity={measurement.relHumidity} %")
                        # Save this measurement
                        self._data_control.measurements.append(measurement)

                    # Change time for next measurement
                    record_time = record_time - timedelta(minutes=1)

            else:  # default to H507*
                for i in range(6):
                    minutes_back = struct.unpack(">H", bytes[0:2])[0]
                    if bytes[2 + 3 * i] == 0xff:
                        continue

                    timestamp = self._data_control.timestamp - \
                        timedelta(minutes=minutes_back - i)
                    _ba = bytearray(bytes[2 + 3 * i:5 + 3 * i])
                    measurement = Measurement.from_bytes(
                        bytes=_ba, timestamp=timestamp, humidityOffset=self.humidityOffset, temperatureOffset=self.temperatureOffset)
                    LOGGER.debug(f"{self.address}: Decoded measurement data("
                                 f"{MyLogger.hexstr(_ba)}) is temperature={measurement.temperatureC} °C, humidity={measurement.relHumidity} %")
                    self._data_control.measurements.append(measurement)

            self._data_control.count()

        async def notification_handler_command(device: BLEDevice, bytes: bytearray) -> None:

            LOGGER.debug(f"{self.address}: <<< received notification after command ("
                         f"{MyLogger.hexstr(bytes)})")

            if self.is_aes:
                bytes = bytearray(
                    self.decrypt_govee_packet(bytes, self.session_key))

            if bytes[0:2] == GoveeThermometerHygrometer.REQUEST_CURRENT_MEASUREMENT:

                self.measurement = Measurement.from_bytes(
                    bytes=bytes[2:6], little_endian=False, humidityOffset=self.humidityOffset or 0, temperatureOffset=self.temperatureOffset or 0)
                self.batteryLevel = bytes[6]
                LOGGER.info(f'{self.address}: received current measurement and battery level:\n'
                            f'{str(self.measurement)}\nBattery level:        {self.batteryLevel} %')

            elif bytes[0:2] == GoveeThermometerHygrometer.SEND_RECORDS_TX_REQUEST and self._data_control:

                LOGGER.info(f"{self.address}: Data transmission starts")
                self._data_control.status = DataControl.DATA_CONTROL_STARTED

            elif bytes[0:2] == GoveeThermometerHygrometer.RECORDS_TX_COMPLETED and self._data_control:
                self._data_control.received_msg = struct.unpack(">H", bytes[2:4])[
                    0]
                if self._data_control.received_msg == self._data_control.counted_msg:
                    LOGGER.info(
                        f"{self.address}: Data transmission completed")
                    self._data_control.status = DataControl.DATA_CONTROL_COMPLETE
                else:
                    LOGGER.info(f"{self.address}: Data transmission aborted")
                    self._data_control.status = DataControl.DATA_CONTROL_INCOMPLETE

        auth_responses = asyncio.Queue()

        async def notification_handler_auth(device: BLEDevice, bytes: bytearray) -> None:
            decrypted = self.decrypt_govee_packet(bytes, self.GOVEE_KEY)
            await auth_responses.put(decrypted)

        LOGGER.info(f"{self.address}: Request to connect")
        await super().connect()

        if self.is_connected:

            for service in self.services:
                LOGGER.debug(f"Service: {service.uuid}")
                for char in service.characteristics:
                    LOGGER.debug(f"  -> Charakteristik: {char.uuid} | Properties: {char.properties}")
                    self.is_aes |= char.uuid == GoveeThermometerHygrometer.UUID_DATA_AES

            LOGGER.info(f"{self.address}: Successfully connected")
            if self.is_aes:
                LOGGER.info(f"Device uses AES encrypted communication")

            device_notify_uuid = GoveeThermometerHygrometer.UUID_DEVICE
            LOGGER.debug(f'{self.address}: Start listening for notifications for device data on UUID '
                         f'{device_notify_uuid}')
            try:
                await self.start_notify(device_notify_uuid, callback=notification_handler_device)
            except Exception as e:
                LOGGER.warning(f'{self.address}: Could not enable notifications for device: {e}')

            command_notify_uuid = GoveeThermometerHygrometer.UUID_COMMAND
            LOGGER.debug(f'{self.address}: Start listening for notifications for commands on UUID '
                        f'{command_notify_uuid}')
            try:
                await self.start_notify(command_notify_uuid, callback=notification_handler_command)

            except Exception as e:
                LOGGER.warning(f'{self.address}: Could not enable notifications for commands: {e}')

            if self.is_aes:
                LOGGER.debug(f'{self.address}: Start listening for AES authentication notifications on UUID '
                             f'{self.UUID_DATA_AES}')
                await self.start_notify(
                    self.UUID_DATA_AES, callback=notification_handler_auth)

            LOGGER.debug(f'{self.address}: Start listening for notifications for data on UUID '
                         f'{GoveeThermometerHygrometer.UUID_DATA}')
            try:
                await self.start_notify(
                    GoveeThermometerHygrometer.UUID_DATA,
                    callback=notification_handler_data)
            except Exception as e:
                LOGGER.warning(f'{self.address}: Could not enable notifications for data: {e}')

            if self.is_aes:
                await self._authenticate(auth_responses)
            await asyncio.sleep(.2)
        else:
            LOGGER.error(f"{self.address}: Connecting has failed")

    async def disconnect(self) -> None:
        """Disconnect from the sensor if a connection is active."""

        LOGGER.info(f"{self.address}: Request to disconnect")
        if self.is_connected:
            await super().disconnect()
            LOGGER.info(f"{self.address}: Successfully disconnected")

    def get_characteristic_by_uuid(self, uuid: str, required_property: str = None):
        """Find characteristic by UUID, optionally filtering by required property.
        If multiple characteristics have the same UUID, prefer the one with required property."""
        chars_with_uuid = []
        for service in self.services:
            for char in service.characteristics:
                if char.uuid.lower() == uuid.lower():
                    chars_with_uuid.append(char)

        if not chars_with_uuid:
            LOGGER.warning(f"No characteristic found with UUID {uuid}")
            return None

        # If only one characteristic, return it
        if len(chars_with_uuid) == 1:
            return chars_with_uuid[0]

        # If multiple characteristics and a required property is specified, filter by property
        if required_property:
            for char in chars_with_uuid:
                if required_property in char.properties:
                    return char

        # Return the first one if no property filter or no matching property found
        LOGGER.debug(f"Found {len(chars_with_uuid)} characteristics with UUID {uuid}, using first one")
        return chars_with_uuid[0]

    async def write_gatt_char(self, char_specifier, data: bytearray, response: bool = False):
        """Override write_gatt_char to handle multiple characteristics with same UUID."""
        try:
            # Try to get characteristic by UUID if multiple exist
            if isinstance(char_specifier, str):
                char = self.get_characteristic_by_uuid(char_specifier, required_property="write-without-response")
                if char:
                    char_specifier = char
            return await super().write_gatt_char(char_specifier, data, response)
        except Exception as e:
            LOGGER.debug(f"Error in write_gatt_char: {e}")
            raise

    async def read_gatt_char(self, char_specifier):
        """Override read_gatt_char to handle multiple characteristics with same UUID."""
        try:
            # Try to get characteristic by UUID if multiple exist
            if isinstance(char_specifier, str):
                char = self.get_characteristic_by_uuid(char_specifier, required_property="read")
                if char:
                    char_specifier = char
            return await super().read_gatt_char(char_specifier)
        except Exception as e:
            LOGGER.debug(f"Error in read_gatt_char: {e}")
            raise

    async def start_notify(self, char_specifier, callback, **kwargs):
        """Override start_notify to handle multiple characteristics with same UUID."""
        if isinstance(char_specifier, str):
            char = self.get_characteristic_by_uuid(
                char_specifier, required_property="notify")
            if char:
                char_specifier = char
        return await super().start_notify(char_specifier, callback, **kwargs)

    def encrypt_govee_packet(self, payload: bytes, key: bytes) -> bytes:
        """Encrypt the first 16 bytes with AES-ECB and the last 4 with RC4."""
        # Govee-Befehle müssen exakt 20 Bytes lang sein
        if len(payload) < 20:
            payload = payload.ljust(20, b'\x00')

        aes_block = AES.new(key, AES.MODE_ECB).encrypt(payload[:16])
        rc4_block = ARC4.new(key).encrypt(payload[16:20])
        return aes_block + rc4_block

    def decrypt_govee_packet(self, encrypted_payload: bytes, key: bytes) -> bytes:
        """Decrypt the AES-ECB and RC4 sections of a Govee packet."""
        if len(encrypted_payload) < 20:
            return encrypted_payload

        aes_block = AES.new(key, AES.MODE_ECB).decrypt(encrypted_payload[:16])
        rc4_block = ARC4.new(key).decrypt(encrypted_payload[16:20])
        return aes_block + rc4_block

    async def _authenticate(self, responses: asyncio.Queue) -> None:
        """Negotiate the per-connection session key for encrypted devices."""
        def packet(command: bytes) -> bytes:
            payload = bytearray(command).ljust(20, b"\x00")
            payload[-1] = 0
            for value in payload[:-1]:
                payload[-1] ^= value
            return self.encrypt_govee_packet(bytes(payload), self.GOVEE_KEY)

        await self.write_gatt_char(
            self.UUID_COMMAND_AES, packet(b"\xe7\x01"), response=True)
        response = await asyncio.wait_for(responses.get(), timeout=5)
        checksum = 0
        for value in response[:-1]:
            checksum ^= value
        if response[:2] != b"\xe7\x01" or response[-1] != checksum:
            raise RuntimeError("Invalid AES authentication response")

        self.session_key = response[2:18]
        await self.write_gatt_char(
            self.UUID_COMMAND_AES, packet(b"\xe7\x02"), response=True)
        await asyncio.wait_for(responses.get(), timeout=5)

    def _encrypt_session_packet(self, payload: bytes) -> bytes:
        if not self.is_aes:
            return payload
        return self.encrypt_govee_packet(payload, self.session_key)

    async def write_H5179_hist_gatt_char_command(self, uuid: str, command: bytearray, start: int = None, end: int = None) -> None:

        # H5179 command is the command + start time and end time in minutes since 1/1/1970 00:00
        _bytearray = bytearray(command)
        if start and end:
            _bytearray = _bytearray + start.to_bytes(4, byteorder="little")
            _bytearray = _bytearray + end.to_bytes(4, byteorder="little")
        else:
            ba_len = 10
            if len(_bytearray) < ba_len:
                _bytearray.extend([0] * (ba_len - 1 - len(_bytearray)))
                _checksum = 0
                for _b in _bytearray:
                    _checksum ^= _b

                _bytearray.append(_checksum)

        LOGGER.debug("%s: >>> write_gatt_char(%s, %s)" %
                     (self.address, uuid, MyLogger.hexstr(_bytearray)))

        if self.is_aes:
            _bytearray = bytearray(
                self._encrypt_session_packet(bytes(_bytearray)))

        await self.write_gatt_char(uuid, _bytearray, response=True)

        return

    async def write_gatt_char_command(self, uuid: str, command: bytearray, params: bytearray = None) -> None:

        if not uuid or not command:
            return None

        _bytearray = bytearray(command)
        if params:
            _bytearray.extend(params)

        ba_len = 20
        if len(_bytearray) < ba_len:
            _bytearray.extend([0] * (ba_len - 1 - len(_bytearray)))
            _checksum = 0
            for _b in _bytearray:
                _checksum ^= _b

            _bytearray.append(_checksum)

        LOGGER.debug("%s: >>> write_gatt_char(%s, %s)" %
                    (self.address, uuid, MyLogger.hexstr(_bytearray)))

        if self.is_aes:
            _bytearray = bytearray(
                self._encrypt_session_packet(bytes(_bytearray)))

        await self.write_gatt_char(uuid, _bytearray, response=True)

    async def read_gatt_char_as_str(self, uuid: str) -> str:

        if not uuid:
            return None

        LOGGER.debug(f"{self.address}: >>> read_gatt_char("
                     f"{GoveeThermometerHygrometer.UUID_NAME})")
        bytes = await super().read_gatt_char(GoveeThermometerHygrometer.UUID_NAME)

        if not bytes:
            LOGGER.debug(f"{self.address}: <<< no response data received")
            return None
        else:
            LOGGER.debug(
                f"{self.address}: <<< response data({MyLogger.hexstr(bytes)})")
            return bytes.decode().replace("\u0000", "")

    async def requestRecordedData(self, start: int, end: int,
                                  device_type: str = "H5075",
                                  progress=None) -> 'list[Measurement]':
        """Request and decode measurements between two device-specific offsets."""

        device_category = DataControl.get_device_category(device_type)

        if device_category == "H5179":
            LOGGER.info(f"{self.address}: request recorded measurements from "
                        f"{start} to {end} minutes since 1/1/1970 00:00")
        else:
            LOGGER.info(f"{self.address}: request recorded measurements from "
                        f"{start} to {end} minutes in the past")

        self._data_control = DataControl(
            expected_msg=expected_recorded_data_messages(
                start, end, device_type))
        # Now set the device category
        self._data_control.set_device_category(device_type)
        if progress:
            progress(0, self._data_control.expected_msg)

        # Special case for 5179
        if device_category == "H5179":
            # H5179
            await self.write_H5179_hist_gatt_char_command(
                uuid=GoveeThermometerHygrometer.UUID_COMMAND,
                command=GoveeThermometerHygrometer.SEND_RECORDS_H5179_TX_REQUEST,
                start=start,
                end=end)
        else:
            # Default to H507*
            await self.write_gatt_char_command(
                uuid=GoveeThermometerHygrometer.UUID_COMMAND,
                command=GoveeThermometerHygrometer.SEND_RECORDS_TX_REQUEST,
                params=[start >> 8, start & 0xff, end >> 8, end & 0xff])

        i = 0
        while i < 600 and (self._data_control.status not in [DataControl.DATA_CONTROL_COMPLETE, DataControl.DATA_CONTROL_INCOMPLETE]):
            if progress:
                progress(self._data_control.counted_msg,
                         self._data_control.expected_msg)
            await asyncio.sleep(.1)
            i += 1

        if progress:
            progress(self._data_control.counted_msg,
                     self._data_control.expected_msg)
        measurements = self._data_control.measurements
        self._data_control = None
        return measurements

    async def requestDeviceName(self) -> str:
        """Read the device name and infer its manufacturer and model."""

        LOGGER.info(f"{self.address}: request device name")

        name = await self.read_gatt_char_as_str(
            uuid=GoveeThermometerHygrometer.UUID_NAME)
        LOGGER.info(f"{self.address}: received device name: {name}")

        self.deviceName = name or self.deviceName
        if not self.deviceName:
            self.manufacturer = "Unknown"
            self.model = "Unknown"
            return self.deviceName

        if any(m in self.deviceName for m in (
                "H5075", "H5104", "H5105", "H5108", "5108")):
            raw_mfg = self.deviceName[0:2]
            self.manufacturer = "Govee" if raw_mfg == "GV" else raw_mfg
            self.model = next(
                (model for model in ("H5075", "H5104", "H5105", "H5108")
                 if model in self.deviceName),
                "H5108" if "5108" in self.deviceName else self.deviceName[2:7])
        elif "H5074" in self.deviceName or "H5179" in self.deviceName:
            self.manufacturer = self.deviceName[0:5]
            self.model = self.deviceName[6:11]
        else:
            self.manufacturer = "Unknown"
            self.model = "Unknown"

        return self.deviceName

    async def requestHumidityAlarm(self) -> None:

        LOGGER.info(
            f"{self.address}: request configuration for humidity alarm")

        await self.write_gatt_char_command(uuid=GoveeThermometerHygrometer.UUID_DEVICE, command=GoveeThermometerHygrometer.REQUEST_ALARM_HUMIDTY)

    async def requestTemperatureAlarm(self) -> None:

        LOGGER.info(
            f"{self.address}: request configuration for temperature alarm")

        await self.write_gatt_char_command(uuid=GoveeThermometerHygrometer.UUID_DEVICE, command=GoveeThermometerHygrometer.REQUEST_ALARM_TEMPERATURE)

    async def requestHumidityOffset(self) -> None:

        LOGGER.info(
            f"{self.address}: request configuration for humidity offset")

        await self.write_gatt_char_command(uuid=GoveeThermometerHygrometer.UUID_DEVICE, command=GoveeThermometerHygrometer.REQUEST_OFFSET_HUMIDTY)

    async def requestTemperatureOffset(self) -> None:

        LOGGER.info(
            f"{self.address}: request configuration for temperature offset")

        await self.write_gatt_char_command(uuid=GoveeThermometerHygrometer.UUID_DEVICE, command=GoveeThermometerHygrometer.REQUEST_OFFSET_TEMPERATURE)

    async def requestBatteryLevel(self) -> None:

        LOGGER.info(
            f"{self.address}: request battery level")

        await self.write_gatt_char_command(uuid=GoveeThermometerHygrometer.UUID_DEVICE, command=GoveeThermometerHygrometer.REQUEST_BATTERY_LEVEL)

    async def requestMacAddress(self) -> None:

        LOGGER.info(
            f"{self.address}: request MAC address")

        await self.write_gatt_char_command(uuid=GoveeThermometerHygrometer.UUID_DEVICE, command=GoveeThermometerHygrometer.REQUEST_MAC_ADDRESS)

    async def requestMacAndSerial(self) -> None:

        LOGGER.info(
            f"{self.address}: request MAC address and serial no.")

        await self.write_gatt_char_command(uuid=GoveeThermometerHygrometer.UUID_DEVICE, command=GoveeThermometerHygrometer.REQUEST_MAC_AND_SERIAL)

    async def requestHardwareVersion(self) -> None:

        LOGGER.info(
            f"{self.address}: request hardware version")

        await self.write_gatt_char_command(uuid=GoveeThermometerHygrometer.UUID_DEVICE, command=GoveeThermometerHygrometer.REQUEST_HARDWARE)

    async def requestFirmwareVersion(self) -> None:

        LOGGER.info(
            f"{self.address}: request firmware version")

        await self.write_gatt_char_command(uuid=GoveeThermometerHygrometer.UUID_DEVICE, command=GoveeThermometerHygrometer.REQUEST_FIRMWARE)

    async def requestMeasurement(self) -> None:

        LOGGER.info(
            f"{self.address}: request current measurement")

        await self.write_gatt_char_command(uuid=GoveeThermometerHygrometer.UUID_DEVICE, command=GoveeThermometerHygrometer.REQUEST_CURRENT_MEASUREMENT2)

    async def requestMeasurementAndBattery(self, device_type: str = "H5075") -> None:

        LOGGER.info(
            f"{self.address}: request current measurement and battery")
        if device_type == "H5179":
            # This doesn't work, it just returns 01
            await self.write_H5179_hist_gatt_char_command(
                uuid=GoveeThermometerHygrometer.UUID_DEVICE,
                command=GoveeThermometerHygrometer.REQUEST_CURRENT_MEASUREMENT2)
        else:
            await self.write_gatt_char_command(
                uuid=GoveeThermometerHygrometer.UUID_COMMAND,
                command=GoveeThermometerHygrometer.REQUEST_CURRENT_MEASUREMENT)

    async def setHumidityAlarm(self, alarm: Alarm) -> None:

        LOGGER.info(
            f"{self.address}: set humidity alarm: {str(alarm)}")

        if alarm.active == None or alarm.lower < 0.0 or alarm.lower > 99.9 or alarm.upper < 0.1 or alarm.upper > 100:
            LOGGER.error("Values for humidity alarm are invalid.")
            return None

        bytes = alarm.to_bytes()
        await self.write_gatt_char_command(uuid=GoveeThermometerHygrometer.UUID_DEVICE, command=GoveeThermometerHygrometer.SEND_ALARM_HUMIDTY, params=bytes)

    async def setTemperatureAlarm(self, alarm: Alarm) -> None:

        LOGGER.info(
            f"{self.address}: set temperature alarm: {str(alarm)}")

        if alarm.active == None or alarm.lower < -20.0 or alarm.lower > 59.9 or alarm.upper < -19.9 or alarm.upper > 60.0:
            LOGGER.error("Values for temperature alarm are invalid.")
            return None

        bytes = alarm.to_bytes()
        await self.write_gatt_char_command(uuid=GoveeThermometerHygrometer.UUID_DEVICE, command=GoveeThermometerHygrometer.SEND_ALARM_TEMPERATURE, params=bytes)

    async def setHumidityOffset(self, offset: float) -> None:

        LOGGER.info(
            f"{self.address}: set humidity offset: {offset:.1f} %")

        if offset == None or offset < -20.0 or offset > 20.0:
            LOGGER.error(
                "Value for humidity offset is invalid. Must be between -20.0 and 20.0")
            return None

        bytes = struct.pack("<h", int(offset * 100))
        await self.write_gatt_char_command(uuid=GoveeThermometerHygrometer.UUID_DEVICE, command=GoveeThermometerHygrometer.SEND_OFFSET_HUMIDTY, params=bytes)

    async def setTemperatureOffset(self, offset: float) -> None:

        LOGGER.info(
            f"{self.address}: set temperature offset: {offset:.1f} °C")

        if offset == None or offset < -3.0 or offset > 3.0:
            LOGGER.error(
                "Value for temperature offset is invalid. Must be between -3.0 and 3.0")
            return None

        bytes = struct.pack("<h", int(offset * 100))
        await self.write_gatt_char_command(uuid=GoveeThermometerHygrometer.UUID_DEVICE, command=GoveeThermometerHygrometer.SEND_OFFSET_TEMPERATURE, params=bytes)

    @staticmethod
    async def scan(consumer, duration: int = 20, unique: bool = True, mac_filter: str = None, progress=None):
        """Scan advertisements and pass decoded measurements to ``consumer``."""

        found_devices = list()

        def decode_5074(bytes) -> 'tuple[float,float]':
            # Decode data from Govee 5074
            temperatureC, relHumidity = struct.unpack("<hh", bytes[1:5])
            temperatureC /= 100
            relHumidity /= 100
            battery = bytes[5]

            return round(temperatureC, 1), round(relHumidity, 1), battery

        def decode_5179(mfg_data):
            # Decode advertising data from Govee 5179
            # Courtesy of ThrilleratPlay on Github
            # https://github.com/Home-Is-Where-You-Hang-Your-Hack/sensor.goveetemp_bt_hci/blob/master/custom_components/govee_ble_hci/govee_advertisement.py#L97
            temp, hum, batt = struct.unpack_from("<HHB", mfg_data, 4)
            # Negative temperature stored an two's complement
            temperature = float(Measurement.twos_complement(temp) / 100.0)
            humidity = float(hum / 100.0)
            battery = int(batt)

            return temperature, humidity, battery

        def callback(device: BLEDevice, advertising_data: AdvertisementData):

            if unique is False or device.address not in found_devices:
                # Only record as found if advertisement has measurement data
                if 0xec88 in advertising_data.manufacturer_data \
                        or 0x8801 in advertising_data.manufacturer_data \
                        or 0x0001 in advertising_data.manufacturer_data:
                    found_devices.append(device.address)
                    LOGGER.debug(f"Found {device.address} ({device.name})")
                if GoveeThermometerHygrometer.is_supported_scan_target(
                        device.address, device.name):
                    # print (advertising_data)
                    if 0xec88 in advertising_data.manufacturer_data:
                        LOGGER.debug(
                            f"{device.address} ({device.name}): Received advertisement data({MyLogger.hexstr(advertising_data.manufacturer_data[0xec88])})")

                        if device.address in alias.aliases:
                            humidityOffset = alias.aliases[device.address][1] if alias.aliases[device.address][1] else 0.0
                            temperatureOffset = alias.aliases[device.address][
                                2] if alias.aliases[device.address][2] else 0.0
                        else:
                            humidityOffset = 0.0
                            temperatureOffset = 0.0

                        # H5075 and H5074 have different format
                        if "H5074" in device.name:
                            temperatureC, relHumidity, battery = decode_5074(
                                advertising_data.manufacturer_data[0xec88])
                            measurement = Measurement(
                                datetime.now(), temperatureC, relHumidity, 0, 0)
                        else:
                            measurement = Measurement.from_bytes(
                                bytes=advertising_data.manufacturer_data[0xec88][1:4], humidityOffset=humidityOffset, temperatureOffset=temperatureOffset)
                            battery = advertising_data.manufacturer_data[0xec88][4]

                        LOGGER.debug(f"{device.address}: Decoded measurement data("
                                     f"{MyLogger.hexstr(advertising_data.manufacturer_data[0xec88][0:4])}) is temperature={measurement.temperatureC}°C, humidity={measurement.relHumidity}%")
                        LOGGER.debug(f"{device.address}: Decoded battery data("
                                     f"{hex(advertising_data.manufacturer_data[0xec88][4])}) is {battery}%")

                        consumer(device.address, device.name,
                                 battery, measurement)
                    elif 0x0001 in advertising_data.manufacturer_data:
                        mfg_data = advertising_data.manufacturer_data[0x0001]
                        LOGGER.debug(
                            f"{device.address} ({device.name}): Received advertisement data({MyLogger.hexstr(mfg_data)})")
                        if len(mfg_data) < 6:
                            LOGGER.warning(
                                f"{device.address}: ignoring short H5104/H5105/H5108 advertisement")
                            return

                        if device.address in alias.aliases:
                            humidityOffset = alias.aliases[device.address][1] if alias.aliases[device.address][1] else 0.0
                            temperatureOffset = alias.aliases[device.address][2] if alias.aliases[device.address][2] else 0.0
                        else:
                            humidityOffset = 0.0
                            temperatureOffset = 0.0

                        measurement, battery = (
                            GoveeThermometerHygrometer.decode_h5104_advertisement(
                                mfg_data))
                        if humidityOffset or temperatureOffset:
                            measurement = Measurement(
                                datetime.now(),
                                measurement.temperatureC,
                                measurement.relHumidity,
                                humidityOffset=humidityOffset,
                                temperatureOffset=temperatureOffset,
                            )

                        LOGGER.debug(f"{device.address}: Decoded measurement data("
                                     f"{MyLogger.hexstr(mfg_data[2:5])}) is temperature={measurement.temperatureC}°C, humidity={measurement.relHumidity}%")
                        LOGGER.debug(f"{device.address}: Decoded battery data("
                                     f"{hex(mfg_data[5])}) is {battery}%")

                        consumer(device.address, device.name,
                                 battery, measurement)
                    elif 0x8801 in advertising_data.manufacturer_data:
                        # Govee 5179
                        LOGGER.debug(
                            f"{device.address} ({device.name}): Received advertisement data({MyLogger.hexstr(advertising_data.manufacturer_data[0x8801])})")

                        temperatureC, relHumidity, battery = decode_5179(
                            advertising_data.manufacturer_data[0x8801])
                        measurement = Measurement(
                            datetime.now(), temperatureC, relHumidity, 0, 0)
                        consumer(device.address, device.name,
                                 battery, measurement)

                elif device.name and progress:
                    progress(len(found_devices))

        async with BleakScanner(callback) as scanner:
            if duration:
                await asyncio.sleep(duration)
            else:
                while True:
                    await asyncio.sleep(1)

    def __str__(self) -> str:

        s: 'list[str]' = list()

        if self.deviceName:
            s.append(f"Devicename:           {self.deviceName}")

        s.append(f"Address:              {self.address}")

        if self.manufacturer:
            s.append(f"Manufacturer:         {self.manufacturer}")

        if self.model:
            s.append(f"Model:                {self.model}")

        if self.hardware:
            s.append(f"Hardware-Rev.:        {self.hardware}")

        if self.firmware:
            s.append(f"Firmware-Rev.:        {self.firmware}")

        if self.batteryLevel:
            s.append(f"Battery level:        {self.batteryLevel} %")

        if self.humidityAlarm:
            s.append(f"Humidity alarm:       {str(self.humidityAlarm)}")

        if self.temperatureAlarm:
            s.append(f"Temperature alarm:    {str(self.temperatureAlarm)}")

        if self.humidityOffset:
            s.append(f"Humidity offset:      {self.humidityOffset:.1f} %")

        if self.temperatureOffset:
            s.append(f"Temperature offset:   {self.temperatureOffset:.1f} °C")

        if self.measurement:
            s.append(f"\n{str(self.measurement)}")

        return "\n".join(s)

    def to_dict(self) -> dict:

        return {
            "name": self.deviceName.strip() if self.deviceName else None,
            "address": self.address,
            "manufacturer": self.manufacturer,
            "model": self.model,
            "hardware": self.hardware,
            "firmware": self.firmware,
            "battery": self.batteryLevel,
            "humidityAlarm": self.humidityAlarm.to_dict() if self.humidityAlarm else None,
            "temperatureAlarm": self.temperatureAlarm.to_dict() if self.temperatureAlarm else None,
            "humidityOffset": self.humidityOffset,
            "temperatureOffset": self.temperatureOffset,
            "currentMeasurement": self.measurement.to_dict() if self.measurement else None
        }


class Alias():
    """Loads friendly names and calibration offsets from ``~/.known_govees``."""

    _KNOWN_DEVICES_FILE = ".known_govees"

    def __init__(self) -> None:

        self.aliases: 'dict[str,tuple[str, float, float]]' = dict()
        try:
            filename = os.path.join(os.environ['USERPROFILE'] if os.name == "nt" else os.environ['HOME']
                                    if "HOME" in os.environ else "~", Alias._KNOWN_DEVICES_FILE)

            if os.path.isfile(filename):
                with open(filename, "r") as ins:
                    for line in ins:
                        _m = re.match(
                            r"(\S+) +([^ ]+)( (-?\d+\.\d) (-?\d+\.\d))?$", line)
                        if _m and GoveeThermometerHygrometer.is_device_address(
                                _m.groups()[0]):

                            alias = _m.groups()[1].strip()
                            humidityOffset = float(_m.groups()[3]) if _m.groups()[
                                3] else 0.0
                            temperatureOffset = float(
                                _m.groups()[4]) if _m.groups()[4] else 0.0

                            self.aliases[_m.groups()[0]] = (
                                alias, humidityOffset, temperatureOffset)

        except:
            pass

    def resolve(self, label: str) -> str:
        """Resolve a device address or alias prefix to a device address."""

        if GoveeThermometerHygrometer.is_device_address(label):
            return label
        else:
            macs = [
                a for a in self.aliases if self.aliases[a][0].startswith(label)]
            return macs[0] if macs else None


def arg_parse(args: 'list[str]') -> dict:
    """Parse command-line arguments."""

    parser = argparse.ArgumentParser(
        prog='govee-h5075', description='CLI for Govee H5074/H5075/H5179 temperature and humidity sensors')

    parser.add_argument('-a', '--address', help='device address or alias')
    parser.add_argument(
        '-s', '--scan', nargs='?', const=20, type=int, metavar='SECONDS',
        help='scan for devices for SECONDS (default: 20)')
    parser.add_argument('-m', '--measure',
                        help='capture measurements/advertisements from nearby devices', action='store_true')
    parser.add_argument(
        '--status', help='request current temperature, humidity and battery level for given device address or alias', action='store_true')
    parser.add_argument(
        '-i', '--info', help='request device information and configuration for given device address or alias', action='store_true')
    parser.add_argument(
        '--set-humidity-alarm', metavar="\"<on|off> <lower> <upper>\"", help='set temperature alarm. Range is from 0.0 to 100.0 in steps of 0.1, e.g. \"on 30.0 75.0\"', type=str)
    parser.add_argument(
        '--set-temperature-alarm', metavar="\"<on|off> <lower> <upper>\"", help='set temperature alarm. Range is from -20.0 to 60.0 in steps of 0.1, e.g. \"on 15.0 26.0\"', type=str)
    parser.add_argument(
        '--set-humidity-offset', metavar="<offset>", help='set offset for humidity to calibrate. Range is from -20.0 to 20.0 in steps of 0.1, e.g. -5.0', type=float)
    parser.add_argument(
        '--set-temperature-offset', metavar="<offset>", help='set offset for temperature to calibrate. Range is from -3.0 to 3.0 in steps of 0.1, e.g. -1.0', type=float)
    parser.add_argument(
        '-d', '--data', help='request recorded data for given device address or alias', action='store_true')
    parser.add_argument(
        '--start', metavar="<hhh:mm>", help='request recorded data from start time expression, e.g. 480:00 (here max. value 20 days)', type=str, default=None)
    parser.add_argument(
        '--end', metavar="<hhh:mm>", help='request recorded data to end time expression, e.g. 480:00 (here max. value 20 days)', type=str, default=None)
    parser.add_argument(
        '-A', '--aggregate', metavar="<minutes>", help='aggregate historical data into aligned arithmetic averages', type=int, choices=[5, 10, 15, 30, 60, 120, 180])
    parser.add_argument(
        '-I', '--interval', metavar="<minutes>", help='average historical minute records at this aligned interval (a multiple of 5)', type=parse_interval)
    parser.add_argument(
        '--graph', nargs='?', const='C', choices=['C', 'F'], type=str.upper,
        metavar="[C|F]", help='draw historical data as a terminal graph')
    parser.add_argument(
        '-j', '--json', help='print in JSON format', action='store_true')
    parser.add_argument(
        '-l', '--log', help='print logging information', choices=MyLogger.NAMES)

    parsed = parser.parse_args(args)
    if parsed.interval and parsed.aggregate:
        if parsed.aggregate < parsed.interval or parsed.aggregate % parsed.interval:
            parser.error(
                "--aggregate must be a multiple of --interval and at least as large")
    return parsed


def scan(duration: int = 20):
    """Scan for nearby sensors and print their current advertisements."""

    def stdout_consumer(address: str, name: str, battery: int, measurement: Measurement) -> None:

        label = (alias.aliases[address][0]
                 if address in alias.aliases else address) + " " * 21
        print(
            f"{label[:21]} {name}  {measurement.temperatureC:.1f}°C       {measurement.dewPointC:.1f}°C     {measurement.temperatureF:.1f}°F       {measurement.dewPointF:.1f}°F     {measurement.relHumidity:.1f}%          {measurement.absHumidity:.1f} g/m³      {measurement.steamPressure:.1f} mbar       {battery}%", flush=True)

    def progress(found: int) -> None:

        print(' %i bluetooth devices seen' % found, end='\r', file=sys.stderr)

    print("MAC-Address/Alias     Device name   Temperature  Dew point  Temperature  Dew point  Rel. humidity  Abs. humidity  Steam pressure  Battery", flush=True)
    asyncio.run(GoveeThermometerHygrometer.scan(
        consumer=stdout_consumer, duration=duration, progress=progress))


def measure():
    """Run the interactive s-tui-style measurement dashboard."""

    curses.wrapper(lambda screen: asyncio.run(_measure_dashboard(screen)))


async def status(label: str, _json: bool = False) -> None:
    """Print the current measurement for one sensor."""

    mac = alias.resolve(label=label)
    if not mac:
        LOGGER.error(f"Unable to resolve alias or mac "
                     f"{label}. Pls. check ~/.known_govees")
        return

    try:
        device = GoveeThermometerHygrometer(mac)
        await device.connect()
        await device.requestHumidityOffset()
        await device.requestTemperatureOffset()
        await device.requestMeasurement()

        await asyncio.sleep(.3)
        if _json:
            print(json.dumps(device.measurement.to_dict(), indent=2))
        else:
            print(str(device.measurement))

    except Exception as e:
        LOGGER.error(f"{mac}: {str(e)}")

    finally:
        await device.disconnect()


async def device_info(label: str, _json: bool = False) -> None:
    """Print sensor identity, configuration, and current measurement."""

    try:
        mac = alias.resolve(label=label)
        device = GoveeThermometerHygrometer(mac)
        await device.connect()
        await device.requestDeviceName()
        await device.requestHumidityAlarm()
        await device.requestTemperatureAlarm()
        await device.requestHumidityOffset()
        await device.requestTemperatureOffset()
        await device.requestHardwareVersion()
        await device.requestFirmwareVersion()
        await device.requestBatteryLevel()
        device_type = device.model
        if device_type == "H5179":
            await device.requestMeasurement()
        else:
            await device.requestMeasurementAndBattery(device_type)

        await asyncio.sleep(.5)
        if _json:
            print(json.dumps(device.to_dict(), indent=2))
        else:
            print(str(device))

    except Exception as e:
        LOGGER.error(f"{mac}: {str(e)}")

    finally:
        await device.disconnect()


async def configure_device(label: str, humidityAlarm: str = None, temperatureAlarm: str = None, humidityOffset: str = None, temperatureOffset: str = None) -> None:
    """Apply alarm or calibration settings to one sensor."""

    def parseAlarm(arg: str) -> 'tuple[bool, float, float]':

        if not arg:
            return None, None, None

        m = re.match(
            r"^(on|off) (-?\d{1,2}\.\d) (-?\d{1,3}\.\d)$", arg.lower())
        if not m:
            return None, None, None

        return "on" == m.groups()[0], float(m.groups()[1]), float(m.groups()[2])

    has_errors = False
    if humidityAlarm:
        humidityAlarmActive, humidityAlarmLower, humidityAlarmUpper = parseAlarm(
            arg=humidityAlarm)
        if humidityAlarmActive == None or humidityAlarmLower < 0 or humidityAlarmLower > 99.9 or humidityAlarmUpper < 0.1 or humidityAlarmUpper > 100:
            LOGGER.error("Parameters for humidity alarm are incorrect.")
            has_errors = True

    if temperatureAlarm:
        temperatureAlarmActive, temperatureAlarmLower, temperatureAlarmUpper = parseAlarm(
            arg=temperatureAlarm)
        if temperatureAlarmActive == None or temperatureAlarmLower < -20.0 or temperatureAlarmLower > 59.9 or temperatureAlarmUpper < -19.9 or temperatureAlarmUpper > 60:
            LOGGER.error("Parameters for temperature alarm are incorrect.")
            has_errors = True

    if humidityOffset:
        if humidityOffset < -20.0 or humidityOffset > 20.0:
            LOGGER.error("Parameter for humidity offset is incorrect.")
            return

    if temperatureOffset:
        if temperatureOffset < -3.0 or temperatureOffset > 3.0:
            LOGGER.error("Parameter for temperature offset is incorrect.")
            has_errors = True

    if has_errors:
        return

    try:
        mac = alias.resolve(label=label)
        device = GoveeThermometerHygrometer(mac)
        await device.connect()

        if humidityAlarm != None:
            await device.setHumidityAlarm(alarm=Alarm(active=humidityAlarmActive, lower=humidityAlarmLower, upper=humidityAlarmUpper, unit=" %"))

        if temperatureAlarm != None:
            await device.setTemperatureAlarm(alarm=Alarm(active=temperatureAlarmActive, lower=temperatureAlarmLower, upper=temperatureAlarmUpper, unit=" °C"))

        if humidityOffset != None:
            await device.setHumidityOffset(offset=humidityOffset)

        if temperatureOffset != None:
            await device.setTemperatureOffset(offset=temperatureOffset)

        await asyncio.sleep(.5)

    except Exception as e:
        LOGGER.error(f"{mac}: {str(type(e))} {str(e)}")

    finally:
        await device.disconnect()


async def recorded_data(label: str, start: str, end: str, _json: bool = False, aggregate: int = None, interval: int = None, graph: str = None):
    """Print historical measurements for one sensor."""

    def parseTimeStr(s: str) -> int:

        a = s.split(":")
        return (int(a[0]) * 60 + int(a[1])) if len(a) == 2 else int(a[0])

    def get_1970_offset(minutes_before_now):
        # Convert time to minutes since 1/1/1970 00:00
        t_delta = datetime.now() - datetime(year=1970, month=1, day=1)
        offset = int(t_delta.total_seconds()/60) - minutes_before_now
        return offset

    try:
        mac = alias.resolve(label=label)
        device = GoveeThermometerHygrometer(mac)
        await device.connect()
        # Get device name - this loads self.model with the device type
        await device.requestDeviceName()
        device_type = device.model
        if device_type == "H5179":
            start = get_1970_offset(parseTimeStr(
                start)) if start else get_1970_offset(60)
            end = get_1970_offset(parseTimeStr(
                end)) if end else get_1970_offset(0)
            # ensure start time is older than end time
            starttime = start if start < end else end
            endtime = end if end > start else start
        else:
            start = min(parseTimeStr(start) if start else 60, 28800)
            end = min(parseTimeStr(end) if end else 0, 28800)
            # ensure start time is older than end time
            starttime = start if start > end else end
            endtime = end if end < start else start
        LOGGER.debug(
            f"Device type: {device_type}, start: {str(start)}, end: {str(end)}")
        await device.requestHumidityOffset()
        await device.requestTemperatureOffset()
        measurements = await device.requestRecordedData(start=starttime, end=endtime, device_type=device_type)
        if interval:
            measurements = aggregate_measurements(
                measurements, interval_minutes=interval)
        if aggregate:
            measurements = aggregate_measurements(
                measurements, interval_minutes=aggregate)
        if graph:
            print(render_graph(measurements, unit=graph), flush=True)
        elif _json:
            print(json.dumps([m.to_dict()
                              for m in measurements], indent=2))
        else:
            print("Timestamp         Temperature  Dew point  Temperature  Dew point  Rel. humidity  Abs. humidity  Steam pressure", flush=True)
            for m in measurements:
                timestamp = m.timestamp.strftime("%Y-%m-%d %H:%M")
                print(f"{timestamp}  {m.temperatureC:.1f}°C       {m.dewPointC:.1f}°C     {m.temperatureF:.1f}°F       "
                      f"{m.dewPointF:.1f}°F     {m.relHumidity:.1f}%          {m.absHumidity:.1f} g/m³      {m.steamPressure:.1f} mbar", flush=True)

    except Exception as e:
        LOGGER.error(f"An exception has occured: {str(e)}")

    finally:
        await device.disconnect()

def main() -> int:
    """Run the command-line interface."""
    global alias
    alias = Alias()
    try:

        if len(sys.argv) == 1:
            scan()

        else:
            args = arg_parse(sys.argv[1:])

            if args.log:
                LOGGER.level = MyLogger.NAMES.index(args.log)

            if args.scan is not None:
                scan(duration=args.scan)

            elif args.measure:
                measure()

            elif not args.address and (args.status or args.info or args.data or args.graph or args.set_humidity_alarm or args.set_temperature_alarm or args.set_humidity_offset or args.set_temperature_offset):

                print("This operation requires to pass a device address or alias",
                      file=sys.stderr, flush=True)

            elif args.set_humidity_alarm or args.set_temperature_alarm or args.set_humidity_offset or args.set_temperature_offset:
                asyncio.run(configure_device(label=args.address, humidityAlarm=args.set_humidity_alarm, temperatureAlarm=args.set_temperature_alarm,
                            humidityOffset=args.set_humidity_offset, temperatureOffset=args.set_temperature_offset))

            elif args.status:
                asyncio.run(status(label=args.address, _json=args.json))

            elif args.data or args.graph:
                asyncio.run(recorded_data(label=args.address,
                            start=args.start, end=args.end,
                            aggregate=args.aggregate, interval=args.interval,
                            graph=args.graph, _json=args.json))

            else:
                asyncio.run(device_info(label=args.address, _json=args.json))

    except KeyboardInterrupt:
        pass

    return 0


if __name__ == '__main__':
    sys.exit(main())
