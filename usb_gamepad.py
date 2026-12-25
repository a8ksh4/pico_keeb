'''USB HID gamepad, for the game layer.  It's a plain HID gamepad (not
XInput), with buttons numbered so Linux gives them the standard gamepad
codes: A is BTN_SOUTH, B BTN_EAST, and so on (see BUTTON_* below).  Buttons
past the Xbox set (the N64 C buttons) come through as BTN_TRIGGER_HAPPY1..4.
The d-pad is a hat switch, and the left stick is X/Y.  Like usb_mouse.py,
reports don't allocate.'''

# pylint: disable=import-error

from micropython import const
import machine
from time import ticks_ms, ticks_add, ticks_diff
from usb.device.hid import HIDInterface

# Button bit numbers in the report.  HID button n + 1, so Linux's hid-input
# maps the first 16 to BTN_GAMEPAD + n and the rest to BTN_TRIGGER_HAPPY.
# The gaps (C, Z, L3, R3, ...) are unused.
BUTTON_A = const(0)       # BTN_SOUTH
BUTTON_B = const(1)       # BTN_EAST
BUTTON_Y = const(3)       # BTN_NORTH
BUTTON_X = const(4)       # BTN_WEST
BUTTON_LB = const(6)      # BTN_TL
BUTTON_RB = const(7)      # BTN_TR
BUTTON_LT = const(8)      # BTN_TL2
BUTTON_RT = const(9)      # BTN_TR2
BUTTON_SELECT = const(10)  # BTN_SELECT
BUTTON_START = const(11)  # BTN_START
BUTTON_GUIDE = const(12)  # BTN_MODE
BUTTON_C_UP = const(16)   # BTN_TRIGGER_HAPPY1
BUTTON_C_DOWN = const(17)  # BTN_TRIGGER_HAPPY2
BUTTON_C_LEFT = const(18)  # BTN_TRIGGER_HAPPY3
BUTTON_C_RIGHT = const(19)  # BTN_TRIGGER_HAPPY4
_NUM_BUTTONS = const(20)

# Hat switch values: 0 up, then clockwise in 45 degree steps, 8 centered.
HAT_CENTER = const(8)


class GamepadInterface(HIDInterface):
    '''A gamepad with 20 buttons, a hat d-pad and one analog stick.'''
    def __init__(self, interface_str="pico_keeb Gamepad"):
        super().__init__(
            _GAMEPAD_REPORT_DESC,
            interface_str=interface_str,
            interval_ms=1,  # ask the host to collect reports every 1 ms
        )
        self._buf = bytearray(6)

    def send_report(self, buttons, hat, x, y, timeout_ms=0):
        '''Sends buttons (bit n is BUTTON n), the hat (0..7, or HAT_CENTER)
        and the stick (-127..127, +y is down).  Returns False if the report
        couldn't be sent because the last one is still waiting for the host
        after timeout_ms.  By default it doesn't wait, so the main loop
        doesn't stall: the caller should send it again next tick.'''
        deadline = ticks_add(ticks_ms(), timeout_ms)
        while self.busy():
            if ticks_diff(deadline, ticks_ms()) <= 0:
                return False
            machine.idle()
        buf = self._buf
        buf[0] = buttons & 0xFF
        buf[1] = (buttons >> 8) & 0xFF
        buf[2] = (buttons >> 16) & 0x0F
        buf[3] = hat
        buf[4] = x & 0xFF
        buf[5] = y & 0xFF
        return super().send_report(buf)


# fmt: off
_GAMEPAD_REPORT_DESC = (
    b'\x05\x01'  # Usage Page (Generic Desktop)
    b'\x09\x05'  # Usage (Gamepad)
    b'\xA1\x01'  # Collection (Application)
        b'\x05\x09'  # Usage Page (Buttons)
        b'\x19\x01'  # Usage Minimum (1)
        b'\x29\x14'  # Usage Maximum (20)
        b'\x15\x00'  # Logical Minimum (0)
        b'\x25\x01'  # Logical Maximum (1)
        b'\x75\x01'  # Report Size (1)
        b'\x95\x14'  # Report Count (20)
        b'\x81\x02'  # Input (Data, Variable, Absolute) ;20 button bits
        b'\x75\x04'  # Report Size (4)
        b'\x95\x01'  # Report Count (1)
        b'\x81\x01'  # Input (Constant) ;4 bit padding
        b'\x05\x01'  # Usage Page (Generic Desktop)
        b'\x09\x39'  # Usage (Hat Switch)
        b'\x15\x00'  # Logical Minimum (0)
        b'\x25\x07'  # Logical Maximum (7)
        b'\x35\x00'  # Physical Minimum (0)
        b'\x46\x3B\x01'  # Physical Maximum (315)
        b'\x65\x14'  # Unit (Degrees)
        b'\x75\x04'  # Report Size (4)
        b'\x95\x01'  # Report Count (1)
        b'\x81\x42'  # Input (Data, Variable, Absolute, Null State) ;hat
        b'\x65\x00'  # Unit (None)
        b'\x75\x04'  # Report Size (4)
        b'\x95\x01'  # Report Count (1)
        b'\x81\x01'  # Input (Constant) ;4 bit padding
        b'\x09\x30'  # Usage (X)
        b'\x09\x31'  # Usage (Y)
        b'\x15\x81'  # Logical Minimum (-127)
        b'\x25\x7F'  # Logical Maximum (127)
        b'\x35\x00'  # Physical Minimum (0) ;reset from the hat
        b'\x45\x00'  # Physical Maximum (0)
        b'\x75\x08'  # Report Size (8)
        b'\x95\x02'  # Report Count (2)
        b'\x81\x02'  # Input (Data, Variable, Absolute) ;stick x, y
    b'\xC0'  # End Collection
)
# fmt: on
