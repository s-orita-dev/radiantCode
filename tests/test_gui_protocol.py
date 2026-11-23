import pytest
from pydantic import ValidationError

from radiant.gui.protocol import (
    InterruptRequest,
    NewSessionRequest,
    PermissionResponseRequest,
    UserMessageRequest,
    parse_client_message,
)


def test_user_message_request():
    """UserMessageRequestのテスト"""
    # 正しいデータ
    message = UserMessageRequest(text="test message")
    assert message.text == "test message"

    # 空文字は無効
    with pytest.raises(ValidationError):
        UserMessageRequest(text="")

    # 100,000文字を超えると無効
    long_text = "a" * 100001
    with pytest.raises(ValidationError):
        UserMessageRequest(text=long_text)


def test_permission_response_request():
    """PermissionResponseRequestのテスト"""
    message = PermissionResponseRequest(request_id="req123", allow=True)
    assert message.request_id == "req123"
    assert message.allow is True


def test_interrupt_request():
    """InterruptRequestのテスト"""
    message = InterruptRequest()
    assert message.type == "interrupt"


def test_new_session_request():
    """NewSessionRequestのテスト"""
    message = NewSessionRequest()
    assert message.type == "new_session"


def test_parse_client_message_valid():
    """parse_client_messageで有効なメッセージをパースできるかテスト"""
    # user_message
    json_str = '{"type": "user_message", "text": "hello world"}'
    message = parse_client_message(json_str)
    assert message.type == "user_message"
    assert message.text == "hello world"

    # permission_response
    json_str = '{"type": "permission_response", "request_id": "req123", "allow": true}'
    message = parse_client_message(json_str)
    assert message.type == "permission_response"
    assert message.request_id == "req123"
    assert message.allow is True

    # interrupt
    json_str = '{"type": "interrupt"}'
    message = parse_client_message(json_str)
    assert message.type == "interrupt"

    # new_session
    json_str = '{"type": "new_session"}'
    message = parse_client_message(json_str)
    assert message.type == "new_session"


def test_parse_client_message_invalid_json():
    """parse_client_messageで無効なJSONを処理できるかテスト"""
    # 無効なJSON
    with pytest.raises(ValidationError):
        parse_client_message("not json")

    # 未知のtype
    with pytest.raises(ValidationError):
        parse_client_message('{"type": "unknown_type"}')

    # typeが違う
    with pytest.raises(ValidationError):
        parse_client_message('{"type": "user_message", "text": 123}')


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
