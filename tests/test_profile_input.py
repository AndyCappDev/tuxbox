"""Regression coverage for profile activation and press-time input bindings."""
from unittest.mock import Mock

from evdev import ecodes as e
from evdev.uinput import UInputError
import pytest

from input_helpers import send, start_with_combo

from tuxbox.config_loader import BUTTON_CODES, Profile, create_button_mapping, parse_action


@pytest.mark.parametrize('transport', ['ble', 'usb'])
def test_default_profile_combo_works_at_startup(monkeypatch, tmp_path, transport, caplog):
    with caplog.at_level('DEBUG'):
        controller = start_with_combo(monkeypatch, tmp_path, transport, 'KEY_B')
    controller.write.assert_called_with(e.EV_KEY, e.KEY_B, 1)
    assert 'Modifier side PRESSED' in caplog.text
    assert 'Combo: side.c1 -> KEY_B:PRESS' in caplog.text


def test_reload_releases_held_modifier_before_loading_new_bindings(driver, monkeypatch):
    driver.modifier_buttons = {'side'}
    driver.modifier_base_actions = {'side': parse_action('KEY_LEFTCTRL')}
    send(driver, 'side')

    controller = driver.controller
    replacement = Profile('test', mapping={}, capabilities={}, modifier_buttons={'side'})
    monkeypatch.setattr('tuxbox.device_base.load_profiles', lambda _: [replacement])
    driver.reload_config_mappings()
    controller.write.assert_called_with(e.EV_KEY, e.KEY_LEFTCTRL, 0)
    send(driver, 'side')
    send(driver, 'side', False)


@pytest.mark.parametrize('on_release', [False, True])
def test_late_modifier_does_not_steal_release(driver, on_release):
    driver.modifier_buttons = {'side'}
    driver.modifier_mappings = {('side', 'c1'): parse_action('KEY_B')}
    if on_release:
        driver.current_profile.on_release_controls.add('c1')
    driver.mapping = {bytes([code]): events for code, events in
                      zip(BUTTON_CODES['c1'], create_button_mapping('KEY_A'))}

    send(driver, 'c1')
    send(driver, 'side')
    send(driver, 'c1', False)
    driver.controller.write.assert_called_with(e.EV_KEY, e.KEY_A, 0)
    assert [call.args for call in driver.controller.write.call_args_list] == [
        (e.EV_KEY, e.KEY_A, 1), (e.EV_KEY, e.KEY_A, 0),
    ]


@pytest.mark.parametrize('modifier_released_first', [False, True])
@pytest.mark.parametrize('on_release', [False, True])
def test_button_combo_scrolls_once(driver, on_release, modifier_released_first):
    driver.modifier_buttons = {'side'}
    driver.modifier_mappings = {('side', 'c1'): parse_action('KEY_LEFTCTRL+REL_WHEEL:1')}
    if on_release:
        driver.current_profile.on_release_controls.add('c1')

    send(driver, 'side')
    send(driver, 'c1')
    for control in ('side', 'c1') if modifier_released_first else ('c1', 'side'):
        send(driver, control, False)
    assert [call.args for call in driver.controller.write.call_args_list] == [
        (e.EV_KEY, e.KEY_LEFTCTRL, 1), (e.EV_REL, e.REL_WHEEL, 1), (e.EV_KEY, e.KEY_LEFTCTRL, 0),
    ]


@pytest.mark.parametrize('on_release', [False, True])
def test_keyboard_double_press_releases_both_keys(driver, on_release):
    driver.current_profile.double_press_actions = {'c1': 'KEY_B'}
    if on_release:
        driver.current_profile.on_release_controls.add('c1')
    driver.mapping = {bytes([code]): events for code, events in
                      zip(BUTTON_CODES['c1'], create_button_mapping('KEY_A'))}
    for _ in range(2):
        send(driver, 'c1')
        send(driver, 'c1', False)
    assert [call.args for call in driver.controller.write.call_args_list] == [
        (e.EV_KEY, key, value) for key in (e.KEY_A, e.KEY_B) for value in (1, 0)
    ]


@pytest.mark.parametrize('error', [OSError, UInputError])
def test_failed_virtual_device_replacement_keeps_active_profile(driver, monkeypatch, error):
    monkeypatch.setattr('tuxbox.device_base.UInput', Mock(side_effect=error('open failed')))
    controller = driver.controller
    active = driver.current_profile

    driver.switch_profile(Profile('replacement', capabilities={e.EV_KEY: [e.KEY_A]}))

    assert driver.current_profile is active
    assert driver.controller is controller
    controller.close.assert_not_called()


@pytest.mark.parametrize('empty', [True, False])
def test_failed_reload_preserves_configuration(driver, monkeypatch, empty):
    original = driver.profiles = [driver.current_profile]
    delay = driver._global_modifier_delay
    ctrl = parse_action('KEY_LEFTCTRL')
    replacement = Profile('test', mapping={}, capabilities={e.EV_KEY: [e.KEY_B]})
    monkeypatch.setattr('tuxbox.device_base.load_device_config',
                        lambda _: {'ctrl_key': 'right', 'modifier_delay': 65})
    monkeypatch.setattr('tuxbox.device_base.load_profiles', lambda _: [] if empty else [replacement])
    monkeypatch.setattr('tuxbox.device_base.UInput', Mock(side_effect=UInputError('open failed')))

    driver.reload_config_mappings()

    assert driver.profiles is original
    assert driver.current_profile is original[0]
    assert driver._global_modifier_delay == delay
    assert parse_action('KEY_LEFTCTRL') == ctrl
