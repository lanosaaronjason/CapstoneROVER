#!/usr/bin/env python3
"""
rover_motor_test.py — Bench bring-up for the tracked chassis
=============================================================
Run this on the Pi BEFORE rover_controller.py, with the chassis on blocks
so the tracks spin free:

    python3 rover_motor_test.py

It answers the four questions the main program cannot answer for itself,
each of which is a config value in rover_config.py:

  1. Does the board answer on I2C at all?        → wiring / power
  2. Which track is on which channel?            → MOTOR_CHANNEL_*
  3. Which way does each track turn?             → MOTOR_INVERT_* / SWAP
  4. How many encoder pulses per wheel turn?     → ENCODER_PULSES_PER_REV

It also reads pack voltage so you can compare it against a multimeter
before trusting the dashboard battery reading.

Every test stops the motors when it finishes, and Ctrl+C stops them too.
Nothing here writes to rover_config.py — it prints the values it worked
out and you edit them in, so a bad run cannot corrupt a good config.
"""

import sys
import time

import rover_config as cfg
import rover_motor_driver as motordrv

JOG_PWM = 30          # gentle duty for direction checks — enough to see
JOG_SECONDS = 1.5


def banner(text):
    print("\n" + "=" * 58)
    print(f"  {text}")
    print("=" * 58)


def ask(prompt):
    try:
        return input(f"  {prompt} ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return ''


def confirm(prompt):
    return ask(f"{prompt} [y/N]").startswith('y')


# ─────────────────────────────────────────────────────────────────────────
# 1. Connection and battery
# ─────────────────────────────────────────────────────────────────────────

def test_connection(driver):
    banner("1. Board connection")
    if not driver.available:
        print("  FAILED — the board did not answer.")
        print()
        print("  Check, in this order:")
        print("    - Is the board powered? It needs the 11.1V pack on its")
        print("      3-pin port. It will not answer on I2C without it.")
        print("    - Is I2C enabled?  sudo raspi-config > Interface > I2C")
        print("    - Does it appear?  sudo i2cdetect -y 1   (look for 34)")
        print("    - SDA to pin 3, SCL to pin 5, GND to pin 6.")
        print("    - The IIC port's 5V pin is input only — leave it off.")
        return False
    print(f"  OK — board responding at 0x{cfg.MOTOR_I2C_ADDR:02X} "
          f"on bus {cfg.MOTOR_I2C_BUS}.")
    print(f"  Control mode: {driver.control_mode}   "
          f"motor type: {cfg.MOTOR_TYPE}   "
          f"encoder polarity: {cfg.MOTOR_ENCODER_POLARITY}")
    return True


def test_battery(driver):
    banner("2. Pack voltage")
    readings = []
    for _ in range(5):
        mv = driver.read_battery_mv()
        if mv:
            readings.append(mv)
        time.sleep(0.2)

    if not readings:
        print("  No reading. The ADC returned nothing — battery telemetry")
        print("  will stay disabled, but the motors can still be tested.")
        return

    avg = sum(readings) / len(readings)
    print(f"  Board reports: {avg / 1000.0:.2f} V  "
          f"({avg:.0f} mV, {len(readings)} samples)")
    print(f"  Per cell:      {avg / 1000.0 / cfg.BATTERY_CELLS:.2f} V")
    print()
    print("  Compare this against a multimeter across the pack. Hiwonder")
    print("  does not publish this ADC's accuracy, so if the two disagree")
    print("  by more than about 0.2 V, note the offset — the dashboard")
    print("  percentage inherits that error.")
    print()
    print("  Reference: 12.6 V full, 11.1 V nominal, ~9.0 V BMS cutoff.")


# ─────────────────────────────────────────────────────────────────────────
# 3. Channel and direction
# ─────────────────────────────────────────────────────────────────────────

def jog_channel(driver, channel, value, label):
    """Drive one raw channel briefly, then stop."""
    outputs = [0, 0, 0, 0]
    outputs[channel] = value
    print(f"  -> {label} ...")
    driver._write_outputs(tuple(outputs))     # raw, bypasses side mapping
    time.sleep(JOG_SECONDS)
    driver.stop()
    time.sleep(0.4)


def test_channels(driver):
    banner("3. Channel mapping and direction")
    print("  Each track is driven on its own for a moment. Watch which one")
    print("  moves and which way the TOP of the track travels.")
    print()
    print("  CHASSIS ON BLOCKS. Tracks must spin free.")
    if not confirm("Ready?"):
        print("  Skipped.")
        return None

    results = {}
    for name, channel in (("LEFT (M1)", cfg.MOTOR_CHANNEL_LEFT),
                          ("RIGHT (M2)", cfg.MOTOR_CHANNEL_RIGHT)):
        print()
        jog_channel(driver, channel, JOG_PWM, f"{name} positive")
        moved = ask(f"Which track moved? [l]eft / [r]ight / [n]either")
        if moved.startswith('n'):
            print(f"     Nothing moved on channel {channel}. Check that the")
            print(f"     motor is plugged into the 6-pin 2.0mm port, not the")
            print(f"     1.25mm one, and that the pack can supply the current.")
            results[name] = None
            continue
        direction = ask("Did the top of the track move "
                        "[f]orward or [b]ackward?")
        results[name] = {
            'side_seen': 'left' if moved.startswith('l') else 'right',
            'forward': direction.startswith('f'),
        }

    print()
    print("  Suggested rover_config.py values:")

    left, right = results.get("LEFT (M1)"), results.get("RIGHT (M2)")
    if not left or not right:
        print("    (incomplete — one channel did not move)")
        return results

    swap = left['side_seen'] == 'right'
    print(f"    MOTOR_SWAP_SIDES   = {swap}"
          + ("    # M1 is physically the right track" if swap else ""))
    # A positive channel value must produce forward motion. If it did not,
    # that side needs inverting.
    print(f"    MOTOR_INVERT_LEFT  = {not left['forward']}")
    print(f"    MOTOR_INVERT_RIGHT = {not right['forward']}")
    print()
    print("  Set those, then re-run this test — both tracks should now read")
    print("  forward on a positive value.")
    return results


# ─────────────────────────────────────────────────────────────────────────
# 4. Combined movement, through the real motor layer
# ─────────────────────────────────────────────────────────────────────────

def test_movement(driver):
    banner("4. Movement commands")
    print("  Drives each command through rover_hardware.execute_command(),")
    print("  the same path the operator's controls use — so this checks the")
    print("  inversion and swap settings end to end, not just the board.")
    print()
    if not confirm("Chassis still on blocks?"):
        print("  Skipped.")
        return

    import rover_hardware as hw
    hw.setup_motors(driver=driver)

    for cmd, expect in (
        ('FORWARD',  'both tracks forward'),
        ('BACKWARD', 'both tracks backward'),
        ('LEFT',     'tracks counter-rotating'),
        ('RIGHT',    'tracks counter-rotating the other way'),
    ):
        print(f"\n  -> {cmd}  (expect: {expect})")
        try:
            hw.execute_command(cmd, speed=40)
            time.sleep(JOG_SECONDS)
        finally:
            hw.execute_command('STOP', speed=0)
        time.sleep(0.4)
        if not ask("Correct? [y/n]").startswith('y'):
            print("     Note which command was wrong. FORWARD or BACKWARD")
            print("     wrong means an inversion setting; LEFT/RIGHT swapped")
            print("     while forward is fine means MOTOR_SWAP_SIDES.")

    print("\n  Movement test done — motors stopped.")


# ─────────────────────────────────────────────────────────────────────────
# 5. Encoder calibration
# ─────────────────────────────────────────────────────────────────────────

def test_encoders(driver):
    banner("5. Encoder calibration")
    print("  This measures ENCODER_PULSES_PER_REV, which no datasheet gives")
    print("  for these motors: the board's assumed ratio for motor type 3")
    print("  does not match a 45:1 JGB3865, so it has to be counted.")
    print()

    counts = driver.read_encoders()
    if counts is None:
        print("  No encoder data. The board answered but register 0x3C read")
        print("  nothing — check the motor cables carry the encoder wires")
        print("  (6-pin, not a 2-wire motor lead).")
        return

    print(f"  Current raw counts (M1..M4): {counts}")
    if not confirm("Measure pulses per revolution now?"):
        return

    turns = ask("How many full wheel turns will you make by hand? [10]") or "10"
    try:
        turns = float(turns)
        if turns <= 0:
            raise ValueError
    except ValueError:
        print("  Not a number — skipping.")
        return

    driver.reset_encoders()
    time.sleep(0.2)
    print()
    print(f"  Now turn the LEFT track's drive sprocket exactly {turns:g} full")
    print("  revolutions by hand, in the forward direction.")
    ask("Press Enter when done.")

    counts = driver.read_encoders()
    if counts is None:
        print("  Read failed.")
        return

    left_pulses = counts[cfg.MOTOR_CHANNEL_LEFT]
    print(f"\n  Counted: {left_pulses} pulses over {turns:g} revolutions")

    if left_pulses == 0:
        print("  Zero pulses. Either the sprocket did not turn, or the")
        print("  encoder leads are not connected on that motor.")
        return
    if left_pulses < 0:
        print("  Negative count — the encoder reads backward for the")
        print("  direction you turned. That is what MOTOR_ENCODER_POLARITY")
        print("  corrects. Try flipping it to "
              f"{0 if cfg.MOTOR_ENCODER_POLARITY else 1} and re-running.")

    per_rev = abs(left_pulses) / turns
    print(f"\n  Suggested rover_config.py value:")
    print(f"    ENCODER_PULSES_PER_REV = {per_rev:.0f}")
    print()
    print("  Repeat two or three times and average — hand-turning is not")
    print("  precise, and this constant scales every distance the rover")
    print("  ever reports.")
    print()
    print("  Also measure the drive sprocket's effective diameter in mm and")
    print("  set WHEEL_DIAMETER_MM. Until both are set, the odometry helper")
    print("  returns None rather than a confidently wrong distance.")


# ─────────────────────────────────────────────────────────────────────────

def main():
    banner("IronScout — tracked chassis bring-up")
    print("  Hiwonder 4-channel encoder motor module, I2C 0x34")
    print()
    print("  SAFETY: chassis on blocks, tracks free to spin, nothing")
    print("  near them. Ctrl+C stops the motors at any point.")

    driver = motordrv.open_driver()

    try:
        if not test_connection(driver):
            return 1
        test_battery(driver)
        test_channels(driver)
        test_movement(driver)
        test_encoders(driver)

        banner("Done")
        print("  Copy the suggested values into rover_config.py, re-run this")
        print("  until every check reads correct, then start the rover with:")
        print("      python3 rover_controller.py")
        print()
        print("  Closed-loop speed control (MOTOR_CONTROL_MODE = 'speed')")
        print("  holds speed on slopes, but only switch to it once the")
        print("  encoders count cleanly in both directions above — a wrong")
        print("  polarity there makes the motors run away.")
        return 0

    except KeyboardInterrupt:
        print("\n\n  Interrupted — stopping motors.")
        return 130
    finally:
        driver.close()
        print("  Motors stopped, bus closed.")


if __name__ == '__main__':
    sys.exit(main())