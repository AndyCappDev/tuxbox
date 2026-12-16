"""Script actions never reach uinput or repeat on button release."""
import json
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from input_helpers import send, start_with_combo
from tuxbox import command_action
from tuxbox.command_action import COMMAND_EVENT, CommandRunner, format_command, parse_command
from tuxbox.config_loader import (
    BUTTON_CODES, Profile, create_button_mapping, events_to_action_string, parse_action,
)
from tuxbox.profile_io import load_profile_from_file, save_profile_to_file

ARGV = ('/tmp/a script', 'a+b', ' # literal', '100%', 'quote"', '$HOME', 'λ')
ACTION = format_command(ARGV)


@pytest.mark.parametrize('text', ['COMMAND:[]', 'COMMAND:{}', 'COMMAND:[1]',
                                  'COMMAND:[""]', 'COMMAND:["a", null]',
                                  'COMMAND:["a\\u0000"]', 'COMMAND:broken'])
def test_invalid_commands_are_inert(text):
    assert parse_action(text) == []


def test_command_roundtrip(tmp_path):
    assert parse_command(ACTION) == ARGV
    press, release = create_button_mapping(ACTION)
    assert press == [(COMMAND_EVENT, ARGV, 1)]
    assert release == []
    assert events_to_action_string(press) == ACTION
    path = tmp_path / 'test.profile'
    path.write_text('[profile]\nname=test\n[mappings]\nc1=' + ACTION + '\nknob_cw=' + ACTION + '\n')
    original = load_profile_from_file(path).mapping
    for _ in range(2):
        assert save_profile_to_file(load_profile_from_file(path), path)
        assert load_profile_from_file(path).mapping == original


@pytest.mark.parametrize('control', ['c1', 'knob_cw'])
def test_press_once_release_never_launches(driver, monkeypatch, control):
    launch = Mock()
    monkeypatch.setattr('tuxbox.device_base.command_runner.launch', launch)
    press, release = create_button_mapping(ACTION)
    driver.mapping = {bytes([BUTTON_CODES[control][0]]): press,
                      bytes([BUTTON_CODES[control][1]]): release}
    send(driver, control)
    send(driver, control, False)
    launch.assert_called_once_with(ARGV)
    assert not driver.controller.write.called


def test_combo_does_not_launch_again_on_release(driver, monkeypatch):
    launch = Mock()
    monkeypatch.setattr('tuxbox.device_base.command_runner.launch', launch)
    driver.modifier_buttons = {'side'}
    driver.modifier_mappings = {('side', 'c1'): parse_action(ACTION)}
    send(driver, 'side')
    send(driver, 'c1')
    send(driver, 'side', False)
    send(driver, 'c1', False)
    launch.assert_called_once_with(ARGV)
    assert not driver.controller.write.called


@pytest.mark.parametrize('transport', ['ble', 'usb'])
def test_default_profile_command_combo_works_at_startup(monkeypatch, tmp_path, transport, caplog):
    launch = Mock()
    monkeypatch.setattr('tuxbox.device_base.command_runner.launch', launch)
    with caplog.at_level('DEBUG'):
        start_with_combo(monkeypatch, tmp_path, transport, ACTION)
    launch.assert_called_once_with(ARGV)
    assert 'Modifier side PRESSED' in caplog.text
    assert 'Combo: side.c1 -> <command>' in caplog.text
    assert all(arg not in caplog.text for arg in (ARGV[0], ARGV[2], ARGV[5]))


@pytest.fixture(autouse=True)
def no_systemd(monkeypatch):
    monkeypatch.setattr(command_action, 'which', lambda *args, **kwargs: None)


def test_launch_limit_covers_startup_only(monkeypatch):
    starting = threading.Event()
    started = threading.Event()
    reaping = threading.Event()
    finished = threading.Event()
    first, second = Mock(), Mock()
    second.wait.return_value = 0

    def wait():
        reaping.set()
        assert finished.wait(3)
        return 0

    first.wait.side_effect = wait

    def launch(*args, **kwargs):
        if popen.call_count == 1:
            starting.set()
            assert started.wait(3)
            return first
        return second

    popen = Mock(side_effect=launch)
    monkeypatch.setattr(command_action.subprocess, 'Popen', popen)
    runner = CommandRunner(limit=1)
    worker = runner.launch(ARGV)
    try:
        assert starting.wait(1)
        assert runner.launch(ARGV) is None
        started.set()
        assert reaping.wait(1)
        later = runner.launch(ARGV)
        assert later is not None
        later.join(1)
        second.wait.assert_called_once_with()
        assert popen.call_args.kwargs['shell'] is False
        assert popen.call_args.args == (ARGV,)
    finally:
        started.set()
        finished.set()
        worker.join(3)
    assert not worker.is_alive()


def test_missing_program_does_not_consume_slot(caplog):
    runner = CommandRunner(limit=1)
    for _ in range(2):
        worker = runner.launch(('/definitely-not-a-real-executable',))
        worker.join(3)
        assert not worker.is_alive()
    assert 'Could not run command executable' in caplog.text


def test_real_child_receives_literal_arguments(tmp_path):
    result = tmp_path / 'result'
    runner = CommandRunner()
    code = 'import pathlib,sys; pathlib.Path(sys.argv[1]).write_text(sys.argv[2])'
    worker = runner.launch((sys.executable, '-c', code, str(result), '$HOME; echo nope'))
    worker.join(3)
    assert not worker.is_alive()
    assert result.read_text() == '$HOME; echo nope'


@pytest.mark.parametrize('scope_starts', [False, True])
def test_scope_fallback_preserves_argv_and_does_not_retry_failed_apps(
        tmp_path, monkeypatch, caplog, scope_starts):
    # Stand in for systemd-run so the real Python scope launcher and subprocess
    # handoff are exercised even without a user manager.
    fake = tmp_path / 'systemd-run'
    invocation = tmp_path / 'scope-invocation'
    fake.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        f"open({str(invocation)!r}, 'w').write(' '.join(sys.argv[1:4]))\n"
        f"if {scope_starts!r}:\n"
        "    argv = sys.argv[sys.argv.index('--') + 1:]\n"
        "    os.execv(argv[0], argv)\n"
        "raise SystemExit(1)\n"
    )
    fake.chmod(0o755)
    monkeypatch.setattr(command_action, 'which', lambda *args, **kwargs: str(fake))
    result = tmp_path / 'result'
    literal = '${HOME}; $ two # " \\'
    code = ('import sys; '
            'open(sys.argv[1], "a").write(sys.argv[2]); '
            'raise SystemExit(1)')
    worker = CommandRunner().launch((sys.executable, '-c', code, str(result), literal))
    worker.join(3)

    assert not worker.is_alive()
    assert invocation.read_text() == '--user --scope --collect'
    assert result.read_text() == literal
    assert 'exited with status 1' in caplog.text


def test_scope_helper_never_executes_without_confirmation(tmp_path):
    result = tmp_path / 'unexpected'
    argv = [sys.executable, '-c', 'import pathlib, sys; pathlib.Path(sys.argv[1]).touch()', str(result)]
    helper = subprocess.run(
        [sys.executable, '-IS', '-c', command_action._SCOPE_EXEC, json.dumps(argv)],
        input=b'', capture_output=True, timeout=3,
    )
    assert helper.stdout == b'1'
    assert helper.returncode != 0
    assert not result.exists()


def test_stalled_scope_falls_back_and_releases_slot(tmp_path, monkeypatch, caplog):
    fake = tmp_path / 'systemd-run'
    fake.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(10)\n")
    fake.chmod(0o755)
    monkeypatch.setattr(command_action, 'which', lambda *args, **kwargs: str(fake))
    monkeypatch.setattr(command_action, 'SCOPE_TIMEOUT_MS', 100)
    runner = CommandRunner(limit=1)
    result = tmp_path / 'result'
    argv = (sys.executable, '-c', 'import sys; open(sys.argv[1], "a").write("x")', str(result))
    worker = runner.launch(argv)
    worker.join(3)
    assert not worker.is_alive()
    assert 'Timed out starting systemd user scope' in caplog.text
    monkeypatch.setattr(command_action, 'which', lambda *args, **kwargs: None)
    runner.launch(argv).join(3)
    assert result.read_text() == 'xx'


def test_gui_enables_release_for_modifier_base_command(qapp):
    from tuxbox.gui.control_editor import ControlEditor

    editor = ControlEditor()
    editor.load_control('side', ACTION, modifier_combos={'c1': ('KEY_B', '')})
    emitted = Mock()
    editor.on_release_changed.connect(emitted)

    assert not editor.on_release_checkbox.isChecked()
    editor._on_apply()
    assert editor.on_release_checkbox.isChecked()
    emitted.assert_called_once_with('side', True)


def test_modifier_base_command_only_fires_when_tapped(driver, monkeypatch):
    launch = Mock()
    monkeypatch.setattr('tuxbox.device_base.command_runner.launch', launch)
    driver.current_profile.on_release_controls = {'side'}
    driver.modifier_buttons = {'side'}
    driver.modifier_base_actions = {'side': parse_action(ACTION)}
    driver.modifier_mappings = {('side', 'c1'): parse_action('KEY_B')}

    send(driver, 'side')
    send(driver, 'c1')
    send(driver, 'side', False)
    send(driver, 'c1', False)
    launch.assert_not_called()

    send(driver, 'side')
    launch.assert_not_called()
    send(driver, 'side', False)
    launch.assert_called_once_with(ARGV)


@pytest.mark.parametrize('class_name', ['ControlEditor', 'ComboConfigDialog', 'DoublePressDialog'])
def test_gui_load_edit_save_command(qapp, class_name):
    from tuxbox.gui import control_editor
    widget = getattr(control_editor, class_name)()
    widget._parse_and_populate(ACTION)
    assert widget.action_type_combo.currentData() == 'Run command'
    getter = widget._build_action_string if class_name == 'ControlEditor' else widget.get_action
    assert parse_command(getter()) == ARGV
    long_argv = (ARGV[0], 'x' * 40_000)
    widget._parse_and_populate(format_command(long_argv))
    assert parse_command(getter()) == long_argv
    widget.command_input.setText('/tmp/script "new argument"')
    assert parse_command(getter()) == ('/tmp/script', 'new argument')
    widget.command_input.setText('"unterminated')
    with pytest.raises(ValueError): getter()
    widget.close()


def test_switching_controls_clears_previous_command(qapp):
    from tuxbox.gui.control_editor import ControlEditor
    editor = ControlEditor()
    editor.load_control('c1', ACTION)
    editor.load_control('c2', 'KEY_X')
    editor.action_type_combo.setCurrentIndex(editor.action_type_combo.findData('Run command'))
    assert editor.command_input.text() == ''


@pytest.mark.parametrize(('previous', 'action_type', 'expected'), [
    ('KEY_LEFTCTRL+KEY_X', 'Keyboard', 'none'),
    ('KEY_LEFTCTRL+BTN_RIGHT', 'Mouse', 'REL_WHEEL:1'),
])
def test_command_starts_with_default_keyboard_and_mouse_fields(qapp, previous, action_type, expected):
    from tuxbox.gui.control_editor import ControlEditor
    editor = ControlEditor()
    editor.load_control('c1', previous)
    editor.load_control('c2', ACTION)
    editor.action_type_combo.setCurrentIndex(editor.action_type_combo.findData(action_type))
    assert editor._build_action_string() == expected


def test_command_display_preserves_arguments(qapp):
    from tuxbox.gui.control_editor import ControlEditor
    from tuxbox.gui.controls_list import ControlsList
    from tuxbox.gui.main_window import TuxBoxConfigWindow
    action = format_command(('/bin/echo', 'a+REL_WHEEL:1', 'x+KEY_X+y'))
    assert ControlEditor()._action_to_readable(action) == action
    assert ControlsList()._parse_action_string_to_readable(action) == action
    assert TuxBoxConfigWindow._action_to_readable(None, action) == action


@pytest.mark.parametrize(('section', 'key', 'dialog_name'), [
    ('mappings', 'c1.double', 'DoublePressDialog'),
    ('modifiers', 'side.c1', 'ComboConfigDialog'),
    ('mappings', 'c1', 'ControlEditor'),
    ('modifiers', 'side.base_action', 'ControlEditor'),
])
def test_malformed_profile_commands_are_reported_and_editable(qapp, tmp_path, section, key, dialog_name):
    from tuxbox.gui import control_editor
    from tuxbox.gui.main_window import TuxBoxConfigWindow
    from tuxbox.profile_io import import_profile_from_file
    action = 'COMMAND:[]'
    path = tmp_path / 'bad.profile'
    mappings = '[mappings]\nc2=KEY_A\n'
    modifiers = '[modifiers]\nside=modifier\n'
    setting = f'{key}={action}\n'
    path.write_text('[profile]\nname=bad\n'
                    + mappings + (setting if section == 'mappings' else '')
                    + modifiers + (setting if section == 'modifiers' else ''))
    imported, error = import_profile_from_file(path)
    assert imported is None
    assert f'[{section}] {key}' in error

    profile = load_profile_from_file(path)
    assert profile.mapping[bytes([BUTTON_CODES['c2'][0]])] == parse_action('KEY_A')
    if key == 'c1':
        assert profile.mapping[bytes([BUTTON_CODES['c1'][0]])] == []
        window = SimpleNamespace(modified_mappings={}, current_profile=profile)
        loaded_action = TuxBoxConfigWindow._get_raw_action_string(window, 'c1')
    elif key == 'c1.double':
        loaded_action = profile.double_press_actions['c1']
    elif key == 'side.c1':
        loaded_action = profile.modifier_mappings[('side', 'c1')]
    else:
        loaded_action = profile.modifier_base_actions['side']
    assert loaded_action == action
    editor = getattr(control_editor, dialog_name)()
    editor._parse_and_populate(loaded_action)
    assert editor.action_type_combo.currentData() == 'Run command'
    assert editor.command_input.placeholderText() == action
    assert not editor.command_input.text()


@pytest.mark.parametrize('replacement', [ACTION, 'none'])
def test_saving_profile_preserves_and_then_replaces_invalid_command(tmp_path, monkeypatch, replacement):
    from tuxbox.gui import config_writer
    path = tmp_path / 'test.profile'
    path.write_text('[profile]\nname=test\n[mappings]\nc1=COMMAND:[\n    5]\nc2=KEY_A\n')
    profile = load_profile_from_file(path)
    assert save_profile_to_file(profile, path)
    reloaded = load_profile_from_file(path)
    assert reloaded.invalid_command_mappings == {'c1': 'COMMAND:[\n5]'}

    monkeypatch.setattr(config_writer, '_using_new_format', lambda: True)
    monkeypatch.setattr(config_writer, 'get_profile_filepath', lambda name: path)
    assert config_writer.save_profile(reloaded, {'c1': replacement})
    repaired = load_profile_from_file(path)
    assert not repaired.invalid_command_mappings
    assert repaired.mapping.get(bytes([BUTTON_CODES['c1'][0]]), []) == parse_action(replacement)
    assert repaired.mapping[bytes([BUTTON_CODES['c2'][0]])] == parse_action('KEY_A')


def test_invalid_double_press_command_keeps_base_action(driver, monkeypatch):
    launch = Mock()
    monkeypatch.setattr('tuxbox.device_base.command_runner.launch', launch)
    driver.current_profile.double_press_actions = {'c1': 'COMMAND:[]'}
    driver.mapping = {bytes([BUTTON_CODES['c1'][0]]): parse_action(ACTION)}
    for _ in range(2):
        send(driver, 'c1')
        send(driver, 'c1', False)
    assert launch.call_count == 2


def test_root_without_sudo_caller_skips_launch(monkeypatch, caplog):
    monkeypatch.setattr(command_action.os, 'geteuid', lambda: 0)
    monkeypatch.delenv('SUDO_UID', raising=False)
    popen = Mock()
    monkeypatch.setattr(command_action.subprocess, 'Popen', popen)
    CommandRunner().launch(ARGV).join(3)
    popen.assert_not_called()
    assert 'No valid non-root sudo caller' in caplog.text


def test_sudo_launch_drops_credentials_and_keeps_desktop_environment(monkeypatch):
    monkeypatch.setattr(command_action.os, 'geteuid', lambda: 0)
    for name, value in {'SUDO_UID': '1001', 'SUDO_USER': 'alice', 'HOME': '/root',
                        'WAYLAND_DISPLAY': 'wayland-2', 'PYTHONPATH': '/root/tools'}.items():
        monkeypatch.setenv(name, value)
    account = SimpleNamespace(pw_name='alice', pw_gid=1002, pw_dir='/home/alice', pw_shell='/bin/sh')
    lookup = Mock(return_value=account)
    monkeypatch.setattr(command_action.pwd, 'getpwuid', lookup)
    monkeypatch.setattr(command_action.os, 'getgrouplist', lambda *_: [0, 1002, 1003])
    popen = Mock()
    popen.return_value.wait.return_value = 0
    monkeypatch.setattr(command_action.subprocess, 'Popen', popen)
    CommandRunner().launch(ARGV).join(3)
    lookup.assert_called_once_with(1001)
    kwargs = popen.call_args.kwargs
    assert (kwargs['user'], kwargs['group'], kwargs['extra_groups']) == (1001, 1002, [1002, 1003])
    assert kwargs['cwd'] == kwargs['env']['HOME'] == '/home/alice'
    assert kwargs['env']['WAYLAND_DISPLAY'] == 'wayland-2'
    assert 'PYTHONPATH' not in kwargs['env']


def test_on_release_command_defers_until_release(driver, monkeypatch):
    launch = Mock()
    monkeypatch.setattr('tuxbox.device_base.command_runner.launch', launch)
    driver.current_profile.on_release_controls = {'c1'}
    driver.mapping = {bytes([BUTTON_CODES['c1'][0]]): parse_action(ACTION)}
    send(driver, 'c1')
    launch.assert_not_called()
    send(driver, 'c1', False)
    launch.assert_called_once_with(ARGV)


def test_double_press_command_launches_once(driver, monkeypatch):
    launch = Mock()
    monkeypatch.setattr('tuxbox.device_base.command_runner.launch', launch)
    driver.current_profile.double_press_actions = {'c1': ACTION}
    send(driver, 'c1')
    send(driver, 'c1', False)
    send(driver, 'c1')
    send(driver, 'c1', False)
    launch.assert_called_once_with(ARGV)


@pytest.mark.parametrize('modifier', [False, True])
def test_double_press_command_without_base_action_on_release(driver, monkeypatch, modifier):
    launch = Mock()
    monkeypatch.setattr('tuxbox.device_base.command_runner.launch', launch)
    driver.current_profile.on_release_controls = {'c1'}
    driver.current_profile.double_press_actions = {'c1': ACTION}
    if modifier:
        driver.modifier_buttons = {'c1'}

    send(driver, 'c1')
    send(driver, 'c1', False)
    launch.assert_not_called()
    send(driver, 'c1')
    launch.assert_called_once_with(ARGV)
    send(driver, 'c1', False)
    launch.assert_called_once_with(ARGV)


def test_modifier_base_command_does_not_repeat_on_release(driver, monkeypatch):
    launch = Mock()
    monkeypatch.setattr('tuxbox.device_base.command_runner.launch', launch)
    driver.modifier_buttons = {'side'}
    driver.modifier_base_actions = {'side': parse_action(ACTION)}
    send(driver, 'side')
    send(driver, 'side', False)
    launch.assert_called_once_with(ARGV)


def test_profile_switch_discards_pending_on_release_command(driver, monkeypatch):
    launch = Mock()
    monkeypatch.setattr('tuxbox.device_base.command_runner.launch', launch)
    driver.current_profile.on_release_controls = {'c1'}
    driver.mapping = {bytes([BUTTON_CODES['c1'][0]]): parse_action(ACTION)}
    send(driver, 'c1')
    driver.switch_profile(Profile('other', mapping={}, capabilities={}))
    send(driver, 'c1', False)
    launch.assert_not_called()


def test_config_reload_discards_pending_on_release_command(driver, monkeypatch):
    launch = Mock()
    monkeypatch.setattr('tuxbox.device_base.command_runner.launch', launch)
    driver.current_profile.on_release_controls = {'c1'}
    driver.mapping = {bytes([BUTTON_CODES['c1'][0]]): parse_action(ACTION)}
    send(driver, 'c1')

    replacement = Profile('test', mapping={}, capabilities={}, on_release_controls={'c1'})
    monkeypatch.setattr('tuxbox.device_base.load_profiles', lambda _: [replacement])
    driver.reload_config_mappings()
    send(driver, 'c1', False)
    launch.assert_not_called()


def test_profile_saves_pending_command(qapp, tmp_path, monkeypatch):
    from tuxbox.gui import config_writer, main_window

    path = tmp_path / 'new.profile'
    monkeypatch.setattr(config_writer, '_using_new_format', lambda: True)
    monkeypatch.setattr(config_writer, 'get_profile_filepath', lambda name: path)
    reload_driver = Mock(return_value=(True, ''))
    monkeypatch.setattr(main_window.DriverManager, 'reload_driver', reload_driver)
    monkeypatch.setattr(main_window.QMessageBox, 'information', Mock())
    monkeypatch.setattr(main_window.QMessageBox, 'question', Mock(return_value=main_window.QMessageBox.Save))
    window = main_window.TuxBoxConfigWindow()
    profile = Profile('new', mapping={})
    monkeypatch.setattr(config_writer, 'profile_exists', lambda name: path.exists())
    write = Mock(wraps=save_profile_to_file)
    monkeypatch.setattr(config_writer, 'save_profile_to_file', write)
    window._on_profile_selected(profile)
    window._on_control_selected('c1')
    editor = window.control_editor
    editor.action_type_combo.setCurrentIndex(editor.action_type_combo.findData('Run command'))
    editor.command_input.setText('/tmp/script "new argument"')
    editor._on_apply()
    window._on_save()

    profile = load_profile_from_file(path)
    assert profile.mapping[bytes([BUTTON_CODES['c1'][0]])] == [
        (COMMAND_EVENT, ('/tmp/script', 'new argument'), 1),
    ]
    write.assert_called_once()
    reload_driver.assert_called_once()
    window.close()


def test_cancel_import_with_command_leaves_profile_uninstalled(qapp, tmp_path, monkeypatch):
    from tuxbox.gui import profile_manager

    path = tmp_path / 'incoming.profile'
    path.write_text(f'[profile]\nname=incoming\n[mappings]\nc1.double={ACTION}\n')
    monkeypatch.setattr(profile_manager.QFileDialog, 'getOpenFileName', lambda *_: (str(path), ''))
    confirm = Mock(return_value=profile_manager.QMessageBox.Cancel)
    monkeypatch.setattr(profile_manager.QMessageBox, 'warning', confirm)
    install = Mock()
    monkeypatch.setattr(profile_manager, 'install_imported_profile', install)

    profile_manager.ProfileManager._on_import_profile(None)
    confirm.assert_called_once()
    install.assert_not_called()


def test_failed_import_preserves_existing_profile(qapp, tmp_path, monkeypatch):
    from tuxbox.gui import profile_manager as gui

    path = tmp_path / 'incoming.profile'
    path.write_text(f'[profile]\nname=incoming\n[mappings]\nc1={ACTION}\n')
    monkeypatch.setattr(gui.QFileDialog, 'getOpenFileName', lambda *_: (str(path), ''))
    monkeypatch.setattr(gui.QMessageBox, 'warning', Mock(return_value=gui.QMessageBox.Ok))
    monkeypatch.setattr(gui.QMessageBox, 'critical', Mock())
    monkeypatch.setattr(gui, 'profile_exists_in_config', lambda name: True)
    dialog = Mock()
    dialog.exec.return_value = gui.QDialog.Accepted
    dialog.get_result.return_value = (gui.ImportConflictDialog.REPLACE, None)
    monkeypatch.setattr(gui, 'ImportConflictDialog', Mock(return_value=dialog))
    delete = Mock()
    install = Mock(return_value=False)
    monkeypatch.setattr(gui, 'delete_profile', delete)
    monkeypatch.setattr(gui, 'install_imported_profile', install)

    gui.ProfileManager._on_import_profile(None)
    install.assert_called_once()
    delete.assert_not_called()
