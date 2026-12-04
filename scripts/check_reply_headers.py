"""Offline, read-only comparison. Prints booleans/counts, never header values."""

import argparse
import json
import re
from email import policy
from email.parser import BytesHeaderParser
from pathlib import Path


def identifiers(value):
    return re.findall(r"<[^<>\s]+@[^<>\s]+>", str(value or ""))


def load(path):
    with Path(path).open("rb") as stream:
        return BytesHeaderParser(policy=policy.default).parse(stream)


def parent_id(mail):
    fields = mail.get_all("Message-ID", [])
    if len(fields) != 1 or fields[0].defects:
        return None
    values = identifiers(fields[0])
    return values[0] if len(values) == 1 else None


def raw_thread_fields(mail):
    return [
        (key.lower(), re.sub(r"\s+", " ", value).strip())
        for key, value in mail.raw_items()
        if key.lower() in {"in-reply-to", "references"}
    ]


def has_encoded_thread_headers(mail):
    return any(re.search(r"=\?[^?]+\?[bBqQ]\?", value) for _, value in raw_thread_fields(mail))


def compare(parent, received, sent=None):
    mid = parent_id(parent)
    inherited = identifiers(parent.get("References"))
    if not inherited:
        fallback = identifiers(parent.get("In-Reply-To"))
        inherited = fallback if len(fallback) == 1 else []
    expected = inherited + ([mid] if mid else [])
    reply = identifiers(received.get("In-Reply-To"))
    refs = identifiers(received.get("References"))
    result = {
        "received_thread_headers_contain_encoded_words": has_encoded_thread_headers(received),
        "parent_message_id_usable": mid is not None,
        "parent_message_id_field_count": len(parent.get_all("Message-ID", [])),
        "received_message_id_usable": parent_id(received) is not None,
        "received_in_reply_to_field_count": len(received.get_all("In-Reply-To", [])),
        "received_references_field_count": len(received.get_all("References", [])),
        "reply_targets_selected_parent": reply == [mid] if mid else None,
        "references_end_with_parent": bool(refs) and refs[-1] == mid if mid else None,
        "references_follow_parent_history": refs == expected if mid else None,
        "subject_equals_parent": str(parent.get("Subject", "")) == str(received.get("Subject", "")),
    }
    if sent is not None:
        result["sent_thread_headers_contain_encoded_words"] = has_encoded_thread_headers(sent)
        result["sent_received_raw_thread_headers_equal"] = raw_thread_fields(sent) == raw_thread_fields(
            received
        )
        for field in ("Message-ID", "In-Reply-To", "References", "Subject"):
            left, right = sent.get_all(field, []), received.get_all(field, [])
            # Unfold whitespace only: no identifier/domain case folding.
            result["sent_received_equal_" + field.lower().replace("-", "_")] = [
                re.sub(r"\s+", " ", str(value)).strip() for value in left
            ] == [re.sub(r"\s+", " ", str(value)).strip() for value in right]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parent", help="Original selected parent .eml, kept outside repository")
    parser.add_argument("received", help="Already delivered reply .eml")
    parser.add_argument("--sent", help="Existing Yandex Sent copy .eml")
    args = parser.parse_args()
    try:
        result = compare(load(args.parent), load(args.received), load(args.sent) if args.sent else None)
    except Exception:
        print(json.dumps({"comparison_failed": True}))
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
