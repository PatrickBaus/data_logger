# ##### BEGIN GPL LICENSE BLOCK #####
#
# Copyright (C) 2021  Patrick Baus
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.

# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
#
# ##### END GPL LICENSE BLOCK #####
"""The logging devices. They wrap the instrument drivers and turn their readings into data events."""

from __future__ import annotations

import ast
import asyncio
import logging
import operator
import struct
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Generic, Protocol, TypeVar
from uuid import UUID

from tinkerforge_async import IPConnectionAsync, base58decode
from tinkerforge_async.bricklet_humidity_v2 import BrickletHumidityV2

from data_logger.devices import (
    EE07,
    LDT5948,
    EthernetConnection,
    Fluke1524,
    Fluke1590,
    GenericI2C,
    GpibConnection,
    Hp3458A,
    Keithley26xxB,
    Keithley2002,
    KeithleyDMM6500,
    Keysight34470A,
    PrologixGpibConnection,
    SerialConnection,
    Wavemaster,
)
from data_logger.errors import ConfigurationError


@dataclass(frozen=True)
class DataEvent:
    """
    The base class to encapsulate any data event.
    """

    sender: UUID
    sid: int
    topic: str
    value: Any
    unit: str
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __str__(self) -> str:
        return str(self.value)


def to_decimal(value: Any) -> Decimal:
    """
    Convert an instrument reply to a Decimal.

    Parameters
    ----------
    value: Any
        The value returned by the instrument, typically a string

    Returns
    -------
    Decimal
        The converted value

    Raises
    ------
    ValueError
        If the value cannot be converted. `Decimal()` raises `decimal.InvalidOperation`, which is not a `ValueError`
        and would not be caught by the retry logic of the data generator.
    """
    try:
        return Decimal(value)
    except (InvalidOperation, TypeError) as exc:
        raise ValueError(f"Could not convert {value!r} to Decimal") from exc


# The operators allowed in the delay of a post-read command
_DELAY_OPERATORS: dict[type[ast.AST], Callable[..., int | float]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}
_MAX_EXPONENT = 100  # Prevent expressions like 9**9**9, which take forever to calculate


def _evaluate_arithmetic(node: ast.AST) -> int | float:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _DELAY_OPERATORS:
        left, right = _evaluate_arithmetic(node.left), _evaluate_arithmetic(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > _MAX_EXPONENT:
            raise ValueError(f"Exponent {right} is too large.")
        return _DELAY_OPERATORS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _DELAY_OPERATORS:
        return _DELAY_OPERATORS[type(node.op)](_evaluate_arithmetic(node.operand))
    raise ValueError(f"Unsupported expression '{ast.unparse(node)}'.")


def evaluate_delay(expression: Any) -> float:
    """
    Evaluate the delay of a post-read command. It is either a number or an arithmetic expression like "60*60*24".

    Only numbers and the operators +, -, *, /, //, %, ** are allowed. Unlike `eval()`, this cannot run code.

    Raises
    ------
    ConfigurationError
        If the delay is not a number or a valid arithmetic expression
    """
    if isinstance(expression, (int, float)) and not isinstance(expression, bool):
        return float(expression)
    if not isinstance(expression, str):
        raise ConfigurationError(f"Invalid delay {expression!r}. Use a number or an arithmetic expression.")
    try:
        return float(_evaluate_arithmetic(ast.parse(expression.strip(), mode="eval").body))
    except (SyntaxError, ValueError, ArithmeticError) as exc:
        raise ConfigurationError(f"Invalid delay {expression!r}: {exc}") from exc


@dataclass
class PostReadCommand:
    """
    A command sent to the instrument after a reading.

    Parameters
    ----------
    cmd: str
        The command
    delay: float or None
        Only send the command, once this many seconds have passed since the logger started.
    repeat: int
        Send the command this many times. -1 sends it after every reading.
    """

    cmd: str
    delay: float | None = None
    repeat: int = -1

    @classmethod
    def from_config(cls, config: str | dict[str, Any]) -> PostReadCommand:
        """
        Create a command from the configuration, either a plain command string or a dict with the keys `cmd`, `delay`
        and `repeat`.

        Raises
        ------
        ConfigurationError
            If the configuration is invalid
        """
        if isinstance(config, str):
            return cls(cmd=config)
        if not isinstance(config, dict) or not isinstance(config.get("cmd"), str):
            raise ConfigurationError(f"Invalid post-read command {config!r}. It needs a 'cmd'.")
        unknown_keys = set(config) - {"cmd", "delay", "repeat"}
        if unknown_keys:
            raise ConfigurationError(f"Unknown keys {sorted(unknown_keys)} in post-read command {config!r}.")
        delay = config.get("delay")
        try:
            repeat = int(config.get("repeat", -1))
        except (TypeError, ValueError) as exc:
            raise ConfigurationError(f"Invalid repeat in post-read command {config!r}.") from exc
        return cls(cmd=config["cmd"], delay=evaluate_delay(delay) if delay is not None else None, repeat=repeat)


class Instrument(Protocol):
    """The methods of an instrument driver, that are used by `LoggingDevice`."""

    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...

    async def get_id(self) -> str: ...

    async def write(self, cmd: str) -> None: ...


class ReadableInstrument(Instrument, Protocol):
    """An instrument, that returns a reading as text, used by `GenericLogger`."""

    async def read(self) -> str: ...


DeviceT = TypeVar("DeviceT", bound=Instrument)
ReadableDeviceT = TypeVar("ReadableDeviceT", bound=ReadableInstrument)


def _serial_connection(  # pylint: disable=too-many-arguments
    timeout: float,
    baudrate: int,
    *,
    tty: str | None,
    vid: int | None,
    pid: int | None,
    serial_number: str | None,
) -> SerialConnection:
    """Create a serial connection to the device configured by its tty or by the VID/PID of its USB adapter."""
    if vid is not None and pid is not None:
        return SerialConnection(vid_pid=(vid, pid), serial_number=serial_number, timeout=timeout, baudrate=baudrate)
    return SerialConnection(tty=tty, timeout=timeout, baudrate=baudrate)


class LoggingDevice(Generic[DeviceT]):  # pylint: disable=too-many-instance-attributes
    """
    The base class of all logging devices. It connects and initializes the instrument and runs the post-read commands.
    """

    @classmethod
    def driver(cls) -> str:
        """
        Returns
        -------
        str
            The driver that identifies it to the factory. Implemented by the logging devices, that can be configured.
        """
        raise NotImplementedError

    @property
    def column_names(self) -> list[str]:
        """
        Returns a list/tuple of column names. The
        number of elements is the same as returned
        by the read() command.
        """
        return self.__column_names

    @property
    def device(self) -> DeviceT:
        return self.__device

    @property
    def uuid(self) -> UUID:
        return self.__uuid

    @property
    def base_topic(self) -> str:
        return self.__base_topic

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        device: DeviceT,
        uuid: UUID,
        device_name: str | None = None,
        column_names: list[str] | None = None,
        initial_commands: list[str] | None = None,
        post_read_commands: Sequence[str | dict[str, Any]] | None = None,
        base_topic: str | None = None,
    ) -> None:
        self.__device = device
        self.__uuid = uuid
        self.__device_name = device_name
        self.__column_names = [""] if column_names is None else column_names
        self.__initial_commands = [] if initial_commands is None else initial_commands
        # Parse the commands now, so that configuration errors are reported at startup
        self.__post_read_commands = [
            PostReadCommand.from_config(cmd) for cmd in ([] if post_read_commands is None else post_read_commands)
        ]
        self.__base_topic = base_topic if base_topic is not None else ""
        self.__logger = logging.getLogger(__name__)
        self.__start_time = datetime.now(UTC)

    @staticmethod
    async def __batch_run(coros: Iterable[Awaitable[None]], timeout: float = 1) -> None:
        """
        Execute coros in order with a timeout
        """
        for coro in coros:
            await asyncio.wait_for(coro, timeout=timeout)

    async def connect(self) -> None:
        await self.__device.connect()
        self.__logger.debug("Device %s connected", self.__device)
        await self.initialize()

    async def disconnect(self) -> None:
        await self.__device.disconnect()

    async def get_id(self) -> str:
        return await self.__device.get_id()

    async def initialize(self) -> None:
        device_id = await self.get_id()
        self.__logger.info("Initializing %s", device_id)
        if self.__device_name is None:
            self.__device_name = device_id
        await self.__batch_run([self.__device.write(cmd) for cmd in self.__initial_commands])

    async def get_log_header(self) -> str:
        return ""

    async def read(self) -> tuple[DataEvent, ...]:
        """
        Must be implemented to return a list/tuple of strings to be inserted into the log
        """
        self.__logger.debug("Reading %s...", self.__device_name)
        return ()

    async def post_read(self) -> None:
        """Send the post-read commands, that are due."""
        commands_to_run = []
        elapsed = (datetime.now(UTC) - self.__start_time).total_seconds()
        for command in self.__post_read_commands:
            if command.repeat == 0:
                continue
            if command.delay and command.delay > elapsed:
                continue
            if command.repeat > 0:
                command.repeat -= 1
            commands_to_run.append(command.cmd)

        await self.__batch_run([self.__device.write(cmd) for cmd in commands_to_run])


class GenericLogger(LoggingDevice[ReadableDeviceT]):  # pylint: disable=abstract-method  # A base class
    async def read(self) -> tuple[DataEvent]:
        await super().read()
        data = await self.device.read()

        return (
            DataEvent(
                sender=self.uuid,
                sid=0,
                topic=self.base_topic,
                value=to_decimal(data),
                unit="",
            ),
        )


class Keysight3458ALogger(GenericLogger[Hp3458A]):
    @classmethod
    def driver(cls) -> str:
        """
        Returns
        -------
        str
            The driver that identifies it to the factory
        """
        return "hp3458a"

    def __init__(self, name: int | str, pad: int, timeout: float, *args: Any, **kwargs: Any) -> None:
        device = Hp3458A(connection=GpibConnection(name=name, pad=pad, timeout=timeout))

        super().__init__(device, *args, **kwargs)

    async def get_log_header(self) -> str:
        cal_const71 = await self.device.get_acal1v()
        cal_const72 = await self.device.get_acal10v()
        cal_7v = await self.device.get_cal7v()
        cal_40k = await self.device.get_cal40k()
        temperature_acal_dcv = await self.device.get_temperature_acal_dcv()
        temperature = await self.device.get_temperature()

        return (
            f"HP3458A ACAL constants CAL71="
            f"{cal_const71}; CAL72={cal_const72}; ACAL TEMP={temperature_acal_dcv} °C;"
            f" 7Vref={cal_7v} V; 40kref={cal_40k} Ω; TEMP={temperature} °C"
        )


class Keysight34470ALogger(LoggingDevice[Keysight34470A]):
    @classmethod
    def driver(cls) -> str:
        """
        Returns
        -------
        str
            The driver that identifies it to the factory
        """
        return "ks34470a"

    def __init__(self, host: str, port: int, timeout: float, *args: Any, **kwargs: Any) -> None:
        connection = EthernetConnection(host=host, port=port, timeout=timeout)
        device = Keysight34470A(connection=connection)

        super().__init__(device, *args, **kwargs)

    async def get_log_header(self) -> str:
        acal_date, acal_temperature = await self.device.get_acal_data()
        cal_date, cal_temperature, _ = await self.device.get_cal_data()
        uptime = await self.device.get_system_uptime()
        return (
            f"KS34470A CAL DATE={cal_date}; TEMP={cal_temperature} °C;"
            f" ACAL DATE={acal_date}; TEMP={acal_temperature} °C;"
            f" Uptime={uptime}"
        )

    async def read(self) -> tuple[DataEvent]:
        await super().read()
        data = await self.device.query("READ?")

        return (
            DataEvent(
                sender=self.uuid,
                sid=0,
                topic=self.base_topic,
                value=to_decimal(data),
                unit="",
            ),
        )


class KeithleyDMM6500Logger(LoggingDevice[KeithleyDMM6500]):
    @classmethod
    def driver(cls) -> str:
        """
        Returns
        -------
        str
            The driver that identifies it to the factory
        """
        return "dmm6500"

    def __init__(self, host: str, port: int, timeout: float, *args: Any, **kwargs: Any) -> None:
        connection = EthernetConnection(host=host, port=port, timeout=timeout)
        device = KeithleyDMM6500(connection=connection)

        super().__init__(device, *args, **kwargs)

    async def read(self) -> tuple[DataEvent]:
        await super().read()
        data = await self.device.query("READ?")
        # data = await self.device.query("READ?", length=8)
        # data, = struct.unpack('d', data)  # The result of unpack is always a tuple, but we need only the first element
        return (
            DataEvent(
                sender=self.uuid,
                sid=0,
                topic=self.base_topic,
                value=to_decimal(data),
                unit="",
            ),
        )


class LDT5948Logger(LoggingDevice[LDT5948]):
    @classmethod
    def driver(cls) -> str:
        """
        Returns
        -------
        str
            The driver that identifies it to the factory
        """
        return "ldt5948"

    def __init__(  # pylint: disable=too-many-arguments
        self,
        timeout: float,
        baudrate: int,
        *args: Any,
        tty: str | None = None,
        vid: int | None = None,
        pid: int | None = None,
        serial_number: str | None = None,
        **kwargs: Any,
    ) -> None:
        connection = _serial_connection(timeout, baudrate, tty=tty, vid=vid, pid=pid, serial_number=serial_number)
        device = LDT5948(connection)
        super().__init__(device, *args, **kwargs)

    async def get_log_header(self) -> str:
        (
            kp,
            ki,
            kd,
        ) = await self.device.get_pid_constants()  # pylint: disable=invalid-name
        uptime = await self.device.query("TIME?")

        return (
            f"LDT5948 {await self.device.get_id()}; PID constants Kp={kp:.2f}; Ki={ki:.3f}; Kd={kd:.3f};"
            f" Uptime={uptime}"
        )

    async def read(self) -> tuple[DataEvent, DataEvent, DataEvent, DataEvent]:
        await super().read()
        temperature: Decimal
        current: Decimal
        voltage: Decimal
        setpoint: Decimal
        temperature, current, voltage, setpoint = await asyncio.gather(
            self.device.read_temperature(),
            self.device.read_current(),
            self.device.read_voltage(),
            self.device.get_temperature_setpoint(),
        )
        setpoint = setpoint.quantize(Decimal("1.000"))

        return (
            DataEvent(
                sender=self.uuid,
                sid=0,
                topic=self.base_topic + "/temperature",
                value=temperature,
                unit="°C",
            ),
            DataEvent(
                sender=self.uuid,
                sid=1,
                topic=self.base_topic + "/tec_current",
                value=current,
                unit="A",
            ),
            DataEvent(
                sender=self.uuid,
                sid=2,
                topic=self.base_topic + "/tec_voltage",
                value=voltage,
                unit="V",
            ),
            DataEvent(
                sender=self.uuid,
                sid=3,
                topic=self.base_topic + "/setpoint",
                value=setpoint,
                unit="°C",
            ),
        )


class Keithley2002Logger(LoggingDevice[Keithley2002]):
    @classmethod
    def driver(cls) -> str:
        """
        Returns
        -------
        str
            The driver that identifies it to the factory
        """
        return "k2002"

    def __init__(self, name: int | str, pad: int, timeout: float, *args: Any, **kwargs: Any) -> None:
        device = Keithley2002(connection=GpibConnection(name=name, pad=pad, timeout=timeout))

        super().__init__(device, *args, **kwargs)

    async def get_log_header(self) -> str:
        cal_date, cal_due_date = await self.device.get_cal_data()
        return f"K2002 Cal date={cal_date}; Next Cal due={cal_due_date}"

    async def query_channel(self, channel: int) -> DataEvent:
        await self.device.write(f":rout:clos (@{channel+1})")
        data = await self.device.query(":DATA:FRESh?", length=8)  # get a *new* 8 byte double from the instrument
        try:
            # The result of unpack is always a tuple, but we need only the first element
            (value,) = struct.unpack("d", data)
        except struct.error as exc:
            raise ValueError(f"Device returned invalid data {data!r}.") from exc
        return DataEvent(
            sender=self.uuid,
            sid=channel,
            topic=self.base_topic + f"/channel{channel+1}",
            value=value,
            unit="V",
        )

    async def read(self) -> tuple[DataEvent, ...]:
        await super().read()
        data = await self.device.query(":DATA:FRESh?", length=8)  # get a *new* 8 byte double from the instrument
        try:
            # The result of unpack is always a tuple, but we need only the first element
            (value,) = struct.unpack("d", data)
        except struct.error as exc:
            raise ValueError(f"Device returned invalid data {data!r}.") from exc
        return (DataEvent(sender=self.uuid, sid=0, topic=self.base_topic, value=value, unit=""),)


class Keithley2002ScannerLogger(Keithley2002Logger):
    @classmethod
    def driver(cls) -> str:
        """
        Returns
        -------
        str
            The driver that identifies it to the factory
        """
        return "k2002_scanner"

    def __init__(self, active_channels: Sequence[int], *args: Any, **kwargs: Any) -> None:
        # Only generate the column names, if the user did not configure them
        kwargs.setdefault("column_names", [f"K2002 CH{channel+1}" for channel in active_channels])
        super().__init__(*args, **kwargs)
        self.__active_channels = active_channels

    async def read(self) -> tuple[DataEvent, ...]:
        await LoggingDevice.read(self)  # Only prints the logging output, it does not read.
        # pylint: disable=consider-using-generator
        return tuple([await self.query_channel(channel) for channel in self.__active_channels])


class Keithley26xxBLogger(LoggingDevice[Keithley26xxB]):
    @classmethod
    def driver(cls) -> str:
        """
        Returns
        -------
        str
            The driver that identifies it to the factory
        """
        return "k26xxb"

    def __init__(self, host: str, port: int, timeout: float, *args: Any, **kwargs: Any) -> None:
        connection = EthernetConnection(host=host, port=port, timeout=timeout)
        device = Keithley26xxB(connection=connection)

        super().__init__(device, *args, **kwargs)

    async def get_log_header(self) -> str:
        cal_date, cal_due_date = await self.device.get_cal_data()
        fw_version = await self.device.get_fw_version()
        sn = await self.device.get_serial_number()
        model = await self.device.get_model()
        return (
            f"K{model} Serial {sn}; FW {fw_version}; Cal date ChA={cal_date[0]}; ChB={cal_date[1]};"
            f" Next Cal due ChA={cal_due_date[0]}; ChB={cal_due_date[1]}"
        )

    async def read(self) -> tuple[DataEvent, ...]:
        await super().read()
        data = await self.device.query("print(smua.measure.i())")

        return (DataEvent(sender=self.uuid, sid=0, topic=self.base_topic, value=to_decimal(data), unit="A"),)


class TinkerforgeHumidity:
    """Adapts the Tinkerforge humidity bricklet to the `Instrument` interface."""

    def __init__(self, bricklet: BrickletHumidityV2) -> None:
        self.__bricklet = bricklet

    async def connect(self) -> None:
        await self.__bricklet.connect()

    async def disconnect(self) -> None:
        await self.__bricklet.disconnect()

    async def get_id(self) -> str:
        return str(await self.__bricklet.get_identity())

    async def write(self, cmd: str) -> None:
        raise ConfigurationError(f"The Tinkerforge humidity bricklet does not accept commands like '{cmd}'.")

    async def get_humidity(self) -> Decimal:
        return await self.__bricklet.get_humidity()


class TinkerforgeLogger(LoggingDevice[TinkerforgeHumidity]):
    @classmethod
    def driver(cls) -> str:
        """
        Returns
        -------
        str
            The driver that identifies it to the factory
        """
        return "tinkerforge"

    def __init__(self, host: str, uid: int | str, *args: Any, **kwargs: Any) -> None:
        ipcon = IPConnectionAsync(host=host)
        bricklet = BrickletHumidityV2(uid if isinstance(uid, int) else base58decode(uid), ipcon)
        super().__init__(TinkerforgeHumidity(bricklet), *args, **kwargs)

    # TODO: Rework TF api to be more general
    async def read(self) -> tuple[DataEvent]:
        await super().read()
        try:
            value = await self.device.get_humidity()
        except ConnectionError as exc:
            try:
                await self.device.connect()
            except Exception:  # pylint: disable=broad-exception-caught
                logging.getLogger(__name__).exception("Error during re-connect attempt to Tinkerforge Brick daemon.")
            raise asyncio.TimeoutError("Connection to Tinkerforge bricklet timed out. Reconnecting.") from exc
        return (
            DataEvent(
                sender=self.uuid,
                sid=0,
                topic=self.base_topic + "/humidity",
                value=value,
                unit="%rH",
            ),
        )


class Fluke1524Logger(LoggingDevice[Fluke1524]):
    @classmethod
    def driver(cls) -> str:
        """
        Returns
        -------
        str
            The driver that identifies it to the factory
        """
        return "fluke1524"

    def __init__(  # pylint: disable=too-many-arguments
        self,
        timeout: float,
        baudrate: int,
        *args: Any,
        tty: str | None = None,
        vid: int | None = None,
        pid: int | None = None,
        serial_number: str | None = None,
        **kwargs: Any,
    ) -> None:
        connection = _serial_connection(timeout, baudrate, tty=tty, vid=vid, pid=pid, serial_number=serial_number)
        device = Fluke1524(connection)
        super().__init__(device, *args, **kwargs)

    # TODO: Rework API
    async def read(self) -> tuple[DataEvent, DataEvent]:
        await super().read()
        temperature1, temperature2 = await asyncio.gather(self.device.read_sensor1(), self.device.read_sensor2())
        return (
            DataEvent(
                sender=self.uuid,
                sid=0,
                topic=self.base_topic + "/temperature/channel1",
                value=to_decimal(temperature1),
                unit="°C",
            ),
            DataEvent(
                sender=self.uuid,
                sid=1,
                topic=self.base_topic + "/temperature/channel2",
                value=to_decimal(temperature2),
                unit="°C",
            ),
        )

    async def get_log_header(self) -> str:
        return f"{await self.device.get_id()}"


class Fluke1590Logger(LoggingDevice[Fluke1590]):
    @classmethod
    def driver(cls) -> str:
        """
        Returns
        -------
        str
            The driver that identifies it to the factory
        """
        return "fluke1590"

    def __init__(self, host: str, port: int, pad: int, timeout: float, *args: Any, **kwargs: Any) -> None:
        # The Fluke 1590 is slow to respond, so poll the adapter less often
        connection = PrologixGpibConnection(host=host, port=port, pad=pad, timeout=timeout, wait_delay=1)
        device = Fluke1590(connection=connection)

        super().__init__(device, *args, **kwargs)

    async def read(self) -> tuple[DataEvent]:
        await super().read()
        channel, value, unit, _ = await self.device.read_temperature()
        return (
            DataEvent(
                sender=self.uuid,
                sid=channel,
                topic=f"{self.base_topic}/resistance/channel{channel}",
                value=value,
                unit=unit,
            ),
        )

    async def initialize(self) -> None:
        await super().initialize()
        await self.device.set_line_termination(self.device.LineTerminator.LF)
        await self.device.set_timestamp(date=True, time=True)  # print date and time with each reading
        await self.device.set_mode(self.device.SamplingMode.RUN)
        await self.device.set_screensaver(5 * 60)
        await self.device.set_time(datetime.now(UTC))
        await self.device.set_sample_interval(4)
        await self.device.set_conversion_time(2)
        await self.device.set_integration_time(4)


class EE07Logger(LoggingDevice[EE07]):
    @classmethod
    def driver(cls) -> str:
        """
        Returns
        -------
        str
            The driver that identifies it to the factory
        """
        return "ee07"

    def __init__(  # pylint: disable=too-many-arguments
        self,
        timeout: float,
        baudrate: int,
        *args: Any,
        tty: str | None = None,
        vid: int | None = None,
        pid: int | None = None,
        serial_number: str | None = None,
        **kwargs: Any,
    ) -> None:
        connection = _serial_connection(timeout, baudrate, tty=tty, vid=vid, pid=pid, serial_number=serial_number)
        device = EE07(connection)
        super().__init__(device, *args, **kwargs)

    async def read(self) -> tuple[DataEvent, DataEvent]:
        await super().read()
        humidity, temperature = await asyncio.gather(self.device.read_sensor1(), self.device.read_sensor2())
        return (
            DataEvent(
                sender=self.uuid,
                sid=0,
                topic=self.base_topic + "/humidity",
                value=to_decimal(humidity),
                unit="%rH",
            ),
            DataEvent(
                sender=self.uuid,
                sid=1,
                topic=self.base_topic + "/temperature",
                value=to_decimal(temperature),
                unit="°C",
            ),
        )

    async def get_log_header(self) -> str:
        return f"{await self.device.get_id()}"


class GenericI2cUsbLogger(LoggingDevice[GenericI2C]):
    @classmethod
    def driver(cls) -> str:
        """
        Returns
        -------
        str
            The driver that identifies it to the factory
        """
        return "generic usb i2c"

    def __init__(  # pylint: disable=too-many-arguments
        self,
        timeout: float,
        baudrate: int,
        *args: Any,
        tty: str | None = None,
        vid: int | None = None,
        pid: int | None = None,
        serial_number: str | None = None,
        **kwargs: Any,
    ) -> None:
        connection = _serial_connection(timeout, baudrate, tty=tty, vid=vid, pid=pid, serial_number=serial_number)
        device = GenericI2C(connection)
        super().__init__(device, *args, **kwargs)

    async def read(self) -> tuple[DataEvent, DataEvent, DataEvent]:
        await super().read()
        pressure, temperature, humidity = await asyncio.gather(
            self.device.read_sensor(1), self.device.read_sensor(2), self.device.read_sensor(3)
        )
        return (
            DataEvent(
                sender=self.uuid,
                sid=0,
                topic=self.base_topic + "/pressure",
                value=to_decimal(pressure),
                unit="Pa",
            ),
            DataEvent(
                sender=self.uuid,
                sid=1,
                topic=self.base_topic + "/temperature",
                value=to_decimal(temperature),
                unit="°C",
            ),
            DataEvent(
                sender=self.uuid,
                sid=2,
                topic=self.base_topic + "/humidity",
                value=to_decimal(humidity),
                unit="%rH",
            ),
        )


class WavemasterLogger(LoggingDevice[Wavemaster]):  # pylint: disable=abstract-method  # Not configurable yet
    async def read(self) -> tuple[DataEvent]:
        await super().read()
        wavelength = await self.device.read_wavelength()
        return (
            DataEvent(
                sender=self.uuid,
                sid=0,
                topic=self.base_topic,
                value=wavelength,
                unit="nm",
            ),
        )
