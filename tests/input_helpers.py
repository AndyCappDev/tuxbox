"""Feed controller input to a test driver without physical hardware."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from tuxbox.config_loader import BUTTON_CODES, Profile


def send(driver, control, press=True):
    driver.process_button_code(bytearray([BUTTON_CODES[control][0 if press else 1]]))


def start_with_combo(monkeypatch, tmp_path, transport, action):
    from tuxbox import device_ble, device_usb

    port = tmp_path / 'port'
    port.touch()
    options = {'pidfile': str(tmp_path / 'pid')}
    if transport == 'ble':
        module, device_type = device_ble, device_ble.TuxBoxBLE
    else:
        module, device_type = device_usb, device_usb.TuxBoxUSB
        options['port'] = str(port)

    profile = Profile('default', mapping={}, capabilities={}, modifier_buttons={'side'},
                      modifier_mappings={('side', 'c1'): action})
    monkeypatch.setattr(module, 'load_profiles', lambda _: [profile])
    monkeypatch.setattr(module, 'WindowMonitor', lambda: SimpleNamespace(compositor=None))
    monkeypatch.setattr('tuxbox.device_base.GracefulKiller',
                        lambda: SimpleNamespace(kill_now=False, reload_config=False))
    controller = Mock()
    monkeypatch.setattr('tuxbox.device_base.UInput', Mock(return_value=controller))
    device = device_type(**options)

    async def run_connection():
        send(device, 'side')
        send(device, 'c1')
        return False

    device.run_connection = run_connection
    device.disconnect = AsyncMock()
    asyncio.run(device.start())
    return controller
