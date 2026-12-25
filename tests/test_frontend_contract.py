"""Contract between the API schemas and the frontend's TypeScript interfaces.

Both sides are written by hand. A field that is renamed or changes its type in
``schemas.py`` alone would show up only as an empty cell in the browser. For
every pair below, each field the frontend reads must be declared by the model
with the same basic type.

Not compared: whether a field can be null. The models declare most fields as
optional because the handlers may omit them, so that says nothing about the
frontend's stricter types. Nor the inside of fields that the model declares
only as ``dict`` or ``list[dict]`` (``StatsResponse.top_airlines`` and others).
"""
from __future__ import annotations

import re
import types
import typing
from pathlib import Path

import pytest
from pydantic import BaseModel

from readsbstats import schemas

SRC = Path(__file__).resolve().parents[1] / "frontend" / "src"

# (model, file, interface)
PAIRS = [
    ("PositionFull", "components/flight/types.ts", "Position"),
    ("PositionChart", "components/flight/types.ts", "Position"),
    ("FlightPositionsChartResponse", "pages/Flight.tsx", "PositionChartResp"),
    ("FlightPositionsResponse", "pages/Flight.tsx", "PositionPageResp"),
    ("FlightMeta", "components/flight/types.ts", "OtherFlight"),
    ("FlightMeta", "components/FlightsTable.tsx", "Flight"),
    ("FlightDetailResponse", "components/flight/types.ts", "FlightDetail"),
    ("PhotoResponse", "components/flight/types.ts", "PhotoResp"),
    ("PhotoResponse", "pages/Aircraft.tsx", "PhotoResp"),
    ("WatchlistItem", "lib/types.ts", "WatchlistEntry"),
    ("WatchlistListResponse", "lib/types.ts", "WatchlistResponse"),
    ("MapSnapshotAircraft", "hooks/useMapDataQueries.ts", "Aircraft"),
    ("MapSnapshotResponse", "hooks/useMapDataQueries.ts", "SnapshotResp"),
    ("StatsResponse", "pages/statsCharts.ts", "StatsResponse"),
    ("Vdl2Message", "lib/types.ts", "Vdl2Message"),
    ("Vdl2MessagesResponse", "lib/types.ts", "Vdl2MessagesResponse"),
    ("Vdl2TopLabel", "lib/types.ts", "Vdl2TopLabel"),
    ("Vdl2TopAirline", "lib/types.ts", "Vdl2TopAirline"),
    ("Vdl2GroundStation", "lib/types.ts", "Vdl2GroundStation"),
    ("Vdl2StatsResponse", "lib/types.ts", "Vdl2StatsResponse"),
    ("Vdl2ActiveResponse", "lib/types.ts", "Vdl2ActiveResponse"),
    ("Vdl2Position", "lib/types.ts", "Vdl2Position"),
    ("Vdl2PositionsResponse", "lib/types.ts", "Vdl2PositionsResponse"),
    ("Vdl2TimeseriesResponse", "lib/types.ts", "Vdl2TimeseriesResp"),
    ("Vdl2SignalResponse", "lib/types.ts", "Vdl2SignalResp"),
    ("Vdl2OooiEvent", "lib/types.ts", "Vdl2OooiEvent"),
    ("Vdl2OooiRoute", "lib/types.ts", "Vdl2OooiRoute"),
    ("Vdl2OooiSummary", "lib/types.ts", "Vdl2OooiSummary"),
]

# (model, field) that the frontend types in place -> model of that object.
INLINE = {
    ("StatsResponse", "source_breakdown"): "SourceBreakdown",
    ("StatsResponse", "trends"): "StatsTrends",
    ("StatsResponse", "previous_window"): "StatsPreviousWindow",
    ("StatsResponse", "lifetime"): "StatsLifetime",
    ("Vdl2Message", "filed_route"): "Vdl2FiledRoute",
    ("FlightDetailResponse", "flight"): "FlightMeta",
}
UNPAIRED = {"ApiModel"}
# (model, interface) -> fields that come from another endpoint.
ELSEWHERE = {
    ("FlightMeta", "Flight"): {"has_acars"},        # GET /api/flights, no model
    ("PositionChart", "Position"): {"rssi"},        # only in the positions table
}


# ---- a small reader for the interfaces, no Node needed -----------------------

def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return re.sub(r"(^|\s)//[^\n]*", r"\1", text)


def _block(text: str, start: int) -> str:
    """The text between the brace at *start* and its closing brace."""
    depth = 0
    for i in range(start, len(text)):
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        if depth == 0:
            return text[start + 1:i]
    raise ValueError("unbalanced braces")


def _fields(body: str) -> dict[str, str]:
    """Top-level ``name: type`` members of an interface body."""
    out, depth, part = {}, 0, ""
    for ch in body + ";":
        depth += {"{": 1, "[": 1, "(": 1, "}": -1, "]": -1, ")": -1}.get(ch, 0)
        if depth == 0 and ch in ";,":
            if part.strip():
                m = re.fullmatch(r"\s*(?:readonly\s+)?['\"]?(\w+)['\"]?\??\s*:\s*(.+?)\s*", part, re.S)
                assert m, f"cannot read the member {part.strip()!r}"
                out[m[1]] = m[2]
            part = ""
        else:
            part += ch
    return out


def _interface(path: str, name: str) -> dict[str, str]:
    text = _strip_comments((SRC / path).read_text())
    m = re.search(rf"\binterface {name}( extends (\w+))? \{{", text)
    assert m, f"no interface {name} in {path}"
    fields = _fields(_block(text, m.end() - 1))
    return {**_interface(path, m[2]), **fields} if m[2] else fields


def _aliases() -> dict[str, str]:
    text = _strip_comments("\n".join(
        p.read_text() for p in SRC.rglob("*.ts*") if ".test." not in p.name))
    return dict(re.findall(r"^(?:export )?type (\w+) =\s*([^;{]+);", text, re.M))


ALIASES = _aliases()


def _ts_kind(ts: str) -> str:
    ts = ts.strip().removeprefix("|").strip()
    if ts.endswith("]"):                        # T[], [A, B]
        return "array"
    if ts.startswith("{"):
        # { … } | null is an object, { … }[] | null an array
        rest = ts[len(_block(ts, 0)) + 2:]
        return "array" if rest.startswith("[]") else "object"
    kinds = set()
    for option in ts.split("|"):
        option = option.strip()
        if option in ("null", "undefined"):
            continue
        if option in ("string", "number", "boolean"):
            kinds.add(option)
        elif re.fullmatch(r"'[^']*'", option):
            kinds.add("string")
        elif re.fullmatch(r"-?\d+(\.\d+)?", option):
            kinds.add("number")
        elif option in ("true", "false"):
            kinds.add("boolean")
        elif option.endswith("]") or option.startswith("Array<"):
            kinds.add("array")
        elif option in ALIASES:
            kinds.add(_ts_kind(ALIASES[option]))
        else:
            kinds.add("object")
    assert len(kinds) == 1, f"cannot classify {ts!r}: {kinds}"
    return kinds.pop()


def _py_kind(annotation) -> str:
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        kinds = {_py_kind(a) for a in typing.get_args(annotation) if a is not type(None)}
        assert len(kinds) == 1, annotation
        return kinds.pop()
    base = typing.get_origin(annotation) or annotation
    if base is bool:
        return "boolean"
    if base in (int, float):
        return "number"
    if base is str:
        return "string"
    if base is list:
        return "array"
    assert base is dict or issubclass(base, BaseModel), annotation
    return "object"


def _differences(model: type[BaseModel], fields: dict[str, str]) -> list[str]:
    out = []
    for name, ts in fields.items():
        if name not in model.model_fields:
            out.append(f"{name}: not declared by {model.__name__}")
            continue
        py = _py_kind(model.model_fields[name].annotation)
        if _ts_kind(ts) != py:
            out.append(f"{name}: {ts} in the frontend, {py} in {model.__name__}")
        nested = INLINE.get((model.__name__, name))
        if nested:
            assert ts.startswith("{"), f"{name}: {ts} is a named type now, add it to PAIRS"
            out += [f"{name}.{d}" for d in
                    _differences(getattr(schemas, nested), _fields(_block(ts, 0)))]
    return out


@pytest.mark.parametrize("model, path, name", PAIRS, ids=[f"{p[0]}-{p[2]}" for p in PAIRS])
def test_frontend_reads_only_declared_fields(model, path, name):
    fields = _interface(path, name)
    assert fields
    fields = {k: v for k, v in fields.items() if k not in ELSEWHERE.get((model, name), ())}
    assert _differences(getattr(schemas, model), fields) == []


def test_every_schema_is_compared():
    models = {n for n, v in vars(schemas).items()
              if isinstance(v, type) and issubclass(v, schemas.ApiModel)}
    assert models == {p[0] for p in PAIRS} | set(INLINE.values()) | UNPAIRED


def test_the_reader_sees_a_difference():
    fields = _fields(_strip_comments("""
        at: string;            // wrong type; note
        is_live?: boolean | null;
        aircraft: { a: number; b: string }[];
        gone: number;
    """))
    assert _differences(schemas.MapSnapshotResponse, fields) == [
        "at: string in the frontend, number in MapSnapshotResponse",
        "gone: not declared by MapSnapshotResponse",
    ]
