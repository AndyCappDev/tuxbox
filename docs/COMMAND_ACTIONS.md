# Running programs and scripts

In the GUI's control editor, choose **Run command**, enter a program and its
arguments, click **Apply**, then save the profile. The action is also available
for modifier combinations and double presses. This example passes one argument
containing spaces.

```text
/home/alice/bin/toggle-recording "argument with spaces"
```

Quote arguments that contain spaces. The driver passes arguments directly to the
program. Shell expansions, pipes, and redirects require a script or an explicit
shell invocation. Give executable scripts a shebang and execute permission, or
pass the script path to an interpreter such as `python3`. Use absolute paths for
programs outside the driver's PATH.

## Profile syntax

Write `COMMAND:` followed by a JSON array of strings. The first string is the
executable and the rest are its arguments.

```ini
[mappings]
c1 = COMMAND:["/home/alice/bin/toggle-recording", "argument with spaces"]
c1.double = COMMAND:["notify-send", "TourBox", "C1 pressed twice"]

[modifiers]
side = modifier
side.c2 = COMMAND:["notify-send", "TourBox", "Side + C2"]
```

Use `\u0023` for a literal `#` in hand-edited arguments to avoid INI comments.
A command is a standalone action. Combine steps inside the script.
The GUI asks for confirmation before importing a profile with command bindings.

## Permissions and desktop environment

The installed user service runs commands as your account, in your home
directory, with the service's environment. Inspect its desktop settings with
`systemctl --user show-environment`.

For a manual launch through `sudo`, commands run as the invoking user, in that
user's home directory, with a system PATH. To pass desktop settings from a
graphical terminal, use
`sudo --preserve-env=XDG_RUNTIME_DIR,WAYLAND_DISPLAY,DBUS_SESSION_BUS_ADDRESS,DISPLAY,XAUTHORITY`
before the driver command, if your sudo policy allows it. A root launch without
a valid non-root sudo caller logs a warning and skips command bindings.

## Timing and process lifetime

A button launches its command on press, or on release with
**Activate on release**. The GUI enables **Activate on release** when you apply
a command as the base action of a modifier. That way the command launches when
you tap the modifier by itself and is skipped when you use a combination. For
hand-edited profiles, set `<control>.on_release = true` in `[mappings]` for
modifiers with a command base action.

With double-press configured, the base action fires first at its normal time
and a second press within the timeout fires the double action. Rotaries launch
once per event.

Up to four launches can be in progress at a time. Once a process starts, it no
longer occupies a slot. If all launch slots are busy, the driver drops the
press with a warning. It also logs launch failures and nonzero exits. Commands
run without a terminal, with standard input, output, and error disconnected.

When a systemd user manager is available, the driver launches each command in
its own scope so apps can stay open through a driver restart. If scope setup fails
or takes longer than five seconds, the driver launches directly. In that case,
stopping or restarting the user service can terminate commands still in its
control group.
Profile switches and in-process reloads leave running programs alone in either
case. Logging out can stop apps if it shuts down the systemd user manager.
