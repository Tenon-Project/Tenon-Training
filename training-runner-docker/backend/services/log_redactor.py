"""按源字节位置脱敏，保留日志游标和跨块匹配所需的重叠区。"""
from array import array


MARKER = b"[REDACTED_SECRET]"


class LogRedactor:
    """按 KMP 前缀表在字节流中定位敏感值并整段替换为占位符。"""

    def __init__(self, needles: tuple[bytes, ...]):
        """初始化脱敏器：去重 needles 并预计算各自的最长前缀后缀表。"""
        self.needles = tuple(dict.fromkeys(needle for needle in needles if needle))
        self.overlap = max((len(needle) - 1 for needle in self.needles), default=0)
        self.prefixes = tuple(self._prefix_table(needle) for needle in self.needles)
        self._ends = tuple((rev, self._prefix_table(rev)) for rev in (n[::-1] for n in self.needles))

    @staticmethod
    def _prefix_table(needle: bytes):
        """计算 needle 的 KMP 最长前缀后缀（failure）表。"""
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
        """脱敏一段日志字节：命中的敏感区整体替换，返回 [skip:] 之后的内容。

        对每个 needle 扫描全部出现位置；末尾不足一个 needle 的部分用
        KMP 状态机匹配跨块前缀并同样屏蔽，避免敏感值跨日志块泄漏。
        替换长度不小于占位符时保留占位符并补 *，否则整段替换为 *。

        Args:
            data: 待脱敏的原始日志字节。
            skip: 返回前跳过的字节数（日志游标语义）。

        Returns:
            脱敏后的字节。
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
