from unittest.mock import Mock

import pytest

from tuxbox.config_loader import BUTTON_CODES, Profile, parse_action
from tuxbox.profile_io import load_profile_from_file, save_profile_to_file


@pytest.mark.parametrize('save_flow', ['save', 'switch', 'close', 'update'])
def test_profile_saves_pending_mapping(qapp, tmp_path, monkeypatch, save_flow):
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
    if save_flow == 'update':
        profile.mapping_comments['c2'] = 'Keep this'
        assert save_profile_to_file(profile, path)
    monkeypatch.setattr(config_writer, 'profile_exists', lambda name: path.exists())
    write = Mock(wraps=save_profile_to_file)
    monkeypatch.setattr(config_writer, 'save_profile_to_file', write)
    window._on_profile_selected(profile)
    window._on_action_changed('c1', 'KEY_A')
    if save_flow in ('save', 'update'):
        window._on_save()
    elif save_flow == 'switch':
        window._on_profile_selected(Profile('other', mapping={}))
    else:
        assert window.close()

    profile = load_profile_from_file(path)
    assert profile.mapping[bytes([BUTTON_CODES['c1'][0]])] == parse_action('KEY_A')
    write.assert_called_once()
    if save_flow == 'update':
        assert profile.mapping_comments['c2'] == 'Keep this'
    reload_driver.assert_called_once()
    if save_flow != 'close':
        window.close()


def test_reload_reports_permission_denied(monkeypatch):
    import errno
    from tuxbox.gui import driver_manager

    manager = driver_manager.DriverManager
    monkeypatch.setattr(manager, '_get_driver_pids', lambda: ['123'])
    kill = Mock(side_effect=PermissionError(errno.EPERM, 'Operation not permitted'))
    monkeypatch.setattr(driver_manager.os, 'kill', kill)

    success, message = manager.reload_driver()
    kill.assert_called_once_with(123, driver_manager.signal.SIGHUP)
    assert not success
    assert 'Operation not permitted' in message


def test_revisiting_modifier_before_first_save(qapp, tmp_path, monkeypatch):
    from tuxbox.gui import config_writer
    from tuxbox.gui.main_window import TuxBoxConfigWindow
    from tuxbox.profile_io import get_profile_filepath

    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setattr(config_writer, 'get_config_path', lambda: config_writer.DEFAULT_MAPPINGS_PATH)
    window = TuxBoxConfigWindow()
    window._on_profile_selected(Profile('scratch', mapping={}))
    window._on_control_selected('side')
    editor = window.control_editor
    editor._parse_and_populate('KEY_A')
    editor._add_combo_row('c1', 'KEY_B', 'combo')
    editor.comment_text.setPlainText('pending')
    editor._on_apply()

    window._on_control_selected('c2')
    window._on_control_selected('side')
    assert editor.comment_text.toPlainText() == 'pending'
    editor.comment_text.setPlainText('edited')
    editor._on_apply()
    assert window._persist_profile()

    saved = load_profile_from_file(get_profile_filepath('scratch'))
    assert saved.modifier_mappings == {('side', 'c1'): 'KEY_B'}
    assert saved.modifier_combo_comments['side', 'c1'] == 'combo'
    assert saved.mapping_comments['side'] == 'edited'
    assert saved.on_release_controls == {'side'}
    assert get_profile_filepath('default').exists()
    window.deleteLater()
