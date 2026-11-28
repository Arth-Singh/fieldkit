"""fieldkit: a toolkit for embedded AI safety assessments.

The core is one event store. Adapters turn the logs of a given agent setup into canonical
records, and assessment modules run on those records.
"""

from importlib.metadata import version

__version__ = version("fieldkit")
