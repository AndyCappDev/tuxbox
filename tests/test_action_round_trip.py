"""Bindings must survive being saved and reloaded (#45, #72)"""

from types import SimpleNamespace

import pytest

from tuxbox.config_loader import (
    BUTTON_CODES, KEY_NAMES, LEGACY_KEY_ALIASES, REL_NAMES,
    create_button_mapping, load_profiles_from_legacy_file, parse_action,
)
from tuxbox.gui import config_writer
from tuxbox.profile_io import load_profile_from_file, save_profile_to_file

COMBINATIONS = [
    'KEY_LEFTCTRL+KEY_C',
    'KEY_LEFTCTRL+KEY_MUTE',
    'KEY_LEFTCTRL+BTN_LEFT',
    'KEY_LEFTALT+REL_WHEEL:-1',
    'KEY_LEFTCTRL+KEY_LEFTSHIFT+REL_HWHEEL:1',
]
ACTIONS = (
    list(KEY_NAMES)
    + [f'{name}:{value}' for name in REL_NAMES for value in (1, -1)]
    + COMBINATIONS
)

# Alternative names that are saved under the standard one
SAVED_AS = {'KEY_PERIOD': 'KEY_DOT'}


def write_profile(path, mappings, extra=''):
    lines = [f'{control} = {action}' for control, action in mappings.items()]
    path.write_text('[profile]\nname = test\n\n[mappings]\n' + '\n'.join(lines) + '\n' + extra)


def saved_lines(path):
    return path.read_text().splitlines()


@pytest.mark.parametrize('action', ACTIONS)
def test_profile_file_keeps_action(tmp_path, action):
    """Save twice: in #72 the first save wrote a bad name, the second lost it"""
    path = tmp_path / 'test.profile'
    write_profile(path, {'side': action, 'knob_cw': action})
    original = load_profile_from_file(path).mapping
    assert original[bytes([BUTTON_CODES['side'][0]])]

    expected = SAVED_AS.get(action, action)
    for _ in range(2):
        assert save_profile_to_file(load_profile_from_file(path), path)
        assert f'side = {expected}' in saved_lines(path)
        assert f'knob_cw = {expected}' in saved_lines(path)
        assert load_profile_from_file(path).mapping == original


@pytest.mark.parametrize('action', ACTIONS)
def test_events_to_action_string_keeps_action(action):
    press, release = create_button_mapping(action)
    expected = SAVED_AS.get(action, action)
    assert config_writer.events_to_action_string(press) == expected
    # Rotary controls keep their press and release events together
    assert config_writer.events_to_action_string(press + release) == expected


@pytest.mark.parametrize('action', ACTIONS)
def test_main_window_keeps_action(action):
    """The action handed to the editor when a control is selected"""
    from tuxbox.gui.main_window import TuxBoxConfigWindow

    profile = SimpleNamespace(
        mapping={bytes([BUTTON_CODES['side'][0]]): parse_action(action)},
        modifier_buttons=set(),
    )
    window = SimpleNamespace(modified_mappings={}, current_profile=profile)
    result = TuxBoxConfigWindow._get_raw_action_string(window, 'side')
    assert result == SAVED_AS.get(action, action)


def test_adding_legacy_profile_keeps_actions(tmp_path, monkeypatch):
    """Add a profile to an old single-file config"""
    path = tmp_path / 'mappings.conf'
    actions = dict(zip(
        ['side', 'top', 'c1', 'knob_cw', 'knob_ccw'], COMBINATIONS))
    path.write_text('[profile:original]\n' + ''.join(
        f'{control} = {action}\n' for control, action in actions.items()))
    monkeypatch.setattr(config_writer, '_using_new_format', lambda: False)
    monkeypatch.setattr(config_writer, 'get_config_path', lambda: str(path))

    profile = load_profiles_from_legacy_file(str(path))[0]
    profile.name = 'copy'
    assert config_writer.create_new_profile(profile)

    original, copy = load_profiles_from_legacy_file(str(path))
    assert copy.name == 'copy'
    assert copy.mapping == original.mapping


@pytest.mark.parametrize('old, new', LEGACY_KEY_ALIASES.items())
def test_profile_file_repairs_old_names(tmp_path, old, new):
    path = tmp_path / 'test.profile'
    write_profile(
        path,
        {'side': old, 'top': f'KEY_LEFTCTRL + {old}', 'c1.double': old},
        f'\n[modifiers]\ntall = modifier\ntall.base_action = {old}\n'
        f'tall.c2 = KEY_LEFTSHIFT+{old}\n',
    )
    profile = load_profile_from_file(path)
    assert profile.mapping[bytes([BUTTON_CODES['side'][0]])] == parse_action(new)
    assert profile.double_press_actions == {'c1': new}
    assert profile.modifier_base_actions == {'tall': new}
    assert profile.modifier_mappings == {('tall', 'c2'): f'KEY_LEFTSHIFT+{new}'}

    assert save_profile_to_file(profile, path)
    lines = saved_lines(path)
    for line in (f'side = {new}', f'top = KEY_LEFTCTRL+{new}', f'c1.double = {new}',
                 f'tall.base_action = {new}', f'tall.c2 = KEY_LEFTSHIFT+{new}'):
        assert line in lines
    assert old not in path.read_text()


@pytest.mark.parametrize('old, new', LEGACY_KEY_ALIASES.items())
def test_legacy_config_accepts_old_names(tmp_path, old, new):
    path = tmp_path / 'mappings.conf'
    path.write_text(
        f'[profile:default]\nside = {old}\ntall = modifier\n'
        f'tall.base_action = {old}\ntall.c2 = KEY_LEFTSHIFT+{old}\n')
    profile = load_profiles_from_legacy_file(str(path))[0]
    assert profile.mapping[bytes([BUTTON_CODES['side'][0]])] == parse_action(new)
    assert profile.modifier_base_actions == {'tall': new}
    assert profile.modifier_mappings == {('tall', 'c2'): f'KEY_LEFTSHIFT+{new}'}


def test_editor_special_keys_can_be_loaded():
    """Every key in the editor's list must be saved under a name TuxBox loads"""
    from tuxbox.gui.control_editor import _EVDEV_CODE_TO_NAME, SPECIAL_KEYS

    for label, code in SPECIAL_KEYS.items():
        if code is not None:
            name = _EVDEV_CODE_TO_NAME.get(code)
            assert KEY_NAMES.get(name) == code, f'{label} is saved as {name}'


@pytest.mark.parametrize('action', [
    'KEY_A', 'KEY_MUTE', 'BTN_LEFT', 'BTN_RIGHT', 'BTN_MIDDLE', 'REL_WHEEL:1',
] + COMBINATIONS)
def test_editor_keeps_action(qapp, action):
    from tuxbox.gui.control_editor import ControlEditor

    editor = ControlEditor()
    editor._parse_and_populate(action)
    assert editor._build_action_string() == action
