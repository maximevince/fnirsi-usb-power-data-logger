#!/usr/bin/env python3

import sys
import os.path
import time
from dataclasses import dataclass

import usb.core
import usb.util
import argparse
from typing import Union, Optional


# FNB48
# Bus 001 Device 020: ID 0483:003a STMicroelectronics FNB-48
VID = 0x0483
PID_FNB48 = 0x003A

#  iManufacturer           1 FNIRSI
#  iProduct                2 FNB-48
#  iSerial                 3 0001A0000000

# C1
# Bus 001 Device 029: ID 0483:003b STMicroelectronics USB Tester
PID_C1 = 0x003B

# FNB58
VID_FNB58 = 0x2E3C
PID_FNB58 = 0x5558

# FNB48S
# Bus 001 Device 003: ID 2e3c:0049 FNIRSI USB Tester
VID_FNB48S = 0x2E3C
PID_FNB48S = 0x0049


@dataclass
class MeasurementData:
    """Single measurement point from USB power meter."""
    timestamp: float
    sample_in_packet: int
    voltage_V: float
    current_A: float
    dp_V: float
    dn_V: float
    temp_C_ema: float
    energy_Ws: float
    capacity_As: float

    def to_csv_line(self) -> str:
        """Convert measurement to CSV line."""
        return (f"{self.timestamp:.3f},{self.sample_in_packet},"
                f"{self.voltage_V:.5f},{self.current_A:.5f},"
                f"{self.dp_V:.3f},{self.dn_V:.3f},"
                f"{self.temp_C_ema:.3f},{self.energy_Ws:.6f},{self.capacity_As:.6f}")

    def to_formatted_line(self) -> str:
        """Convert measurement to formatted output line."""
        return (f"{self.timestamp:.3f} {self.sample_in_packet} "
                f"{self.voltage_V:7.5f} {self.current_A:7.5f} "
                f"{self.dp_V:5.3f} {self.dn_V:5.3f} "
                f"{self.temp_C_ema:6.3f} {self.energy_Ws:.6f} {self.capacity_As:.6f}")

    @staticmethod
    def average(measurements: list['MeasurementData']) -> 'MeasurementData':
        """Compute average of a list of measurements."""
        if not measurements:
            raise ValueError("Cannot average empty list of measurements")

        n = len(measurements)
        avg_voltage = sum(m.voltage_V for m in measurements) / n
        avg_current = sum(m.current_A for m in measurements) / n
        avg_dp = sum(m.dp_V for m in measurements) / n
        avg_dn = sum(m.dn_V for m in measurements) / n
        avg_temp = sum(m.temp_C_ema for m in measurements) / n

        # Use first timestamp and last (cumulative) energy/capacity
        return MeasurementData(
            timestamp=measurements[0].timestamp,
            sample_in_packet=0,
            voltage_V=avg_voltage,
            current_A=avg_current,
            dp_V=avg_dp,
            dn_V=avg_dn,
            temp_C_ema=avg_temp,
            energy_Ws=measurements[-1].energy_Ws,
            capacity_As=measurements[-1].capacity_As
        )


class USBMeter:
    """USB power meter device interface."""

    def __init__(self, verbose: bool = False):
        self.verbose = verbose
        self.dev = None
        self.is_fnb58_or_fnb48s = False
        self.ep_in = None
        self.ep_out = None
        self.energy = 0.0
        self.capacity = 0.0
        self.temp_ema: Optional[float] = None
        self.sps = 100
        self.time_interval = 1.0 / self.sps

    def setup_crc(self):
        """Setup CRC calculator if available."""
        import crc
        # $ ./reveng -w 8 -s $(shuf -n 100 /tmp/dump2.txt)
        # width=8  poly=0x39  init=0x42  refin=false  refout=false  xorout=0x00  check=0x4b  residue=0x00  name=(none)
        width = 8
        poly = 0x39
        init_value = 0x42
        final_xor_value = 0x00
        reverse_input = False
        reverse_output = False
        configuration = crc.Configuration(width, poly, init_value, final_xor_value, reverse_input, reverse_output)
        if hasattr(crc, "CrcCalculator"):  # crc 1.x
            crc_calculator = crc.CrcCalculator(configuration, use_table=True)
            return crc_calculator.calculate_checksum
        else:  # crc 2.x+
            calculator = crc.Calculator(configuration, optimized=True)
            return calculator.checksum

    def find_device(self):
        """Find and return USB power meter device."""
        self.is_fnb58_or_fnb48s = False
        dev = usb.core.find(idVendor=VID, idProduct=PID_FNB48)
        if dev is None:
            dev = usb.core.find(idVendor=VID, idProduct=PID_C1)
        if dev is None:
            dev = usb.core.find(idVendor=VID_FNB58, idProduct=PID_FNB58)
            if dev:
                self.is_fnb58_or_fnb48s = True
        if dev is None:
            dev = usb.core.find(idVendor=VID_FNB48S, idProduct=PID_FNB48S)
            if dev:
                self.is_fnb58_or_fnb48s = True
        self.dev = dev
        return dev

    @staticmethod
    def find_hid_interface_num(dev):
        """Find HID interface number."""
        # https://github.com/pyusb/pyusb/issues/76#issuecomment-118460796
        for cfg in dev:
            for interface in cfg:
                if interface.bInterfaceClass == 0x03:  # HID class
                    return interface.bInterfaceNumber

    @staticmethod
    def ensure_interface_not_busy(dev, interface):
        """Detach kernel driver if active."""
        if dev.is_kernel_driver_active(interface.bInterfaceNumber):
            try:
                dev.detach_kernel_driver(interface.bInterfaceNumber)
            except usb.core.USBError as e:
                print(f"Could not detatch kernel driver from interface({interface.bInterfaceNumber}): {e}", file=sys.stderr)
                sys.exit(1)

    def ensure_all_interfaces_not_busy(self):
        """Detach kernel drivers from all interfaces."""
        for cfg in self.dev:
            for interface in cfg:
                self.ensure_interface_not_busy(self.dev, interface)

    def print_configs(self):
        """Print device configuration details."""
        for cfg in self.dev:
            print("cfg", cfg.bConfigurationValue, file=sys.stderr)
            for interface in cfg:
                print(
                    "   ",
                    "interface",
                    interface.bInterfaceNumber,
                    interface.bAlternateSetting,
                    file=sys.stderr,
                )
                for ep in interface:
                    print("         ", "ep", ep.bEndpointAddress, file=sys.stderr)

    def print_configs_overview(self):
        """Print device configuration overview."""
        for cfg in self.dev:
            for interface in cfg:
                print(interface)

    def connect(self):
        """Connect to the USB power meter device."""
        if not self.find_device():
            raise RuntimeError("Device not found")

        if self.verbose:
            if self.is_fnb58_or_fnb48s:
                print("Found FNB48S or FNB58 device", file=sys.stderr)
            else:
                print("Found FNB48 or C1 device", file=sys.stderr)

        self.dev.reset()

        if self.verbose:
            print("Configs:", file=sys.stderr)
            self.print_configs()
            print("", file=sys.stderr)
            print("Configs overview:", file=sys.stderr)
            self.print_configs_overview()
            print("", file=sys.stderr)

        interface_hid_num = self.find_hid_interface_num(self.dev)
        if self.verbose:
            print(f"Using interface_hid_num={interface_hid_num}", file=sys.stderr)

        if self.verbose:
            print(f"Ensuring all interfaces not busy and detaching kernel driver, if needed …", file=sys.stderr)
        self.ensure_all_interfaces_not_busy()

        if self.verbose:
            print(f"Setting configuration …", file=sys.stderr)
        self.dev.set_configuration()

        # Get endpoints
        cfg = self.dev.get_active_configuration()
        intf = cfg[(interface_hid_num, 0)]

        self.ep_out = usb.util.find_descriptor(
            intf,
            custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_OUT,
        )

        self.ep_in = usb.util.find_descriptor(
            intf,
            custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_IN,
        )

        assert self.ep_in
        assert self.ep_out

        if self.verbose:
            print(f"Starting data request …", file=sys.stderr)

        self.request_data()

    def request_data(self):
        """Request data from the power meter."""
        self.ep_out.write(b"\xaa\x81" + b"\x00" * 61 + b"\x8e")
        self.ep_out.write(b"\xaa\x82" + b"\x00" * 61 + b"\x96")

        if self.is_fnb58_or_fnb48s:
            self.ep_out.write(b"\xaa\x82" + b"\x00" * 61 + b"\x96")
        else:
            self.ep_out.write(b"\xaa\x83" + b"\x00" * 61 + b"\x9e")

    def continue_request(self):
        """Continue requesting data from the meter."""
        self.ep_out.write(b"\xaa\x83" + b"\x00" * 61 + b"\x9e")

    def decode_packet(self, data, calculate_crc, alpha) -> list[MeasurementData]:
        """Decode a data packet and return list of measurements."""
        # Data is 64 bytes (64 bytes of HID data minus vendor constant 0xaa)
        # First byte is HID vendor constant 0xaa
        # Second byte is payload type:
        #    0x04 is data packet
        #    Other types (0x03 and maybe other ones) is unknown
        # Next 4 samples each 15 bytes. 60 bytes total.
        # At the end 2 bytes:
        #   1 byte is semi constant with unknown purpose.
        #   1 byte (last) is a 8-bit CRC checksum

        packet_type = data[1]
        if packet_type != 0x04:
            # ignore all non-data packets
            return []

        if calculate_crc:
            actual_checksum = data[-1]
            expected_checksum = calculate_crc(bytearray(data[1:-1]))
            if actual_checksum != expected_checksum:
                print(
                    f"Ignoring packet of length {len(data)} with unexpected checksum. "
                    f"Expected: {expected_checksum:02x} Actual: {actual_checksum:02x}",
                    file=sys.stderr,
                )
                return []

        measurements = []
        t0 = time.time() - 4 * self.time_interval

        for i in range(4):
            offset = 2 + 15 * i
            # 4 + 4 + 2 + 2 + 2 + 1 (unknown constant 1) = 15 bytes
            voltage = (
                data[offset + 3] * 256 * 256 * 256
                + data[offset + 2] * 256 * 256
                + data[offset + 1] * 256
                + data[offset + 0]
            ) / 100000
            current = (
                data[offset + 7] * 256 * 256 * 256
                + data[offset + 6] * 256 * 256
                + data[offset + 5] * 256
                + data[offset + 4]
            ) / 100000
            dp = (data[offset + 8] + data[offset + 9] * 256) / 1000
            dn = (data[offset + 10] + data[offset + 11] * 256) / 1000
            # unknown12 = data[offset + 12]  # ? constant 1  # some PD info?
            temp_C = (data[offset + 13] + data[offset + 14] * 256) / 10.0

            if self.temp_ema is not None:
                self.temp_ema = temp_C * (1.0 - alpha) + self.temp_ema * alpha
            else:
                self.temp_ema = temp_C

            power = voltage * current
            # TODO(baryluk): This might be slightly inaccurate, if there is sampling jitter.
            self.energy += power * self.time_interval
            self.capacity += current * self.time_interval
            t = t0 + i * self.time_interval

            measurement = MeasurementData(
                timestamp=t,
                sample_in_packet=i,
                voltage_V=voltage,
                current_A=current,
                dp_V=dp,
                dn_V=dn,
                temp_C_ema=self.temp_ema,
                energy_Ws=self.energy,
                capacity_As=self.capacity
            )
            measurements.append(measurement)

        return measurements

    def read_packet(self, timeout: int = 5000):
        """Read a single packet from the device."""
        return self.ep_in.read(size_or_buffer=64, timeout=timeout)

    def get_refresh_interval(self) -> float:
        """Get the refresh interval for the device."""
        return 1.0 if self.is_fnb58_or_fnb48s else 0.003

    def drain(self):
        """Drain remaining data from the device."""
        try:
            while True:
                if self.verbose:
                    print("Please wait until draining is finished …", file=sys.stderr)
                data = self.ep_in.read(size_or_buffer=64, timeout=1000)
                if data:
                    if self.verbose:
                        print(f"During termination drained {len(data)} bytes", file=sys.stderr)
        except usb.core.USBTimeoutError:
            if self.verbose:
                print("Exiting …", file=sys.stderr)
        except Exception as e:
            print(f"Exception {type(e)} {e}", file=sys.stderr)
            raise


# Argument handling
def str2bool(v: str) -> bool:
    vl = v.lower()
    if vl in ("yes", "true", "t", "1"):
        return True
    if vl in ("no", "false", "f", "0"):
        return False
    assert False, "Argument must be a boolean (true or false)"


def continuous_mode(meter: USBMeter, crc_calculator, alpha: float, csv_output: bool = False):
    """Run continuous measurement mode."""
    time.sleep(0.1)
    refresh = meter.get_refresh_interval()
    continue_time = time.time() + refresh

    if not csv_output:
        print()  # Extra line so concatenation work better in gnuplot.
        print("timestamp sample_in_packet voltage_V current_A dp_V dn_V temp_C_ema energy_Ws capacity_As")

    stop = False
    while not stop:
        try:
            data = meter.read_packet()
            measurements = meter.decode_packet(data, crc_calculator, alpha)

            for measurement in measurements:
                if csv_output:
                    print(measurement.to_csv_line())
                else:
                    print(measurement.to_formatted_line())

            if time.time() >= continue_time:
                continue_time = time.time() + refresh
                meter.continue_request()
        except KeyboardInterrupt:
            print(
                "Terminating due to the keyboard interrupt, please wait until draining is complete …", file=sys.stderr
            )
            stop = True

        if os.path.exists("fnirsi_stop"):
            stop = True

    meter.drain()


def oneshot_mode(meter: USBMeter, crc_calculator, alpha: float):
    """Get a single measurement and output as CSV line."""
    time.sleep(0.1)

    # Read packets until we get a valid measurement
    while True:
        try:
            data = meter.read_packet(timeout=5000)
            measurements = meter.decode_packet(data, crc_calculator, alpha)

            if measurements:
                # Output the first measurement as CSV
                print(measurements[0].to_csv_line())
                return
        except KeyboardInterrupt:
            sys.exit(1)


def sample_mode(meter: USBMeter, crc_calculator, alpha: float, num_samples: int, csv_output: bool = False):
    """Collect a fixed number of samples then stop."""
    time.sleep(0.1)
    refresh = meter.get_refresh_interval()
    continue_time = time.time() + refresh

    if not csv_output:
        print()  # Extra line so concatenation work better in gnuplot.
        print("timestamp sample_in_packet voltage_V current_A dp_V dn_V temp_C_ema energy_Ws capacity_As")

    collected = 0
    while collected < num_samples:
        try:
            data = meter.read_packet()
            measurements = meter.decode_packet(data, crc_calculator, alpha)

            for measurement in measurements:
                if collected >= num_samples:
                    break
                if csv_output:
                    print(measurement.to_csv_line())
                else:
                    print(measurement.to_formatted_line())
                collected += 1

            if time.time() >= continue_time:
                continue_time = time.time() + refresh
                meter.continue_request()
        except KeyboardInterrupt:
            print(
                "Terminating due to the keyboard interrupt, please wait until draining is complete …", file=sys.stderr
            )
            break

    meter.drain()


def duration_mode(meter: USBMeter, crc_calculator, alpha: float, duration_seconds: float, csv_output: bool = False):
    """Collect samples for a fixed duration then stop."""
    time.sleep(0.1)
    refresh = meter.get_refresh_interval()
    continue_time = time.time() + refresh
    end_time = time.time() + duration_seconds

    if not csv_output:
        print()  # Extra line so concatenation work better in gnuplot.
        print("timestamp sample_in_packet voltage_V current_A dp_V dn_V temp_C_ema energy_Ws capacity_As")

    while time.time() < end_time:
        try:
            data = meter.read_packet()
            measurements = meter.decode_packet(data, crc_calculator, alpha)

            for measurement in measurements:
                if time.time() >= end_time:
                    break
                if csv_output:
                    print(measurement.to_csv_line())
                else:
                    print(measurement.to_formatted_line())

            if time.time() >= continue_time:
                continue_time = time.time() + refresh
                meter.continue_request()
        except KeyboardInterrupt:
            print(
                "Terminating due to the keyboard interrupt, please wait until draining is complete …", file=sys.stderr
            )
            break

    meter.drain()


def average_mode(meter: USBMeter, crc_calculator, alpha: float,
                 num_samples: Optional[int] = None, duration_seconds: Optional[float] = None):
    """Collect samples and output their average as CSV."""
    if num_samples is None and duration_seconds is None:
        raise ValueError("Must specify either num_samples or duration_seconds")
    if num_samples is not None and duration_seconds is not None:
        raise ValueError("Cannot specify both num_samples and duration_seconds")

    time.sleep(0.1)
    refresh = meter.get_refresh_interval()
    continue_time = time.time() + refresh

    measurements = []
    end_time = time.time() + duration_seconds if duration_seconds else None

    while True:
        # Check stopping condition
        if num_samples is not None and len(measurements) >= num_samples:
            break
        if end_time is not None and time.time() >= end_time:
            break

        try:
            data = meter.read_packet()
            packet_measurements = meter.decode_packet(data, crc_calculator, alpha)

            for measurement in packet_measurements:
                # Check again after each measurement
                if num_samples is not None and len(measurements) >= num_samples:
                    break
                if end_time is not None and time.time() >= end_time:
                    break
                measurements.append(measurement)

            if time.time() >= continue_time:
                continue_time = time.time() + refresh
                meter.continue_request()
        except KeyboardInterrupt:
            print("Interrupted, computing average of collected samples …", file=sys.stderr)
            break

    meter.drain()

    if measurements:
        avg = MeasurementData.average(measurements)
        print(avg.to_csv_line())
    else:
        print("No measurements collected", file=sys.stderr)
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    parser.add_argument("--crc", type=str2bool, help="Enable CRC checks", default=False)
    parser.add_argument("--verbose", type=str2bool, help="Show some extra initalization information", default=False)
    parser.add_argument("--alpha", type=float, help="Set temperature smoothing factor", default=0.9)
    parser.add_argument("--oneshot", action="store_true", help="Take a single measurement and output as CSV line to stdout")
    parser.add_argument("--samples", type=int, metavar="N", help="Collect exactly N samples then stop")
    parser.add_argument("--duration", type=float, metavar="SECONDS", help="Collect samples for SECONDS seconds then stop")
    parser.add_argument("--average-samples", type=int, metavar="N", help="Collect N samples and output their average as CSV")
    parser.add_argument("--average-duration", type=float, metavar="SECONDS", help="Collect samples for SECONDS seconds and output their average as CSV")
    parser.add_argument("--csv", action="store_true", help="Output measurements in CSV format")
    args = parser.parse_args()

    # Validate mutually exclusive modes
    modes = [args.oneshot, args.samples is not None, args.duration is not None,
             args.average_samples is not None, args.average_duration is not None]
    if sum(modes) > 1:
        parser.error("Only one of --oneshot, --samples, --duration, --average-samples, --average-duration can be specified")

    # Setup CRC if requested
    crc_calculator = None
    if args.crc:
        try:
            meter = USBMeter(verbose=args.verbose)
            crc_calculator = meter.setup_crc()
            print("CRC checks enabled", file=sys.stderr)
        except ModuleNotFoundError:
            print("Warning: crc package not found. crc checks will not be performed", file=sys.stderr)
            crc_calculator = None
        except Exception as e:
            print(f"Warning: crc calculator got exception: {e}, disabling crc checks", file=sys.stderr)
            crc_calculator = None

    # Create and connect to meter
    meter = USBMeter(verbose=args.verbose)
    meter.connect()

    # Run in appropriate mode
    if args.oneshot:
        oneshot_mode(meter, crc_calculator, args.alpha)
    elif args.samples is not None:
        sample_mode(meter, crc_calculator, args.alpha, args.samples, csv_output=args.csv)
    elif args.duration is not None:
        duration_mode(meter, crc_calculator, args.alpha, args.duration, csv_output=args.csv)
    elif args.average_samples is not None:
        average_mode(meter, crc_calculator, args.alpha, num_samples=args.average_samples)
    elif args.average_duration is not None:
        average_mode(meter, crc_calculator, args.alpha, duration_seconds=args.average_duration)
    else:
        continuous_mode(meter, crc_calculator, args.alpha, csv_output=args.csv)


if __name__ == "__main__":
    main()
