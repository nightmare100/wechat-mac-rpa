import json
import sqlite3

import numpy as np
import pytest
from PIL import Image, ImageDraw

from src.treasure_map.cli import main
from src.treasure_map.dataset import scan_dataset
from src.treasure_map.models import TreasureMapError
from src.treasure_map.recognition import BoardRecognizer, _WOOD_COVER

_CROWNS = [(0, 4), (2, 0), (4, 3), (8, 6), (11, 9)]


@pytest.fixture
def screenshots(tmp_path):
    templates = tmp_path / "templates"
    templates.mkdir()
    crown = Image.new("RGBA", (48, 48))
    draw = ImageDraw.Draw(crown)
    draw.polygon([(7, 34), (2, 12), (14, 21), (24, 4), (34, 21), (46, 12), (41, 34)], fill="#fcbf21")
    draw.rectangle((7, 34, 41, 38), fill="#e28b25")
    draw.ellipse((19, 17, 28, 26), fill="red")
    crown.save(templates / "prize.png")
    Image.new("RGB", (40, 40), "#893bcc").save(templates / "cover.png")

    folder = tmp_path / "screenshots"
    folder.mkdir()
    for height in (1170, 1260):
        image = Image.new("RGB", (540, height), "#261611")
        first_y = round(height * 0.40 - 122)
        for row, col in _CROWNS:
            image.paste(crown, (25 + 49 * col, first_y - 24 + 49 * row), crown)
        image.save(folder / f"{height}.png")
    return folder, templates


def test_detects_crown_coordinates_across_viewport_heights(screenshots):
    folder, templates = screenshots
    recognizer = BoardRecognizer(templates)
    for path in sorted(folder.glob("*.png")):
        with Image.open(path) as image:
            observation = recognizer.recognize(np.asarray(image))
        assert [(crown.row, crown.col) for crown in observation.crowns] == _CROWNS
        assert abs(observation.board.x - 24) <= 2
        assert abs(observation.board.width - 490) <= 2
        assert not observation.cover_candidates


def test_detects_standard_16_9_viewport_screenshot(screenshots):
    _, templates = screenshots
    recognizer = BoardRecognizer(templates)
    with Image.open(templates / "prize.png") as crown:
        # 540x962 corresponds to 16:9 (e.g. 812x1446 / 1080x1920) where row 0 sits around y=230
        image = Image.new("RGB", (540, 962), "#261611")
        for row, col in _CROWNS:
            image.paste(crown, (25 + 49 * col, 230 - 24 + 49 * row), crown)
    observation = recognizer.recognize(np.asarray(image))
    assert [(crown.row, crown.col) for crown in observation.crowns] == _CROWNS
    assert abs(observation.board.x - 24) <= 2
    assert abs(observation.board.width - 490) <= 2


def test_refuses_a_board_without_enough_landmarks(screenshots):
    _, templates = screenshots
    with pytest.raises(TreasureMapError, match="皇冠位置不足"):
        BoardRecognizer(templates).recognize(np.zeros((1170, 540, 3), dtype=np.uint8))


def test_detects_wooden_cover_without_marking_it_as_a_crown(screenshots):
    folder, templates = screenshots
    recognizer = BoardRecognizer(templates)
    with Image.open(folder / "1170.png") as source, Image.open(_WOOD_COVER) as cover:
        image = source.copy()
        observation = recognizer.recognize(np.asarray(image))
        left, top, right, bottom = observation.board.cell_bounds(6, 7)
        image.paste(cover.resize((right - left, bottom - top)), (left, top))
    observation = recognizer.recognize(np.asarray(image))
    assert observation.cover_candidates == ((6, 7),)
    assert [(crown.row, crown.col) for crown in observation.crowns] == _CROWNS


def test_locates_fully_covered_new_version_board(screenshots):
    _, templates = screenshots
    image = Image.new("RGB", (540, 1170), "#261611")
    with Image.open(_WOOD_COVER) as cover:
        tile = cover.resize((49, 49))
        for row in range(12):
            for col in range(10):
                image.paste(tile, (25 + 49 * col, 322 + 49 * row))
    observed = BoardRecognizer(templates).recognize(np.asarray(image))
    assert len(observed.cover_candidates) == 120
    assert not observed.crowns


def test_scan_preserves_version_boundaries_and_reports_bad_files(screenshots, tmp_path):
    folder, templates = screenshots
    path = folder / "1170.png"
    path.with_name("copy.png").write_bytes(path.read_bytes())
    path.with_name("broken.png").write_bytes(b"invalid")
    path.with_name("skip.heic").touch()
    database = tmp_path / "review.sqlite"
    recognizer = BoardRecognizer(templates)
    result = scan_dataset(folder, database, "new", recognizer, workers=2)
    assert result["review_required"] == 2
    assert result["recognition_failed"] == 1
    assert result["duplicate_sources"] == result["unsupported"] == 1
    assert scan_dataset(path, database, "new", recognizer)["duplicate_sources"] == 1
    assert scan_dataset(path, database, "old", recognizer)["review_required"] == 1
    with sqlite3.connect(database) as connection:
        records = connection.execute(
            "SELECT game_version, observation_json FROM board_observations WHERE observation_json IS NOT NULL"
        ).fetchall()
    assert [version for version, _ in records].count("new") == 2
    assert all(len(json.loads(observation)["crowns"]) == 5 for _, observation in records)


def test_inspect_outputs_a_review_image(screenshots, monkeypatch, tmp_path, capsys):
    folder, templates = screenshots
    monkeypatch.setattr("src.treasure_map.recognition.BoardRecognizer", lambda: BoardRecognizer(templates))
    target = tmp_path / "review.png"
    assert main(["inspect", str(folder / "1170.png"), "--overlay", str(target)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "review_required"
    with Image.open(target) as image:
        assert image.size == (540, 1170)
