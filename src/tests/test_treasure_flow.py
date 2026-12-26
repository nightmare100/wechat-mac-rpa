"""藏宝图指令：藏宝图预测、藏宝图添加（关闭藏宝图鉴别）及满 10 张刷新 SQLite 采样。"""
import json
import sqlite3
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from src.bot.treasure_flow import TreasureFlow
from src.models.base import ActionResult, ChatMessage, SenderType
from src.treasure_map.grid import Board
from src.treasure_map.models import AddResult, CoveredTreasureMapError, TreasureMapError
from src.treasure_map.prediction import CELL_COUNT, ITEM_CODES
from src.treasure_map.recognition import BoardObservation, CrownObservation
from src.treasure_map.service import NewVersionTreasureService, format_refresh_report
from src.treasure_map.structure import ItemPlacement, StructuredBoard


def _sample_prediction(method="historical_conditional", matched=5, recommended=None):
    recommended = [{"row": 1, "col": 2}, {"row": 3, "col": 4}] if recommended is None else recommended
    cells = [
        {
            "row": idx // 10,
            "col": idx % 10,
            "revealed": idx == 0,
            "itemType": "crown" if idx == 0 else None,
            "crownProbability": None,
            "informationGain": None,
            "recommendScore": None if idx == 0 else (0.5 if idx == 12 else 0.2),
        }
        for idx in range(CELL_COUNT)
    ]
    return {
        "rows": 12,
        "columns": 10,
        "cells": cells,
        "matchedMapCount": matched,
        "effectiveSampleSize": float(matched) if matched else None,
        "confidence": "low",
        "recommendedCells": recommended,
        "modelVersion": "test",
        "method": method,
        "warnings": [],
    }


def _sample_board(conflicts=()):
    return StructuredBoard(
        Board(10, 20, 200, 240),
        (ItemPlacement("crown", 0, 0, 0, ((0, 0),), 0.01),),
        ((1, 2), (3, 4)),
        conflicts,
    )


class FakeService:
    def __init__(self, *, prediction=None, board=None, add_result=None, refreshed=False):
        self.calls = []
        self.pixels = np.full((300, 240, 3), 48, dtype=np.uint8)
        self.board = board or _sample_board()
        self.prediction = prediction or _sample_prediction()
        self.add_result = add_result or AddResult("added", Path("images/new_version/new.png"))
        self.refreshed = refreshed

    def predict_image(self, path, *, remaining_digs=None):
        self.calls.append(("predict", Path(path).name) if remaining_digs is None else ("predict", Path(path).name, remaining_digs))
        return self.pixels, self.board, self.prediction

    def add_image(self, path):
        self.calls.append(("add", Path(path).name))
        return self.add_result, self.refreshed


def message(local_id, text="", sender="甲", wxid="wx_a", kind="text", created=None):
    return ChatMessage(
        text=text, sender=sender, sender_type=SenderType.OTHER, chat_name="群",
        chatroom_id="room@chatroom", sender_wxid=wxid, message_type=kind,
        create_time=created if created is not None else local_id,
        local_id=local_id, server_id=str(local_id),
    )


def harness(tmp_path, service):
    sent = []
    marked = []

    def fetch(msg):
        path = tmp_path / f"{msg.local_id}.png"
        path.write_bytes(b"png")
        return path

    def send_text(chat, text):
        sent.append(("text", chat, text))
        return ActionResult(success=True, sent_text=text)

    def send_image(chat, path):
        sent.append(("image", chat, str(path)))
        return ActionResult(success=True)

    def mark(chat, msg, reply):
        marked.append((msg.local_id, reply))

    flow = TreasureFlow(service, fetch, send_text, send_image, mark)
    return flow, sent, marked


def test_match_command_is_disabled(tmp_path):
    service = FakeService()
    flow, sent, marked = harness(tmp_path, service)
    assert flow.handle("群", [message(1, "藏宝图鉴别"), message(2, kind="image")]) is False
    assert service.calls == []
    assert sent == []
    assert marked == []


def test_predict_takes_the_next_three_images_and_stops(tmp_path):
    service = FakeService()
    flow, sent, marked = harness(tmp_path, service)
    messages = [message(1, "藏宝图预测")] + [message(i, kind="image") for i in range(2, 6)]

    assert flow.handle("群", messages[:4])
    assert flow.handle("群", messages[4:]) is False
    assert service.calls == [("predict", "2.png"), ("predict", "3.png"), ("predict", "4.png")]
    assert [item[0] for item in sent] == ["text", "image", "text", "image", "text", "image"]
    assert "1. 第2行第3列" in sent[0][2]
    assert "2. 第4行第5列" in sent[0][2]
    assert "历史条件匹配（相符布局 5 组）" in sent[0][2]
    assert [item[0] for item in marked] == [1, 2, 3, 4]


def test_two_users_keep_separate_counts(tmp_path):
    service = FakeService()
    flow, _, _ = harness(tmp_path, service)
    flow.handle("群", [
        message(1, "藏宝图预测", sender="甲", wxid="wx_a"),
        message(2, "藏宝图添加", sender="乙", wxid="wx_b"),
        message(3, kind="image", sender="乙", wxid="wx_b"),
        message(4, kind="image", sender="甲", wxid="wx_a"),
    ])
    assert service.calls == [("add", "3.png"), ("predict", "4.png")]
    assert flow.sessions[("room@chatroom", "wx_a")].remaining == 2
    assert flow.sessions[("room@chatroom", "wx_b")].remaining == 9
    assert flow.sessions[("room@chatroom", "wx_a")].mode == "predict"
    assert flow.sessions[("room@chatroom", "wx_b")].mode == "add"


def test_add_takes_the_next_ten_images_and_stops(tmp_path):
    service = FakeService()
    flow, sent, marked = harness(tmp_path, service)
    messages = [message(1, "藏宝图添加")] + [message(i, kind="image") for i in range(2, 13)]

    assert flow.handle("群", messages[:11])
    assert flow.handle("群", messages[11:]) is False
    assert service.calls == [("add", f"{i}.png") for i in range(2, 12)]
    assert sent == [
        ("text", "群", "已加入 10 张藏宝图"),
    ]
    assert [item[0] for item in marked] == list(range(1, 12))


def test_add_batch_sends_single_mixed_summary(tmp_path, monkeypatch):
    service = FakeService()
    outcomes = iter([
        (AddResult("added", Path("1.png")), False),
        (AddResult("duplicate", Path("2.png")), False),
        CoveredTreasureMapError("该藏宝图未全开，不予收录"),
        (AddResult("added", Path("4.png")), True),
    ])

    def fake_add(path):
        item = next(outcomes)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(service, "add_image", fake_add)
    flow, sent, marked = harness(tmp_path, service)
    flow.handle("群", [message(1, "藏宝图添加")] + [message(i, kind="image") for i in range(2, 6)])

    assert sent == [
        ("text", "群", "处理完成（共 4 张）：已加入 2 张藏宝图，已重复 1 张，未全开 1 张（新增满 50 张，已触发 SQLite 采样数据更新）"),
    ]
    assert [item[0] for item in marked] == [1, 2, 3, 4, 5]
    assert flow.sessions[("room@chatroom", "wx_a")].remaining == 6


def test_add_batch_appends_pending_progress_and_refresh_report_includes_pool_ratio(tmp_path):
    service = FakeService()
    service.sample_stats = lambda: {
        "total_samples": 599, "collected_samples": 409, "estimated_pool": 975,
        "pending_refresh": 3, "refresh_threshold": 10,
    }
    flow, sent, _ = harness(tmp_path, service)
    flow.handle("群", [message(1, "藏宝图添加")] + [message(i, kind="image") for i in range(2, 5)])

    assert sent == [
        ("text", "群", "已加入 3 张藏宝图（待更新 3/10）"),
    ]

    report = format_refresh_report(406, 412, 24.0, 24.3, estimated_pool=982)
    assert "独立布局：406 → 412 组（+6）" in report
    assert "样本进度：412 / 预估总样本 982（样本比率：42.0%）" in report
    assert "离线回测单刀中冠率：24.0% → 24.3%（+0.3%）" in report


def test_images_before_the_command_and_stickers_do_not_count(tmp_path):
    service = FakeService()
    flow, _, marked = harness(tmp_path, service)
    assert flow.handle("群", [
        message(1, kind="image"),
        message(2, kind="sticker"),
        message(3, "@囡囡 藏宝图预测"),
        message(4, kind="sticker"),
        message(5, kind="image"),
    ])
    assert service.calls == [("predict", "5.png")]
    assert [item[0] for item in marked] == [3, 5]
    assert flow.sessions[("room@chatroom", "wx_a")].remaining == 2


def test_a_new_command_restarts_only_that_user(tmp_path):
    service = FakeService()
    flow, _, _ = harness(tmp_path, service)
    flow.handle("群", [message(1, "藏宝图预测"), message(2, kind="image")])
    flow.handle("群", [message(3, "藏宝图预测"), message(4, kind="image")])
    assert service.calls == [("predict", "2.png"), ("predict", "4.png")]
    assert flow.sessions[("room@chatroom", "wx_a")].remaining == 2


def test_predict_renders_annotated_board_and_cleans_up_after_two_minutes(tmp_path, monkeypatch):
    now = 0
    monkeypatch.setattr("src.bot.treasure_flow.monotonic", lambda: now)
    service = FakeService(
        prediction=_sample_prediction(method="version_prior", matched=0),
        board=_sample_board(conflicts=((2, 2),)),
    )
    flow, sent, _ = harness(tmp_path, service)

    flow.handle("群", [message(1, "藏宝图预测"), message(2, kind="image")])
    assert "按位置先验排序" in sent[0][2]
    assert "建议发原图" in sent[0][2]
    assert sent[1][:2] == ("image", "群")
    reply_path = Path(sent[1][2])
    with Image.open(reply_path) as output:
        assert output.width > 200 and output.height > 240
    now = 119
    flow.handle("群", [])
    assert reply_path.is_file()
    now = 120
    flow.handle("群", [])
    assert not reply_path.exists()


def test_predict_with_no_recommendations_sends_only_text(tmp_path):
    service = FakeService(prediction=_sample_prediction(recommended=[]))
    flow, sent, marked = harness(tmp_path, service)
    flow.handle("群", [message(1, "藏宝图预测"), message(2, kind="image")])
    assert sent == [("text", "群", "当前没有可推荐的格子")]
    assert marked[1] == (2, "当前没有可推荐的格子")


def test_predict_error_reports_friendly_message(tmp_path, monkeypatch):
    service = FakeService()
    monkeypatch.setattr(service, "predict_image", lambda _: (_ for _ in ()).throw(TreasureMapError("皇冠位置不足")))
    flow, sent, _ = harness(tmp_path, service)
    flow.handle("群", [message(1, "藏宝图预测"), message(2, kind="image")])
    assert sent == [("text", "群", "皇冠位置不足（建议发原图重试）")]


def test_predict_command_supports_optional_remaining_digs(tmp_path):
    service = FakeService()
    flow, sent, _ = harness(tmp_path, service)
    flow.handle("群", [message(1, "藏宝图预测 8"), message(2, kind="image")])
    assert service.calls == [("predict", "2.png", 8)]
    assert "剩余 8 刀" in sent[0][2]

    flow.handle("群", [message(3, "藏宝图预测1"), message(4, kind="image")])
    assert service.calls[-1] == ("predict", "4.png", 1)
    assert "剩余 1 刀（单步最高概率）" in sent[2][2]


def test_add_reports_duplicate_refresh_and_covered_rejection(tmp_path, monkeypatch):
    dup = FakeService(add_result=AddResult("duplicate", Path("images/new_version/old.png")))
    flow, sent, _ = harness(tmp_path, dup)
    flow.handle("群", [message(1, "藏宝图添加"), message(2, kind="image")])
    assert sent == [("text", "群", "已重复")]

    refreshed = FakeService(refreshed=True)
    flow, sent, _ = harness(tmp_path, refreshed)
    flow.handle("群", [message(1, "藏宝图添加"), message(2, kind="image")])
    assert sent == [("text", "群", "已加入 1 张藏宝图（新增满 50 张，已触发 SQLite 采样数据更新）")]

    covered = FakeService()
    monkeypatch.setattr(
        covered, "add_image", lambda _: (_ for _ in ()).throw(CoveredTreasureMapError("该藏宝图未全开，不予收录"))
    )
    flow, sent, marked = harness(tmp_path, covered)
    flow.handle("群", [message(1, "藏宝图添加"), message(2, kind="image")])
    assert sent == [("text", "群", "该藏宝图未全开，不予收录")]
    assert marked[1] == (2, "该藏宝图未全开，不予收录")


def test_failed_send_keeps_the_image_for_the_next_turn(tmp_path):
    service = FakeService()
    flow, _, marked = harness(tmp_path, service)
    flow.send_image = lambda chat, path: ActionResult(success=False, error="发送失败")
    flow.handle("群", [message(1, "藏宝图预测"), message(2, kind="image")])
    assert marked == [(1, "")]
    assert flow.sessions[("room@chatroom", "wx_a")].remaining == 3
    flow.send_image = lambda chat, path: ActionResult(success=True)
    flow.handle("群", [message(2, kind="image")])
    assert service.calls == [("predict", "2.png"), ("predict", "2.png")]
    assert flow.sessions[("room@chatroom", "wx_a")].remaining == 2


def test_new_version_service_saves_to_target_and_refreshes_sqlite_every_ten_images(tmp_path):
    source_dir = tmp_path / "new_version"
    database = tmp_path / "observations.sqlite"
    model = tmp_path / "new_version_model.json"

    class FakeBoardRecognizer:
        def __init__(self):
            self.covered = False

        def recognize(self, image):
            covers = ((0, 0),) if self.covered else ()
            return BoardObservation(
                Board(0, 0, 100, 120),
                (CrownObservation(0, 1, 0.01),),
                covers,
            )

    class FakeLayoutRecognizer:
        def __init__(self):
            self.board_recognizer = FakeBoardRecognizer()

        def recognize(self, image):
            return _sample_board()

    recognizer = FakeLayoutRecognizer()
    service = NewVersionTreasureService(
        source_dir=source_dir,
        model_path=model,
        database_path=database,
        refresh_threshold=10,
        async_refresh=False,
        recognizer=recognizer,
    )

    # Missing model gives a clear domain error without crashing initialization.
    probe = tmp_path / "probe.png"
    Image.new("RGB", (120, 140), (10, 20, 30)).save(probe)
    with pytest.raises(TreasureMapError, match="build-model"):
        service.predict_image(probe)

    # Covered maps are rejected unless logically complete.
    recognizer.board_recognizer.covered = True
    with pytest.raises(CoveredTreasureMapError):
        service.add_image(probe)

    # Logically complete covered maps (full 34-item inventory resolved) are accepted.
    original_recognize = recognizer.recognize
    recognizer.recognize = lambda image: type("CompleteBoard", (), {"complete": True})()
    logically_complete = tmp_path / "logically_complete.png"
    Image.new("RGB", (120, 140), (15, 25, 35)).save(logically_complete)
    lc_result, lc_refreshed = service.add_image(logically_complete)
    assert lc_result.status == "added"
    assert lc_refreshed is False
    lc_result.path.unlink()
    recognizer.recognize = original_recognize
    recognizer.board_recognizer.covered = False

    # Add 9 distinct images: saved directly under source_dir, no SQLite refresh yet.
    for idx in range(9):
        img = tmp_path / f"in_{idx}.png"
        Image.new("RGB", (120, 140), (idx * 20, 40, 60)).save(img)
        result, refreshed = service.add_image(img)
        assert result.status == "added"
        assert result.path.parent == source_dir
        assert refreshed is False
    assert not database.exists()

    # Duplicate image is detected and does not trigger refresh.
    dup_result, dup_refreshed = service.add_image(tmp_path / "in_0.png")
    assert dup_result.status == "duplicate"
    assert dup_refreshed is False
    assert not database.exists()

    # 10th distinct image triggers SQLite refresh and populates observations.sqlite.
    notifications = []
    tenth = tmp_path / "in_9.png"
    Image.new("RGB", (120, 140), (200, 40, 60)).save(tenth)
    result, refreshed = service.add_image(tenth, on_refresh_complete=notifications.append)
    assert result.status == "added"
    assert refreshed is True
    assert len(notifications) == 1
    assert "新版藏宝图 SQLite 采样与预测模型已更新完成" in notifications[0]
    assert database.is_file()
    with sqlite3.connect(database) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM board_observations WHERE game_version = 'new_version'"
        ).fetchone()[0]
    assert count == 10

    # Once model file exists, predict_image loads it and reloads on file change.
    cells = [0] * CELL_COUNT
    cells[0] = ITEM_CODES["crown"]
    cells[1] = ITEM_CODES["crown"]
    model.write_text(json.dumps({
        "schema": 1,
        "game_version": "new_version",
        "model_version": "v-test",
        "layouts": [{
            "layout_hash": "h1",
            "cells": cells,
            "items": [
                {"item_type": "crown", "row": 0, "col": 0, "rotation": 0, "occupied_cells": [(0, 0)]},
                {"item_type": "crown", "row": 0, "col": 1, "rotation": 0, "occupied_cells": [(0, 1)]},
            ],
            "sources": ["001.png"],
        }],
    }))
    _, _, prediction = service.predict_image(probe)
    assert prediction["modelVersion"] == "v-test"
    assert prediction["recommendedCells"] == [{"row": 1, "col": 2}, {"row": 3, "col": 4}]


def test_format_refresh_report_and_flow_delivery(tmp_path):
    up = format_refresh_report(80, 88, 18.0, 20.5)
    assert "独立布局：80 → 88 组（+8）" in up
    assert "18.0% → 20.5%（+2.5%）" in up

    dip = format_refresh_report(80, 80, 20.0, 19.2)
    assert "本批均为已有布局" in dip
    assert "小样本波动属正常" in dip

    small = format_refresh_report(None, 5, None, None)
    assert "当前完整布局不足 12 组" in small

    class NotifyingService(FakeService):
        def add_image(self, path, *, on_refresh_complete=None):
            self.calls.append(("add", Path(path).name))
            if on_refresh_complete is not None:
                on_refresh_complete(up)
            return self.add_result, True

    flow, sent, _ = harness(tmp_path, NotifyingService())
    flow.handle("群", [message(1, "藏宝图添加"), message(2, kind="image")])
    texts = [item[2] for item in sent if item[0] == "text"]
    assert any("18.0% → 20.5%（+2.5%）" in text for text in texts)
    assert any("已加入 1 张藏宝图" in text for text in texts)


def test_session_expires_after_three_minutes_of_inactivity(tmp_path, monkeypatch):
    now = 100.0
    monkeypatch.setattr("src.bot.treasure_flow.monotonic", lambda: now)
    service = FakeService()
    flow, _, _ = harness(tmp_path, service)

    flow.handle("群", [message(1, "藏宝图添加")])
    now = 279.0  # 179s later: still active
    assert flow.handle("群", [message(2, kind="image")]) is True
    assert service.calls == [("add", "2.png")]

    now = 459.0  # 180s after last image: expired
    assert flow.handle("群", [message(3, kind="image")]) is False
    assert service.calls == [("add", "2.png")]
    assert ("room@chatroom", "wx_a") not in flow.sessions


def test_subprocess_refresh_isolates_scan_and_build_and_handles_timeout(tmp_path, monkeypatch):
    import subprocess
    from src.treasure_map import service as service_mod

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("timeout")))
        return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}', stderr="")

    monkeypatch.setattr(service_mod.subprocess, "run", fake_run)
    svc = NewVersionTreasureService(
        source_dir=tmp_path / "src",
        model_path=tmp_path / "model.json",
        database_path=tmp_path / "obs.sqlite",
        async_refresh=False,
        subprocess_refresh=True,
    )
    notes = []
    svc._run_sqlite_refresh(on_refresh_complete=notes.append)
    assert len(calls) == 2
    assert "scan" in calls[0][0] and calls[0][1] == 300
    assert "build-model" in calls[1][0] and calls[1][1] == 600
    assert len(notes) == 1

    # When model.json exists, hit-rate eval also runs in an isolated subprocess (never in-process) and caches by version.
    model_path = tmp_path / "model.json"
    model_path.write_text(json.dumps({
        "schema": 1, "game_version": "new_version", "model_version": "v-sub", "layouts": [],
    }), encoding="utf-8")
    calls.clear()
    notes.clear()

    def fake_run_with_eval(cmd, **kwargs):
        calls.append((cmd, kwargs.get("timeout")))
        if "eval-rate" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout='{"modelVersion": "v-sub", "uniqueLayouts": 20, "hitRate": 23.4}', stderr=""
            )
        return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}', stderr="")

    monkeypatch.setattr(service_mod.subprocess, "run", fake_run_with_eval)
    svc._run_sqlite_refresh(on_refresh_complete=notes.append)
    assert len(calls) == 3
    assert "eval-rate" in calls[2][0] and calls[2][1] == 180
    assert any("23.4%" in text for text in notes)
    # Second run with same model_version reuses cached hit rate without spawning eval-rate again.
    calls.clear()
    svc._run_sqlite_refresh(on_refresh_complete=notes.append)
    assert len(calls) == 2

    calls.clear()
    notes.clear()
    monkeypatch.setattr(
        service_mod.subprocess,
        "run",
        lambda cmd, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd, 300)),
    )
    svc._run_sqlite_refresh(on_refresh_complete=notes.append)
    assert notes == []


def test_pending_sqlite_count_ignores_stale_rows_from_deleted_files(tmp_path):
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    db_path = tmp_path / "obs.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE board_observations (game_version TEXT, source_hash TEXT, source_path TEXT, observation_json TEXT, recognition_error TEXT)"
        )
        for i in range(5):
            conn.execute(
                "INSERT INTO board_observations VALUES (?, ?, ?, ?, ?)",
                ("new_version", f"{i:064x}", str(source_dir / f"deleted_{i}.png"), "{}", None),
            )
    for i in range(2):
        Image.new("RGB", (20, 20), (i * 50, 10, 10)).save(source_dir / f"new_{i}.png")

    svc = NewVersionTreasureService(
        source_dir=source_dir,
        model_path=tmp_path / "model.json",
        database_path=db_path,
        async_refresh=False,
    )
    assert svc._pending_sqlite_count() == 2


def test_fetch_treasure_image_focuses_chat_and_retries_before_rejecting_thumbnail(tmp_path, monkeypatch):
    from io import BytesIO
    import pytest
    from src.bot.wechat_bot import WeChatBot
    from src.treasure_map.models import LowResolutionImageError

    def png_bytes(size):
        buf = BytesIO()
        Image.new("RGB", size, (40, 50, 60)).save(buf, format="PNG")
        return buf.getvalue()

    thumb_bytes = png_bytes((150, 260))
    hd_bytes = png_bytes((900, 1400))

    sleeps = []
    focused_chats = []
    monkeypatch.setattr("src.bot.wechat_bot.time.sleep", sleeps.append)

    class FakeClient:
        def __init__(self, mapping):
            self.mapping = mapping
            self.calls = []

        def read_bytes(self, url):
            self.calls.append(url)
            return self.mapping[url]

    class FakePerception:
        def __init__(self, client, refreshed_msg):
            self.client = client
            self.refreshed_msg = refreshed_msg

        def recent_group_messages(self, chatroom_id, start_time):
            return [self.refreshed_msg]

    def make_bot(perception):
        bot = WeChatBot.__new__(WeChatBot)
        bot.perception = perception
        bot._focus_chat_for_media = lambda chat_name: (focused_chats.append(chat_name), True)[1]
        return bot

    # Case 0: First fetch already returns HD image -> never focuses chat or sleeps.
    msg0 = message(9, kind="image")
    msg0.media_url = "/media/hd0"
    msg0.server_id = "srv09"
    client0 = FakeClient({"/media/hd0": hd_bytes})
    bot0 = make_bot(FakePerception(client0, msg0))
    fetched0 = bot0._fetch_treasure_image(msg0)
    try:
        assert fetched0 is not None and fetched0.is_file()
        assert focused_chats == []
        assert sleeps == []
    finally:
        if fetched0 is not None:
            fetched0.unlink(missing_ok=True)

    # Case 1: First fetch returns thumbnail, focuses chat once and gets HD image on first retry.
    msg1 = message(10, kind="image")
    msg1.media_url = "/media/thumb"
    msg1.server_id = "srv10"
    refreshed_hd = message(10, kind="image")
    refreshed_hd.media_url = "/media/hd"
    refreshed_hd.server_id = "srv10"
    client1 = FakeClient({"/media/thumb": thumb_bytes, "/media/hd": hd_bytes})
    bot = make_bot(FakePerception(client1, refreshed_hd))

    fetched = bot._fetch_treasure_image(msg1)
    try:
        assert fetched is not None and fetched.is_file()
        assert focused_chats == [msg1.chat_name]
        assert sleeps == [2.0]
        assert client1.calls == ["/media/thumb", "/media/hd"]
    finally:
        if fetched is not None:
            fetched.unlink(missing_ok=True)

    # Case 2: All retries still return thumbnail -> focuses once, raises LowResolutionImageError.
    sleeps.clear()
    focused_chats.clear()
    refreshed_still_thumb = message(11, kind="image")
    refreshed_still_thumb.media_url = "/media/thumb2"
    refreshed_still_thumb.server_id = "srv11"
    msg2 = message(11, kind="image")
    msg2.media_url = "/media/thumb1"
    msg2.server_id = "srv11"
    client2 = FakeClient({"/media/thumb1": thumb_bytes, "/media/thumb2": thumb_bytes})
    bot2 = make_bot(FakePerception(client2, refreshed_still_thumb))

    with pytest.raises(LowResolutionImageError):
        bot2._fetch_treasure_image(msg2)
    assert focused_chats == [msg2.chat_name] * len(WeChatBot._TREASURE_RETRY_WAITS)
    assert sleeps == list(WeChatBot._TREASURE_RETRY_WAITS)
    assert client2.calls == ["/media/thumb1"] + ["/media/thumb2"] * len(WeChatBot._TREASURE_RETRY_WAITS)

    # Case 3: First read raises TraceMemoError (file not downloaded yet), focuses chat and succeeds.
    from src.perception.tracememo_pipeline import TraceMemoError

    sleeps.clear()
    focused_chats.clear()
    msg3 = message(12, kind="image")
    msg3.media_url = "/media/missing"
    msg3.server_id = "srv12"
    refreshed_ok = message(12, kind="image")
    refreshed_ok.media_url = "/media/hd12"
    refreshed_ok.server_id = "srv12"

    class FlakyClient:
        def __init__(self):
            self.calls = []

        def read_bytes(self, url):
            self.calls.append(url)
            if url == "/media/missing":
                raise TraceMemoError("not ready")
            return hd_bytes

    client3 = FlakyClient()
    bot3 = make_bot(FakePerception(client3, refreshed_ok))
    fetched3 = bot3._fetch_treasure_image(msg3)
    try:
        assert fetched3 is not None and fetched3.is_file()
        assert focused_chats == [msg3.chat_name]
        assert sleeps == [2.0]
        assert client3.calls == ["/media/missing", "/media/hd12"]
    finally:
        if fetched3 is not None:
            fetched3.unlink(missing_ok=True)


def test_focus_chat_for_media_only_opens_in_tracememo_when_not_current(monkeypatch):
    from threading import RLock
    from types import SimpleNamespace
    from src.bot.wechat_bot import WeChatBot

    events = []

    class FakeOpener:
        current = False

        def __init__(self, perception):
            self.perception = perception

        def is_current(self, chat_name):
            events.append(("is_current", chat_name))
            return self.current

        def open(self, chat_name):
            events.append(("open", chat_name))
            return True

    monkeypatch.setattr("src.bot.wechat_bot.ChatOpener", FakeOpener)

    bot = WeChatBot.__new__(WeChatBot)
    bot._window_lock = RLock()

    # Non-tracememo mode: no-op
    bot.perception = SimpleNamespace(source_name="vision")
    assert bot._focus_chat_for_media("测试群") is False
    assert events == []

    # TraceMemo mode, not current -> opens target chat
    bot.perception = SimpleNamespace(source_name="tracememo")
    assert bot._focus_chat_for_media("测试群") is True
    assert events == [("is_current", "测试群"), ("open", "测试群")]

    # Silent mode non-whitelist -> blocked
    events.clear()
    FakeOpener.current = False
    bot.sender = SimpleNamespace(silent_mode=True, in_silent_whitelist=lambda name: name == "白名单群")
    assert bot._focus_chat_for_media("测试群") is False
    assert events == []
    assert bot._focus_chat_for_media("白名单群") is True
    assert events == [("is_current", "白名单群"), ("open", "白名单群")]

    # Already current -> skips open
    events.clear()
    FakeOpener.current = True
    assert bot._focus_chat_for_media("白名单群") is True
    assert events == [("is_current", "白名单群")]


def test_treasure_flow_handles_low_resolution_thumbnail_without_consuming_predict_quota(tmp_path):
    from src.treasure_map.models import LowResolutionImageError

    service = FakeService()
    flow, sent, marked = harness(tmp_path, service)
    flow.fetch_image = lambda msg: (_ for _ in ()).throw(
        LowResolutionImageError("当前只读到缩略图，请稍等几秒或发送原图后重试")
    )

    flow.handle("群", [message(1, "藏宝图预测"), message(2, kind="image")])
    assert service.calls == []
    assert sent == [("text", "群", "当前只读到缩略图，请稍等几秒或发送原图后重试")]
    assert flow.sessions[("room@chatroom", "wx_a")].remaining == 3
    assert marked[1][0] == 2

    sent.clear()
    flow.handle("群", [message(3, "藏宝图添加"), message(4, kind="image")])
    assert service.calls == []
    assert sent == [("text", "群", "当前只读到缩略图，请稍等几秒或发送原图后重试")]
