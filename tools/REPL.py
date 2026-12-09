from machine import Pin
import time
buzzer = Pin(10, Pin.OUT)
buzzer.value(1)
time.sleep_ms(1000)
buzzer.value(0)
