from __future__ import annotations

from pathlib import Path
from dataclasses import replace

from config import (
    Account,
    Agent,
    GroupRule,
    Scope,
    _agent,
    _conversations,
    _group_rules,
    load_config,
)
from policy import decide
from run_watcher import ChangeGate, is_visually_verified
from state import (
    AuditStore,
    ContextEvent,
    ConversationContext,
    WatcherLock,
    normalize_message_text,
    normalize_visual_verification_text,
)
from mimo_client import build_inspection_prompt, build_reply_messages
from desktop import TargetWindow, is_window_minimized
from ocr import OcrEngine
from ocr import OcrLine, OcrResult
from local_vision import (
    find_allowed_conversation_entry,
    find_messages_navigation_entry,
    find_unread_allowed_conversation_entry,
    inspect_local,
)
from PIL import Image, ImageDraw


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    config = load_config(root / "config.example.yaml")
    assert config.agent.type == "客服"
    assert config.models.use_project_model
    assert config.window.blocked_scan_interval_seconds == 10.0
    assert config.window.max_consecutive_blocked_scans == 36
    assert config.context.enabled
    assert config.context.compact_after_messages > config.context.keep_recent_messages
    customer_prompt = config.agent.system_prompt(config.policy.reply_system_prompt)
    assert "专业、耐心" in customer_prompt
    assert "以下回复规则优先级高于人设" in customer_prompt
    bestie = Agent("闺蜜", "小暖", "每次回复不超过三句话。")
    bestie_prompt = bestie.system_prompt("不要臆造事实。")
    assert "自然、温暖" in bestie_prompt and "小暖" in bestie_prompt
    assert bestie_prompt.endswith("不要臆造事实。")
    parsed_names, parsed_groups = _conversations([
        {"name": "任意联系人-甲", "type": "private"},
        {
            "name": "任意项目群-乙",
            "type": "group",
            "require_mention": False,
            "allowed_senders": ["成员甲"],
        },
        {"name": "停用会话", "type": "private", "enabled": False},
    ])
    assert parsed_names == ("任意联系人-甲", "任意项目群-乙")
    assert parsed_groups == (
        GroupRule("任意项目群-乙", False, (), ("成员甲",)),
    )
    assert _group_rules(
        {"旧格式群": {"require_mention": True, "allowed_senders": ["all"]}},
        ("旧格式群",),
    ) == (GroupRule("旧格式群", True, (), ("all",)),)
    prompt_context = ConversationContext(
        "用户此前询问订单进度。",
        (
            ContextEvent(
                1,
                "incoming:test",
                "user",
                "成员甲",
                "订单号是 A100。",
                "local",
                0.99,
                "2026-07-20T00:00:00+00:00",
            ),
            ContextEvent(
                2,
                "assistant:test",
                "assistant",
                "",
                "我来帮您查询。",
                "mimo",
                1.0,
                "2026-07-20T00:00:01+00:00",
            ),
        ),
    )
    reply_messages = build_reply_messages(
        config,
        "示例项目群",
        "成员甲",
        "@客服助手 好的，我找找",
        prompt_context,
    )
    assert "只是路由元数据" in reply_messages[0]["content"]
    assert "只回复 user_message" in reply_messages[0]["content"]
    assert '"conversation_name": "示例项目群"' in reply_messages[1]["content"]
    assert '"summary": "用户此前询问订单进度。"' in reply_messages[1]["content"]
    assert '"content": "订单号是 A100。"' in reply_messages[1]["content"]
    assert '"user_message": "@客服助手 好的，我找找"' in reply_messages[1]["content"]
    inspection_prompt = build_inspection_prompt(config, "客户A\n你好")
    assert "three columns" in inspection_prompt
    assert "RIGHT-aligned" in inspection_prompt and "LEFT-aligned" in inspection_prompt
    assert "bottom LEFT-aligned bubble is a new" in inspection_prompt
    assert "客户A\n你好" in inspection_prompt
    assert _agent({"type": "bestie"}).type == "闺蜜"
    assert _agent({"type": "销售顾问", "custom_instructions": "只介绍已有产品信息。"}).type == "销售顾问"
    try:
        _agent({"type": "自定义"})
    except ValueError as exc:
        assert "custom_instructions" in str(exc)
    else:
        raise AssertionError("custom agent without instructions must be rejected")
    assert not decide(config, "客户A", "", "你好", 0.99, 0).allowed
    mutable = replace(config, scope=config.scope.__class__(("客户A",), 3))
    assert decide(mutable, "客户A", "", "你好", 0.99, 0).allowed
    assert decide(mutable, "客户A", "", "请发票", 0.99, 0).reason == "sensitive_content_requires_human"
    group_all = replace(
        config,
        scope=Scope(("客户群",), 3, (GroupRule("客户群", True, ("@客服助手",), ("all",)),)),
    )
    assert decide(group_all, "客户群", "张三", "你好", 0.99, 0).reason == "group_mention_required"
    assert decide(group_all, "客户群", "张三", "@客服助手 你好", 0.99, 0).allowed
    inherited_alias = replace(
        group_all,
        account=Account("客服助手", ("@客服助手",)),
        scope=Scope(("客户群",), 3, (GroupRule("客户群", True, (), ("all",)),)),
    )
    assert decide(inherited_alias, "客户群", "张三", "@客服助手 你好", 0.99, 0).allowed
    group_named = replace(
        group_all,
        scope=Scope(("客户群",), 3, (GroupRule("客户群", False, (), ("李四",)),)),
    )
    assert decide(group_named, "客户群", "张三", "你好", 0.99, 0).reason == "group_sender_not_allowed"
    assert decide(group_named, "客户群", "李四", "你好", 0.99, 0).allowed
    gate = ChangeGate(config.window)
    white = Image.new("RGB", (1000, 800), "white")
    changed = white.copy()
    for x in range(350, 600):
        for y in range(400, 520):
            changed.putpixel((x, y), (210, 210, 210))
    assert not gate.check(white, 0).changed
    assert not gate.check(changed, 0).changed
    assert gate.check(changed, 0).changed
    assert ChangeGate(config.window).check(white, 0, force=True).changed
    ocr = OcrEngine(replace(config.ocr, backend="multimodal"))
    assert ocr.extract(Image.new("RGB", (40, 40), "white")).backend == "multimodal"
    local_ocr = OcrResult("客户A\n你好", 0.99, "rapidocr", True, (
        OcrLine("客户A", 0.99, 350, 20, 500, 50),
        OcrLine("你好", 0.99, 350, 450, 430, 480),
    ))
    local = inspect_local(Image.new("RGB", (1000, 800), "white"), local_ocr, config.vision, expected_conversations=("客户A",))
    assert local.state == "new_message" and local.text == "你好"
    assert local.confidence >= config.vision.local_confidence_threshold
    group_local = inspect_local(
        Image.new("RGB", (1000, 800), "white"),
        local_ocr,
        config.vision,
        expected_conversations=("客户A",),
        group_conversations=("客户A",),
    )
    assert group_local.state == "uncertain" and group_local.reason == "group_sender_requires_multimodal"
    group_ocr = OcrResult("客户A\n张三\n@客服助手 你好", 0.99, "rapidocr", True, (
        OcrLine("客户A", 0.99, 350, 20, 500, 50),
        OcrLine("张三", 0.99, 350, 400, 410, 425),
        OcrLine("@客服助手 你好", 0.99, 365, 450, 520, 480),
    ))
    group_bound = inspect_local(
        white,
        group_ocr,
        config.vision,
        expected_conversations=("客户A",),
        group_conversations=("客户A",),
    )
    assert group_bound.state == "new_message" and group_bound.sender == "张三"
    assert group_bound.text == "@客服助手 你好"
    message_only_ocr = OcrResult("@客服助手 你好", 0.99, "rapidocr", True, (
        OcrLine("@客服助手 你好", 0.99, 365, 450, 520, 480),
    ))
    group_sender_fallback = inspect_local(
        white,
        group_ocr,
        config.vision,
        expected_conversations=("客户A",),
        chat_ocr=message_only_ocr,
        group_conversations=("客户A",),
    )
    assert group_sender_fallback.state == "new_message"
    assert group_sender_fallback.sender == "张三"
    timestamp_ocr = OcrResult("1分钟前\n你好", 0.99, "rapidocr", True, (
        OcrLine("1分钟前", 0.99, 350, 20, 500, 50),
        OcrLine("你好", 0.99, 350, 450, 430, 480),
    ))
    rejected = inspect_local(Image.new("RGB", (1000, 800), "white"), timestamp_ocr, config.vision, expected_conversations=("客户A",))
    assert rejected.state == "uncertain" and rejected.reason == "allowed_conversation_title_not_found"
    list_ocr = OcrResult("客户A\n1分钟前", 0.99, "rapidocr", True, (
        OcrLine("客户A", 0.99, 120, 90, 240, 120),
        OcrLine("1分钟前", 0.99, 250, 90, 295, 120),
    ))
    entry = find_allowed_conversation_entry(white, list_ocr, config.vision, ("客户A",))
    assert entry is not None and entry.conversation == "客户A" and entry.x == 180
    multi_list_image = white.copy()
    multi_list_draw = ImageDraw.Draw(multi_list_image)
    multi_list_draw.ellipse((90, 80, 110, 100), fill=(245, 65, 55))
    multi_list_draw.ellipse((90, 170, 110, 190), fill=(245, 65, 55))
    multi_list_ocr = OcrResult("客户A\n客户群全员", 0.99, "rapidocr", True, (
        OcrLine("客户A", 0.99, 120, 80, 240, 110),
        OcrLine("客户群全员", 0.99, 120, 170, 260, 200),
    ))
    unread_entry = find_unread_allowed_conversation_entry(
        multi_list_image,
        multi_list_ocr,
        config.vision,
        ("客户A", "客户群"),
        exclude_conversations=("客户A",),
    )
    assert unread_entry is not None and unread_entry.conversation == "客户群"
    assert find_unread_allowed_conversation_entry(
        multi_list_image,
        multi_list_ocr,
        config.vision,
        ("客户A",),
        exclude_conversations=("客户A",),
    ) is None
    nav_ocr = OcrResult("消息", 0.99, "rapidocr", True, (
        OcrLine("消息", 0.99, 10, 80, 50, 110),
    ))
    nav_entry = find_messages_navigation_entry(white, nav_ocr, config.vision)
    assert nav_entry is not None and nav_entry.label == "消息"
    login_ocr = OcrResult("当前设备环境异常\n退出登录", 0.99, "rapidocr", True, (
        OcrLine("当前设备环境异常", 0.99, 350, 200, 650, 240),
        OcrLine("退出登录", 0.99, 450, 500, 550, 540),
    ))
    blocked = inspect_local(white, login_ocr, config.vision, expected_conversations=("客户A",))
    assert blocked.state == "blocked" and blocked.reason == "wecom_login_required"
    chat_image_login_ocr = OcrResult("客户A\n当前设备环境异常\n退出登录\n你好", 0.99, "rapidocr", True, (
        OcrLine("客户A", 0.99, 350, 20, 500, 50),
        OcrLine("当前设备环境异常", 0.99, 650, 200, 850, 230),
        OcrLine("退出登录", 0.99, 700, 250, 800, 280),
        OcrLine("你好", 0.99, 350, 450, 430, 480),
    ))
    chat_image_not_blocked = inspect_local(
        white,
        chat_image_login_ocr,
        config.vision,
        expected_conversations=("客户A",),
    )
    assert chat_image_not_blocked.state != "blocked"
    store = AuditStore(":memory:")
    assert not store.seen("客户A", "你好")
    store.record("客户A", "你好", "dry_run_draft", False)
    assert store.seen("客户A", "你好")
    store.close()
    context_store = AuditStore(":memory:")
    current_key = context_store.remember_recognition(
        "任意联系人",
        "",
        "第二个问题",
        "local",
        0.98,
    )
    context_store.remember_recognition(
        "任意联系人",
        "",
        "第二个问题",
        "local",
        0.98,
    )
    context_store.remember_reply(
        "任意联系人",
        "上一次答复",
        "incoming:previous",
        "mimo",
    )
    context_store.remember_recognition(
        "另一个会话",
        "",
        "不能串入当前会话",
        "local",
        0.99,
    )
    context_window = context_store.context_for(
        "任意联系人", 2000, exclude_event_key=current_key
    )
    assert [event.content for event in context_window.messages] == ["上一次答复"]
    assert all(event.content != "不能串入当前会话" for event in context_window.messages)
    for index in range(30):
        context_store.remember_recognition(
            "压缩测试会话",
            "测试成员",
            f"识别消息{index}",
            "multimodal",
            0.95,
        )
    candidate = context_store.compaction_candidate("压缩测试会话", 24, 12)
    assert candidate is not None and len(candidate.events) == 18
    context_store.save_context_summary(
        "压缩测试会话",
        "已压缩前十八条消息。",
        candidate.events[-1].id,
    )
    compacted_window = context_store.context_for("压缩测试会话", 2000)
    assert compacted_window.summary == "已压缩前十八条消息。"
    assert len(compacted_window.messages) == 12
    assert compacted_window.messages[0].content == "识别消息18"
    context_store.close()
    assert normalize_message_text("@温立 我订单查下") == normalize_message_text("@温立我订单查下")
    assert normalize_visual_verification_text("好的，稍等 😊") == normalize_visual_verification_text("好的稍等")
    long_reply = "我已经收到你的消息正在为你查询订单状态请稍候等待最新结果"
    assert is_visually_verified(long_reply, long_reply[:20])
    assert not is_visually_verified(long_reply, "正在查询订单状态")
    assert is_window_minimized(TargetWindow(0, -32000, -32000, 900, 600, "企业微信"))
    retry_store = AuditStore(":memory:")
    assert retry_store.fingerprint("示例项目群", "@客服助手 我订单查下") == retry_store.fingerprint(
        "示例项目群", "@客服助手我订单查下"
    )
    retry_store.record("示例项目群", "@客服助手 我订单查下", "vision_confidence_too_low", False)
    assert not retry_store.seen("示例项目群", "@客服助手我订单查下")
    assert retry_store.retry_attempts("示例项目群", "@客服助手我订单查下") == 1
    retry_store.record("示例项目群", "@客服助手我订单查下", "sent_unverified", False)
    assert retry_store.seen("示例项目群", "@客服助手 我订单查下")
    assert retry_store.retry_attempts("示例项目群", "@客服助手 我订单查下") == 1
    retry_store.remember_reply(
        "示例项目群",
        "我正在核实订单信息。",
        "incoming:unverified",
        "unverified",
    )
    unverified_context = retry_store.context_for("示例项目群", 2000)
    assert unverified_context.messages[-1].source == "unverified"
    retry_store.record("示例项目群", "@客服助手我订单查下", "sent_verified", True)
    assert retry_store.seen("示例项目群", "@客服助手 我订单查下")
    assert retry_store.sent_today() == 1
    retry_store.close()
    watcher_lock = WatcherLock(root / "artifacts" / "self-test-audit.db")
    try:
        try:
            WatcherLock(root / "artifacts" / "self-test-audit.db")
        except RuntimeError as exc:
            assert "already_running" in str(exc)
        else:
            raise AssertionError("second watcher lock must be rejected")
    finally:
        watcher_lock.close()
    print("self_test: ok")


if __name__ == "__main__":
    main()
