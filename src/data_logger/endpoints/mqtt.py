"""
MQTT endpoint to push data to an MQTT broker
"""

from __future__ import annotations

import asyncio
import datetime
import itertools
import logging
import re
from types import TracebackType
from typing import cast

import aiomqtt
import simplejson as json
from paho.mqtt.client import convert_connack_rc_to_reason_code, error_string
from paho.mqtt.enums import ConnackCode
from paho.mqtt.reasoncodes import ReasonCode
from pydantic import BaseModel, field_validator

from data_logger.logger.logger import DataEvent

# A regular expression to match a hostname with an optional port.
# It adheres to RFC 1035 (https://www.rfc-editor.org/rfc/rfc1035) and matches ports
# between 0-65535.
HOSTNAME_REGEX = (
    r"^((?=.{1,255}$)[0-9A-Za-z](?:(?:[0-9A-Za-z]|-){0,61}[0-9A-Za-z])?(?:\.[0-9A-Za-z](?:(?:["
    r"0-9A-Za-z]|-){0,61}[0-9A-Za-z])?)*\.?)(?:\:([0-9]{1,4}|[1-5][0-9]{4}|6[0-4][0-9]{3}|65[0-4][0-9]{"
    r"2}|655[0-2][0-9]|6553[0-5]))?$"
)


class MQTTParams(BaseModel):
    """
    Parameters used to connect to the MQTT broker.

    Parameters
    ----------
    hosts: List of Tuple of str and int
        A list of host:port tuples. The list contains the servers of a cluster. If no port is provided it defaults to
        1883. If port number 0 is provided the default value of 1883 is used.
    username: str or None
        The username used for authentication. Set to None if no username is required
    password: str or None
        The password used for authentication. Set to None if no username is required
    """

    hosts: list[tuple[str, int]]
    username: str | None
    password: str | None

    @field_validator("hosts", mode="before")
    @classmethod
    def ensure_list_of_hosts(cls, value: str | list[str]) -> list[tuple[str, int]]:
        """
        Parse the list of MQTT brokers.

        Parameters
        ----------
        value: str or list of str
            Either a single hostname:port string, a comma separated list of hostname:port strings or a (YAML) list of
            hostname:port strings.

        Returns
        -------
        list of tuple of str and int
            A list of (hostname, port) tuples.
        """
        hosts = value.split(",") if isinstance(value, str) else [str(host) for host in value]
        if not hosts:
            raise ValueError("No MQTT host given.")
        result = []
        for host in hosts:
            host = host.strip()
            match = re.search(HOSTNAME_REGEX, host)
            if match is None:
                raise ValueError(f"'{value}' is not a valid hostname or list of hostnames.")
            result.append(
                (
                    match.group(1),
                    int(match.group(2)) if match.group(2) and not match.group(2) == "0" else 1883,
                )
            )
        return result


class MqttWriter:
    """
    Consumer takes data and writes it to an MQTT broker as JSON dict.
    """

    @classmethod
    def driver(cls) -> str:
        """
        Returns
        -------
        str
            The driver that identifies it to the factory
        """
        return "mqtt"

    def __init__(
        self, hosts: str | list[str], username: str | None, password: str | None, number_of_workers: int = 5
    ) -> None:
        # Validate the raw configuration. The validator converts the hosts to (hostname, port) tuples.
        self.__mqtt_params = MQTTParams.model_validate({"hosts": hosts, "username": username, "password": password})
        self.__number_of_workers = int(number_of_workers)
        self.__write_queue: asyncio.Queue[tuple[datetime.datetime, tuple[DataEvent, ...]]] = asyncio.Queue()
        self.__running_tasks: set[asyncio.Task[None]] = set()
        self.__logger = logging.getLogger(__name__)

    @staticmethod
    def _convert_to_json(timestamp: datetime.datetime, event: DataEvent) -> tuple[str, str]:
        """
        Convert an event to a (topic, JSON payload) tuple.

        Raises
        ------
        ValueError
            If the topic is not a valid MQTT topic to publish to. Publishing to it would fail every time.
        TypeError
            If the value cannot be serialized
        """
        if not event.topic or "#" in event.topic or "+" in event.topic:
            raise ValueError(f"Invalid MQTT topic '{event.topic}'. Is the 'base_topic' of the device configured?")
        payload = {
            "timestamp": timestamp.timestamp(),
            "uuid": str(event.sender),
            "sid": event.sid,
            "value": event.value,
            "unit": event.unit,
        }
        return event.topic, json.dumps(payload, use_decimal=True)

    def _convert_events(self, timestamp: datetime.datetime, events: tuple[DataEvent, ...]) -> list[tuple[str, str]]:
        """
        Convert the events to (topic, payload) tuples. Events, that cannot be published are logged and dropped, so they
        do not block the queue.
        """
        payloads = []
        for event in events:
            try:
                payloads.append(self._convert_to_json(timestamp, event))
            except (TypeError, ValueError) as exc:
                self.__logger.error("Dropping event %r: %s", event, exc)
        return payloads

    @staticmethod
    def _calculate_timeout(last_reconnect_attempt: float, reconnect_interval: float) -> float:
        """
        Calculates the time to wait between reconnect attempts.
        Parameters
        ----------
        last_reconnect_attempt: A timestamp in seconds
        reconnect_interval: The reconnect interval in seconds

        Returns
        -------
        float
            The number of seconds to wait. This is a number greater than 0.
        """
        return max(
            0.0,
            reconnect_interval - (asyncio.get_running_loop().time() - last_reconnect_attempt),
        )

    async def _consumer(self, reconnect_interval: int = 5) -> None:  # pylint: disable=too-many-branches,too-many-locals
        """
        Pushes the data from the input queue to the MQTT broker. It will make sure,
        that no data is lost if the MQTT broker disconnects.

        Parameters
        ----------
        reconnect_interval: int, default=5
            The time in seconds to wait between connection attempts.
        """
        item: tuple[datetime.datetime, tuple[DataEvent, ...]] | None = None
        last_reconnect_attempt = asyncio.get_running_loop().time() - reconnect_interval
        for hostname, port in itertools.cycle(self.__mqtt_params.hosts):  # pragma: no branch  # An endless loop
            # Wait for at least reconnect_interval before connecting again
            timeout = self._calculate_timeout(last_reconnect_attempt, reconnect_interval)
            if round(timeout) > 0:  # Do not print '0 s' as this is confusing, Waiting for less than a second is OK.
                self.__logger.info("Delaying reconnect by %.0f s.", timeout)
            await asyncio.sleep(timeout)
            last_reconnect_attempt = asyncio.get_running_loop().time()
            try:
                self.__logger.info("Connecting worker to MQTT broker at '%s:%i'.", hostname, port)
                async with aiomqtt.Client(
                    hostname=hostname,
                    port=port,
                    **self.__mqtt_params.model_dump(exclude={"hosts"}),
                ) as mqtt_client:
                    self.__logger.info("Successfully connected worker to MQTT broker at '%s:%i'.", hostname, port)
                    while "queue not done":
                        if item is None:
                            # only get new data if we have pushed everything to the broker
                            item = await self.__write_queue.get()
                        timestamp, events = item
                        for topic, payload in self._convert_events(timestamp, events):
                            await mqtt_client.publish(topic, payload=payload, qos=2)
                        item = None  # Get a new event to publish
                        self.__write_queue.task_done()
            except aiomqtt.exceptions.MqttConnectError as exc:
                # The broker answered, but rejected the connection. paho-mqtt reports the reason as a ReasonCode for all
                # versions of the MQTT protocol, aiomqtt accepts the return code of an MQTT 3.1.1 CONNACK (int) as well.
                reason = (
                    exc.rc
                    if isinstance(exc.rc, ReasonCode)
                    else convert_connack_rc_to_reason_code(cast(ConnackCode, exc.rc))  # Any unknown int is accepted
                )
                # This is most likely an error of the configuration, so tell the user where to look. Do not log the
                # credentials.
                is_login_error = reason.getName() in ("Bad user name or password", "Not authorized")
                self.__logger.error(
                    "MQTT server (%s:%i) rejected the connection: %s (code %i).%s Retrying.",
                    hostname,
                    port,
                    reason.getName(),
                    exc.rc.value if isinstance(exc.rc, ReasonCode) else exc.rc,
                    " Check the username and password of the MQTT endpoint." if is_login_error else "",
                )
            except aiomqtt.MqttCodeError as exc:
                # A call of the client failed, which is client.publish() here. paho-mqtt reports an MQTTErrorCode (int),
                # e.g. 4 (MQTT_ERR_NO_CONN), if the connection is gone when publishing. aiomqtt accepts a ReasonCode or
                # None as well.
                code = exc.rc
                if isinstance(code, ReasonCode):
                    error = f"{code.getName()} (code {code.value})"
                elif code is None:
                    error = "Unknown error"
                else:
                    error = f"{error_string(code).rstrip('.')} (code {int(code)})"
                self.__logger.error("MQTT server (%s:%i) error: %s. Reconnecting.", hostname, port, error)
            except aiomqtt.MqttError as exc:
                # aiomqtt converts the OSError raised when opening the socket to an MqttError (raise ... from None),
                # which only has the message of the OSError. The OSError itself is still available as its context.
                if isinstance(exc.__context__, ConnectionRefusedError):
                    self.__logger.warning(
                        "Connection refused by MQTT server (%s:%i). Retrying.",
                        hostname,
                        port,
                    )
                elif str(exc) == "Operation timed out":
                    # Raised by aiomqtt if the broker does not answer in time, e.g. when connecting or publishing
                    self.__logger.warning(
                        "Connection to MQTT server (%s:%i) timed out. Retrying.",
                        hostname,
                        port,
                    )
                elif isinstance(exc.__context__, OSError):
                    # Any other error of the socket, e.g. the hostname cannot be resolved or there is no route to the
                    # host. This must be tested after the timeout, because its context is a TimeoutError (an OSError).
                    self.__logger.warning(
                        "Connection to MQTT server (%s:%i) failed: %s. Retrying.",
                        hostname,
                        port,
                        exc,
                    )
                else:
                    self.__logger.exception("Connection error. Retrying.")
            except Exception:  # pylint: disable=broad-except
                # Catch all exceptions, log them, then try to restart the worker.
                self.__logger.exception("Error while publishing data to MQTT broker. Reconnecting.")

    async def __aenter__(self) -> asyncio.Queue[tuple[datetime.datetime, tuple[DataEvent, ...]]]:
        self.__logger.info("Initializing MQTT writer")

        consumers = {asyncio.create_task(self._consumer()) for _ in range(self.__number_of_workers)}
        self.__running_tasks.update(consumers)

        return self.__write_queue

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            await asyncio.wait_for(self.__write_queue.join(), timeout=3)
        except asyncio.TimeoutError:
            self.__logger.error("Timeout while flushing the MQTT writer.")

        # Stop running tasks and wait for them, so they are not destroyed while pending
        for task in self.__running_tasks:
            task.cancel()
        await asyncio.gather(*self.__running_tasks, return_exceptions=True)
        self.__running_tasks.clear()
        self.__logger.info("MQTT endpoint at '%s' closed.", self.__mqtt_params.hosts)
