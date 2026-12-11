"""Set safe test-only API credentials before application modules are imported."""

import os

os.environ["API_KEYS"] = "test-client=Test_API_Key_0123456789_abcdefghijklmnopqrstuvwxyz"
