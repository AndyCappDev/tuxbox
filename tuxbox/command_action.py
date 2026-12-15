"""Explicit program actions, kept separate from kernel input events.

COMMAND:["program", "argument"] uses JSON argv, never an implicit shell.
The private event marker fits the existing press/release action pipeline.
"""
import json
import logging
import os
import pwd
import subprocess
import threading
from pathlib import Path

logger = logging.getLogger(__name__)
COMMAND_EVENT = -1  # Never written to uinput.
PREFIX = 'COMMAND:'
SESSION_ENV = (
    'XDG_RUNTIME_DIR', 'WAYLAND_DISPLAY', 'DBUS_SESSION_BUS_ADDRESS',
    'DISPLAY', 'XAUTHORITY',
)


def parse_command(text):
    try:
        argv = json.loads(text[len(PREFIX):])
    except RecursionError:
        raise ValueError('Command must be a flat JSON list of strings') from None
    if not isinstance(argv, list) or not argv or not all(
            isinstance(arg, str) and '\0' not in arg for arg in argv):
        raise ValueError('Command must be a nonempty JSON list of strings without NULs')
    if not argv[0]:
        raise ValueError('Command executable must not be empty')
    return tuple(argv)


def format_command(argv):
    # INI readers treat a whitespace-prefixed # as an inline comment.
    return PREFIX + json.dumps(list(argv), ensure_ascii=True).replace('#', '\\u0023')


def _command_context():
    if os.geteuid() != 0:
        return {'cwd': Path.home()}

    try:
        uid = int(os.environ['SUDO_UID'])
        if uid <= 0:
            raise ValueError
        account = pwd.getpwuid(uid)
        if account.pw_gid == 0 or account.pw_name != os.environ['SUDO_USER']:
            raise ValueError
    except (KeyError, ValueError, OverflowError):
        raise ValueError('No valid non-root sudo caller. Start the TuxBox user service '
                         'or launch the driver from your normal account.') from None

    groups = os.getgrouplist(account.pw_name, account.pw_gid)
    env = {name: os.environ[name] for name in SESSION_ENV if name in os.environ}
    env.update(HOME=account.pw_dir, USER=account.pw_name, LOGNAME=account.pw_name,
               SHELL=account.pw_shell, PATH=os.defpath)
    return {'cwd': account.pw_dir, 'env': env, 'user': uid, 'group': account.pw_gid,
            'extra_groups': [group for group in groups if group != 0], 'umask': 0o022}


class CommandRunner:
    """Bounded, nonblocking launch; children are reaped even without further input."""
    def __init__(self, limit=4):
        self.limit = limit
        self._active = 0
        self._lock = threading.Lock()

    def launch(self, argv):
        try:
            context = _command_context()
        except (OSError, ValueError) as error:
            logger.warning('Command action skipped: %s', error)
            return False

        with self._lock:
            if self._active >= self.limit:
                logger.warning('Command concurrency limit reached; action dropped')
                return False
            self._active += 1
        try:
            child = subprocess.Popen(
                argv, shell=False, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, close_fds=True, **context)
        except (OSError, ValueError):
            with self._lock:
                self._active -= 1
            logger.exception('Could not launch command executable %r', argv[0])
            return False

        def reap():
            try:
                status = child.wait()
                if status:
                    logger.warning('Command executable %r exited with status %s', argv[0], status)
            finally:
                with self._lock:
                    self._active -= 1
        threading.Thread(target=reap, daemon=True, name='tuxbox-command').start()
        return True


runner = CommandRunner()
