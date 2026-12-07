"""Tests of the file and MQTT endpoints."""

from __future__ import annotations

import asyncio
import logging
import socket
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Self

import aiomqtt
import pytest
from paho.mqtt.enums import MQTTErrorCode
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode
from pydantic import ValidationError

from data_logger.endpoints import Filewriter, MqttWriter
from data_logger.endpoints.mqtt import MQTTParams

from .fakes import event

TIMESTAMP = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


def test_filewriter(tmp_path: Path) -> None:
    filename = tmp_path / "logs" / "test_{date}.csv"

    async def test() -> None:
        writer = Filewriter(filename=str(filename), descriptor="A test")
        async with writer as queue:
            await writer.write(["# Date,a,b\n"])
            queue.put_nowait((TIMESTAMP, (event(Decimal("1.5")), event(2))))

    asyncio.run(test())
    (path,) = (tmp_path / "logs").iterdir()
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[2] == "# A test"
    assert lines[3] == "# Date,a,b"
    assert lines[4] == f"{TIMESTAMP},1.5,2"


def test_filewriter_write_requires_context() -> None:
    with pytest.raises(RuntimeError):
        asyncio.run(Filewriter(filename="unused.csv", descriptor="").write(["foo"]))


@pytest.mark.parametrize(
    "hosts, expected",
    [
        ("example.com", [("example.com", 1883)]),
        ("example1.com:1884, example2.com:0", [("example1.com", 1884), ("example2.com", 1883)]),
        (["example1.com:1884", "10.0.0.1"], [("example1.com", 1884), ("10.0.0.1", 1883)]),  # YAML list
    ],
)
def test_mqtt_hosts(hosts: str | list[str], expected: list[tuple[str, int]]) -> None:
    assert MQTTParams.model_validate({"hosts": hosts, "username": None, "password": None}).hosts == expected


@pytest.mark.parametrize("hosts", ["", "bad host", "example.com:70000", []])
def test_mqtt_invalid_hosts(hosts: str | list[str]) -> None:
    with pytest.raises(ValidationError):
        MQTTParams.model_validate({"hosts": hosts, "username": None, "password": None})


@pytest.mark.parametrize("topic", ["", "sensors/#", "sensors/+/temperature"])
def test_mqtt_invalid_topics_are_rejected(topic: str) -> None:
    with pytest.raises(ValueError):
        MqttWriter._convert_to_json(TIMESTAMP, event(1, topic=topic))  # pylint: disable=protected-access


class FakeMqttClient:  # pylint: disable=missing-function-docstring
    """
    Stand-in for aiomqtt.Client. The errors in `connect_errors` and `publish_errors` are raised by the connection
    attempts and the publications one after another.
    """

    published: list[tuple[str, str]] = []
    hosts: list[tuple[str, int]] = []
    connect_errors: list[BaseException] = []
    publish_errors: list[BaseException] = []

    def __init__(self, hostname: str, port: int, **_kwargs: Any) -> None:
        self.hosts.append((hostname, port))

    async def __aenter__(self) -> Self:
        if self.connect_errors:
            raise self.connect_errors.pop(0)
        return self

    async def __aexit__(self, *_args: Any) -> None:
        pass

    async def publish(self, topic: str, payload: str, qos: int) -> None:  # pylint: disable=unused-argument
        if self.publish_errors:
            raise self.publish_errors.pop(0)
        self.published.append((topic, payload))


@pytest.fixture(name="mqtt_client")
def fixture_mqtt_client(monkeypatch: pytest.MonkeyPatch) -> type[FakeMqttClient]:
    FakeMqttClient.published, FakeMqttClient.hosts = [], []
    FakeMqttClient.connect_errors, FakeMqttClient.publish_errors = [], []
    monkeypatch.setattr(aiomqtt, "Client", FakeMqttClient)
    return FakeMqttClient


def test_mqtt_invalid_event_does_not_block_the_queue(mqtt_client: type[FakeMqttClient]) -> None:
    """An event with an empty topic used to be retried forever and block the worker."""

    async def test() -> None:
        writer = MqttWriter(hosts="localhost", username=None, password=None, number_of_workers=1)
        async with writer as queue:
            queue.put_nowait((TIMESTAMP, (event(1, topic=""), event(Decimal("2.5"), topic="sensors/a"))))
            queue.put_nowait((TIMESTAMP, (event(3, topic="sensors/b"),)))
            await asyncio.wait_for(queue.join(), timeout=1)

    asyncio.run(test())
    assert [topic for topic, _ in mqtt_client.published] == ["sensors/a", "sensors/b"]
    assert '"value": 2.5' in mqtt_client.published[0][1]
    assert '"timestamp": 1767323045.0' in mqtt_client.published[0][1]


def socket_error(error: OSError) -> aiomqtt.MqttError:
    """
    Create the exception, that `aiomqtt.Client` raises, if the socket cannot be opened. aiomqtt replaces the `OSError`
    with an `MqttError`, that has the message of the `OSError` and the `OSError` as its (suppressed) context.
    """
    with pytest.raises(aiomqtt.MqttError) as exc_info:
        try:
            raise error
        except OSError as exc:
            raise aiomqtt.MqttError(str(exc)) from None
    return exc_info.value


def timeout_error() -> aiomqtt.MqttError:
    """
    Create the exception, that `aiomqtt.Client` raises, if the broker does not answer in time. aiomqtt replaces the
    `TimeoutError` of asyncio with an `MqttError`, that has the `TimeoutError` as its (suppressed) context.
    """
    with pytest.raises(aiomqtt.MqttError) as exc_info:
        try:
            raise TimeoutError
        except TimeoutError:
            raise aiomqtt.MqttError("Operation timed out") from None
    return exc_info.value


def connect_error(reason: str | int) -> aiomqtt.MqttError:
    """
    Create the exception, that `aiomqtt.Client` raises, if the broker rejects the connection. With the callback API of
    paho-mqtt used by aiomqtt, the reason is a `ReasonCode` for all versions of the MQTT protocol. aiomqtt accepts the
    return code of the CONNACK packet of MQTT 3.1.1 (int) as well.
    """
    return aiomqtt.exceptions.MqttConnectError(
        reason if isinstance(reason, int) else ReasonCode(PacketTypes.CONNACK, reason)
    )


MQTT_ERRORS: list[tuple[BaseException, int, str, bool]] = [
    # Raised by aiomqtt if the broker rejects the connection. paho-mqtt converts the return code of the CONNACK packet
    # of MQTT 3.1.1 (e.g. 4: bad user name or password) to the reason code of MQTT 5 (134).
    (
        connect_error("Bad user name or password"),
        logging.ERROR,
        "MQTT server (broker:1883) rejected the connection: Bad user name or password (code 134). "
        "Check the username and password of the MQTT endpoint. Retrying.",
        False,
    ),
    (
        connect_error("Not authorized"),
        logging.ERROR,
        "MQTT server (broker:1883) rejected the connection: Not authorized (code 135). "
        "Check the username and password of the MQTT endpoint. Retrying.",
        False,
    ),
    # The credentials are not the reason for any other rejection
    (
        connect_error("Server unavailable"),
        logging.ERROR,
        "MQTT server (broker:1883) rejected the connection: Server unavailable (code 136). Retrying.",
        False,
    ),
    (
        connect_error(5),
        logging.ERROR,
        "MQTT server (broker:1883) rejected the connection: Not authorized (code 5). "
        "Check the username and password of the MQTT endpoint. Retrying.",
        False,
    ),
    (
        connect_error(3),
        logging.ERROR,
        "MQTT server (broker:1883) rejected the connection: Server unavailable (code 3). Retrying.",
        False,
    ),
    # Raised by aiomqtt, if publishing fails, because the connection is gone. The other error codes of paho-mqtt are
    # logged with its text as well.
    (
        aiomqtt.MqttCodeError(MQTTErrorCode.MQTT_ERR_NO_CONN, "Could not publish message"),
        logging.ERROR,
        "MQTT server (broker:1883) error: The client is not currently connected (code 4). Reconnecting.",
        False,
    ),
    (
        aiomqtt.MqttCodeError(99, "Could not publish message"),
        logging.ERROR,
        "MQTT server (broker:1883) error: Unknown error (code 99). Reconnecting.",
        False,
    ),
    # aiomqtt accepts a ReasonCode or no code as well
    (
        aiomqtt.MqttCodeError(ReasonCode(PacketTypes.PUBACK, "Not authorized"), "Could not publish message"),
        logging.ERROR,
        "MQTT server (broker:1883) error: Not authorized (code 135). Reconnecting.",
        False,
    ),
    (
        aiomqtt.MqttCodeError(None, "Could not publish message"),
        logging.ERROR,
        "MQTT server (broker:1883) error: Unknown error. Reconnecting.",
        False,
    ),
    # aiomqtt wraps the errors of the socket in an MqttError, that only has the message of the error
    (
        socket_error(ConnectionRefusedError(111, "Connection refused")),
        logging.WARNING,
        "Connection refused by MQTT server (broker:1883). Retrying.",
        False,
    ),
    # The error number depends on the platform, this is macOS
    (
        socket_error(ConnectionRefusedError(61, "Connection refused")),
        logging.WARNING,
        "Connection refused by MQTT server (broker:1883). Retrying.",
        False,
    ),
    # Any other error of the socket is an expected condition of the network as well and logged without a traceback
    (
        socket_error(OSError(113, "No route to host")),
        logging.WARNING,
        "Connection to MQTT server (broker:1883) failed: [Errno 113] No route to host. Retrying.",
        False,
    ),
    # The hostname of the broker cannot be resolved
    (
        socket_error(socket.gaierror(-2, "Name or service not known")),
        logging.WARNING,
        "Connection to MQTT server (broker:1883) failed: [Errno -2] Name or service not known. Retrying.",
        False,
    ),
    (
        socket_error(socket.gaierror(-3, "Temporary failure in name resolution")),
        logging.WARNING,
        "Connection to MQTT server (broker:1883) failed: [Errno -3] Temporary failure in name resolution. Retrying.",
        False,
    ),
    (
        socket_error(socket.gaierror(-5, "No address associated with hostname")),
        logging.WARNING,
        "Connection to MQTT server (broker:1883) failed: [Errno -5] No address associated with hostname. Retrying.",
        False,
    ),
    (
        aiomqtt.MqttError("Operation timed out"),
        logging.WARNING,
        "Connection to MQTT server (broker:1883) timed out. Retrying.",
        False,
    ),
    # The timeout of aiomqtt has a `TimeoutError` as its context, which is an `OSError` as well
    (
        timeout_error(),
        logging.WARNING,
        "Connection to MQTT server (broker:1883) timed out. Retrying.",
        False,
    ),
    # Any other error of aiomqtt is not expected
    (
        aiomqtt.MqttError("Disconnected during publish"),
        logging.ERROR,
        "Connection error. Retrying.",
        True,
    ),
    # Neither is any other exception, but the worker must not die
    (
        RuntimeError("bug"),
        logging.ERROR,
        "Error while publishing data to MQTT broker. Reconnecting.",
        True,
    ),
]


def run_writer(hosts: str = "broker") -> None:
    """Publish a single event, then close the writer."""

    async def test() -> None:
        writer = MqttWriter(hosts=hosts, username=None, password=None, number_of_workers=1)
        async with writer as queue:
            queue.put_nowait((TIMESTAMP, (event(1, topic="sensors/a"),)))
            await asyncio.wait_for(queue.join(), timeout=5)

    asyncio.run(test())


@pytest.fixture(name="sleeps")
def fixture_sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Do not wait between the connection attempts. Record the delays instead."""
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def sleep(delay: float) -> None:
        if delay:
            sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return sleeps


def get_log(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    """Get the warnings and errors logged by the MQTT endpoint."""
    return [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == "data_logger.endpoints.mqtt" and record.levelno >= logging.WARNING
    ]


@pytest.mark.parametrize(["error", "level", "message", "has_traceback"], MQTT_ERRORS)
@pytest.mark.parametrize("stage", ["connect_errors", "publish_errors"])
# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def test_mqtt_worker_reconnects_after_error(
    stage: str,
    error: BaseException,
    level: int,
    message: str,
    has_traceback: bool,
    mqtt_client: type[FakeMqttClient],
    sleeps: list[float],  # pylint: disable=unused-argument
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    The error is logged and the worker reconnects, no matter if the error is raised while connecting or publishing. The
    event is not lost.
    """
    setattr(mqtt_client, stage, [error])

    run_writer()

    assert [topic for topic, _ in mqtt_client.published] == ["sensors/a"]
    assert len(mqtt_client.hosts) == 2
    assert get_log(caplog) == [(level, message)]
    record = next(record for record in caplog.records if record.getMessage() == message)
    assert (record.exc_info is not None) == has_traceback


def test_mqtt_worker_cycles_through_hosts(
    mqtt_client: type[FakeMqttClient], sleeps: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    """The worker reconnects to the next broker after an error and waits before each reconnect. No data is lost."""
    mqtt_client.connect_errors = [error for error, *_ in MQTT_ERRORS]
    mqtt_client.publish_errors = [aiomqtt.MqttError("Disconnected during publish")]

    run_writer(hosts="broker1:1883,broker2")

    # The event survived the failed publish
    assert [topic for topic, _ in mqtt_client.published] == ["sensors/a"]
    assert mqtt_client.hosts[:4] == [("broker1", 1883), ("broker2", 1883), ("broker1", 1883), ("broker2", 1883)]
    assert len(mqtt_client.hosts) == len(MQTT_ERRORS) + 2
    assert len(sleeps) == len(MQTT_ERRORS) + 1  # A delay before each reconnect
    assert len(get_log(caplog)) == len(MQTT_ERRORS) + 1


def test_mqtt_worker_logs_connection_refused_by_real_client(caplog: pytest.LogCaptureFixture) -> None:
    """
    Test the worker with the real `aiomqtt.Client` and a port, that refuses the connection. This makes sure, that the
    exceptions raised by the fake client above are the ones raised by aiomqtt.
    """

    async def test(port: int) -> None:
        writer = MqttWriter(hosts=f"127.0.0.1:{port}", username=None, password=None, number_of_workers=1)
        async with writer as queue:
            queue.put_nowait((TIMESTAMP, (event(1, topic="sensors/a"),)))
            for _ in range(100):  # pragma: no branch
                await asyncio.sleep(0.05)
                if get_log(caplog):
                    break
            queue.join = _join_timeout  # type: ignore[method-assign]

    # A socket, that is bound, but does not listen, refuses connections and keeps the port from being used by others
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        asyncio.run(test(port))

    message = f"Connection refused by MQTT server (127.0.0.1:{port}). Retrying."
    assert get_log(caplog)[0] == (logging.WARNING, message)
    assert all(record.exc_info is None for record in caplog.records if record.getMessage() == message)


async def _join_timeout() -> None:
    raise TimeoutError()


def test_mqtt_flush_timeout_is_logged(mqtt_client: type[FakeMqttClient], caplog: pytest.LogCaptureFixture) -> None:
    """If the broker cannot be reached, the queue is not flushed. The writer gives up after 3 s."""
    mqtt_client.connect_errors = [socket_error(ConnectionRefusedError(111, "Connection refused"))] * 100

    async def test() -> None:
        writer = MqttWriter(hosts="broker", username=None, password=None, number_of_workers=1)
        async with writer as queue:
            queue.put_nowait((TIMESTAMP, (event(1, topic="sensors/a"),)))
            queue.join = _join_timeout  # type: ignore[method-assign]

    asyncio.run(test())
    assert "Timeout while flushing the MQTT writer." in caplog.text


def test_filewriter_exit_without_enter_is_a_no_op(tmp_path: Path) -> None:
    asyncio.run(Filewriter(filename=str(tmp_path / "x.csv"), descriptor="").__aexit__(None, None, None))
    assert not list(tmp_path.iterdir())


def test_filewriter_flush_timeout_is_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async def test() -> None:
        async with Filewriter(filename=str(tmp_path / "x.csv"), descriptor="") as queue:
            queue.join = _join_timeout  # type: ignore[method-assign]

    asyncio.run(test())
    assert "Timeout while flushing the file writer." in caplog.text


def test_filewriter_write_error_is_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """An item, that cannot be written, stops the writer. The error is logged on shutdown."""

    async def test() -> None:
        async with Filewriter(filename=str(tmp_path / "x.csv"), descriptor="") as queue:
            queue.put_nowait((TIMESTAMP, 42))  # type: ignore[arg-type]  # not a tuple of events

    asyncio.run(test())
    assert "Error during shutdown of the file writer" in caplog.text
