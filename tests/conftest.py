"""Test setup. This runs before any test module imports TuxBox.

Set TUXBOX_TEST_ECODES=runtime to test with evdev.ecodes_runtime in place of
the evdev.ecodes module generated when evdev is installed. The two list names
that share a code in different orders, so a bad lookup can break Left Click with
one and Mute with the other (#72). Run the tests with both.
"""

import os
import sys
import tempfile
from importlib.metadata import version

import pytest

# TuxBox can migrate ~/.config the first time it looks up its config directory,
# so never let the tests see the real one
_home = tempfile.TemporaryDirectory(prefix='tuxbox-tests-')
os.environ['HOME'] = _home.name
os.environ['XDG_CONFIG_HOME'] = os.path.join(_home.name, '.config')
os.environ.pop('SUDO_USER', None)

# No display needed for the GUI tests
os.environ['QT_QPA_PLATFORM'] = 'offscreen'

_ecodes_choice = os.environ.get('TUXBOX_TEST_ECODES', 'default')
if _ecodes_choice == 'runtime':
    import evdev
    import evdev.ecodes_runtime

    sys.modules['evdev.ecodes'] = evdev.ecodes_runtime
    evdev.ecodes = evdev.ecodes_runtime
elif _ecodes_choice != 'default':
    raise pytest.UsageError("TUXBOX_TEST_ECODES must be 'default' or 'runtime'")


def pytest_report_header(config):
    from evdev import ecodes
    return f"evdev {version('evdev')}, using {ecodes.__name__}"


@pytest.fixture(scope='session')
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])
