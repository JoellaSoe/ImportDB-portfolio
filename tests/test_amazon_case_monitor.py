from datetime import datetime, timedelta, timezone

from amazon_case_monitor import (
    CaseActivity,
    CaseState,
    can_send_reply,
    case_id_from_url,
    conversation_cards,
    latest_case_sender,
    newest_case_activity,
    unchanged_activity_message,
    normalize_page_text,
    page_fingerprint,
    parse_decision,
    recent_send_count,
    visible_page_summary,
)


def test_case_id_and_stable_page_fingerprint():
    url = "https://sellercentral.amazon.de/cu/case-dashboard/view-case?caseID=13071286502"
    assert case_id_from_url(url) == "13071286502"
    assert normalize_page_text("  Hello   there \n\n Amazon ") == "Hello there\nAmazon"
    assert page_fingerprint("Hello   there") == page_fingerprint("Hello there")


def test_parse_reply_decision_from_fenced_json():
    decision = parse_decision(
        """```json
        {"action":"reply","reason":"Wrong team","reply":"Please transfer this existing case to the correct internal team."}
        ```"""
    )
    assert decision.action == "reply"
    assert "transfer" in decision.reply


def test_parse_help_arrived_discards_reply_field():
    decision = parse_decision(
        '{"action":"help_arrived","reason":"Specialist accepted the case","reply":"unused"}'
    )
    assert decision.action == "help_arrived"
    assert decision.reply == ""


def test_duplicate_and_daily_limits():
    now = datetime(2026, 8, 4, 10, 0, tzinfo=timezone.utc)
    reply = "Please transfer this existing case to the correct internal support team."
    state = CaseState(
        case_id="1",
        last_reply=reply,
        sent_at=[(now - timedelta(hours=2)).isoformat()],
    )
    allowed, reason = can_send_reply(state, reply, 5, 30, now)
    assert not allowed
    assert "same reply" in reason

    state.last_reply = ""
    state.sent_at = [(now - timedelta(hours=index + 1)).isoformat() for index in range(5)]
    assert recent_send_count(state, now) == 5
    allowed, reason = can_send_reply(state, reply, 5, 30, now)
    assert not allowed
    assert "Daily safety limit" in reason


def test_cooldown_and_allowed_reply():
    now = datetime(2026, 8, 4, 10, 0, tzinfo=timezone.utc)
    reply = "Could you please escalate this case to a supervisor who can take ownership?"
    state = CaseState(
        case_id="1",
        sent_at=[(now - timedelta(minutes=10)).isoformat()],
    )
    assert can_send_reply(state, reply, 5, 30, now)[0] is False
    state.sent_at = [(now - timedelta(minutes=40)).isoformat()]
    assert can_send_reply(state, reply, 5, 30, now)[0] is True


def test_visible_page_summary_exposes_page_state():
    class Driver:
        title = "Choose account"

        @staticmethod
        def execute_script(_script):
            return " Select   a seller account \n Importtoys Germany "

    summary = visible_page_summary(Driver())
    assert "Title: Choose account" in summary
    assert "Select a seller account" in summary


def test_latest_sender_guard_recognizes_seller_and_amazon():
    class Label:
        def __init__(self, text):
            self.text = text

    class Card:
        def __init__(self, sender):
            self.sender = sender
            self.text = f"{sender}\n04 Aug 2026\n11:20 CEST\nPreview"

        def find_elements(self, _by, selector):
            if selector == "[data-testid='sender-label']":
                return [Label(self.sender)]
            return []

    class Driver:
        def __init__(self, sender):
            self.sender = sender

        def find_elements(self, _by, _selector):
            return [Card(self.sender)]

    assert latest_case_sender(Driver("You")) == "seller"
    assert latest_case_sender(Driver("Amazon")) == "amazon"
    assert latest_case_sender(Driver("Unknown team")) == "unknown"


def test_newest_activity_key_uses_sender_and_timestamp_not_message_body():
    class Label:
        text = "Amazon"

    class Card:
        def __init__(self, body):
            self.text = f"Amazon\n04 Aug 2026\n11:20 CEST\n{body}"

        def find_elements(self, _by, selector):
            if selector == "[data-testid='sender-label']":
                return [Label()]
            return []

    class Driver:
        def __init__(self, body):
            self.body = body

        def find_elements(self, _by, _selector):
            return [Card(self.body)]

    collapsed = newest_case_activity(Driver("Short preview"))
    expanded = newest_case_activity(Driver("Full expanded message with much more text"))
    assert collapsed.sender == "amazon"
    assert collapsed.key == expanded.key
    assert collapsed.timestamp == "04 Aug 2026|11:20 CEST"


def test_unchanged_activity_message_explains_what_monitor_is_waiting_for():
    seller = CaseActivity(
        sender="seller",
        key="key",
        timestamp="04 Aug 2026|11:20 CEST",
    )
    amazon = CaseActivity(sender="amazon", key="key")

    assert unchanged_activity_message(seller) == (
        "Checked case (04 Aug 2026 11:20 CEST): "
        "your message is still newest; waiting for Amazon."
    )
    assert unchanged_activity_message(amazon) == (
        "Checked case: no new activity since the last processed Amazon message."
    )


def test_conversation_cards_can_be_found_inside_iframe():
    card = object()
    frame = object()

    class Switch:
        def __init__(self):
            self.context = "main"

        def default_content(self):
            self.context = "main"

        def frame(self, _frame):
            self.context = "frame"

    class Driver:
        def __init__(self):
            self.switch_to = Switch()

        def find_elements(self, _by, selector):
            if selector == "iframe":
                return [frame] if self.switch_to.context == "main" else []
            if selector == "[data-test-tag='inline-contact']":
                return [card] if self.switch_to.context == "frame" else []
            return []

    driver = Driver()
    assert conversation_cards(driver) == [card]
    assert driver.switch_to.context == "frame"
