"""Sensors on boards whose EC is not a Framework's (collect.hw)."""
from kiln.collect.hw import Sensors


def write(root, files):
    for name, text in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"{text}\n")


AXB35 = {"class/ec_su_axb35/fan1/rpm": 1810, "class/ec_su_axb35/fan2/rpm": 1795,
         "class/ec_su_axb35/fan3/rpm": 0, "class/ec_su_axb35/apu/power_mode": "balanced"}


def test_axb35_fans_and_power_mode(tmp_path):
    write(tmp_path, AXB35)
    s = Sensors(root=tmp_path, proc=tmp_path).sample()
    assert s == {"fan_rpm": 1810, "fans_rpm": [1810, 1795, 0], "profile": "balanced"}


def test_stopped_fans_read_zero_not_missing(tmp_path):
    write(tmp_path, {**AXB35, "class/ec_su_axb35/fan1/rpm": 0, "class/ec_su_axb35/fan2/rpm": 0})
    assert Sensors(root=tmp_path, proc=tmp_path).sample()["fan_rpm"] == 0


def test_without_an_ec_driver_the_readings_are_left_out(tmp_path):
    assert Sensors(root=tmp_path, proc=tmp_path).sample() == {}


def test_framework_readings_are_unchanged(tmp_path):
    write(tmp_path, {"class/hwmon/hwmon6/name": "cros_ec", "class/hwmon/hwmon6/fan1_input": 1784,
                     "firmware/acpi/platform_profile": "performance"})
    assert Sensors(root=tmp_path, proc=tmp_path).sample() == {"fan_rpm": 1784, "profile": "performance"}
