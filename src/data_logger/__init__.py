"""
A data logger for lab instruments. It reads GPIB, serial, Ethernet and Tinkerforge instruments and writes their data
to CSV files or an MQTT broker.
"""

from data_logger._version import __version__

__all__ = ["__version__"]
