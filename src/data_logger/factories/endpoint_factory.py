"""
This file contains the logger factory, that produces loggers using the parameters given by the configurations.
"""

from data_logger.endpoints import Filewriter, MqttWriter
from data_logger.factories.generic_factory import DriverFactory

endpoint_factory = DriverFactory[Filewriter | MqttWriter]()
endpoint_factory.register(cls=Filewriter)
endpoint_factory.register(cls=MqttWriter)
