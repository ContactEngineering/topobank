"""Processing steps: `topobank_file_processing.steps`.

The module moved to the Django-free package `topobank_file_processing`. This
name is kept for the code that imports it from here, and is that very module.
"""

import sys

from topobank_file_processing import steps

sys.modules[__name__] = steps
