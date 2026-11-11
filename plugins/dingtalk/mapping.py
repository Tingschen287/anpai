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

    # Source identifiers are data only; the authenticated host assigns trust.
    context = {}
    for name, aliases in (("group_id", ("group_id", "conversationId", "conversation_id")),
                          ("thread_id", ("thread_id", "conversation_id", "conversationId"))):
        if any(key in record and (not isinstance(record[key], str) or not record[key]) for key in aliases):
            raise ValueError("invalid synthetic message")
        value = _string(record, *aliases, required=False)
        if value is not None:
            if len(value) > 256:
                raise ValueError("invalid synthetic message")
            context[name] = value
    return {
        "source": "dingtalk",
        "sender_id": sender_id,
        "raw_text": text,
        "dedupe_key": message_id,
        **context,
    }
