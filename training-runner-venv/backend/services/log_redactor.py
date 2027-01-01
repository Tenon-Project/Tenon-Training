"""按源字节位置脱敏，保留日志游标和跨块匹配所需的重叠区。"""
from array import array


# 脱敏占位标记，长度不足时以星号补齐，保证输出长度与输入一致。
MARKER = b"[REDACTED_SECRET]"


class LogRedactor:
    """按固定敏感串集合做字节级脱敏，输出长度与输入严格对齐。

    通过保留末尾重叠区并用 KMP 前缀表判定跨块命中，使分块传输的日志
    在拼接边界处也不会漏掉跨越块边界的敏感串。
    """

    def __init__(self, needles: tuple[bytes, ...]):
        """构建脱敏器：去空去重后预计算各敏感串的最长重叠长度与 KMP 前缀表。"""
        self.needles = tuple(dict.fromkeys(needle for needle in needles if needle))
        self.overlap = max((len(needle) - 1 for needle in self.needles), default=0)
        self.prefixes = tuple(self._prefix_table(needle) for needle in self.needles)
        self._ends = tuple((rev, self._prefix_table(rev)) for rev in (n[::-1] for n in self.needles))

    @staticmethod
    def _prefix_table(needle: bytes):
        """为单个敏感串构造 KMP 部分匹配表，供尾部重叠区判定使用。"""
        table = array("I", [0]) * len(needle)
        matched = 0
        for index in range(1, len(needle)):
            while matched and needle[index] != needle[matched]:
                matched = table[matched - 1]
            if needle[index] == needle[matched]:
                matched += 1
            table[index] = matched
        return table

    def protect_unknown_prefix(self, raw: bytes, redacted: bytes, stream_offset: int) -> bytes:
        """Protect a possible continuation when the authenticated wire omits overlap bytes."""
        protect = 0
        for needle, (rev, table) in zip(self.needles, self._ends):
            if len(needle) <= 1:
                continue
            if len(raw) < len(needle) and needle.find(raw, 1, stream_offset + len(raw)) >= 0:
                return b"*" * len(raw)
            matched = 0
            for byte in reversed(raw[:len(needle)-1]):
                while matched and byte != rev[matched]:
                    matched = table[matched-1]
                if byte == rev[matched]:
                    matched += 1
            if len(needle)-matched <= stream_offset:
                protect = max(protect, matched)
        return b"*" * protect + redacted[protect:] if protect else redacted

    def redact(self, data: bytes, *, skip: int = 0) -> bytes:
        """脱敏输入字节并保持长度不变，跳过前 skip 个字节的前置重叠区。

        Args:
            data: 待脱敏的原始字节，通常由重叠区与当前块拼接而成。
            skip: 需要跳过的前置字节数，即重叠区长度。

        Returns:
            与输入等长的脱敏字节；敏感串替换为占位标记或等长星号。
        """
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
