# Repository Coverage

[Full report](https://htmlpreview.github.io/?https://github.com/PatrickBaus/data_logger/blob/python-coverage-comment-action-data/htmlcov/index.html)

| Name                                                 |    Stmts |     Miss |   Branch |   BrPart |    Cover |   Missing |
|----------------------------------------------------- | -------: | -------: | -------: | -------: | -------: | --------: |
| src/data\_logger/\_\_init\_\_.py                     |        2 |        0 |        0 |        0 |     100% |           |
| src/data\_logger/\_\_main\_\_.py                     |        1 |        0 |        0 |        0 |     100% |           |
| src/data\_logger/daemon.py                           |      174 |        0 |       26 |        0 |     100% |           |
| src/data\_logger/devices/\_\_init\_\_.py             |        9 |        0 |        0 |        0 |     100% |           |
| src/data\_logger/devices/coherent.py                 |       44 |        0 |        0 |        0 |     100% |           |
| src/data\_logger/devices/connections/\_\_init\_\_.py |        6 |        0 |        0 |        0 |     100% |           |
| src/data\_logger/devices/connections/base.py         |       76 |        0 |       14 |        0 |     100% |           |
| src/data\_logger/devices/connections/ethernet.py     |       48 |        0 |        0 |        0 |     100% |           |
| src/data\_logger/devices/connections/gpib.py         |       29 |        0 |        0 |        0 |     100% |           |
| src/data\_logger/devices/connections/prologix.py     |       33 |        0 |        0 |        0 |     100% |           |
| src/data\_logger/devices/connections/serial.py       |       73 |        0 |       18 |        0 |     100% |           |
| src/data\_logger/devices/e\_plus\_e.py               |       41 |        0 |        0 |        0 |     100% |           |
| src/data\_logger/devices/errors.py                   |        1 |        0 |        0 |        0 |     100% |           |
| src/data\_logger/devices/fluke.py                    |      158 |        0 |       12 |        0 |     100% |           |
| src/data\_logger/devices/generic\_i2c.py             |       35 |        0 |        0 |        0 |     100% |           |
| src/data\_logger/devices/ilx.py                      |       94 |        0 |        4 |        0 |     100% |           |
| src/data\_logger/devices/keithley.py                 |      115 |        0 |        6 |        0 |     100% |           |
| src/data\_logger/devices/keysight.py                 |      131 |        0 |        2 |        0 |     100% |           |
| src/data\_logger/endpoints/\_\_init\_\_.py           |        3 |        0 |        0 |        0 |     100% |           |
| src/data\_logger/endpoints/filewriter.py             |       66 |        0 |       14 |        0 |     100% |           |
| src/data\_logger/endpoints/mqtt.py                   |      119 |        0 |       30 |        0 |     100% |           |
| src/data\_logger/errors.py                           |        4 |        0 |        0 |        0 |     100% |           |
| src/data\_logger/factories/\_\_init\_\_.py           |        3 |        0 |        0 |        0 |     100% |           |
| src/data\_logger/factories/device\_factory.py        |       17 |        0 |        0 |        0 |     100% |           |
| src/data\_logger/factories/endpoint\_factory.py      |        5 |        0 |        0 |        0 |     100% |           |
| src/data\_logger/factories/generic\_factory.py       |       17 |        0 |        0 |        0 |     100% |           |
| src/data\_logger/logger/\_\_init\_\_.py              |        2 |        0 |        0 |        0 |     100% |           |
| src/data\_logger/logger/logger.py                    |      362 |        0 |       32 |        0 |     100% |           |
| **TOTAL**                                            | **1668** |    **0** |  **158** |    **0** | **100%** |           |


## Setup coverage badge

Below are examples of the badges you can use in your main branch `README` file.

### Direct image

[![Coverage badge](https://raw.githubusercontent.com/PatrickBaus/data_logger/python-coverage-comment-action-data/badge.svg)](https://htmlpreview.github.io/?https://github.com/PatrickBaus/data_logger/blob/python-coverage-comment-action-data/htmlcov/index.html)

This is the one to use if your repository is private or if you don't want to customize anything.

### [Shields.io](https://shields.io) Json Endpoint

[![Coverage badge](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/PatrickBaus/data_logger/python-coverage-comment-action-data/endpoint.json)](https://htmlpreview.github.io/?https://github.com/PatrickBaus/data_logger/blob/python-coverage-comment-action-data/htmlcov/index.html)

Using this one will allow you to [customize](https://shields.io/endpoint) the look of your badge.
It won't work with private repositories. It won't be refreshed more than once per five minutes.

### [Shields.io](https://shields.io) Dynamic Badge

[![Coverage badge](https://img.shields.io/badge/dynamic/json?color=brightgreen&label=coverage&query=%24.message&url=https%3A%2F%2Fraw.githubusercontent.com%2FPatrickBaus%2Fdata_logger%2Fpython-coverage-comment-action-data%2Fendpoint.json)](https://htmlpreview.github.io/?https://github.com/PatrickBaus/data_logger/blob/python-coverage-comment-action-data/htmlcov/index.html)

This one will always be the same color. It won't work for private repos. I'm not even sure why we included it.

## What is that?

This branch is part of the
[python-coverage-comment-action](https://github.com/marketplace/actions/python-coverage-comment)
GitHub Action. All the files in this branch are automatically generated and may be
overwritten at any moment.