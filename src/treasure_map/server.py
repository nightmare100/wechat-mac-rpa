"""Local web application and prediction API for the new-version catalog."""
import logging
from base64 import b64encode
from contextlib import closing
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from time import perf_counter
from typing import Annotated, Literal

import numpy as np
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from PIL import Image, ImageOps
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .catalog import DEFAULT_MODEL, GAME_VERSION, load_index
from .grid import COLS, ROWS
from .models import TreasureMapError
from .prediction import CELL_COUNT, ObservedCell, PredictionIndex
from .structure import LayoutRecognizer

_INDEX_HTML = Path(__file__).with_name("web") / "index.html"
_MAX_UPLOAD_BYTES = 12 * 1024 * 1024
_MAX_PIXELS = 16_000_000
_ITEM = Literal["empty", "crown", "sword", "key", "dice", "anchor", "bow", "chest"]
_LOG = logging.getLogger("uvicorn.error")


class CellRequest(BaseModel):
    row: int = Field(ge=0, lt=ROWS)
    col: int = Field(ge=0, lt=COLS)
    revealed: bool
    itemType: _ITEM | None = None
    confidence: float = Field(default=1.0, ge=0, le=1)


class ObservationRequest(BaseModel):
    observations: list[CellRequest] = Field(default_factory=list, max_length=CELL_COUNT)
    remainingDigs: int | None = Field(default=None, ge=0, le=CELL_COUNT)
    gameVersion: str = GAME_VERSION
    experimentalConstraints: bool = False
    multiStepStrategy: bool = False


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, detail={"code": code, "message": message})


def _log_prediction(result: dict, started: float) -> None:
    _LOG.info(
        "Treasure prediction method=%s candidates=%d confidence=%s latency_ms=%.1f warnings=%s",
        result["method"], result["matchedMapCount"], result["confidence"],
        (perf_counter() - started) * 1000, result["warnings"],
    )


def _version(game_version: str) -> None:
    if game_version != GAME_VERSION:
        raise _error(422, "UNSUPPORTED_GAME_VERSION", "当前模型使用新版图库。")


@lru_cache(maxsize=2)
def _load_model(model_file: Path, file_stamp: tuple[int, int]) -> PredictionIndex:
    return load_index(model_file)


def _index(model: Path) -> PredictionIndex:
    try:
        stat = model.stat()
        return _load_model(model, (stat.st_mtime_ns, stat.st_size))
    except (OSError, TreasureMapError) as exc:
        raise _error(503, "MODEL_UNAVAILABLE", "新版预测图库尚未生成，请先运行 build-model。") from exc


@lru_cache(maxsize=1)
def _recognizer() -> LayoutRecognizer:
    return LayoutRecognizer()


def _decode(payload: bytes) -> Image.Image:
    try:
        with Image.open(BytesIO(payload)) as source:
            if source.width * source.height > _MAX_PIXELS:
                raise _error(413, "IMAGE_TOO_LARGE", "截图尺寸超出识别上限。")
            image = ImageOps.exif_transpose(source).convert("RGB")
            image.load()
            return image
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise _error(422, "INVALID_IMAGE", "无法读取这张截图。") from exc


@lru_cache(maxsize=128)
def _predict_cached(
    index: PredictionIndex, observations: tuple[ObservedCell, ...], remaining_digs: int | None,
    rollout: bool = False,
) -> dict:
    if getattr(getattr(index, "exact_cover", None), "ready", False):
        return index.predict(
            observations, remaining_digs, use_constraints=False,
            use_exact_cover=True, use_template_match=True, rollout=rollout,
        )
    return index.predict(observations, remaining_digs, use_constraints=False, rollout=rollout)


def _predict(
    index: PredictionIndex, observations: tuple[ObservedCell, ...], remaining_digs: int | None,
    use_constraints: bool = False, rollout: bool = False,
) -> dict:
    if use_constraints:
        if getattr(getattr(index, "exact_cover", None), "ready", False):
            return index.predict(
                observations, remaining_digs, use_constraints=True, use_exact_cover=True,
                use_template_match=True, rollout=rollout, constraint_timeout=0.25,
            )
        return index.predict(
            observations, remaining_digs, use_constraints=True, rollout=rollout, constraint_timeout=0.25
        )
    return _predict_cached(index, observations, remaining_digs, rollout)


def _image_prediction(
    payload: bytes, index: PredictionIndex, remaining_digs: int | None,
    use_constraints: bool, rollout: bool = False,
) -> dict:
    image = _decode(payload)
    try:
        board = _recognizer().recognize(np.asarray(image))
    except TreasureMapError as exc:
        raise _error(422, "BOARD_NOT_FOUND", f"{exc}。可改用手动标注。") from exc

    observations = board.observations()
    try:
        result = _predict(index, observations, remaining_digs, use_constraints, rollout)
    except TreasureMapError as exc:
        raise _error(422, "LOW_RECOGNITION_CONFIDENCE", f"{exc}。可改用手动标注。") from exc
    warnings = list(result["warnings"])
    if board.conflicts or not board.cover_candidates and not board.complete:
        warnings.append("有格子无法可靠识别，请在网格上检查翻开状态后重新预测。")
    box = board.board
    preview = image.crop((box.x, box.y, box.x + box.width, box.y + box.height))
    preview.thumbnail((640, 768))
    with closing(BytesIO()) as buffer:
        preview.save(buffer, format="WEBP", quality=85)
        inline = b64encode(buffer.getvalue()).decode("ascii")
    return {
        **result, "warnings": warnings, "boardImage": f"data:image/webp;base64,{inline}",
        "observations": [
            {"row": value.row, "col": value.col, "revealed": value.revealed,
             "itemType": value.item_type, "confidence": value.confidence}
            for value in observations
        ],
    }


def create_app(model: Path = DEFAULT_MODEL) -> FastAPI:
    app = FastAPI(title="联盟宝藏预测", version="1.0")

    @app.get("/", include_in_schema=False)
    def home():
        return FileResponse(_INDEX_HTML)

    @app.get("/v1/treasure/status")
    def status():
        index = _index(model)
        return {"gameVersion": GAME_VERSION, "modelVersion": index.model_version, "uniqueLayouts": len(index.layouts)}

    @app.post("/v1/treasure/predict")
    async def upload(
        image: Annotated[UploadFile, File()],
        remainingDigs: Annotated[int | None, Form(ge=0, le=CELL_COUNT)] = None,
        gameVersion: Annotated[str, Form()] = GAME_VERSION,
        experimentalConstraints: Annotated[bool, Form()] = False,
        multiStepStrategy: Annotated[bool, Form()] = False,
    ):
        started = perf_counter()
        try:
            _version(gameVersion)
            payload = await image.read(_MAX_UPLOAD_BYTES + 1)
            if len(payload) > _MAX_UPLOAD_BYTES:
                raise _error(413, "IMAGE_TOO_LARGE", "截图大小超出 12 MB。")
            index = _index(model)
            result = await run_in_threadpool(
                _image_prediction, payload, index, remainingDigs, experimentalConstraints, multiStepStrategy
            )
            _log_prediction(result, started)
            return result
        finally:
            await image.close()

    @app.post("/v1/treasure/predict/observations")
    def predict_observations(request: ObservationRequest):
        started = perf_counter()
        _version(request.gameVersion)
        observations = tuple(sorted(
            (
                ObservedCell(cell.row, cell.col, cell.revealed, cell.itemType, cell.confidence)
                for cell in request.observations
            ),
            key=lambda cell: (cell.row, cell.col),
        ))
        try:
            result = _predict(
                _index(model), observations, request.remainingDigs,
                request.experimentalConstraints, request.multiStepStrategy,
            )
        except TreasureMapError as exc:
            raise _error(422, "INCONSISTENT_OBSERVATION", str(exc)) from exc
        _log_prediction(result, started)
        return result

    return app


app = create_app()
