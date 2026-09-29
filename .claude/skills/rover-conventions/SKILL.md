---
name: rover-conventions
description: Hardware pin map, serial protocol, and coding rules for the rover. Use when writing, reviewing, or debugging firmware, motor control, or sensor code.
---

## Hardware
- Microcontroller: <e.g. ESP32 / Arduino Uno / Raspberry Pi Pico>
- Motor driver: <e.g. L298N> — IN1=<pin>, IN2=<pin>, ENA=<pin>
- Ultrasonic sensor: TRIG=<pin>, ECHO=<pin>
- <other components>

## Serial protocol
- <baud> baud, newline-terminated
- Commands: <your format, e.g. MV <left> <right> | STOP | STAT>

## Coding rules
- Every motor command must have a watchdog timeout
- No blocking delays over 50ms in the main loop
- <your own rules>