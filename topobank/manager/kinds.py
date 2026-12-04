"""Kinds of measurement and their adapters: `topobank_file_processing.kinds`.

The module moved to the Django-free package `topobank_file_processing`. This
name is kept for the code that imports it from here, and is that very module.
"""

import sys

from topobank_file_processing import kinds

sys.modules[__name__] = kinds
