import json


def _string(record, *names, required=True):
    for name in names:
        value = record.get(name)
        if isinstance(value, str) and value:
            return value
    if required:
        raise ValueError("invalid synthetic message")
    return None


def map_message(record):
    if not isinstance(record, dict):
        raise ValueError("invalid synthetic message")
    message_id = _string(record, "message_id", "msgId")
    sender_id = _string(record, "sender_id", "senderStaffId")
    text = record.get("text")
    if isinstance(text, dict):
        text = text.get("content")
    if not isinstance(text, str):
        raise ValueError("invalid synthetic message")

    body = {"text": text}
    # 待 owner 确认：群/对话暂借 raw_text，thread 额度映射由服务决定。
    context = {
        "conversation_id": _string(record, "conversation_id", "conversationId", required=False),
        "conversation_type": _string(record, "conversation_type", "conversationType", required=False),
        "message_type": _string(record, "message_type", "msgtype", required=False),
        "created_at": record.get("created_at", record.get("createAt")),
    }
    for key, value in context.items():
        if value is not None:
            if not isinstance(value, (str, int)) or isinstance(value, bool):
                raise ValueError("invalid synthetic message")
            body[key] = value
    return {
        "source": "dingtalk",
        "sender_id": sender_id,
        "raw_text": json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        "dedupe_key": message_id,
    }
