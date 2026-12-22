"""macOS key event intercept for HotkeyListener: swallow a triggered hotkey's keys."""

import logging
import os
import time

# Raw event trace for #90 (first push-to-talk press after idle released early).
# Off unless CLAUDE_STT_HOTKEY_TRACE is set or the file "hotkey-trace" exists in
# the config dir (the menu bar app does not pass shell env); logs only hotkey keycodes and
# non-key event types (tap disabled, media keys), never other keys.
TRACE_LOGGER = "claude_stt.hotkey.raw"
TRACE_ENV = "CLAUDE_STT_HOTKEY_TRACE"
_raw = logging.getLogger(TRACE_LOGGER)
_raw.setLevel(logging.INFO)  # never inherit DEBUG from --log-level; only the switch turns it on

_KEY_DOWN, _KEY_UP, _FLAGS_CHANGED = 10, 11, 12
_TAP_DISABLED = {0xFFFFFFFE: "tap_disabled_by_timeout", 0xFFFFFFFF: "tap_disabled_by_user_input"}


TRACE_FLAG_FILE = "hotkey-trace"


def configure_trace(config_dir=None) -> bool:
    """Enable the raw hotkey trace at debug level when switched on."""
    flag = config_dir is not None and os.path.exists(os.path.join(config_dir, TRACE_FLAG_FILE))
    if os.environ.get(TRACE_ENV) or flag:
        _raw.setLevel(logging.DEBUG)
        return True
    _raw.setLevel(logging.INFO)
    return False

# macOS device-dependent modifier flag bits (NX_DEVICE*KEYMASK) by virtual
# keycode. The generic masks cannot tell left from right while the other side
# is held, so a flagsChanged event is classified with these.
_MAC_MODIFIER_FLAG_BITS = {
    59: 0x1, 62: 0x2000,  # ctrl left/right
    56: 0x2, 60: 0x4,  # shift left/right
    55: 0x8, 54: 0x10,  # cmd left/right
    58: 0x20, 61: 0x40,  # alt left/right
}


class MacInterceptMixin:
    """Needs _lock, _logger, _bindings, _suppressed_vks, _swallow_press_vks, _held_char_vks,
    _pending_injected, _own_pid, on_other_key, _handle_press and
    _handle_release from HotkeyListener."""

    def _intercept_event(self, event_type, event):
        """macOS-only: swallow the keys of a triggered hotkey, pass everything else.

        pynput calls this after _on_press/_on_release have handled the same
        event, so the bindings' active state is already up to date. Events this
        process injected itself (Cmd+V, typed text, undo Backspaces) pass
        untouched and change no state.
        """
        try:
            from Quartz import (
                CGEventGetIntegerValueField,
                kCGEventFlagsChanged,
                kCGEventKeyDown,
                kCGEventSourceUnixProcessID,
                kCGKeyboardEventAutorepeat,
                kCGKeyboardEventKeycode,
            )
            pending, self._pending_injected = self._pending_injected, []
            source_pid = CGEventGetIntegerValueField(event, kCGEventSourceUnixProcessID)
            if pending and source_pid == self._own_pid:
                return event  # sent by this process: no state change, no invalidation
            for is_press, key in pending:  # injected by another process
                (self._handle_press if is_press else self._handle_release)(key)

            if event_type in _TAP_DISABLED:
                self._trace_other(event_type, event)
                return event
            if event_type not in (_KEY_DOWN, _KEY_UP, _FLAGS_CHANGED):
                self._trace_other(event_type, event)
            vk = CGEventGetIntegerValueField(event, kCGKeyboardEventKeycode)
            is_repeat = CGEventGetIntegerValueField(event, kCGKeyboardEventAutorepeat) != 0
            if _raw.isEnabledFor(logging.DEBUG) and any(vk in b.vks for b in self._bindings):
                self._trace_key(event_type, event, vk, is_repeat, source_pid)
            is_key_down = event_type == kCGEventKeyDown
            if event_type == kCGEventFlagsChanged:
                is_key_down = self._modifier_is_down(event, vk)
            with self._lock:
                suppress = self._should_suppress(vk, is_key_down, is_repeat=is_repeat)
            if suppress:
                self._logger.debug("Intercept: suppressing vk=%d", vk)
                return None
            if event_type == kCGEventKeyDown and self.on_other_key is not None:
                self.on_other_key()
        except Exception:
            self._logger.exception("Intercept error")
        return event

    def _trace_key(self, event_type, event, vk: int, is_repeat: bool, source_pid: int) -> None:
        """Debug trace of one hotkey event: type, keycode, repeat, physical state."""
        try:
            from Quartz import (
                CGEventGetTimestamp,
                CGEventSourceKeyState,
                kCGEventSourceStateHIDSystemState,
            )

            held = bool(CGEventSourceKeyState(kCGEventSourceStateHIDSystemState, vk))
            event_ns = CGEventGetTimestamp(event)
        except Exception as exc:  # trace only, never break the intercept
            held, event_ns = None, type(exc).__name__
        _raw.debug(
            "hotkey_raw type=%s vk=%d repeat=%d src_pid=%d hid_down=%s event_ts=%s mono=%.3f",
            {_KEY_DOWN: "down", _KEY_UP: "up", _FLAGS_CHANGED: "flags"}.get(event_type, event_type),
            vk, int(is_repeat), source_pid, held, event_ns, time.monotonic(),
        )

    def _trace_other(self, event_type, event) -> None:
        """Log tap-disabled and other non-key events (at info: they are rare and matter)."""
        name = _TAP_DISABLED.get(event_type)
        if name:
            self._logger.warning("Hotkey event tap: %s", name)
        elif _raw.isEnabledFor(logging.DEBUG):
            _raw.debug("hotkey_raw type=%s mono=%.3f", event_type, time.monotonic())

    def _modifier_is_down(self, event, vk: int) -> bool:
        """Press or release of a flagsChanged event, from the key's own flag bit.

        Falls back to "release" (the behavior before #41) for keycodes without a
        known bit or when the flags cannot be read.
        """
        bit = _MAC_MODIFIER_FLAG_BITS.get(vk)
        if bit is None:
            self._logger.debug("Intercept: no device flag bit for vk=%d, reading it as release", vk)
            return False
        try:
            from Quartz import CGEventGetFlags

            return bool(CGEventGetFlags(event) & bit)
        except Exception as exc:
            self._logger.debug("Intercept: cannot read event flags for vk=%d: %s", vk, exc)
            return False

    def _binding_has_vk(self, binding, vk: int) -> bool:
        if vk in binding.vks:
            return True
        return any(self._held_char_vks.get(k) == vk for k in binding.keys)

    def _should_suppress(self, vk: int, is_key_down: bool, is_repeat: bool = False) -> bool:
        """Whether a key event belongs to a triggered hotkey. Call with the lock held.

        A key is swallowed from the press that completes the full combination
        until its own release, even if a modifier is let go first. Matching the
        keycode alone would swallow every plain Space system-wide when the
        hotkey is ctrl+shift+space.
        """
        if is_key_down and vk in self._swallow_press_vks:
            # The press that cancelled a recording (#60): swallow it and its release.
            self._swallow_press_vks.discard(vk)
            self._suppressed_vks.add(vk)
            return True
        if vk in self._suppressed_vks:
            if not is_key_down:
                self._suppressed_vks.discard(vk)  # key-up or modifier release
                return True
            if is_repeat:
                return True  # still held down
            # Fresh press: its release was missed. Swallow it only if it is part
            # of an active binding again (checked below).
            self._suppressed_vks.discard(vk)
        if any(b.active and self._binding_has_vk(b, vk) for b in self._bindings):
            self._suppressed_vks.add(vk)
            return True
        return False
