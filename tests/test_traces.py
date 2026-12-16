"""Sessions as traces ([traces] to): the OTLP encoding, where requests go, what a trace holds at each include level,
which sessions go when, and sending them (retries, failures, nothing sent twice)."""

import base64
import http.server
import struct
import threading
from dataclasses import replace

import pytest

from interlatch.core import otlp
from interlatch.sharing import traces

from conftest import SECRET, SID


@pytest.fixture()
def synced(synced):
    """The synthetic transcript's session only (the fixture also recovers a prompt-history session)."""
    synced["conn"].execute("DELETE FROM sessions WHERE id != ?", (SID,))
    synced["conn"].commit()
    return synced


# ---------------------------------------------------------------- a small protobuf reader, to check the encoding
def _fields(data: bytes) -> list[tuple[int, int, object]]:
    out, i = [], 0
    while i < len(data):
        key, i = _varint(data, i)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _varint(data, i)
        elif wire == 1:
            value, i = data[i:i + 8], i + 8
        elif wire == 2:
            n, i = _varint(data, i)
            value, i = data[i:i + n], i + n
        elif wire == 5:
            value, i = data[i:i + 4], i + 4
        else:
            raise AssertionError(f"wire type {wire}")
        out.append((number, wire, value))
    return out


def _varint(data: bytes, i: int) -> tuple[int, int]:
    n = shift = 0
    while True:
        b = data[i]
        i += 1
        n |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return n, i


def _one(fields, number):
    return next(v for n, _, v in fields if n == number)


def _all(fields, number):
    return [v for n, _, v in fields if n == number]


def _value(raw: bytes):
    f = _fields(raw)
    number, wire, v = f[0]
    if number == 1:
        return v.decode()
    if number == 2:
        return bool(v)
    if number == 3:
        return v - (1 << 64) if v >= 1 << 63 else v
    if number == 4:
        return struct.unpack("<d", v)[0]
    if number == 5:
        return [_value(x) for x in _all(_fields(v), 1)]
    raise AssertionError(number)


def _spans(body: bytes) -> list[dict]:
    """Every span of an ExportTraceServiceRequest, as dicts."""
    out = []
    for rs in _all(_fields(body), 1):
        for ss in _all(_fields(rs), 2):
            for raw in _all(_fields(ss), 2):
                f = _fields(raw)
                attrs = {}
                for kv in _all(f, 9):
                    kvf = _fields(kv)
                    attrs[_one(kvf, 1).decode()] = _value(_one(kvf, 2))
                status = _all(f, 15)
                out.append({"trace_id": _one(f, 1), "span_id": _one(f, 2), "parent": (_all(f, 4) or [b""])[0],
                            "name": _one(f, 5).decode(), "start": struct.unpack("<Q", _one(f, 7))[0],
                            "end": struct.unpack("<Q", _one(f, 8))[0], "attrs": attrs,
                            "error": bool(status) and dict((n, v) for n, _, v in _fields(status[0])).get(3) == 2})
    return out


def test_encoding_round_trips_every_value_type():
    t = otlp.trace_id("s")
    span = otlp.Span(t, otlp.span_id("a"), "root", 10, 5, attributes={
        "s": "日本語", "b": True, "i": 1234, "neg": -5, "f": 0.25, "list": ["x", "y"], "none": None, "empty": ""},
        error="boom")
    child = otlp.Span(t, otlp.span_id("b"), "child", 1, 2, parent_id=span.span_id)
    body = otlp.export_request([span, child], resource={"service.name": "interlatch"}, scope="interlatch",
                               version="1")
    root, kid = _spans(body)
    assert root["attrs"] == {"s": "日本語", "b": True, "i": 1234, "neg": -5, "f": 0.25, "list": ["x", "y"]}
    assert root["end"] == root["start"] == 10  # an end before the start is moved up to it
    assert root["error"] and not kid["error"] and kid["parent"] == root["span_id"] and not root["parent"]
    assert len(root["trace_id"]) == 16 and len(root["span_id"]) == 8
    assert otlp.trace_id("s") == t and otlp.span_id("a") == root["span_id"]  # stable: a resend replaces


# ---------------------------------------------------------------- where requests go
def _env(cfg, text: str):
    path = traces.env_path(cfg)
    path.write_text(text)
    path.chmod(0o600)


@pytest.fixture()
def clean_env(monkeypatch):
    import os

    for k in list(os.environ):
        if k.startswith(("LANGFUSE_", "LANGSMITH_", "OTEL_")):
            monkeypatch.delenv(k)


def test_langfuse_endpoint_and_basic_auth(env, clean_env):
    cfg = env["cfg"]
    with pytest.raises(traces.TraceError, match="LANGFUSE_PUBLIC_KEY"):
        traces.endpoint(cfg, "langfuse")
    _env(cfg, 'LANGFUSE_PUBLIC_KEY=pk-lf-1\nLANGFUSE_SECRET_KEY="sk-lf-2"\n')
    url, headers = traces.endpoint(cfg, "langfuse")
    assert url == "https://cloud.langfuse.com/api/public/otel/v1/traces"
    assert headers["Authorization"] == "Basic " + base64.b64encode(b"pk-lf-1:sk-lf-2").decode()
    assert headers["x-langfuse-ingestion-version"] == "4" and headers["Content-Type"] == "application/x-protobuf"
    _env(cfg, "LANGFUSE_PUBLIC_KEY=a\nLANGFUSE_SECRET_KEY=b\nLANGFUSE_BASE_URL=https://lf.example.com/\n")
    assert traces.endpoint(cfg, "langfuse")[0] == "https://lf.example.com/api/public/otel/v1/traces"


def test_langsmith_and_otlp_endpoints(env, clean_env, monkeypatch):
    cfg = env["cfg"]
    _env(cfg, "LANGSMITH_API_KEY=lsv2_x\nLANGSMITH_PROJECT=coding\nLANGSMITH_ENDPOINT=https://eu.api.smith.langchain.com\n")
    url, headers = traces.endpoint(cfg, "langsmith")
    assert url == "https://eu.api.smith.langchain.com/otel/v1/traces"
    assert headers["x-api-key"] == "lsv2_x" and headers["Langsmith-Project"] == "coding"
    with pytest.raises(traces.TraceError, match="OTEL_EXPORTER_OTLP_ENDPOINT"):
        traces.endpoint(cfg, "otlp")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318/")  # the environment counts too
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "authorization=Bearer%20abc,x-team=a%3Db")
    url, headers = traces.endpoint(cfg, "otlp")
    assert url == "http://collector:4318/v1/traces"
    assert headers["authorization"] == "Bearer abc" and headers["x-team"] == "a=b"
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "https://self-hosted/api/v1/otel/v1/traces")
    assert traces.endpoint(cfg, "langsmith")[0] == "https://self-hosted/api/v1/otel/v1/traces"
    with pytest.raises(traces.TraceError, match="set it to one of"):
        traces.endpoint(cfg, "datadog")


# ---------------------------------------------------------------- what a trace holds
def test_knowledge_traces_hold_no_prompts_replies_or_tool_io(synced):
    spans = _spans(traces.requests_for(traces.session_spans(synced["conn"], SID, "knowledge"))[0])
    root = spans[0]
    assert not root["parent"] and root["attrs"]["langfuse.observation.type"] == "agent"
    assert root["attrs"]["langfuse.session.id"] == SID == root["attrs"]["langsmith.metadata.thread_id"]
    everything = repr([s["attrs"] for s in spans]) + repr([s["name"] for s in spans])
    for text in ("Fix the failing login test", "I'll run the tests first", "pytest tests/test_login.py",
                 "token expired", SECRET):
        assert text not in everything, text
    turns = [s for s in spans if s["attrs"].get("langfuse.observation.type") == "generation"]
    tools = [s for s in spans if s["attrs"].get("langfuse.observation.type") == "tool"]
    assert turns and all(t["parent"] == root["span_id"] for t in turns)
    assert {t["parent"] for t in tools} <= {t["span_id"] for t in turns}
    assert {t["attrs"]["gen_ai.tool.name"] for t in tools} >= {"Bash", "Edit", "Read"}
    assert any(t["error"] for t in tools if t["name"] == "Read")  # the failed Read
    first = turns[0]["attrs"]
    assert first["gen_ai.request.model"] == "claude-opus-5-5" and first["gen_ai.usage.output_tokens"] > 0
    assert first["gen_ai.usage.cache_read.input_tokens"] > 0


def test_everything_traces_hold_the_conversation_redacted(synced):
    spans = _spans(traces.requests_for(traces.session_spans(synced["conn"], SID, "everything"))[0])
    text = repr([s["attrs"] for s in spans])
    assert "Fix the failing login test" in text and "I'll run the tests first" in text
    assert "token expired" in text  # a tool's output
    assert SECRET not in text


def test_a_long_session_is_capped_and_split_into_requests(synced, monkeypatch):
    monkeypatch.setattr(traces, "MAX_SPANS", 3)
    spans = traces.session_spans(synced["conn"], SID, "knowledge")
    assert len(spans) == 3 and spans[0].parent_id is None
    monkeypatch.setattr(traces, "SPANS_PER_REQUEST", 2)
    assert [len(_spans(b)) for b in traces.requests_for(spans)] == [2, 1]


# ---------------------------------------------------------------- which sessions go
def _cfg(env, **kw):
    return replace(env["cfg"], traces_to="otlp", traces_days=0, **kw)


def test_candidates_idle_recent_not_excluded_and_changed(synced):
    conn = synced["conn"]
    cfg = _cfg(synced)
    assert [r["id"] for r in traces.candidates(conn, cfg, dest="otlp")] == [SID]
    assert traces.candidates(conn, replace(cfg, traces_days=30), dest="otlp") == []  # it started in September
    assert traces.candidates(conn, replace(cfg, exclude_projects=["*demo-app*"]), dest="otlp") == []
    row = conn.execute("SELECT * FROM sessions WHERE id = ?", (SID,)).fetchone()
    from interlatch.storage.kv import kv_set

    kv_set(conn, traces._key("otlp", SID), traces._sig(row, "knowledge"))
    assert traces.candidates(conn, cfg, dest="otlp") == []  # sent already
    assert traces.candidates(conn, cfg, dest="langfuse") != []  # not to this one
    assert traces.candidates(conn, replace(cfg, traces_include="everything"), dest="otlp") != []  # more now goes
    conn.execute("UPDATE sessions SET analyzed_at = '2026-12-01T00:00:00Z' WHERE id = ?", (SID,))
    assert traces.candidates(conn, cfg, dest="otlp") != []  # its analysis landed: send again
    assert [r["id"] for r in traces.candidates(conn, replace(cfg, traces_days=1), dest="otlp", session_ids=[SID])] \
        == [SID]  # asked for by id: whatever its age


def test_a_session_still_running_waits(synced):
    from datetime import timedelta

    from interlatch.core.util import to_iso, utcnow

    synced["conn"].execute("UPDATE sessions SET ended_at = ? WHERE id = ?", (to_iso(utcnow() - timedelta(minutes=5)), SID))
    assert traces.candidates(synced["conn"], _cfg(synced), dest="otlp") == []


# ---------------------------------------------------------------- sending
class _Collector:
    def __init__(self, codes=None):
        self.bodies, self.paths, self.headers, self.codes = [], [], [], list(codes or [])
        collector = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                collector.paths.append(self.path)
                collector.headers.append({k.lower(): v for k, v in self.headers.items()})
                body = self.rfile.read(int(self.headers["Content-Length"]))
                code = collector.codes.pop(0) if collector.codes else 200
                if code == 200:
                    collector.bodies.append(body)
                self.send_response(code)
                self.end_headers()
                self.wfile.write(b"bad key" if code == 401 else b"")

            def log_message(self, *a):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def collector(synced, clean_env, monkeypatch):
    monkeypatch.setattr(traces.time, "sleep", lambda s: None)
    c = _Collector()
    _env(synced["cfg"], f"OTEL_EXPORTER_OTLP_ENDPOINT={c.url}\nOTEL_EXPORTER_OTLP_HEADERS=x-key=k1\n")
    synced["conn"].commit()
    yield c
    c.close()


def test_sync_sends_each_session_once(synced, collector):
    cfg = _cfg(synced)
    res = traces.sync(cfg)
    assert res.summary().startswith("1 sessions sent") and not res.get("error")
    assert collector.paths == ["/v1/traces"] and collector.headers[0]["x-key"] == "k1"
    assert {s["attrs"]["langfuse.session.id"] for s in _spans(collector.bodies[0])} == {SID}
    assert traces.sync(cfg).summary() == "nothing new"
    assert len(collector.bodies) == 1
    assert traces.sync(cfg, session_ids=[SID])["sent"] == 1  # asked for again: sent again
    from interlatch.storage.sqlite import connect

    conn = connect(cfg.db_path)
    assert traces.last(conn)["sent"] == 1
    conn.close()


def test_a_dry_run_sends_and_marks_nothing(synced, collector):
    cfg = _cfg(synced)
    res = traces.sync(cfg, dry_run=True)
    assert res["sessions"] == 1 and res["spans"] > 1 and collector.bodies == []
    assert traces.sync(cfg)["sent"] == 1


def test_a_server_error_is_retried(synced, collector):
    collector.codes = [503, 429]
    assert traces.sync(_cfg(synced))["sent"] == 1
    assert len(collector.paths) == 3


def test_a_rejected_key_stops_the_run_and_marks_nothing(synced, collector):
    collector.codes = [401]
    res = traces.sync(_cfg(synced))
    assert res["error"].endswith("answered 401: bad key") and res["sent"] == 0
    assert len(collector.paths) == 1  # not retried
    assert traces.sync(_cfg(synced))["sent"] == 1  # it goes next run


def test_an_unreachable_collector_is_reported_never_raised(synced, clean_env, monkeypatch):
    monkeypatch.setattr(traces.time, "sleep", lambda s: None)
    _env(synced["cfg"], "OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:9\n")
    synced["conn"].commit()
    res = traces.sync(_cfg(synced))
    assert "can't be reached" in res["error"] and res.summary().startswith("not sent")
    assert "not sent (LANGSMITH_API_KEY" in traces.sync(_cfg(synced), dest="langsmith").summary()


def test_check_sends_a_test_trace_without_session_data(synced, collector):
    assert traces.check(_cfg(synced)).startswith("sent a test trace")
    (span,) = _spans(collector.bodies[0])
    assert span["name"] == "Interlatch connection test" and "langfuse.session.id" not in span["attrs"]


def test_the_worker_sends_traces_when_set_up(synced, collector, monkeypatch):
    from interlatch.application.workflows import run_worker

    report = run_worker(_cfg(synced), analyze=False, synthesize=False, export=None)
    assert report.traced and report.traced.startswith("1 sessions sent") and "traces: 1 sessions" in report.summary()
    report = run_worker(replace(_cfg(synced), traces_to=""), analyze=False, synthesize=False, export=None)
    assert report.traced is None


def test_config_never_sends_prompts_by_typo(tmp_path):
    from interlatch.core.config import load_config

    home = tmp_path / "h"
    home.mkdir()
    (home / "config.toml").write_text('[traces]\nto = "Langfuse"\ninclude = "everythin"\ndays = -3\n')
    cfg = load_config(home)
    assert (cfg.traces_to, cfg.traces_include, cfg.traces_days) == ("langfuse", "knowledge", 0)
    (home / "config.toml").write_text('[traces]\nto = "datadog"\n')
    assert load_config(home).traces_to == ""
