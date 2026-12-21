"""OTLP/HTTP trace requests, protobuf-encoded by hand: what Langfuse, LangSmith and any OpenTelemetry collector take.

Only what a trace export needs is encoded (opentelemetry/proto/collector/trace/v1 ExportTraceServiceRequest and the
messages under it), so Interlatch needs no opentelemetry or protobuf package. Protobuf rather than OTLP/JSON because
every collector must accept protobuf, while LangSmith documents only protobuf.

    ExportTraceServiceRequest  1 resource_spans
    ResourceSpans              1 resource, 2 scope_spans
    Resource                   1 attributes
    ScopeSpans                 1 scope, 2 spans
    InstrumentationScope       1 name, 2 version
    Span                       1 trace_id, 2 span_id, 4 parent_span_id, 5 name, 6 kind, 7 start_time_unix_nano,
                               8 end_time_unix_nano, 9 attributes, 15 status
    Status                     2 message, 3 code
    KeyValue                   1 key, 2 value
    AnyValue                   1 string, 2 bool, 3 int, 4 double, 5 array
    ArrayValue                 1 values
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass, field

SPAN_KIND_INTERNAL = 1
STATUS_ERROR = 2
CONTENT_TYPE = "application/x-protobuf"


def _varint(n: int) -> bytes:
    if n < 0:
        n += 1 << 64  # int64 as two's complement, ten bytes
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _tag(number: int, wire: int) -> bytes:
    return _varint(number << 3 | wire)


def _bytes(number: int, payload: bytes) -> bytes:
    return _tag(number, 2) + _varint(len(payload)) + payload


def _str(number: int, text: str) -> bytes:
    return _bytes(number, text.encode("utf-8", "replace"))


def _uint(number: int, n: int) -> bytes:
    return _tag(number, 0) + _varint(n)


def _fixed64(number: int, n: int) -> bytes:
    return _tag(number, 1) + struct.pack("<Q", n)


def any_value(value) -> bytes:
    if isinstance(value, bool):  # before int: a bool is an int
        return _uint(2, int(value))
    if isinstance(value, int):
        return _uint(3, value)
    if isinstance(value, float):
        return _tag(4, 1) + struct.pack("<d", value)
    if isinstance(value, (list, tuple)):
        return _bytes(5, b"".join(_bytes(1, any_value(v)) for v in value))
    return _str(1, str(value))


def key_value(key: str, value) -> bytes:
    return _str(1, key) + _bytes(2, any_value(value))


def _attributes(number: int, attrs: dict) -> bytes:
    return b"".join(_bytes(number, key_value(k, v)) for k, v in attrs.items() if v is not None and v != "")


@dataclass
class Span:
    trace_id: bytes  # 16 bytes
    span_id: bytes  # 8 bytes
    name: str
    start_ns: int
    end_ns: int
    parent_id: bytes | None = None
    attributes: dict = field(default_factory=dict)
    error: str | None = None  # set: the span failed, with this message

    def encode(self) -> bytes:
        out = _bytes(1, self.trace_id) + _bytes(2, self.span_id)
        if self.parent_id:
            out += _bytes(4, self.parent_id)
        out += _str(5, self.name) + _uint(6, SPAN_KIND_INTERNAL)
        out += _fixed64(7, self.start_ns) + _fixed64(8, max(self.end_ns, self.start_ns))
        out += _attributes(9, self.attributes)
        if self.error is not None:
            out += _bytes(15, _str(2, self.error) + _uint(3, STATUS_ERROR))
        return out


def export_request(spans: list[Span], *, resource: dict, scope: str, version: str) -> bytes:
    """One ExportTraceServiceRequest holding `spans` under one resource and instrumentation scope."""
    scope_msg = _str(1, scope) + _str(2, version)
    scope_spans = _bytes(1, scope_msg) + b"".join(_bytes(2, s.encode()) for s in spans)
    resource_spans = _bytes(1, _attributes(1, resource)) + _bytes(2, scope_spans)
    return _bytes(1, resource_spans)


def trace_id(seed: str) -> bytes:
    """A stable 16-byte trace id: the same seed always names the same trace, so sending again replaces it."""
    return hashlib.sha256(f"trace:{seed}".encode()).digest()[:16]


def span_id(seed: str) -> bytes:
    """A stable 8-byte span id, never all zeros (which OTLP treats as no id)."""
    digest = hashlib.sha256(f"span:{seed}".encode()).digest()
    return next(digest[i:i + 8] for i in range(0, 32, 8) if any(digest[i:i + 8]))
