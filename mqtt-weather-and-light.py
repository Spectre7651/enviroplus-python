#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
weather-and-light + MQTT for the Pimoroni Enviro board (BME280 + LTR559 + LCD).

Example run:
    python3 weather-and-light-mqtt.py --broker 192.168.1.164 --topic enviro \
        --username xxx --password xxxx --interval 60
"""

import argparse
import colorsys
import json
import os
import ssl
import time
from datetime import datetime, timedelta

import numpy
import paho.mqtt.client as mqtt
import pytz
import st7735
from astral.geocoder import database, lookup
from astral.sun import sun
from bme280 import BME280
from fonts.ttf import RobotoMedium as UserFont
from ltr559 import LTR559
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from smbus2 import SMBus


DEFAULT_MQTT_BROKER_IP = "localhost"
DEFAULT_MQTT_BROKER_PORT = 1883
DEFAULT_MQTT_TOPIC = "enviroplus"
DEFAULT_READ_INTERVAL = 60
DEFAULT_TLS_MODE = False
DEFAULT_USERNAME = None
DEFAULT_PASSWORD = None

DEFAULT_CITY = "Aberdeen"
DEFAULT_TIME_ZONE = "Europe/London"


def calculate_y_pos(x, centre):
    """Calculates the y-coordinate on a parabolic curve, given x."""
    centre = 80
    y = 1 / centre * (x - centre) ** 2

    return int(y)


def circle_coordinates(x, y, radius):
    """Calculates the bounds of a circle, given centre and radius."""

    x1 = x - radius  # Left
    x2 = x + radius  # Right
    y1 = y - radius  # Bottom
    y2 = y + radius  # Top

    return (x1, y1, x2, y2)


def map_colour(x, centre, start_hue, end_hue, day):
    """Given an x coordinate and a centre point, a start and end hue (in degrees),
       and a Boolean for day or night (day is True, night False), calculate a colour
       hue representing the "colour" of that time of day."""

    start_hue = start_hue / 360  # Rescale to between 0 and 1
    end_hue = end_hue / 360

    sat = 1.0

    # Dim the brightness as you move from the centre to the edges
    val = 1 - (abs(centre - x) / (2 * centre))

    # Ramp up towards centre, then back down
    if x > centre:
        x = (2 * centre) - x

    # Calculate the hue
    hue = start_hue + ((x / centre) * (end_hue - start_hue))

    # At night, move towards purple/blue hues and reverse dimming
    if not day:
        hue = 1 - hue
        val = 1 - val

    r, g, b = [int(c * 255) for c in colorsys.hsv_to_rgb(hue, sat, val)]

    return (r, g, b)


def x_from_sun_moon_time(progress, period, x_range):
    """Recalculate/rescale an amount of progress through a time period."""

    x = int((progress / period) * x_range)

    return x


def sun_moon_time(city_name, time_zone):
    """Calculate the progress through the current sun/moon period (i.e day or
       night) from the last sunrise or sunset, given a datetime object "t"."""

    city = lookup(city_name, database())

    # Datetime objects for yesterday, today, tomorrow
    utc = pytz.utc
    utc_dt = datetime.now(tz=utc)
    local_dt = utc_dt.astimezone(pytz.timezone(time_zone))
    today = local_dt.date()
    yesterday = today - timedelta(1)
    tomorrow = today + timedelta(1)

    # Sun objects for yesterday, today, tomorrow
    sun_yesterday = sun(city.observer, date=yesterday)
    sun_today = sun(city.observer, date=today)
    sun_tomorrow = sun(city.observer, date=tomorrow)

    # Work out sunset yesterday, sunrise/sunset today, and sunrise tomorrow
    sunset_yesterday = sun_yesterday["sunset"]
    sunrise_today = sun_today["sunrise"]
    sunset_today = sun_today["sunset"]
    sunrise_tomorrow = sun_tomorrow["sunrise"]

    # Work out lengths of day or night period and progress through period
    if sunrise_today < local_dt < sunset_today:
        day = True
        period = sunset_today - sunrise_today
        # mid = sunrise_today + (period / 2)
        progress = local_dt - sunrise_today

    elif local_dt > sunset_today:
        day = False
        period = sunrise_tomorrow - sunset_today
        # mid = sunset_today + (period / 2)
        progress = local_dt - sunset_today

    else:
        day = False
        period = sunrise_today - sunset_yesterday
        # mid = sunset_yesterday + (period / 2)
        progress = local_dt - sunset_yesterday

    # Convert time deltas to seconds
    progress = progress.total_seconds()
    period = period.total_seconds()

    return (progress, period, day, local_dt)


def draw_background(progress, period, day):
    """Given an amount of progress through the day or night, draw the
       background colour and overlay a blurred sun/moon."""

    # x-coordinate for sun/moon
    x = x_from_sun_moon_time(progress, period, WIDTH)

    # If it"s day, then move right to left
    if day:
        x = WIDTH - x

    # Calculate position on sun/moon"s curve
    centre = WIDTH / 2
    y = calculate_y_pos(x, centre)

    # Background colour
    background = map_colour(x, 80, mid_hue, day_hue, day)

    # New image for background colour
    img = Image.new("RGBA", (WIDTH, HEIGHT), color=background)
    # draw = ImageDraw.Draw(img)

    # New image for sun/moon overlay
    overlay = Image.new("RGBA", (WIDTH, HEIGHT), color=(0, 0, 0, 0))
    overlay_draw = ImageDraw.Draw(overlay)

    # Draw the sun/moon
    circle = circle_coordinates(x, y, sun_radius)
    overlay_draw.ellipse(circle, fill=(200, 200, 50, opacity))

    # Overlay the sun/moon on the background as an alpha matte
    composite = Image.alpha_composite(img, overlay).filter(ImageFilter.GaussianBlur(radius=blur))

    return composite


def text_size(font, text):
    x1, y1, x2, y2 = font.getbbox(text)
    return x2 - x1, y2 - y1


def overlay_text(img, position, text, font, align_right=False, rectangle=False):
    draw = ImageDraw.Draw(img)
    w, h = text_size(font, text)
    if align_right:
        x, y = position
        x -= w
        position = (x, y)
    if rectangle:
        x += 1
        y += 1
        position = (x, y)
        border = 1
        rect = (x - border, y, x + w, y + h + border)
        rect_img = Image.new("RGBA", (WIDTH, HEIGHT), color=(0, 0, 0, 0))
        rect_draw = ImageDraw.Draw(rect_img)
        rect_draw.rectangle(rect, (255, 255, 255))
        rect_draw.text(position, text, font=font, fill=(0, 0, 0, 0))
        img = Image.alpha_composite(img, rect_img)
    else:
        draw.text(position, text, font=font, fill=(255, 255, 255))
    return img


def get_cpu_temperature():
    with open("/sys/class/thermal/thermal_zone0/temp", "r") as f:
        temp = f.read()
        temp = int(temp) / 1000.0
    return temp


def correct_humidity(humidity, temperature, corr_temperature):
    dewpoint = temperature - ((100 - humidity) / 5)
    corr_humidity = 100 - (5 * (corr_temperature - dewpoint))
    return min(100, corr_humidity)


def analyse_pressure(pressure, t):
    global time_vals, pressure_vals, trend
    if len(pressure_vals) > num_vals:
        pressure_vals = pressure_vals[1:] + [pressure]
        time_vals = time_vals[1:] + [t]

        # Calculate line of best fit
        line = numpy.polyfit(time_vals, pressure_vals, 1, full=True)

        # Calculate slope, variance, and confidence
        slope = line[0][0]
        intercept = line[0][1]
        variance = numpy.var(pressure_vals)
        residuals = numpy.var([(slope * x + intercept - y) for x, y in zip(time_vals, pressure_vals)])
        r_squared = 1 - residuals / variance

        # Calculate change in pressure per hour
        change_per_hour = slope * 60 * 60
        # variance_per_hour = variance * 60 * 60

        mean_pressure = numpy.mean(pressure_vals)

        # Calculate trend
        if r_squared > 0.5:
            if change_per_hour > 0.5:
                trend = ">"
            elif change_per_hour < -0.5:
                trend = "<"
            elif -0.5 <= change_per_hour <= 0.5:
                trend = "-"

            if trend != "-":
                if abs(change_per_hour) > 3:
                    trend *= 2
    else:
        pressure_vals.append(pressure)
        time_vals.append(t)
        mean_pressure = numpy.mean(pressure_vals)
        change_per_hour = 0
        trend = "-"

    # time.sleep(interval)
    return (mean_pressure, change_per_hour, trend)


def describe_pressure(pressure):
    """Convert pressure into barometer-type description."""
    if pressure < 970:
        description = "storm"
    elif 970 <= pressure < 990:
        description = "rain"
    elif 990 <= pressure < 1010:
        description = "change"
    elif 1010 <= pressure < 1030:
        description = "fair"
    elif pressure >= 1030:
        description = "dry"
    else:
        description = ""
    return description


def describe_humidity(humidity):
    """Convert relative humidity into good/bad description."""
    if 40 < humidity < 60:
        description = "good"
    else:
        description = "bad"
    return description


def describe_light(light):
    """Convert light level in lux to descriptive value."""
    if light < 20:
        description = "dark"
    elif 20 <= light < 100:
        description = "light"
    elif 100 <= light < 500:
        description = "bright"
    elif light >= 500:
        description = "v.bright"
    return description


# --- MQTT helpers -----------------------------------------------------------

def on_connect(client, userdata, flags, rc):
    if rc == 0:
        print("MQTT connected OK")
    else:
        print("MQTT bad connection, returned code =", rc)


def on_disconnect(client, userdata, rc):
    if rc != 0:
        print("MQTT disconnected (code %s); will retry in the background" % rc)


def get_serial_number():
    """Get Raspberry Pi serial number to use as ID."""
    with open("/proc/cpuinfo", "r") as f:
        for line in f:
            if line[0:6] == "Serial":
                return line.split(":")[1].strip()
    return "unknown"

# Backlight night mode
NIGHT_BRIGHTNESS = 0.15 
DAY_BRIGHTNESS = 1.0
BACKLIGHT_PIN = 12


def make_backlight(disp):
    """Return set_brightness(0.0-1.0). Uses real PWM on the backlight pin
    when possible, and falls back to the library's on/off control."""

    # Preferred: gpiozero PWMLED (works with the gpiozero-backed ST7735)
    try:
        from gpiozero import PWMLED
        led = PWMLED(BACKLIGHT_PIN)
        return lambda value: setattr(led, "value", max(0.0, min(1.0, value)))
    except Exception:
        pass

    # Fallback: RPi.GPIO software PWM
    try:
        import RPi.GPIO as GPIO
        GPIO.setmode(GPIO.BCM)
        GPIO.setup(BACKLIGHT_PIN, GPIO.OUT)
        pwm = GPIO.PWM(BACKLIGHT_PIN, 1000)
        pwm.start(100)
        return lambda value: pwm.ChangeDutyCycle(max(0.0, min(1.0, value)) * 100)
    except Exception:
        pass

    # Last resort: on/off only
    return lambda value: disp.set_backlight(1 if value > 0 else 0)

# --- Globals used by the drawing functions ----------------------------------

WIDTH = 160
HEIGHT = 80

# Values that alter the look of the background
blur = 50
opacity = 125

mid_hue = 0
day_hue = 25

sun_radius = 50

# Pressure variables (mutated in place by analyse_pressure)
pressure_vals = []
time_vals = []
num_vals = 1000
trend = "-"


def main():
    global WIDTH, HEIGHT, blur, opacity, mid_hue, day_hue, sun_radius

    parser = argparse.ArgumentParser(
        description="Enviro weather/light display with MQTT publishing"
    )
    parser.add_argument(
        "--broker",
        default=DEFAULT_MQTT_BROKER_IP,
        type=str,
        help="mqtt broker IP",
    )
    parser.add_argument(
        "--port",
        default=DEFAULT_MQTT_BROKER_PORT,
        type=int,
        help="mqtt broker port",
    )
    parser.add_argument(
        "--topic", default=DEFAULT_MQTT_TOPIC, type=str, help="mqtt topic"
    )
    parser.add_argument(
        "--interval",
        default=DEFAULT_READ_INTERVAL,
        type=int,
        help="the publish interval in seconds",
    )
    parser.add_argument(
        "--tls", default=DEFAULT_TLS_MODE, action="store_true", help="enable TLS"
    )
    parser.add_argument(
        "--username", default=DEFAULT_USERNAME, type=str, help="mqtt username"
    )
    parser.add_argument(
        "--password", default=DEFAULT_PASSWORD, type=str, help="mqtt password"
    )
    parser.add_argument(
        "--city", default=DEFAULT_CITY, type=str, help="city for sun/moon times"
    )
    parser.add_argument(
        "--timezone",
        default=DEFAULT_TIME_ZONE,
        type=str,
        help="timezone for sun/moon times and clock",
    )
    args = parser.parse_args()

    city_name = args.city
    time_zone = args.timezone

    # Raspberry Pi ID
    device_serial_number = get_serial_number()
    device_id = "raspi-" + device_serial_number

    print(
        f"""weather-and-light-mqtt - Enviro display with MQTT publishing.

    broker: {args.broker}
    client_id: {device_id}
    port: {args.port}
    topic: {args.topic}
    interval: {args.interval}s
    tls: {args.tls}
    username: {args.username}
    city: {city_name} ({time_zone})

    Press Ctrl+C to exit!

    """
    )

    # MQTT client. connect_async + loop_start keeps retrying in a background
    # thread if the broker is unreachable, so the display keeps running.
    try:
        mqtt_client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION1, client_id=device_id
        )
    except (AttributeError, TypeError):
        # paho-mqtt < 2.0
        mqtt_client = mqtt.Client(client_id=device_id)

    if args.username is not None:
        mqtt_client.username_pw_set(args.username, password=args.password)
    mqtt_client.on_connect = on_connect
    mqtt_client.on_disconnect = on_disconnect
    if args.tls is True:
        mqtt_client.tls_set(tls_version=ssl.PROTOCOL_TLSv1_2)
    mqtt_client.connect_async(args.broker, port=args.port)
    mqtt_client.loop_start()

    # Initialise the LCD
    disp = st7735.ST7735(
        port=0,
        cs=1,
        dc="GPIO9",
        backlight="GPIO12",
        rotation=270,
        spi_speed_hz=10000000,
    )
    disp.begin()
    set_brightness = make_backlight(disp)
    set_brightness(DAY_BRIGHTNESS)
    last_night = None

    WIDTH = disp.width
    HEIGHT = disp.height

    # Fonts
    font_sm = ImageFont.truetype(UserFont, 12)
    font_lg = ImageFont.truetype(UserFont, 14)

    # Margins
    margin = 3

    # Set up BME280 weather sensor
    bus = SMBus(1)
    bme280 = BME280(i2c_dev=bus)

    min_temp = None
    max_temp = None

    factor = 2.25
    cpu_temps = [get_cpu_temperature()] * 5

    # Set up light sensor
    ltr559 = LTR559()

    path = os.path.dirname(os.path.realpath(__file__))

    # Keep track of time elapsed
    start_time = time.time()
    next_publish = 0.0

    while True:
        progress, period, day, local_dt = sun_moon_time(city_name, time_zone)

        # Dim at night: 21:00-07:00 
        night_mode = local_dt.hour >= 21 or local_dt.hour < 7
        if night_mode != last_night:
            last_night = night_mode
            set_brightness(NIGHT_BRIGHTNESS if night_mode else DAY_BRIGHTNESS)

        background = draw_background(progress, period, day)
        
        progress, period, day, local_dt = sun_moon_time(city_name, time_zone)
        background = draw_background(progress, period, day)

        # Time.
        time_elapsed = time.time() - start_time
        date_string = local_dt.strftime("%d %b %y").lstrip("0")
        time_string = local_dt.strftime("%H:%M")
        img = overlay_text(background, (0 + margin, 0 + margin), time_string, font_lg)
        img = overlay_text(img, (WIDTH - margin, 0 + margin), date_string, font_lg, align_right=True)

        # Temperature
        temperature = bme280.get_temperature()

        # Corrected temperature
        cpu_temp = get_cpu_temperature()
        cpu_temps = cpu_temps[1:] + [cpu_temp]
        avg_cpu_temp = sum(cpu_temps) / float(len(cpu_temps))
        corr_temperature = temperature - ((avg_cpu_temp - temperature) / factor)

        if time_elapsed > 30:
            if min_temp is not None and max_temp is not None:
                if corr_temperature < min_temp:
                    min_temp = corr_temperature
                elif corr_temperature > max_temp:
                    max_temp = corr_temperature
            else:
                min_temp = corr_temperature
                max_temp = corr_temperature

        temp_string = f"{corr_temperature:.0f}°C"
        img = overlay_text(img, (68, 18), temp_string, font_lg, align_right=True)
        _, text_height = text_size(font_lg, temp_string)
        spacing = text_height + 1
        if min_temp is not None and max_temp is not None:
            range_string = f"{min_temp:.0f}-{max_temp:.0f}"
        else:
            range_string = "------"
        img = overlay_text(img, (68, 18 + spacing), range_string, font_sm, align_right=True, rectangle=True)
        temp_icon = Image.open(f"{path}/icons/temperature.png")
        img.paste(temp_icon, (margin, 18), mask=temp_icon)

        # Humidity
        humidity = bme280.get_humidity()
        corr_humidity = correct_humidity(humidity, temperature, corr_temperature)
        humidity_string = f"{corr_humidity:.0f}%"
        img = overlay_text(img, (68, 48), humidity_string, font_lg, align_right=True)
        _, text_height = text_size(font_lg, humidity_string)
        spacing = text_height + 1
        humidity_desc = describe_humidity(corr_humidity).upper()
        img = overlay_text(img, (68, 48 + spacing), humidity_desc, font_sm, align_right=True, rectangle=True)
        humidity_icon = Image.open(f"{path}/icons/humidity-{humidity_desc.lower()}.png")
        img.paste(humidity_icon, (margin, 48), mask=humidity_icon)

        # Light
        light = ltr559.get_lux()
        light_string = f"{int(light):,}"
        img = overlay_text(img, (WIDTH - margin, 18), light_string, font_lg, align_right=True)
        _, text_height = text_size(font_lg, light_string.replace(",", ""))
        spacing = text_height + 1
        light_desc = describe_light(light).upper()
        img = overlay_text(img, (WIDTH - margin - 1, 18 + spacing), light_desc, font_sm, align_right=True, rectangle=True)
        light_icon = Image.open(f"{path}/icons/bulb-{light_desc.lower()}.png")
        img.paste(light_icon, (80, 18), mask=light_icon)

        # Pressure
        pressure = bme280.get_pressure()
        t = time.time()
        mean_pressure, change_per_hour, trend = analyse_pressure(pressure, t)
        pressure_string = f"{int(mean_pressure):,} {trend}"
        img = overlay_text(img, (WIDTH - margin, 48), pressure_string, font_lg, align_right=True)
        pressure_desc = describe_pressure(mean_pressure).upper()
        _, text_height = text_size(font_lg, pressure_string.replace(",", ""))
        spacing = text_height + 1
        img = overlay_text(img, (WIDTH - margin - 1, 48 + spacing), pressure_desc, font_sm, align_right=True, rectangle=True)
        pressure_icon = Image.open(f"{path}/icons/weather-{pressure_desc.lower()}.png")
        img.paste(pressure_icon, (80, 48), mask=pressure_icon)

        # Display image
        disp.display(img)

        # MQTT publish at a fixed interval
        now = time.time()
        if now >= next_publish:
            next_publish = now + args.interval
            values = {
                "temperature": round(corr_temperature, 1),
                "humidity": int(corr_humidity),
                "pressure": round(int(pressure * 100), -1),  # Pa, nearest 10
                "lux": int(light),
                "serial": device_serial_number,
            }
            if mqtt_client.is_connected():
                mqtt_client.publish(args.topic, json.dumps(values), retain=True)
            else:
                print("MQTT not connected, skipping publish (will retry)")


if __name__ == "__main__":
    main()
