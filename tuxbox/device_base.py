#!/usr/bin/env python3
"""TuxBox Base Driver - Abstract base class for transport implementations

This module contains the shared logic for both BLE and USB transport implementations.
It handles button code processing, modifier state machine, profile management,
and virtual input device (uinput) creation.
"""

import os
import signal
import logging
import pathlib
import asyncio
import time
from abc import ABC, abstractmethod
from typing import Optional, Dict, Set, List, Tuple

from evdev.uinput import UInputError
from evdev import UInput, ecodes as e
from .command_action import COMMAND_EVENT, runner as command_runner
from .config_loader import (
    load_profiles, load_device_config, BUTTON_CODES, parse_action, set_ctrl_key,
    DEFAULT_CTRL_KEY, create_button_mapping, INVALID_MODIFIER_CONTROLS,
    ActionEvent, KEY_CODE_TO_NAME, REL_CODE_TO_NAME
)
from .window_monitor import WindowMonitor, DEFAULT_POLL_INTERVAL

# Keyboard modifier keys - these need to be sent before main keys for proper combo recognition
KEYBOARD_MODIFIER_KEYS = {
    e.KEY_LEFTCTRL, e.KEY_RIGHTCTRL,
    e.KEY_LEFTSHIFT, e.KEY_RIGHTSHIFT,
    e.KEY_LEFTALT, e.KEY_RIGHTALT,
    e.KEY_LEFTMETA, e.KEY_RIGHTMETA,
    # Sent for Ctrl when [device] ctrl_key = capslock (Ctrl/Caps Lock swapped)
    e.KEY_CAPSLOCK,
}

# Mouse button keys - paired with KEYBOARD_MODIFIER_KEYS to detect modifier+mouse
# combos that need a forced delay (see AUTO_MOUSE_MODIFIER_DELAY_MS).
MOUSE_EVENT_KEYS = {e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE}

# When a single batch contains both a modifier press and a mouse event (REL_* or
# BTN_LEFT/RIGHT/MIDDLE), we force at least this much delay between the modifier
# and the mouse event so the compositor has time to latch the modifier into
# keystate before the pointer event arrives. Without this, apps like DaVinci
# Resolve see Alt+scroll as a plain scroll. Pure-keyboard combos are not
# affected and still honor the user's `modifier_delay` setting verbatim.
AUTO_MOUSE_MODIFIER_DELAY_MS = 15

logger = logging.getLogger(__name__)

# Controls that can be held (buttons) vs momentary (rotary)
# Used for "last-wins" behavior where pressing a new button releases the previous
HOLDABLE_BUTTONS = {
    'side', 'top', 'short', 'tall',
    'c1', 'c2',
    'dpad_up', 'dpad_down', 'dpad_left', 'dpad_right',
    'scroll_click', 'knob_click', 'dial_click',
    'tour'
}


def _describe_events(events):
    parts = []
    for event_type, code, value in events:
        if event_type == COMMAND_EVENT:
            parts.append("<command>")
        elif event_type == e.EV_KEY:
            name = KEY_CODE_TO_NAME.get(code, f"CODE_{code}")
            state = {0: "RELEASE", 1: "PRESS"}.get(value, f"VAL={value}")
            parts.append(f"{name}:{state}")
        elif event_type == e.EV_REL:
            parts.append(f"{REL_CODE_TO_NAME.get(code, f'REL_{code}')}:{value}")
    return ', '.join(parts)


class GracefulKiller:
    """Handle SIGINT, SIGTERM, and SIGHUP gracefully"""
    kill_now = False
    reload_config = False

    def __init__(self):
        signal.signal(signal.SIGINT, self.exit_gracefully)
        signal.signal(signal.SIGTERM, self.exit_gracefully)
        signal.signal(signal.SIGHUP, self.reload_gracefully)

    def exit_gracefully(self, *args):
        self.kill_now = True

    def reload_gracefully(self, *args):
        self.reload_config = True
        logger.info("Received SIGHUP - will reload config")


class TuxBoxBase(ABC):
    """Abstract base class for TourBox Elite transport implementations

    This class contains all transport-agnostic logic including:
    - Button code to control name mapping
    - Modifier button state machine
    - Profile switching and management
    - Virtual input device (uinput) creation and event sending
    - Configuration hot-reload via SIGHUP

    Subclasses must implement:
    - connect(): Establish connection to device
    - disconnect(): Close connection
    - run_connection(): Main connection loop
    """

    def __init__(self, pidfile: Optional[str] = None, config_path: Optional[str] = None):
        """Initialize the TuxBox driver base

        Args:
            pidfile: Path to PID file (default: $XDG_RUNTIME_DIR/tuxbox.pid)
            config_path: Path to configuration file (default: auto-detect)
        """
        # Default to user runtime dir, fallback to /tmp for user access
        default_pidfile = os.path.join(os.getenv('XDG_RUNTIME_DIR', '/tmp'), 'tuxbox.pid')
        self.pidfile = pidfile or os.getenv('pidfile') or default_pidfile
        self.config_path = config_path
        self.controller: Optional[UInput] = None
        self.device_name = "TourBox"
        self.killer = GracefulKiller()
        self.button_count = 0
        self.mapping: Optional[Dict] = None
        self.capabilities: Optional[Dict] = None
        self.profiles: List = []
        self.current_profile = None
        self.window_monitor: Optional[WindowMonitor] = None
        self.use_profiles = False

        # Modifier state tracking
        self.modifier_buttons: Set[str] = set()        # Set of button names that are modifiers
        self.active_modifiers: Set[str] = set()        # Currently pressed modifier buttons
        self.modifier_mappings: Dict[Tuple[str, str], List] = {}  # (modifier, control) -> action events
        self.modifier_base_actions: Dict[str, List] = {}  # modifier -> base action events
        self.base_action_active: Set[str] = set()      # Modifiers with base action currently pressed
        self.combo_used: Set[str] = set()              # Modifiers that had a combo used while held

        # Last-wins button state tracking
        # Maps button_name -> list of (event_type, event_code, value) press events
        self.active_button_events: Dict[str, List[ActionEvent]] = {}

        # Active combo tracking - for proper release when modifier is released first
        # Maps combo_target_button -> list of (event_type, event_code, value) press events
        self.active_combo_events: Dict[str, List[ActionEvent]] = {}

        # Double-click state tracking (immediate fire - no timer-based deferral)
        self._double_click_first_press: Dict[str, float] = {}  # control -> timestamp of first press
        self._double_click_active_events: Dict[str, List] = {}  # control -> active double-press events (for release)

        # On-release button tracking - buttons that fire on release as a tap
        self._on_release_pending: Dict[str, List[ActionEvent]] = {}  # control -> deferred events
        # On-release combo tracking - for on_release buttons pressed while modifier active
        self._on_release_combo_pending: Dict[str, List] = {}
        # On-release modifier tracking - modifier buttons with on_release that need base action on release
        self._on_release_modifier_pending: Dict[str, List[ActionEvent]] = {}  # control -> base action events

        # Load device config for modifier_delay and ctrl_key settings
        device_config = load_device_config(config_path)
        # Must be set before profiles are parsed into key events
        ctrl_key = device_config.get('ctrl_key', DEFAULT_CTRL_KEY)
        self._ctrl_key = ctrl_key
        set_ctrl_key(ctrl_key)
        if ctrl_key != DEFAULT_CTRL_KEY:
            logger.info(f"Ctrl in mappings is sent as: {ctrl_key}")
        # Global modifier delay in milliseconds - time between modifier keys and main keys
        # Default 0 (disabled). Set to 20-50 if apps don't recognize key combos.
        # Per-profile values override this when set.
        self._global_modifier_delay = device_config.get('modifier_delay', 0)
        self.modifier_delay = self._global_modifier_delay
        if self.modifier_delay > 0:
            logger.info(f"Global modifier delay enabled: {self.modifier_delay}ms")

        # How often the active window is polled for profile switching.
        # Configurable via [device] window_poll_interval in config.conf.
        self.window_poll_interval = device_config.get(
            'window_poll_interval', DEFAULT_POLL_INTERVAL
        )

    def is_modifier_button(self, control_name: str) -> bool:
        """Check if a control is configured as a modifier button

        Args:
            control_name: Name of the control (e.g., 'tall', 'short')

        Returns:
            True if the control is a modifier button, False otherwise
        """
        return control_name in self.modifier_buttons

    def _send_events(self, events: List[ActionEvent]):
        """Send events to the virtual input device with optional modifier delay

        If the batch contains a modifier key press (Ctrl/Shift/Alt/Meta) along
        with other events, the modifier is sent first, syned, then the rest of
        the events are sent after a delay. This helps applications recognize
        key combinations.

        The delay used is `max(self.modifier_delay, AUTO_MOUSE_MODIFIER_DELAY_MS)`
        when the batch mixes a modifier with a mouse event (REL_* or BTN_LEFT/
        RIGHT/MIDDLE), and `self.modifier_delay` otherwise. The auto-delay
        exists because compositors need a moment to latch a modifier into
        keystate before processing pointer events; without it, things like
        Alt+scroll get delivered as plain scrolls. Pure keyboard combos still
        honor `self.modifier_delay` verbatim (default 0).

        Args:
            events: List of (event_type, event_code, value) tuples
        """
        if not events:
            return
        # A command occupies the whole action.
        event_type, code, value = events[0]
        if event_type == COMMAND_EVENT:
            if value == 1:
                command_runner.launch(code)
            return
        if not self.controller:
            return

        # Single pass: partition events and detect mouse-mixing.
        modifier_presses = []
        other_events = []
        has_mouse_event = False

        for event in events:
            event_type, event_code, value = event
            if (event_type == e.EV_KEY and
                value == 1 and
                event_code in KEYBOARD_MODIFIER_KEYS):
                modifier_presses.append(event)
            else:
                other_events.append(event)
                if event_type == e.EV_REL:
                    has_mouse_event = True
                elif (event_type == e.EV_KEY and
                      value == 1 and
                      event_code in MOUSE_EVENT_KEYS):
                    has_mouse_event = True

        # Compute the delay to use for this batch. Mouse+modifier combos get
        # the auto floor; everything else just uses the configured value.
        effective_delay = self.modifier_delay
        if modifier_presses and has_mouse_event:
            effective_delay = max(effective_delay, AUTO_MOUSE_MODIFIER_DELAY_MS)

        # If we have both modifiers and other events and a non-zero delay,
        # send the modifier first, wait, then send the rest.
        if effective_delay > 0 and modifier_presses and other_events:
            for event in modifier_presses:
                self.controller.write(*event)
            self.controller.syn()

            time.sleep(effective_delay / 1000.0)

            for event in other_events:
                self.controller.write(*event)
            self.controller.syn()
            return

        # No delay needed - send all events normally
        for event in events:
            self.controller.write(*event)
        self.controller.syn()

    def _tap_events(self, events):
        if events:
            self._send_events(events)
            self._send_events([(t, c, 0) for t, c, v in events if t == e.EV_KEY and v == 1])

    def _release_previous_buttons(self, new_button: str):
        """Release any previously held buttons (last-wins behavior)

        When a new button is pressed, release keyboard events from any
        previously held buttons to prevent modifier stacking.

        Args:
            new_button: The button being pressed (don't release this one)
        """
        for button_name, events in list(self.active_button_events.items()):
            if button_name == new_button:
                continue

            # Send release events for each press event that was sent
            for event_type, event_code, value in events:
                if event_type == e.EV_KEY and value == 1:
                    self.controller.write(event_type, event_code, 0)
            self.controller.syn()

            del self.active_button_events[button_name]
            logger.debug(f"Last-wins: released {button_name}")

    def _release_modifier_base_action(self, control_name):
        for event_type, code, value in self.modifier_base_actions[control_name]:
            if value == 1 and event_type != COMMAND_EVENT:
                self.controller.write(event_type, code, 0)
        self.controller.syn()
        self.base_action_active.discard(control_name)

    def get_control_name_from_code(self, data_bytes: bytes) -> Optional[Tuple[str, bool]]:
        """Get control name and press/release state from button code

        Args:
            data_bytes: Raw button data from device (single byte)

        Returns:
            Tuple of (control_name, is_press) or None if not found
        """
        for control_name, codes in BUTTON_CODES.items():
            if len(codes) >= 2:
                press_code, release_code = codes[0], codes[1]
                if data_bytes == bytes([press_code]):
                    return (control_name, True)
                elif data_bytes == bytes([release_code]):
                    return (control_name, False)
        return None

    def get_modified_action(self, control_name: str) -> Optional[List]:
        """Get modified action if a modifier is currently active

        Args:
            control_name: Name of the control being actuated

        Returns:
            List of action events if a modifier combo exists, None otherwise
        """
        # Check if any modifier is active
        if not self.active_modifiers:
            return None

        # For now, we only support single modifiers (not multiple simultaneous)
        # Take the first (and only) active modifier
        if len(self.active_modifiers) == 1:
            modifier_name = next(iter(self.active_modifiers))

            # Check if there's a combo mapping for this modifier + control
            combo_key = (modifier_name, control_name)
            if combo_key in self.modifier_mappings:
                return self.modifier_mappings[combo_key]

        return None

    def _track_button_press(self, control, events):
        if control in HOLDABLE_BUTTONS:
            self._release_previous_buttons(control)
            keys = [(t, c, v) for t, c, v in events if t == e.EV_KEY and v == 1]
            if keys:
                self.active_button_events[control] = keys

    def _handle_double_press(self, control, on_release):
        """Consume a second press. The first press always uses the normal binding."""
        action = self.current_profile.double_press_actions.get(control)
        if not action:
            return False

        now = time.monotonic()
        first = self._double_click_first_press.pop(control, None)
        elapsed_ms = (now - first) * 1000 if first is not None else None
        if elapsed_ms is not None and elapsed_ms < self.current_profile.double_click_timeout:
            events = parse_action(action)
            if events:
                logger.info("Double-press detected: %s (%.0fms) -> %s",
                            control, elapsed_ms, _describe_events(events))
                if on_release:
                    self._tap_events(events)
                    if self.is_modifier_button(control):
                        self.active_modifiers.add(control)
                else:
                    self._track_button_press(control, events)
                    self._double_click_active_events[control] = events
                    self._send_events(events)
                return True

        if not on_release:
            self._double_click_first_press[control] = now
        return False

    def _tap_on_release(self, control, events):
        if events:
            logger.info("On-release: %s -> %s", control, _describe_events(events))
        self._tap_events(events)
        if control in self.current_profile.double_press_actions:
            self._double_click_first_press[control] = time.monotonic()

    def process_button_code(self, data: bytearray):
        """Process button/dial data from TourBox Elite

        Each notification is a single byte containing button press/release
        or dial rotation data. Maps to Linux input events via MAPPING dict.

        Implements modifier button logic:
        - Tracks modifier button state (pressed/released)
        - Executes modifier base actions if configured
        - Routes to combo actions when modifier is held

        Implements double-click detection:
        - Fires the first action immediately at its configured press or release
        - Detects second press within timeout window

        Args:
            data: Raw button data (single byte as bytearray)
        """
        self.button_count += 1

        # Convert bytearray to bytes for dict lookup
        data_bytes = bytes(data)

        control_info = self.get_control_name_from_code(data_bytes)

        if control_info:
            control_name, is_press = control_info

            # Skip rotary controls - they can't have double-click
            is_rotary = control_name in INVALID_MODIFIER_CONTROLS

            is_on_release = (not is_rotary and self.current_profile and
                             control_name in self.current_profile.on_release_controls)
            combo = self.get_modified_action(control_name) if is_press else None

            if is_press and not combo and not is_rotary and self.current_profile:
                if self._handle_double_press(control_name, is_on_release):
                    return
            if not is_press and control_name in self._double_click_active_events:
                events = self._double_click_active_events.pop(control_name)
                self._send_events([(t, c, 0) for t, c, v in events if t == e.EV_KEY and v == 1])
                self.active_button_events.pop(control_name, None)
                return

            if self.is_modifier_button(control_name) and not combo:
                if is_press:
                    self.active_modifiers.add(control_name)
                    logger.info("Modifier %s PRESSED", control_name)
                    events = self.modifier_base_actions.get(control_name, [])
                    if is_on_release:
                        self._on_release_modifier_pending[control_name] = events
                    elif events:
                        presses = [(t, c, v) for t, c, v in events if v == 1]
                        logger.info("Modifier %s base action -> %s", control_name, _describe_events(presses))
                        self._send_events(presses)
                        self.base_action_active.add(control_name)
                    return

                if control_name in self.active_modifiers:
                    self.active_modifiers.remove(control_name)
                    logger.info("Modifier %s RELEASED", control_name)
                    pending = self._on_release_modifier_pending.pop(control_name, None)
                    if pending is not None and control_name not in self.combo_used:
                        self._tap_on_release(control_name, pending)
                    if control_name in self.base_action_active:
                        self._release_modifier_base_action(control_name)
                    self.combo_used.discard(control_name)
                    return

            # Release the binding chosen at press time, even if modifiers changed.
            if not is_press and control_name in self._on_release_combo_pending:
                events = self._on_release_combo_pending.pop(control_name)
                logger.info("On-release combo: %s -> %s", control_name, _describe_events(events))
                self._tap_events(events)
                return
            if not is_press and control_name in self.active_combo_events:
                # Scrolls already happened on press, so only keys need releasing.
                events = [(t, c, 0) for t, c, v in self.active_combo_events.pop(control_name)
                          if t == e.EV_KEY and v == 1]
                if events:
                    logger.info("Combo release: %s -> %s", control_name, _describe_events(events))
                self._send_events(events)
                return

            if combo:
                modifier = next(iter(self.active_modifiers))
                self._double_click_first_press.pop(modifier, None)
                self._double_click_first_press.pop(control_name, None)
                if modifier in self.base_action_active:
                    self._release_modifier_base_action(modifier)
                self.combo_used.add(modifier)
                logger.info("Combo: %s.%s -> %s%s", modifier, control_name, _describe_events(combo),
                            " (on release)" if is_on_release else "")
                if is_on_release:
                    self._on_release_combo_pending[control_name] = combo
                else:
                    if not is_rotary:
                        self.active_combo_events[control_name] = combo
                    self._send_events(combo)
                return

        # Normal action
        if data_bytes:
            mapping = self.mapping.get(data_bytes, [])
            if control_info and is_on_release:
                control_name, is_press = control_info
                if is_press:
                    self._on_release_pending[control_name] = [
                        (t, c, v) for t, c, v in mapping
                        if (t == e.EV_KEY and v == 1) or t in (e.EV_REL, COMMAND_EVENT)
                    ]
                elif control_name in self._on_release_pending:
                    self._tap_on_release(control_name, self._on_release_pending.pop(control_name))
                return

            if mapping:
                if control_info:
                    if is_press:
                        self._track_button_press(control_name, mapping)
                    else:
                        self.active_button_events.pop(control_name, None)

                logger.info("%s -> %s", data_bytes.hex(), _describe_events(mapping))
                self._send_events(mapping)
            elif control_info:
                # Recognized control, just not bound in the active profile.
                # Normal for a partially-configured profile, so this is debug
                # rather than a warning (see #53).
                control_name, is_press = control_info
                profile_name = self.current_profile.name if self.current_profile else "none"
                action = "press" if is_press else "release"
                logger.debug(
                    f"No binding for {control_name} ({action}) in profile "
                    f"'{profile_name}' [{data_bytes.hex()}]"
                )
            else:
                logger.warning(f"Unknown button code: {data_bytes.hex()}")

    def switch_profile(self, profile):
        """Switch to a different profile

        Updates the active mapping and recreates the virtual input device
        with the new capabilities if needed.

        Args:
            profile: Profile object to switch to
        """
        if profile == self.current_profile and self.controller:
            return

        try:
            self._apply_profile(profile)
        except (OSError, UInputError):
            if not self.controller:
                raise
            logger.exception("Could not switch to profile %s", profile.name)
            return
        print(f"\nSwitched to profile: {profile.name}")
        logger.info("Switched to profile: %s", profile.name)
        if self.modifier_buttons:
            logger.info(f"  Modifiers active: {', '.join(self.modifier_buttons)}")

    def _apply_profile(self, profile, global_delay=None):
        combos = {}
        for (modifier, control), action in profile.modifier_mappings.items():
            press, release = create_button_mapping(action)
            # Rotaries have no separate release notification.
            combos[modifier, control] = press + release if control in INVALID_MODIFIER_CONTROLS else press
        base_actions = {
            modifier: parse_action(action)
            for modifier, action in profile.modifier_base_actions.items()
        }

        old_controller = self.controller
        new_controller = old_controller
        if not old_controller or profile.capabilities != self.capabilities:
            new_controller = self.create_virtual_device(profile.capabilities)

        try:
            self.clear_modifier_state()
        except (OSError, UInputError):
            if new_controller is not old_controller:
                new_controller.close()
            raise

        self.controller = new_controller
        self.capabilities = profile.capabilities
        self.current_profile = profile
        self.mapping = profile.mapping
        self.modifier_buttons = profile.modifier_buttons
        self.modifier_mappings = combos
        self.modifier_base_actions = base_actions
        if global_delay is not None:
            self._global_modifier_delay = global_delay
        self.modifier_delay = (profile.modifier_delay if profile.modifier_delay is not None
                               else self._global_modifier_delay)

        if old_controller and old_controller is not new_controller:
            try:
                old_controller.close()
            except (OSError, UInputError):
                logger.exception("Could not close the previous virtual device")

    def reload_config_mappings(self):
        """Reload configuration from file and update mappings

        Called when SIGHUP is received. Reloads the config file and updates
        the current profile's mappings without restarting the driver.
        """
        print("\nReloading configuration...")
        logger.info("Reloading configuration from file")

        try:
            name = self.current_profile.name if self.current_profile else 'default'
            config = load_device_config(self.config_path)
            ctrl_key = config.get('ctrl_key', DEFAULT_CTRL_KEY)
            # Both profile loading and modifier parsing use the global Ctrl mapping.
            set_ctrl_key(ctrl_key)
            profiles = load_profiles(self.config_path)
            if not profiles:
                raise ValueError("No profiles found in config")

            current = next((p for p in profiles if p.name == name), None)
            if current is None:
                current = next((p for p in profiles if p.name == 'default'), profiles[0])
                logger.warning("Profile '%s' not found, using '%s'", name, current.name)

            self._apply_profile(current, config.get('modifier_delay', 0))
            self.profiles = profiles
            self._ctrl_key = ctrl_key

            print(f"Configuration reloaded successfully - using profile: {self.current_profile.name}")
            if self.modifier_buttons:
                print(f"   Modifiers active: {', '.join(self.modifier_buttons)}")
            logger.info(f"Configuration reload complete - active profile: {self.current_profile.name}")

        except Exception as ex:
            set_ctrl_key(self._ctrl_key)
            logger.error(f"Error reloading config: {ex}", exc_info=True)
            print(f"Error reloading config: {ex}")

    async def send_haptic_config(self):
        """Send haptic configuration to device

        Override in subclasses (BLE, USB) to send the current profile's
        haptic settings to the device. Called when profile switches.

        This is a no-op in the base class - subclasses implement the
        transport-specific logic.
        """
        pass

    async def on_window_change(self, window_info):
        """Handle window focus changes

        Args:
            window_info: WindowInfo object with current window details
        """
        old_profile = self.current_profile

        # Find matching profile
        for profile in self.profiles:
            if profile.matches(window_info):
                if profile != self.current_profile:
                    self.switch_profile(profile)
                break
        else:
            # No match - switch to default profile
            default_profile = next((p for p in self.profiles if p.name == 'default'), None)
            if default_profile and default_profile != self.current_profile:
                self.switch_profile(default_profile)

        # Send haptic config if profile changed
        if self.current_profile != old_profile:
            await self.send_haptic_config()

    def clear_modifier_state(self):
        """Release held keys and discard gestures tied to the old connection or profile."""
        if self.controller:
            held_actions = [
                *self.active_button_events.values(),
                *self.active_combo_events.values(),
                *self._double_click_active_events.values(),
                *(self.modifier_base_actions[control] for control in self.base_action_active),
            ]
            held_keys = {code for events in held_actions for event_type, code, value in events
                         if event_type == e.EV_KEY and value == 1}
            for code in sorted(held_keys):
                self.controller.write(e.EV_KEY, code, 0)
            if held_keys:
                self.controller.syn()

        self.active_modifiers.clear()
        self.base_action_active.clear()
        self.combo_used.clear()
        self.active_button_events.clear()
        self.active_combo_events.clear()
        self._on_release_pending.clear()
        self._on_release_combo_pending.clear()
        self._on_release_modifier_pending.clear()
        self._double_click_first_press.clear()
        self._double_click_active_events.clear()

    def create_virtual_device(self, capabilities):
        """Open a virtual input device for the given capabilities."""
        logger.info("Creating virtual input device...")
        controller = UInput(
            capabilities,
            name=self.device_name,
            vendor=0xC251,
            product=0x2005
        )
        logger.info("Virtual input device created")
        return controller

    def cleanup(self):
        """Clean up resources - close virtual device"""
        if self.controller:
            self.controller.close()
            self.controller = None

    @abstractmethod
    async def connect(self) -> bool:
        """Connect to the TourBox device

        Returns:
            True if connection successful, False otherwise
        """
        pass

    @abstractmethod
    async def disconnect(self):
        """Disconnect from the TourBox device"""
        pass

    @abstractmethod
    async def run_connection(self) -> bool:
        """Run a single connection session

        Returns:
            True if should retry connection, False if user requested exit
        """
        pass
