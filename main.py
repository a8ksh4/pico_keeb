'''main function!'''

# disable pylint import error:
# pylint: disable=import-error

import machine
machine.freq(200_000_000)  # Set the CPU frequency to 200 MHz

import gc
import array
import input_encoder_pio
import input_stick_pio
import input_matrix_pio
import input_adxl
from input import MouseScaler

import keymap_tallcan as KEYMAP
LOOKUP = KEYMAP.LOOKUP
# Kinds of special actions in the lookup table (see keymap_utils.py).
from keymap_utils import MO, DF, MS_BTN, MS_MOVE, GP_BTN, GP_HAT

# import pyb
# pyb.usb_mode("VCP+HID", hid=pyb.hid_keyboard)
import usb.device
from usb_mouse import MouseInterface
from usb_gamepad import GamepadInterface, HAT_CENTER
from usb.device.keyboard import KeyboardInterface, KeyCode, LEDCode

from time import sleep, ticks_us, ticks_add, ticks_diff

from micropython import const, mem_info, heap_lock, heap_unlock

INPUTS = [input_encoder_pio, input_stick_pio,
          input_matrix_pio, input_adxl]
GYRO = None  # the input_adxl module object, set in main()
# If pio machines are too many instructions, different
# clocks, ..., they need to be on separate pio blocks.
PIO_MAP = [0, 4, 2, None]

PERIOD_MS = 10  # 100Hz
# PERIOD_MS = 1  # 1kHz
PERIOD_US = PERIOD_MS * 1000
# PERIOD_US = 500   # 0.5 kHz
# PERIOD_US = 1000  # 1 kHz

# PERIOD_US = 1_000_000  # 1 Hz
DEBUG_INTERVAL = 30_000_000  # 30 seconds
DEBUG_PRINT = False
# Lock the heap around each tick, so anything that allocates raises a
# MemoryError at the offending line.  For development only: it crashes the
# keyboard on the first allocation, and must be off when DEBUG_PRINT is on.
HEAP_LOCK_TICK = False

# Battery voltage, printed as "BATTERY <millivolts>" for the host's serial
# logger (host/tallcan_serial_log.py).  Placeholder until it's wired up: set
# BATTERY_ADC_PIN to an ADC pin (GPIO 28 is free) and BATTERY_DIVIDER to the
# voltage divider ratio (battery volts / pin volts).
BATTERY_ADC_PIN = None
BATTERY_DIVIDER = 2
BATTERY_INTERVAL = 60_000_000  # 60 seconds

NUM_EVENTS = 9  # max simultaneous events (keys / chords held)

# Ticks that take longer than this print how long each part took, to find
# what's stalling the loop.  The times are kept every tick, in TICK_T:
# 0 tick start, 1..len(INPUTS) after each input module, then after the event
# handling, send_keys and send_mouse.
SLOW_TICK_US = 15_000
# If the loop falls this far behind schedule, it restarts the schedule.
RESYNC_US = 50_000
TICK_T = array.array('i', [0] * 8)

# Returned by lookups for key combinations not in the keymap.  A module level
# constant, so a new tuple isn't built for every lookup.
_NO_ACTION = (None, None, None, None, None, 0, 0)

# Mouse keys (MS_UP, ...) move 1 pixel when pressed, so taps give pixel
# level moves.  Held past MOUSE_KEY_DELAY_MS, they move from MIN to MAX
# speed (pixels per tick) over MOUSE_KEY_ACCEL_MS.
MOUSE_KEY_DELAY_MS = 200
MOUSE_KEY_MIN_SPEED = 1    # 100 px/s at 100 Hz
MOUSE_KEY_MAX_SPEED = 16   # 1600 px/s at 100 Hz
MOUSE_KEY_ACCEL_MS = 1000
# The same in ticks, and speeds in 1/16 px, so the ramp is smooth.
_MK_DELAY = MOUSE_KEY_DELAY_MS // PERIOD_MS
_MK_ACCEL = MOUSE_KEY_ACCEL_MS // PERIOD_MS
_MK_MIN = MOUSE_KEY_MIN_SPEED << 4
_MK_MAX = MOUSE_KEY_MAX_SPEED << 4
# Flip the scroll direction of the encoder wheel.
WHEEL_INVERT = False

# The game layer (KEYMAP.GAME_LAYER) skips the event, chord and hold handling
# and the gyro, and sends its keys straight to the USB gamepad, at a faster
# tick for low latency.
GAME_LAYER = KEYMAP.GAME_LAYER
GAME_PERIOD_US = 2000  # 500 Hz
# Game layer keys: {key bit: action}, for GP_BTN, GP_HAT and DF actions.
GAME_ACTIONS = {bits: entry[0] for bits, entry in LOOKUP[GAME_LAYER].items()
                if entry[0] is not None and not bits & (bits - 1)}
# Hat switch value for each combination of d-pad keys held, indexed by
# up | down << 1 | left << 2 | right << 3.  Opposite directions cancel.
_HAT_DIRS = {(0, -1): 0, (1, -1): 1, (1, 0): 2, (1, 1): 3,
             (0, 1): 4, (-1, 1): 5, (-1, 0): 6, (-1, -1): 7}
HAT_TABLE = bytes(_HAT_DIRS.get((((i >> 3) & 1) - ((i >> 2) & 1),
                                 ((i >> 1) & 1) - (i & 1)), HAT_CENTER)
                  for i in range(16))


class KeyboardEvent:
    '''We pre-allocate a few of these at start and use them to associate
    key presses with actions.  We  call cleanup when the event is done.'''
    def __init__(self):
        self.active = False  # True once queued, until recycled
        self.seq = 0         # queue order, the newest active layer wins
        self.set_layer = None
        self.buttons = 0
        self.modifier = 0
        self.is_held = False
        self.start_time = None
        self.oneshot = False
        self.action = None
        self.move_ticks = 0  # ticks a mouse movement key has been sent

    def cleanup(self):
        '''Resets the event for reuse.'''
        self.active = False
        self.seq = 0
        self.set_layer = None
        self.buttons = 0
        self.modifier = 0
        self.start_time = None
        self.is_held = False
        self.oneshot = False
        self.action = None
        self.move_ticks = 0


class InputState:
    '''An instance of this is passed to the input modules to track state.'''
    def __init__(self, ):
        self.buttons = 0            # accumulated key presses as a bitfield
        self.wheel = 0              # accumulated detents this tick
        self.mouse_x = 0            # fixed-point, e.g. 1/256 px units
        self.mouse_y = 0
        self.mouse_enable = 0
        self.mouse_scaler = MouseScaler()  # smoothing and speed
        self.mouse_buttons = 0      # mouse buttons in the last report
        # Movement that couldn't be sent yet, because the last report was
        # still waiting for the host or it was over the -127..127 limit.
        self.mouse_carry_x = 0
        self.mouse_carry_y = 0
        self.mouse_carry_wheel = 0
        self.mouse_key_rem_x = 0    # mouse key movement left over, 1/16 px
        self.mouse_key_rem_y = 0
        self.default_layer = 0      # set by DF(n)
        # Buttons to ignore until they're released, like the key that
        # switched out of the game layer, so it doesn't act again.
        self.ignore_buttons = 0
        self.game_x = 0             # stick for the gamepad, -256..256
        self.game_y = 0
        self.in_game = False        # the game layer was active last tick
        self.game_last_buttons = 0  # keys held last game tick
        # Gamepad report (buttons, hat, x, y), the last one sent, and
        # whether that's valid (nothing sent since entering the game layer).
        self.gamepad_report = array.array('i', [0] * 4)
        self.gamepad_sent = array.array('i', [0] * 4)
        self.gamepad_sent_valid = False
        self.mouse = MouseInterface()
        self.keyboard = KeyboardInterface()
        self.gamepad = GamepadInterface()
        # A fixed pool of events.  Events are marked active rather than moved
        # between lists, since list append/pop/remove can reallocate.
        self.events = tuple(KeyboardEvent() for _ in range(NUM_EVENTS))
        self.event_seq = 0
        self.current_event = None  # the current event being processed
        # Each event can send a key and a modifier.
        # hid send_keys can pass up to six regular keys,
        # and puts shift ctrl alt gui in the modifyer byte,
        # but we pass them as regular keys.
        self.send_keys = array.array('b', [0] * (2 * NUM_EVENTS))
        # send_keys reads every item it's given, so it gets a view of just the
        # used ones.  Slicing a memoryview allocates, so make them all now.
        send_keys_mv = memoryview(self.send_keys)
        self.send_keys_views = tuple(send_keys_mv[:n]
                                     for n in range(len(self.send_keys) + 1))

    def clear_deltas(self):
        '''After each tick, we clear these values.'''
        self.wheel = 0
        self.mouse_x = 0
        self.mouse_y = 0
        self.mouse_enable = 0

    def ensure_current_event(self):
        '''Make sure we have an event object to work on.  Returns False if
        all events are in use.'''
        if self.current_event is None:
            for event in self.events:
                if not event.active:
                    self.current_event = event
                    break
        return self.current_event is not None

    def queue_current_event(self):
        '''Marks the current event active and clears it.'''
        event = self.current_event
        event.active = True
        self.event_seq += 1
        event.seq = self.event_seq
        self.current_event = None

    def recycle_event(self, event):
        '''Recycles an event back to the idle pool.'''
        event.cleanup()
        if self.current_event is event:
            self.current_event = None


def tick(input_state):
    '''Does stuff every PERIOD_US microseconds.'''
    input_state.clear_deltas()
    mouse = input_state.mouse
    keeb = input_state.keyboard

    game = input_state.default_layer == GAME_LAYER

    # Update all input modules.  The gyro isn't used in the game layer.
    tick_t = TICK_T
    tick_t[0] = ticks_us()
    n = 1
    for im in INPUTS:
        if not (game and im is GYRO):
            im.update_state()
        tick_t[n] = ticks_us()
        n += 1

    ignore = input_state.ignore_buttons
    if ignore:
        ignore &= input_state.buttons  # stop ignoring released keys
        input_state.ignore_buttons = ignore
        input_state.buttons &= ~ignore

    if game:
        game_tick(input_state)
        return

    # Smooth and scale the analog mouse movement.  It's sent with the mouse
    # keys at the end of the tick.
    # print("Mouse enabled:", input_state.mouse_enable)
    if input_state.mouse_enable:
        input_state.mouse_scaler.scale(input_state)
    else:
        input_state.mouse_scaler.reset()
        input_state.mouse_x = 0
        input_state.mouse_y = 0

    # The newest active event that sets a layer wins.
    current_layer = input_state.default_layer
    layer_seq = 0
    for event in input_state.events:
        if event.active and event.set_layer is not None and event.seq > layer_seq:
            current_layer = event.set_layer
            layer_seq = event.seq

    # remove buttons that are part of an active event
    buttons = input_state.buttons
    for event in input_state.events:
        if event.active:
            buttons &= ~event.buttons
    # print(input_state.buttons, '->', buttons)

    # recycle completed events back to the idle pool
    for event in input_state.events:
        if event.active and not (event.buttons & input_state.buttons):
            if DEBUG_PRINT:
                print("Recycling event:", event.action)
                mem_info()
            input_state.recycle_event(event)

    if not input_state.ensure_current_event():
        # Every event is in use, so new presses wait until one is released.
        tick_t[5] = ticks_us()
        send_keys(input_state, keeb)
        tick_t[6] = ticks_us()
        send_mouse(input_state, mouse)
        tick_t[7] = ticks_us()
        return
    current_event = input_state.current_event

    ########
    # New event block
    ########


    current_time = ticks_us()
    tap_action, hold_action, in_chord, \
        tap_oneshot, hold_oneshot, \
        tap_modifier, hold_modifier = LOOKUP[current_layer].get(current_event.buttons, _NO_ACTION)
    hold_reqd = hold_action is not None or in_chord
    any_pressed = current_event.buttons != 0

    if current_event.start_time is not None:
        held_time = ticks_diff(current_time, current_event.start_time)
        current_event.is_held = held_time > KEYMAP.HOLD_TIME_US

    # any new buttons pressed / any of the event's buttons released
    new_pressed = (current_event.buttons & buttons) != buttons
    new_released = (current_event.buttons & buttons) != current_event.buttons
    joined_chord = False
    new_unjoinable = False

    if not buttons and not current_event.buttons:
        pass

    # Starting event
    elif buttons and not current_event.buttons:
        if buttons not in LOOKUP[current_layer]:
            # Keys pressed together that aren't a chord (or part of one),
            # like two mouse keys, get an event each, one per tick, lowest
            # bit first.
            buttons &= -buttons
        current_event.buttons = buttons
        if DEBUG_PRINT:
            print("Event starting:", current_event.buttons, current_event.modifier, 'Layer:', current_layer)
        current_event.start_time = current_time

    elif new_pressed:  # and buttons and current_event.buttons
        combo = current_event.buttons | buttons
        if in_chord and combo in LOOKUP[current_layer]:
            # The new keys make (part of) a chord with this event, so they
            # join it.  The lookup above is now stale, so we wait for the next
            # tick to process it.
            current_event.buttons = combo
            joined_chord = True
        else:
            # The new keys can't join this event, so it's done waiting and
            # the new keys will start their own event.
            new_unjoinable = True

    # Check for event processing needed
    process_current_event = False
    if joined_chord:
        pass
    elif not hold_reqd:
        if any_pressed:
            process_current_event = True
    else:  # hold_reqq!
        if new_released or new_unjoinable:
            assert(any_pressed)
            process_current_event = True
        elif current_event.is_held:  # hold time exceeded
            assert(any_pressed)
            process_current_event = True

    if process_current_event:
        # Check what actions the current event maps to:
        if DEBUG_PRINT:
            print("Tap Action/Mod:", tap_action, tap_modifier)
            print("Hold Action/Mod, in_chord:", hold_action, hold_modifier, in_chord)
        # Hold if held past the hold time, or if another key was pressed
        # meanwhile (like QMK's HOLD_ON_OTHER_KEY_PRESS), so LT(1, ...) then
        # a layer 1 key works.  Without a hold action, like a chord key, it's
        # a tap.
        if (current_event.is_held or new_unjoinable) and hold_action is not None:
            action = hold_action
            oneshot = hold_oneshot
            modifier = hold_modifier
        else:  # Tap
            action = tap_action
            oneshot = tap_oneshot
            modifier = tap_modifier

        current_event.oneshot = oneshot
        current_event.modifier = modifier

        kind = action & 0xFF00 if action is not None else 0
        if kind == MO:
            current_event.set_layer = action & 0xFF
        elif kind == DF:
            input_state.default_layer = action & 0xFF
        else:
            current_event.action = action  # key, modifier or mouse key

        input_state.queue_current_event()  # move to active list
        if DEBUG_PRINT:
            print("Event queued:", current_event.action)

    tick_t[5] = ticks_us()
    send_keys(input_state, keeb)
    tick_t[6] = ticks_us()
    send_mouse(input_state, mouse)
    tick_t[7] = ticks_us()


def enter_game(input_state):
    '''Switches to the game layer: drops all keyboard events and releases
    every key and mouse button, since game_tick doesn't send them.'''
    for event in input_state.events:
        input_state.recycle_event(event)
    input_state.current_event = None
    send_keys(input_state, input_state.keyboard)
    input_state.mouse.send_report(0, 0, 0, 0, timeout_ms=20)
    input_state.mouse_buttons = 0
    input_state.mouse_carry_x = 0
    input_state.mouse_carry_y = 0
    input_state.mouse_carry_wheel = 0
    # Keys already held, like the one that switched here, aren't new presses.
    input_state.game_last_buttons = input_state.buttons
    input_state.gamepad_sent_valid = False
    input_state.in_game = True


def leave_game(input_state, key_bit):
    '''Switches out of the game layer, centering the gamepad.'''
    input_state.gamepad.send_report(0, HAT_CENTER, 0, 0, timeout_ms=20)
    # The key that switched out is still held, and would act again.
    input_state.ignore_buttons |= key_bit
    input_state.in_game = False


def _game_axis(v):
    '''Scales the stick's -256..256 to the report's -127..127.'''
    v = (v * 127) >> 8 if v > 0 else -((-v * 127) >> 8)
    return _clamp127(v)


def game_tick(input_state):
    '''The game layer: each key maps straight to a gamepad button or d-pad
    direction, with no events, chords or hold times, and the stick is the
    gamepad's left stick.  A report is sent when anything changes.'''
    if not input_state.in_game:
        enter_game(input_state)
    tick_t = TICK_T
    tick_t[5] = ticks_us()
    tick_t[6] = tick_t[5]

    buttons = input_state.buttons
    new = buttons & ~input_state.game_last_buttons
    input_state.game_last_buttons = buttons
    gp_buttons = 0
    dpad = 0
    b = buttons
    while b:
        bit = b & -b
        b ^= bit
        action = GAME_ACTIONS.get(bit)
        if action is None:
            continue
        kind = action & 0xFF00
        if kind == GP_BTN:
            gp_buttons |= 1 << (action & 0xFF)
        elif kind == GP_HAT:
            dpad |= 1 << (action & 0xFF)
        elif kind == DF and bit & new:
            input_state.default_layer = action & 0xFF
            leave_game(input_state, bit)
            tick_t[7] = ticks_us()
            return

    report = input_state.gamepad_report
    report[0] = gp_buttons
    report[1] = HAT_TABLE[dpad]
    report[2] = _game_axis(input_state.game_x)
    report[3] = _game_axis(input_state.game_y)
    sent = input_state.gamepad_sent
    if (not input_state.gamepad_sent_valid or report[0] != sent[0]
            or report[1] != sent[1] or report[2] != sent[2]
            or report[3] != sent[3]):
        # Doesn't wait for the host to collect the last report.  If it's
        # still waiting, this is sent next tick instead.
        if input_state.gamepad.send_report(report[0], report[1],
                                           report[2], report[3]):
            sent[0] = report[0]
            sent[1] = report[1]
            sent[2] = report[2]
            sent[3] = report[3]
            input_state.gamepad_sent_valid = True
    tick_t[7] = ticks_us()


def report_slow_tick(loop_start):
    '''Prints how long each part of a slow tick took, in us.  Only called
    for slow ticks, so it's okay that it allocates.'''
    t = TICK_T
    print("SLOW TICK", ticks_diff(t[7], loop_start), "us:",
          "before tick", ticks_diff(t[0], loop_start),
          "inputs", [ticks_diff(t[n], t[n - 1]) for n in range(1, 5)],
          "events", ticks_diff(t[5], t[4]),
          "send_keys", ticks_diff(t[6], t[5]),
          "send_mouse", ticks_diff(t[7], t[6]))


def send_keys(input_state, keeb):
    '''Sends the keys and modifiers of all active events.'''
    send_keys_num = 0
    for event in input_state.events:
        if not event.active:
            continue
        # Keycodes are 0..0xFF and modifiers are negative, other actions are
        # handled elsewhere.
        action = event.action
        if action is not None and action < 0x100:
            input_state.send_keys[send_keys_num] = action
            send_keys_num += 1
        if event.modifier < 0:
            # print("sent modifier:", event.modifier)
            input_state.send_keys[send_keys_num] = event.modifier
            send_keys_num += 1

    # Send keys to the hid keyboard interface
    send_keys_view = input_state.send_keys_views[send_keys_num]
    result = keeb.send_keys(send_keys_view, timeout_ms=100)
    if not result and DEBUG_PRINT:
        print("Failed to send keys:", input_state.send_keys[:send_keys_num])


def _clamp(v, limit):
    '''Clamps v to -limit..limit.'''
    if v < -limit:
        return -limit
    if v > limit:
        return limit
    return v


def _clamp127(v):
    '''Clamps v to the -127..127 a mouse report allows.'''
    return _clamp(v, 127)


def mouse_key_speed(event):
    '''Returns how far a held mouse movement key moves this tick, in 1/16 px,
    and counts the tick.  1 px on the first tick, then nothing until the
    delay is over, then speeding up from min to max.'''
    t = event.move_ticks
    if t < _MK_ACCEL + _MK_DELAY:  # stop counting at max speed, no big ints
        event.move_ticks = t + 1
    if t == 0:
        return 16
    if t < _MK_DELAY:
        return 0
    t -= _MK_DELAY
    if t >= _MK_ACCEL:
        return _MK_MAX
    return _MK_MIN + (_MK_MAX - _MK_MIN) * t // _MK_ACCEL


def send_mouse(input_state, mouse):
    '''Sends one mouse report with the analog movement (stick, gyro, already
    scaled at the start of the tick), the wheel, and the buttons and movement
    of active mouse key events.  Nothing is sent if nothing changed.'''
    buttons = 0
    dx = input_state.mouse_x
    dy = input_state.mouse_y
    wheel = -input_state.wheel if WHEEL_INVERT else input_state.wheel
    key_dx = 0  # mouse key movement, in 1/16 px
    key_dy = 0
    for event in input_state.events:
        if not event.active or event.action is None:
            continue
        kind = event.action & 0xFF00
        arg = event.action & 0xFF
        if kind == MS_BTN:
            buttons |= 1 << arg
        elif kind == MS_MOVE:
            speed = mouse_key_speed(event)
            if arg == 0:
                key_dy -= speed
            elif arg == 1:
                key_dy += speed
            elif arg == 2:
                key_dx -= speed
            else:
                key_dx += speed

    # Mouse key movement is in 1/16 px.  Carry the remainder to the next tick
    # so slow speeds still add up, or drop it once the keys are released.
    if key_dx or key_dy:
        key_dx += input_state.mouse_key_rem_x
        key_dy += input_state.mouse_key_rem_y
        # On magnitudes, since >> rounds negative values away from 0.
        px = (key_dx if key_dx > 0 else -key_dx) >> 4
        py = (key_dy if key_dy > 0 else -key_dy) >> 4
        px = px if key_dx > 0 else -px
        py = py if key_dy > 0 else -py
        input_state.mouse_key_rem_x = key_dx - (px << 4)
        input_state.mouse_key_rem_y = key_dy - (py << 4)
        dx += px
        dy += py
    else:
        input_state.mouse_key_rem_x = 0
        input_state.mouse_key_rem_y = 0

    dx += input_state.mouse_carry_x
    dy += input_state.mouse_carry_y
    wheel += input_state.mouse_carry_wheel
    if buttons != input_state.mouse_buttons or dx or dy or wheel:
        send_dx = _clamp127(dx)
        send_dy = _clamp127(dy)
        send_wheel = _clamp127(wheel)
        # This doesn't wait for the last report to be collected by the host,
        # since that stalled the loop.  If it's still waiting, everything is
        # sent next tick instead.  Buttons are remembered only once sent.
        if mouse.send_report(buttons, send_dx, send_dy, send_wheel):
            input_state.mouse_buttons = buttons
            dx -= send_dx
            dy -= send_dy
            wheel -= send_wheel
        # Don't let a disconnected host build up a huge jump.
        input_state.mouse_carry_x = _clamp(dx, 1000)
        input_state.mouse_carry_y = _clamp(dy, 1000)
        input_state.mouse_carry_wheel = _clamp(wheel, 127)
    else:
        input_state.mouse_carry_x = 0
        input_state.mouse_carry_y = 0
        input_state.mouse_carry_wheel = 0


def report_battery(adc):
    '''Prints the battery voltage for the host's serial logger.'''
    millivolts = adc.read_u16() * 3300 * BATTERY_DIVIDER // 65535
    print("BATTERY", millivolts)


def main():
    '''Main program loop...'''
    # global INPUT_STATE
    global INPUTS, GYRO

    print("Get shapes of all inputs to build state shaps...")
    state_num_keys = 0

    input_state = InputState()
    new = []
    for im in INPUTS:
        im_obj = im.InputModule(input_state, DEBUG_PRINT)
        new.append(im_obj)
        print("  * Input module:", im.__name__)
        im_keys_num = im_obj.get_num_keys()
        print('    ', im.__name__, im_keys_num)
        state_num_keys += im_keys_num
    INPUTS = new
    GYRO = INPUTS[3]  # input_adxl, skipped in the game layer
    print("  * State total keys:", state_num_keys)


    # Enable usb mouse
    print("Initializing USB mouse and keyboard...")
    print("pyboard will crash, re-run it to reconnect serial.")
    sleep(1)
    usb.device.get().init(input_state.keyboard,
                          input_state.mouse,
                          input_state.gamepad,
                          builtin_driver=True)
    while not ( input_state.keyboard.is_open()
                and input_state.mouse.is_open()
                and input_state.gamepad.is_open() ):
        pass
    sleep(5)  # Wait for reconnect before continuiing...
    print("Mouse and keyboard are initialized...")

    print("Initializing input moudles...")
    state_num_keys = 0  # reset to count keys as we init each module
    for im, pio_addr in zip(INPUTS, PIO_MAP):
        print("Initializing", im, pio_addr)
        im_keys_num = im.get_num_keys()
        # state_num_keys is the bit offset that the module can write at.
        im.init(state_num_keys, pio_addr)
        state_num_keys += im_keys_num
        # print(dir(im))

    # keymap.LOOKUP
    # {layer: {bitfield: (action, action_args, delay_ms, ?????)}}
    # by layer table of key press (combinatinos) to actions.
    # delay is for chords - pressed keys could be a chord or part of a larger chord,
    # so we either wait for the delay tieout or for any of the keys to be released 
    # to trigger the action.  

    battery_adc = None
    if BATTERY_ADC_PIN is not None:
        battery_adc = machine.ADC(machine.Pin(BATTERY_ADC_PIN))

    print("Looping forever...")
    gc.collect()
    next_t = ticks_us()
    next_debug_t = next_t
    next_battery_t = next_t
    # Time left over after each tick, in us.  Integer math, since floats
    # allocate.  A negative min means a tick overran its period.
    slack_avg = 0
    slack_min = PERIOD_US
    while True:
        loop_start = ticks_us()
        if ticks_diff(next_debug_t, ticks_us()) <= 0:
            next_debug_t = ticks_add(ticks_us(), DEBUG_INTERVAL)
            print("Tick slack avg/min (us):", slack_avg, slack_min)
            slack_min = PERIOD_US
            print("Debug info:")
            print("  * Layer:", input_state.default_layer)
            print("  * Active events:", sum(1 for e in input_state.events if e.active))
            print("  * Current event:", input_state.current_event)
            print("  * Buttons:", input_state.buttons)
            print("  * Mouse enable:", input_state.mouse_enable)
            print("  * Mouse x/y:", input_state.mouse_x, input_state.mouse_y)
            print("  * Wheel:", input_state.wheel)
            print()
            mem_info()
        if battery_adc and ticks_diff(next_battery_t, ticks_us()) <= 0:
            next_battery_t = ticks_add(ticks_us(), BATTERY_INTERVAL)
            report_battery(battery_adc)
        if HEAP_LOCK_TICK:
            heap_lock()
            try:
                tick(input_state)
            finally:
                heap_unlock()
        else:
            tick(input_state)
        if ticks_diff(TICK_T[7], loop_start) > SLOW_TICK_US:
            report_slow_tick(loop_start)
        next_t = ticks_add(next_t, GAME_PERIOD_US if input_state.in_game
                           else PERIOD_US)
        slack = ticks_diff(next_t, ticks_us())
        if slack < -RESYNC_US:
            # Far behind schedule, e.g. after a stall.  Start the schedule
            # over rather than running ticks back to back to catch up.
            next_t = ticks_us()
        slack_avg += (slack - slack_avg) >> 4
        if slack < slack_min:
            slack_min = slack
        while ticks_diff(next_t, ticks_us()) > 0:
            pass


if __name__ == "__main__":
    
    # Your main code logic here
    main()
