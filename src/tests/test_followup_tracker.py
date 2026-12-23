import pytest


@pytest.fixture(autouse=True)
def bot_identity(monkeypatch):
    monkeypatch.setenv("BOT_AT_KEYWORD", "囡囡")
    monkeypatch.setenv("BOT_NAME", "『宵桜』囡囡")


from src.models.base import ChatMessage, SenderType
from src.reply.generator import FollowupTracker, _same_person


def _m(sender, text, quoted=""):
    return ChatMessage(text=text, sender=sender, sender_type=SenderType.OTHER, chat_name="g", quoted_text=quoted)


def _tracker(rounds=3, clock=None):
    clock = clock or [1000.0]
    return FollowupTracker(randint=lambda a, b: rounds, now=lambda: clock[0]), clock


def test_same_person_tolerates_one_ocr_char():
    assert _same_person("Mr乂朧月", "Mrㄨ朧月")
    assert not _same_person("相缺", "相见")  # 两字昵称不做模糊
    assert not _same_person("饿狼1", "许愿大王")


def test_at_opens_thread_and_followups_consume_rounds():
    t, _ = _tracker(rounds=2)
    t.record("g", [_m("相缺", "@『宵桜』囡囡 宝贝，叫哥哥")], ["@相缺 别逗啦"])
    assert t.candidates("g") == [("相缺", 2)]
    t.record("g", [_m("相缺", "那你叫我宝贝")], ["@相缺 别闹啦"])
    assert t.candidates("g") == [("相缺", 1)]
    t.record("g", [_m("相缺", "就叫一声嘛")], ["@相缺 不叫哦"])
    assert t.candidates("g") == []


def test_new_at_resets_rounds():
    t, _ = _tracker(rounds=2)
    t.record("g", [_m("相缺", "@囡囡 在吗")], ["@相缺 在哒"])
    t.record("g", [_m("相缺", "干嘛呢")], ["@相缺 发呆呢"])
    t.record("g", [_m("相缺", "@囡囡 又来了")], ["@相缺 来啦"])
    assert t.candidates("g") == [("相缺", 2)]


def test_quote_opens_thread_and_ocr_variant_counts_as_same_person():
    t, _ = _tracker(rounds=3)
    t.record("g", [_m("Mr乂朧月", "你说对么", quoted="『宵桜』囡囡: 来啦")], ["@Mr乂朧月 对哒"])
    t.record("g", [_m("Mrㄨ朧月", "真棒")], ["@Mrㄨ朧月 嘿嘿"])
    assert t.candidates("g") == [("Mr乂朧月", 2)]


def test_reply_without_at_uses_single_sender_and_unknown_ignored():
    t, _ = _tracker(rounds=3)
    t.record("g", [_m("饿狼1", "@囡囡 早")], ["早呀"])
    t.record("g", [_m("未知", "@囡囡 选一个")], ["@未知 选不出来啦"])
    assert t.candidates("g") == [("饿狼1", 3)]


def test_followup_without_open_thread_does_nothing_and_ttl_expires():
    t, clock = _tracker(rounds=3)
    t.record("g", [_m("相缺", "随便聊聊")], ["@相缺 嗯嗯"])
    assert t.candidates("g") == []
    t.record("g", [_m("相缺", "@囡囡 在吗")], ["@相缺 在哒"])
    clock[0] += 1801
    assert t.candidates("g") == []


def test_rounds_are_random_between_2_and_4():
    import random
    rng = random.Random(1)
    t = FollowupTracker(randint=rng.randint)
    seen = set()
    for i in range(200):
        t.record("g", [_m(f"人{i:03d}", "@囡囡 hi")], [f"@人{i:03d} 嗨"])
    seen = {r for _, r in t.candidates("g")}
    assert seen == {2, 3, 4}


def test_at_someone_else_does_not_open_thread():
    t, _ = _tracker(rounds=3)
    t.record("g", [_m("相缺", "@李桑 来打boss")], ["@相缺 冲呀"])
    assert t.candidates("g") == []


def test_quote_of_someone_else_does_not_open_thread():
    t, _ = _tracker(rounds=3)
    t.record("g", [_m("相缺", "确实", quoted="李桑: 好哒")], ["@相缺 对哒"])
    assert t.candidates("g") == []


def test_named_without_at_opens_thread():
    t, _ = _tracker(rounds=3)
    t.record("g", [_m("Mr乂朧月", "完蛋 囡囡不见了")], ["@Mr乂朧月 在哒"])
    assert t.candidates("g") == [("Mr乂朧月", 3)]


def test_chime_in_opens_thread_like_at():
    t, _ = _tracker(rounds=3)
    t.record("g", [_m("得闲射击", "100 抽 5 件套")], ["@得闲射击 欧皇"], fresh_targets={"得闲射击"})
    assert t.candidates("g") == [("得闲射击", 3)]
    t.record("g", [_m("得闲射击", "哈哈 运气好")], ["@得闲射击 羡慕"])
    assert t.candidates("g") == [("得闲射击", 2)]


def test_chime_in_target_gets_fewer_rounds_than_at():
    t = FollowupTracker(randint=lambda a, b: b, now=lambda: 1000.0, rounds=(2, 3), chime_rounds=(1, 2))
    t.record("g", [_m("得闲射击", "100 抽 5 件套")], ["@得闲射击 欧皇"], fresh_targets={"得闲射击"})
    t.record("g", [_m("相缺", "@『宵桜』囡囡 在吗")], ["@相缺 在哒"])
    assert dict(t.candidates("g")) == {"得闲射击": 2, "相缺": 3}


def test_chime_in_defaults_to_short_rounds_and_independent_ttl():
    clock = [1000.0]
    t = FollowupTracker(now=lambda: clock[0])
    t.record("g", [_m("得闲射击", "100 抽 5 件套")], ["@得闲射击 欧皇"], fresh_targets={"得闲射击"})
    t.record("g", [_m("相缺", "@『宵桜』囡囡 在吗")], ["@相缺 在哒"])
    cands = dict(t.candidates("g"))
    assert 1 <= cands["得闲射击"] <= 3
    assert 2 <= cands["相缺"] <= 4
    # 5 分钟内仍可接话，超过 5 分钟（300s）主动插话窗口失效，@ 窗口（1800s）仍有效
    clock[0] += 301.0
    cands_after = dict(t.candidates("g"))
    assert "得闲射击" not in cands_after
    assert "相缺" in cands_after


def test_consuming_round_does_not_refresh_ttl_and_clears_at_zero():
    clock = [1000.0]
    t = FollowupTracker(randint=lambda a, b: 2, now=lambda: clock[0], ttl=600.0)
    t.record("g", [_m("相缺", "@『宵桜』囡囡 在吗")], ["@相缺 在哒"])
    clock[0] += 500.0
    t.record("g", [_m("相缺", "继续聊")], ["@相缺 嗯嗯"])
    assert t.candidates("g") == [("相缺", 1)]
    # 若错误刷新了 TTL，再过 200s 仍会有效；不刷新 TTL 时总耗时 700s > 600s 应已过期
    clock[0] += 200.0
    assert t.candidates("g") == []


def test_other_messages_over_limit_invalidates_followup_candidate():
    from src.reply.generator import FOLLOWUP_MAX_OTHER_MESSAGES

    clock = [1000.0]
    t = FollowupTracker(randint=lambda a, b: a, now=lambda: clock[0])
    t.record("g", [_m("得闲射击", "100 抽 5 件套")], ["@得闲射击 欧皇"], fresh_targets={"得闲射击"})
    self_msg = ChatMessage(text="@得闲射击 欧皇", sender="自己", sender_type=SenderType.SELF, chat_name="g")
    at_limit = [self_msg] + [_m(f"路人{i}", str(i)) for i in range(FOLLOWUP_MAX_OTHER_MESSAGES)] + [_m("得闲射击", "哈哈")]
    assert t.candidates("g", history=at_limit) == [("得闲射击", 1)]
    over_limit = [self_msg] + [_m(f"路人{i}", str(i)) for i in range(FOLLOWUP_MAX_OTHER_MESSAGES + 1)] + [_m("得闲射击", "哈哈")]
    assert t.candidates("g", history=over_limit) == []


def test_followup_needs_a_reply_visible_at_message_time():
    tracker, _ = _tracker(clock=[1000.5])
    seed = _m("相缺", "@囡囡 集合点在哪？")
    seen_before_send = _m("相缺", "就是，符文呢？")
    tracker.record_delivered("g", [seed], "青竹集合", False, [seed, seen_before_send])
    early = _m("相缺", "确实，符文呢？")
    early.create_time = 999
    same_second = _m("相缺", "就是，集合点在哪里？")
    same_second.create_time = 1000
    self_reply = ChatMessage("青竹集合", "自己", SenderType.SELF, "g", create_time=1000)
    after = _m("相缺", "就是，集合点在哪里？")
    after.create_time = 1001

    for message in (seen_before_send, early, same_second):
        history = [seed, seen_before_send] if message is seen_before_send else [seed, seen_before_send, message]
        assert not tracker.message_candidates("g", [message], history)
        assert not tracker.allows_keyword("g", message, history)

    history = [seed, seen_before_send, self_reply, same_second, after]
    assert tracker.message_candidates("g", [same_second, after], history).keys() == {id(same_second), id(after)}


def test_interleaved_reply_parts_join_their_own_source():
    tracker, clock = _tracker(rounds=2)
    first = _m("相缺", "@囡囡 集合几点？")
    second = _m("相缺", "@囡囡 口令呢？")
    tracker.record_delivered("g", [first], "九点集合", False, [first, second])
    clock[0] = 1003
    tracker.record_delivered("g", [second], "口令是白露", False, [first, second])
    clock[0] = 1006
    tracker.record_delivered("g", [first], "在青竹碰头", False, [first, second])
    between = _m("相缺", "就是，口令是哪个？")
    between.create_time = 1004
    followup = _m("相缺", "就是，集合在哪儿？")
    followup.create_time = 1007
    candidates = tracker.message_candidates("g", [between, followup], [first, second, between, followup])
    assert [part.text for part in candidates[id(between)].replies] == ["口令是白露"]
    anchor = candidates[id(followup)]

    assert [part.text for part in anchor.replies] == ["九点集合", "在青竹碰头"]
    assert anchor.source is first
    assert tracker.candidates("g") == [("相缺", 2)]


def test_direct_at_followup_allows_recent_second_person_turn():
    tracker, clock = _tracker(rounds=2, clock=[1000.0])
    seed = _m("我是牛大宝", "@囡囡 小姐姐，你吃了吗")
    seed.create_time = 995
    self_reply = ChatMessage("吃过了呀，你们继续挖", "自己", SenderType.SELF, "g", create_time=1000)
    tracker.record_delivered("g", [seed], self_reply.text, False, [seed], sent_at=1000.0)

    clock[0] = 1040.0
    other = _m("马失前蹄-战神", "@我是牛大宝 能认 50%")
    other.create_time = 1005
    praise = _m("我是牛大宝", "朋友圈是你吗，你好漂亮")
    praise.create_time = 1030
    plural = _m("我是牛大宝", "你们晚上还打吗")
    plural.create_time = 1031

    history = [seed, self_reply, other, praise, plural]
    candidates = tracker.message_candidates("g", [other, praise, plural], history)
    assert set(candidates.keys()) == {id(praise)}
    assert candidates[id(praise)].source is seed


def test_direct_second_person_followup_respects_chime_ttl_and_other_messages():
    # 1) 主动插话打开的窗口（非直接 @/引用）不放行无字面重叠的“你”
    chime_tracker, clock = _tracker(rounds=2, clock=[1000.0])
    chime_seed = _m("既梦", "刚打过通天塔")
    chime_seed.create_time = 995
    chime_reply = ChatMessage("这层确实难", "自己", SenderType.SELF, "g", create_time=1000)
    chime_tracker.record_delivered("g", [chime_seed], chime_reply.text, True, [chime_seed], sent_at=1000.0)
    clock[0] = 1030.0
    ask = _m("既梦", "朋友圈是你吗，你好漂亮")
    ask.create_time = 1020
    assert chime_tracker.message_candidates("g", [ask], [chime_seed, chime_reply, ask]) == {}

    # 2) 直接 @ 窗口超过短时窗或中间夹杂过多他人发言时，不放行
    tracker, clock = _tracker(rounds=2, clock=[1000.0])
    seed = _m("我是牛大宝", "@囡囡 小姐姐，你吃了吗")
    seed.create_time = 995
    self_reply = ChatMessage("吃过了呀", "自己", SenderType.SELF, "g", create_time=1000)
    tracker.record_delivered("g", [seed], self_reply.text, False, [seed], sent_at=1000.0)

    clock[0] = 1200.0
    late = _m("我是牛大宝", "朋友圈是你吗，你好漂亮")
    late.create_time = 1190
    assert tracker.message_candidates("g", [late], [seed, self_reply, late]) == {}

    clock[0] = 1040.0
    others = [_m(f"路人{i}", f"消息{i}") for i in range(3)]
    for idx, msg in enumerate(others):
        msg.create_time = 1005 + idx
    crowded = _m("我是牛大宝", "朋友圈是你吗，你好漂亮")
    crowded.create_time = 1030
    assert tracker.message_candidates("g", [crowded], [seed, self_reply, *others, crowded]) == {}
