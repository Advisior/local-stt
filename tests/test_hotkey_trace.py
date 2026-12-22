"""Raw hotkey trace stays off unless switched on (#90)."""

import logging
import os
import tempfile
import unittest
from unittest import mock

from claude_stt import hotkey_darwin


class HotkeyTraceSwitchTests(unittest.TestCase):
    def setUp(self):
        self._level = hotkey_darwin._raw.level
        self._root = logging.getLogger().level

    def tearDown(self):
        hotkey_darwin._raw.setLevel(self._level)
        logging.getLogger().setLevel(self._root)

    def test_given_root_at_debug_and_no_switch_then_trace_is_off(self):
        """Given --log-level DEBUG and no env or flag file, then raw events are not logged."""
        logging.getLogger().setLevel(logging.DEBUG)
        with tempfile.TemporaryDirectory() as cfg, mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(hotkey_darwin.configure_trace(cfg))
        self.assertFalse(hotkey_darwin._raw.isEnabledFor(logging.DEBUG))

    def test_given_the_flag_file_then_trace_is_on(self):
        """Given the hotkey-trace file in the config dir, then raw events are logged at debug."""
        with tempfile.TemporaryDirectory() as cfg, mock.patch.dict(os.environ, {}, clear=True):
            open(os.path.join(cfg, hotkey_darwin.TRACE_FLAG_FILE), "w").close()
            self.assertTrue(hotkey_darwin.configure_trace(cfg))
        self.assertTrue(hotkey_darwin._raw.isEnabledFor(logging.DEBUG))


if __name__ == "__main__":
    unittest.main()
