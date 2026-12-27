"""Tools for images and older settings files."""

import hashlib
import json
import tomllib

import pytest
from PIL import Image

from rpi_vstim.cli import main
from rpi_vstim.tools import verify_assets
from rpi_vstim.tools.convert_stringer import convert

LEGACY = {
    "reward_pin_bcm": 19,
    "suction_pin_bcm": 25,
    "lick_pin_bcm": 26,
    "reward_num_pulses": 6,
    "reward_pulse_on_sec": 0.031,
    "reward_volume_ul_per_train": 3.0,
    "suction_duration_sec": 0.1,
    "maximum_session_reward_ul": 700,
    "stim_segment1_refreshes": None,
    "notes": "box 151",
}


def test_older_settings_become_a_profile_without_valve_timing(tmp_path, capsys):
    source = tmp_path / "reward_conditioning_config.json"
    source.write_text(json.dumps(LEGACY))
    before = source.read_bytes()
    assert main(["config", "import-legacy", str(source)]) == 0
    assert source.read_bytes() == before
    hardware = tomllib.loads(source.with_suffix(".toml").read_text())["hardware"]
    assert hardware == {
        "reward_pin_bcm": 19,
        "suction_pin_bcm": 25,
        "lick_pin_bcm": 26,
        "suction_duration_ms": 100.0,
        "max_session_water_ul": 700.0,
    }
    report = json.loads(source.with_suffix(".migration.json").read_text())
    skipped = {item["setting"] for item in report["not_converted"]}
    assert skipped == set(LEGACY) - {item["setting"] for item in report["converted"]}
    assert {"reward_pulse_on_sec", "reward_num_pulses", "reward_volume_ul_per_train"} <= skipped
    assert "not converted: reward_pulse_on_sec" in capsys.readouterr().out
    # A second import never replaces the first.
    assert main(["config", "import-legacy", str(source)]) == 2


@pytest.mark.parametrize(
    "content", ["not json", "[]", "{}", '{"reward_pin_bcm": "x"}', '{"suction_duration_sec": 9}']
)
def test_unusable_older_settings_write_nothing(tmp_path, content):
    source = tmp_path / "old.json"
    source.write_text(content)
    assert main(["config", "import-legacy", str(source)]) == 2
    assert [path.name for path in tmp_path.iterdir()] == ["old.json"]


def test_conversion_keeps_the_chosen_screen(tmp_path):
    np = pytest.importorskip("numpy")
    images = np.zeros((4, 9, 2), dtype=np.uint8)
    images[:, 3:6, 0] = 100
    images[:, 6:, 1] = 200
    output = tmp_path / "png"
    assert convert(images, output) == 2
    with Image.open(output / "natimg_center_0000.png") as first:
        assert (first.mode, first.size, first.getextrema()) == ("L", (3, 4), (100, 100))
    with Image.open(output / "natimg_center_0001.png") as second:
        assert second.getextrema() == (0, 0)
    for line in (output / "MANIFEST.sha256").read_text().splitlines():
        digest, name = line.split("  ")
        assert hashlib.sha256((output / name).read_bytes()).hexdigest() == digest
    with pytest.raises(FileExistsError):
        convert(images, output)
    # Other number types are scaled to the full gray range.
    convert(images.astype(float) - 5.0, tmp_path / "scaled", crop="none")
    with Image.open(tmp_path / "scaled" / "natimg_0001.png") as scaled:
        assert (scaled.size, scaled.getextrema()) == ((9, 4), (0, 255))


def test_image_check_reports_success_and_damage(tmp_path, capsys):
    assert verify_assets.main([]) == 0
    assert json.loads(capsys.readouterr().out)["images"] == 2800
    assert verify_assets.main([str(tmp_path)]) == 1
    assert "images are not valid" in capsys.readouterr().err
