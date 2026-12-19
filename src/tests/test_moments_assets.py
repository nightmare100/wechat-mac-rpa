"""照片计划与 Codex 接入校验；Codex 生图使用桩，不调用真实服务。"""

import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from PIL import Image

from src.bot.moments_assets import build_photo_plan, generate_moments_assets


def _config(tmp_path):
    for filename in ("front.png", "side.png"):
        Image.new("RGB", (8, 8), "white").save(tmp_path / filename)
    return {
        "reference_images": ["front.png", "side.png"],
        "persona": "合成人物设定，以参考图为准",
        "image_count": 2,
        "caption": "合成文案",
        "constraints": ["不加水印"],
        "scenes": [
            {"id": "cafe", "description": "咖啡馆", "combinations": [
                {"服装": ["针织衫", "外套"], "动作": ["看书", "喝咖啡"]},
                {"服装": "休闲装", "动作": "站在门口"},
            ]},
            {"id": "park", "description": "公园", "combinations": [{"动作": ["散步", "坐长椅"]}]},
        ],
    }


def test_plan_is_reproducible_and_combines_only_configured_choices(tmp_path):
    config = _config(tmp_path)
    context = {"id": "photos", "due_at": "2026-12-21T09:00:00+09:00"}
    plan = build_photo_plan(config, context, tmp_path)
    assert plan == build_photo_plan(config, context, tmp_path)
    assert plan["reference_images"] == [str(tmp_path / "front.png"), str(tmp_path / "side.png")]
    assert len(plan["photos"]) == 2
    for photo in plan["photos"]:
        assert "身份参考图" in photo["prompt"]
        assert "人物的面部身份一致" in photo["prompt"]
        assert "不加水印" in photo["prompt"]
        scene = next(s for s in config["scenes"] if s["id"] == photo["scene_id"])
        assert any(all(
            value in combo[key] if isinstance(combo.get(key), list) else value == combo.get(key)
            for key, value in photo["selected"].items()
        ) for combo in scene["combinations"])


def test_different_occurrences_cover_multiple_scene_combinations(tmp_path):
    config = _config(tmp_path)
    picked = set()
    for day in range(1, 25):
        plan = build_photo_plan(config, {"id": "photos", "due_at": f"2026-12-{day:02d}"}, tmp_path)
        picked.update(photo["scene_id"] for photo in plan["photos"])
    assert picked == {"cafe", "park"}


def test_plan_only_writes_prompts_without_calling_codex(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(_config(tmp_path)))
    command = Mock()
    monkeypatch.setattr("src.bot.moments_assets.subprocess.run", command)
    result = generate_moments_assets(path, {"id": "photos"}, tmp_path / "out", plan_only=True, project_root=tmp_path)
    assert Path(result["plan"]).is_file()
    assert len(result["photos"]) == 2
    command.assert_not_called()


def _setup_generation(tmp_path, monkeypatch, mode="success"):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(_config(tmp_path)))
    skill = tmp_path / "SKILL.md"
    skill.write_text("Use built-in image_gen for reference images.")
    calls = []

    def codex(args, **kwargs):
        calls.append((args, kwargs))
        output = Path(kwargs["cwd"])
        images = []
        for i in range(2):
            image = output / f"generated-{i}.png"
            Image.new("RGB", (8, 8), "blue").save(image)
            images.append(str(image))
        if mode == "missing":
            images.pop()
        elif mode == "duplicate":
            images[1] = images[0]
        elif mode == "outside":
            images[0] = str(tmp_path / "front.png")
        elif mode == "invalid_image":
            Path(images[0]).write_text("not an image")
        result = {"images": images, "error": "failed" if mode == "error" else None}
        Path(args[args.index("-o") + 1]).write_text(json.dumps(result))
        return Mock(returncode=0)

    monkeypatch.setattr("src.bot.moments_assets.subprocess.run", codex)
    return path, skill, calls


def test_codex_uses_all_references_builtin_generation_and_returns_images(tmp_path, monkeypatch):
    path, skill, calls = _setup_generation(tmp_path, monkeypatch)
    result = generate_moments_assets(path, {}, tmp_path / "out", project_root=tmp_path, skill_path=skill)
    assert result["text"] == "合成文案"
    assert len(result["images"]) == 2
    args, kwargs = calls[0]
    refs = [args[i + 1] for i, arg in enumerate(args) if arg == "--image"]
    assert refs == [str(tmp_path / "front.png"), str(tmp_path / "side.png")]
    assert "image_generation" in args
    assert "不能静默改用 API/CLI 生图" in kwargs["input"]
    assert "不能用绘图代码或占位图替代" in kwargs["input"]
    assert args[-2:] == ["--", "-"]


@pytest.mark.parametrize("mode", ["missing", "duplicate", "outside", "invalid_image", "error"])
def test_incomplete_or_invalid_codex_outputs_are_rejected(tmp_path, monkeypatch, mode):
    path, skill, _ = _setup_generation(tmp_path, monkeypatch, mode)
    with pytest.raises((ValueError, OSError)):
        generate_moments_assets(path, {}, tmp_path / "out", project_root=tmp_path, skill_path=skill)


def test_codex_timeout_does_not_retry_generation(tmp_path, monkeypatch):
    path, skill, _ = _setup_generation(tmp_path, monkeypatch)
    run = Mock(side_effect=subprocess.TimeoutExpired("codex", 900))
    monkeypatch.setattr("src.bot.moments_assets.subprocess.run", run)
    with pytest.raises(ValueError, match="生图超时"):
        generate_moments_assets(path, {}, tmp_path / "out", project_root=tmp_path, skill_path=skill)
    run.assert_called_once()


@pytest.mark.parametrize("change", [
    lambda d: d.update(reference_images=[]),
    lambda d: d.update(reference_images=["missing.png"]),
    lambda d: d.update(image_count=True),
    lambda d: d.update(scenes=[]),
    lambda d: d["scenes"][0].update(combinations=[]),
    lambda d: d["scenes"][0]["combinations"][0].update(服装=[]),
])
def test_incomplete_photo_configuration_is_rejected_before_generation(tmp_path, change):
    config = _config(tmp_path)
    change(config)
    with pytest.raises(ValueError):
        build_photo_plan(config, {}, tmp_path)
