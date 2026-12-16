"""Explicit program actions, kept separate from kernel input events.

COMMAND:["program", "argument"] uses JSON argv, never an implicit shell.
The private event marker fits the existing press/release action pipeline.
"""
import json
import logging
import os
import pwd
import select
import subprocess
import sys
import threading
from pathlib import Path
from shutil import which

logger = logging.getLogger(__name__)
COMMAND_EVENT = -1  # Never written to uinput.
PREFIX = 'COMMAND:'
SCOPE_TIMEOUT_MS = 5000
SESSION_ENV = (
    'XDG_RUNTIME_DIR', 'WAYLAND_DISPLAY', 'DBUS_SESSION_BUS_ADDRESS',
    'DISPLAY', 'XAUTHORITY',
)

# The helper must get permission to exec. If setup times out, the driver can
# safely fall back even if the helper signalled readiness at the deadline.
_SCOPE_EXEC = """
import json, os, sys
argv = json.loads(sys.argv[1])
os.write(1, b'1')
if os.read(0, 1) != b'1':
    sys.exit(1)
os.dup2(2, 0)
os.dup2(2, 1)
os.execvpe(argv[0], argv, os.environ)
"""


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


def redact_command(action):
    return '<command>' if action and action.startswith(PREFIX) else action


def _enter_scope(child):
    with child.stdin, child.stdout:
        poller = select.poll()
        poller.register(child.stdout, select.POLLIN)
        if not poller.poll(SCOPE_TIMEOUT_MS):
            logger.warning('Timed out starting systemd user scope; launching directly')
        elif child.stdout.read(1) == b'1':
            try:
                os.write(child.stdin.fileno(), b'1')
                return True
            except BrokenPipeError:
                pass

    child.kill()
    child.wait()
    return False


def _start_command(argv, context):
    options = dict(shell=False, stderr=subprocess.DEVNULL,
                   start_new_session=True, close_fds=True, **context)
    systemd_run = which('systemd-run', path=os.defpath)
    if systemd_run:
        # Preserve dollar signs even on systemd versions that expand scope argv.
        payload = json.dumps(argv).replace('$', '\\u0024')
        # -I isolates Python from user settings and -S skips site initialization.
        scoped = (systemd_run, '--user', '--scope', '--collect', '--quiet', '--no-ask-password',
                  '--description=TuxBox command', '--', sys.executable, '-IS', '-c', _SCOPE_EXEC, payload)
        try:
            child = subprocess.Popen(scoped, stdin=subprocess.PIPE, stdout=subprocess.PIPE, **options)
        except OSError:
            logger.debug('Could not start systemd-run; launching directly')
        else:
            if _enter_scope(child):
                return child
            logger.debug('Could not enter a systemd user scope; launching directly')

    return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, **options)


class CommandRunner:
    """Bound in-flight launches without blocking the input thread."""

    def __init__(self, limit=4):
        self._slots = threading.BoundedSemaphore(limit)

    def launch(self, argv):
        if not self._slots.acquire(blocking=False):
            logger.warning('Command launch limit reached; action dropped')
            return None

        worker = threading.Thread(target=self._run, args=(argv,), daemon=True, name='tuxbox-command')
        try:
            worker.start()
        except RuntimeError:
            self._slots.release()
            logger.exception('Could not start command worker')
            return None
        return worker

    def _run(self, argv):
        try:
            child = _start_command(argv, _command_context())
        except (OSError, ValueError, RuntimeError) as error:
            logger.warning('Could not run command executable %r: %s', argv[0], error)
            return
        finally:
            self._slots.release()

        status = child.wait()
        if status:
            logger.warning('Command executable %r exited with status %s', argv[0], status)


runner = CommandRunner()
