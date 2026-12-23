'''USB HID mouse with a scroll wheel.  The usb.device.mouse MouseInterface
from micropython-lib only reports buttons and x/y, so this replaces it.
It sends one report with everything in it, rather than a report per button
change or movement, and doesn't allocate per report.'''

# pylint: disable=import-error

from micropython import const
import machine
from time import ticks_ms, ticks_add, ticks_diff
from usb.device.hid import HIDInterface

_INTERFACE_PROTOCOL_MOUSE = const(0x02)


class MouseInterface(HIDInterface):
    '''A three button USB mouse with a scroll wheel.'''
    def __init__(self, interface_str="pico_keeb Mouse"):
        super().__init__(
            _MOUSE_REPORT_DESC,
            protocol=_INTERFACE_PROTOCOL_MOUSE,
            interface_str=interface_str,
            interval_ms=1,  # ask the host to collect reports every 1 ms
        )
        self._buf = bytearray(4)

    def send_report(self, buttons, dx, dy, wheel, timeout_ms=0):
        '''Sends buttons (bit 0 left, 1 right, 2 middle), movement and wheel
        detents (positive scrolls up).  dx, dy and wheel must be in
        -127..127.  Returns False if the report couldn't be sent, e.g. the
        last one is still waiting for the host after timeout_ms.  By default
        it doesn't wait at all, since waiting stalls the main loop: the
        caller should send it again next tick.'''
        # Wait for the last report to go out before changing the buffer it's
        # being sent from.  busy() is False when the host isn't connected.
        deadline = ticks_add(ticks_ms(), timeout_ms)
        while self.busy():
            if ticks_diff(deadline, ticks_ms()) <= 0:
                return False
            machine.idle()
        buf = self._buf
        buf[0] = buttons
        buf[1] = dx & 0xFF
        buf[2] = dy & 0xFF
        buf[3] = wheel & 0xFF
        return super().send_report(buf)


# Three button mouse HID report descriptor, based on Appendix E.10 of the
# HID v1.11 document, with a wheel byte added after x and y.
# fmt: off
_MOUSE_REPORT_DESC = (
    b'\x05\x01'  # Usage Page (Generic Desktop)
        b'\x09\x02'  # Usage (Mouse)
    b'\xA1\x01'  # Collection (Application)
        b'\x09\x01'  # Usage (Pointer)
        b'\xA1\x00'  # Collection (Physical)
            b'\x05\x09'  # Usage Page (Buttons)
                b'\x19\x01'  # Usage Minimum (01),
                b'\x29\x03'  # Usage Maximum (03),
                b'\x15\x00'  # Logical Minimum (0),
                b'\x25\x01'  # Logical Maximum (1),
                b'\x95\x03'  # Report Count (3),
                b'\x75\x01'  # Report Size (1),
                b'\x81\x02'  # Input (Data, Variable, Absolute), ;3 button bits
                b'\x95\x01'  # Report Count (1),
                b'\x75\x05'  # Report Size (5),
                b'\x81\x01'  # Input (Constant), ;5 bit padding
            b'\x05\x01'  # Usage Page (Generic Desktop),
                b'\x09\x30'  # Usage (X),
                b'\x09\x31'  # Usage (Y),
                b'\x09\x38'  # Usage (Wheel),
                b'\x15\x81'  # Logical Minimum (-127),
                b'\x25\x7F'  # Logical Maximum (127),
                b'\x75\x08'  # Report Size (8),
                b'\x95\x03'  # Report Count (3),
                b'\x81\x06'  # Input (Data, Variable, Relative), ;x, y, wheel bytes
        b'\xC0'  # End Collection
    b'\xC0'  # End Collection
)
# fmt: on
