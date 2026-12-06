"""按源字节位置脱敏，保留日志游标和跨块匹配所需的重叠区。"""
from array import array


MARKER = b"[REDACTED_SECRET]"


class LogRedactor:
    def __init__(self, needles: tuple[bytes, ...]):
        self.needles = tuple(dict.fromkeys(needle for needle in needles if needle))
        self.overlap = max((len(needle) - 1 for needle in self.needles), default=0)
        self.prefixes = tuple(self._prefix_table(needle) for needle in self.needles)

    @staticmethod
    def _prefix_table(needle: bytes):
        table = array("I", [0]) * len(needle)
        matched = 0
        for index in range(1, len(needle)):
            while matched and needle[index] != needle[matched]:
                matched = table[matched - 1]
            if needle[index] == needle[matched]:
                matched += 1
            table[index] = matched
        return table

    def redact(self, data: bytes, *, skip: int = 0) -> bytes:
        if not data or not self.needles:
            return data[skip:]
        mask = bytearray(len(data))
        for needle, table in zip(self.needles, self.prefixes):
            offset = 0
            while True:
                offset = data.find(needle, offset)
                if offset < 0:
                    break
                mask[offset:offset + len(needle)] = b"\1" * len(needle)
                offset += len(needle)
            matched = 0
            for byte in data[-(len(needle) - 1):] if len(needle) > 1 else b"":
                while matched and byte != needle[matched]:
                    matched = table[matched - 1]
                if byte == needle[matched]:
                    matched += 1
            if matched:
                mask[len(data) - matched:] = b"\1" * matched
        output = bytearray(data)
        offset = mask.find(b"\1")
        while offset >= 0:
            end = mask.find(b"\0", offset)
            if end < 0:
                end = len(mask)
            size = end - offset
            replacement = MARKER + b"*" * (size - len(MARKER)) if size >= len(MARKER) else b"*" * size
            output[offset:end] = replacement
            offset = mask.find(b"\1", end)
        return bytes(output[skip:])
