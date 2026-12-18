"""Pair streamed Claude content blocks across records and journal replays."""
from ...facts import digest


class MessageBlocks:
    def __init__(self):
        self.messages = {}

    def forget(self, tids):
        for key in list(self.messages):
            if key[0] in tids:
                del self.messages[key]

    def resolve(self, f, tid, parent):
        # block_stop carries only the index. Ignore stops for tools or other messages.
        op = f["op"]
        if op not in {"message_start", "thinking_start", "text_start", "thinking_summary", "text_summary", "block_stop"}:
            return f
        native, kind = f["native"], f["kind"]
        key = (tid, parent, f["stream"])
        if op == "message_start":
            self.messages[key] = (native or f["nonce"], {})
            return None
        message, blocks = self.messages.get(key, (None, {}))
        index = f["index"]
        if op in ("thinking_summary", "text_summary"):
            if message == native and any(block[1] == kind for block in blocks.values()):
                if not f.get("public_summary") or blocks.get(index, (None, None))[1] != kind:
                    return None
                native = blocks[index][0]
            else:
                native = digest(native or f["eid"] or f["nonce"], index)
        elif op in ("thinking_start", "text_start"):
            if message is None:
                message = f["nonce"]
                self.messages[key] = (message, blocks)
            native = digest(message, index)
            blocks[index] = native, kind
        else:
            if index not in blocks:
                return None
            native, kind = blocks[index]
        return dict(f, op="span", native=native, kind=kind, name=kind)
