"""Regression tests for viewer index and tree reuse."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
from threading import Barrier, Event
from urllib.parse import urlencode

import pytest
from fastapi import routing

from viewer import server
from viewer.data import LibertyData

DEV = Path(__file__).resolve().parents[1] / "dev.lib"


def test_concurrent_cold_viewer_requests_share_index(monkeypatch):
    monkeypatch.setattr(server, "_data", None)
    monkeypatch.setenv("LIBERTY_FILE", str(DEV))
    ready = Barrier(5)
    release = Event()
    data = LibertyData.load(str(DEV))
    calls = []

    def load(_path):
        calls.append(_path)
        assert release.wait(5)
        return data

    def request():
        ready.wait()
        return server.get_data()

    monkeypatch.setattr(LibertyData, "load", load)
    with ThreadPoolExecutor(4) as pool:
        requests = [pool.submit(request) for _ in range(4)]
        ready.wait()
        # Give each request time to enter the cold initialization path.
        release.wait(0.05)
        release.set()
        assert all(request.result() is data for request in requests)
    assert len(calls) == 1


def test_failed_viewer_open_can_retry(monkeypatch):
    monkeypatch.setattr(server, "_data", None)
    monkeypatch.setenv("LIBERTY_FILE", str(DEV))
    load = LibertyData.load

    def fail(_path):
        raise ValueError("unreadable")

    monkeypatch.setattr(LibertyData, "load", fail)
    with pytest.raises(ValueError, match="unreadable"):
        server.get_data()
    monkeypatch.setattr(LibertyData, "load", load)
    assert server.get_data().doc.num_cells() == 2


@pytest.mark.parametrize("name", ["DevBuffer", "DevFlipFlop"])
def test_cell_tree_parses_once_without_fetching_table_payload(monkeypatch, name):
    data = LibertyData.load(str(DEV))
    cell = data.doc.cell
    calls = []

    def counted(name):
        calls.append(name)
        return cell(name)

    def unexpected(*args):
        pytest.fail("tree requested a full table payload")

    monkeypatch.setattr(data.doc, "cell", counted)
    monkeypatch.setattr(data, "table", unexpected)
    tree = data.cell_tree(name)
    assert calls == [name]
    assert tree["id"] == f"cell:{name}"
    assert tree["children"]


@pytest.mark.parametrize(
    ("cell", "pin", "group", "tables", "shape", "dimensions"),
    [
        (
            "DevBuffer",
            "Y",
            "timing",
            ("cell_rise", "cell_fall", "rise_transition", "fall_transition"),
            (2, 2),
            2,
        ),
        ("DevFlipFlop", "QN", "timing", ("cell_rise", "cell_fall"), (2, 2), 2),
        ("DevBuffer", "Y", "power", ("rise_power", "fall_power"), (2, 0), 1),
    ],
)
def test_dev_fixture_tables_have_plot_axes(cell, pin, group, tables, shape, dimensions):
    data = LibertyData.load(str(DEV))
    for table in tables:
        payload = data.table(cell, pin, group, 0, table)
        assert payload["ndim"] == dimensions
        assert (len(payload["index_1"]), len(payload["index_2"])) == shape
        assert payload["scalar"] is None


def test_bus_power_tree_collapses_only_compatible_siblings(tmp_path):
    source = """library (t) {
      voltage_unit : "1V"; current_unit : "1mA"; time_unit : "1ps";
      cell (c) {
        bus (B) {
          pin (Y) {
            internal_power () {
              related_pin : A; when : A';
              rise_power (p) { index_1 ("1, 2"); values ("1, 2"); }
              fall_power (p) { index_1 ("1, 2"); values ("2, 3"); }
            }
            internal_power () {
              related_pin : A;
              rise_power (p) { index_1 ("1, 2"); values ("1, 2"); }
              fall_power (p) { index_1 ("1"); index_3 ("1, 2"); values ("2, 3"); }
            }
          }
        }
      }
    }"""
    path = tmp_path / "bus.lib"
    path.write_text(source)
    data = LibertyData.load(str(path))
    tree = data.cell_tree("c")
    bus = tree["children"][0]
    pin = bus["children"][0]
    condition, default = pin["children"][0]["children"]
    assert condition["label"] == "when: !A"
    assert default["label"] == "when: [default]"
    collapsed = condition["children"][0]
    assert collapsed["ylabel"] == "power (fJ)"
    assert [item["name"] for item in collapsed["multi"]] == ["rise", "fall"]
    assert all(item["ref"]["container"] == "bus:B" for item in collapsed["multi"])
    ref = collapsed["multi"][0]["ref"]
    assert data.table("c", **ref)["values"] == [1, 2]
    refs = default["children"][0]["children"]
    assert [node["ref"]["table"] for node in refs] == ["rise_power", "fall_power"]
    assert data.table("c", **refs[1]["ref"])["ndim"] == 3


VIEWER_VALUES = """library (test) {
  voltage_unit : "1V";
  current_unit : "10mA";
  time_unit : "10ps";
  capacitive_load_unit (0.1, pf);
  lu_table_template (delay) {
    variable_1 : total_output_net_capacitance;
  }
  lu_table_template (resistance) {
    variable_1 : input_voltage;
    variable_2 : output_voltage;
  }
  cell (buf) {
    pin (Y) {
      timing () {
        cell_rise (delay) { index_1 ("1, 3"); values ("nan, 3"); }
        cell_fall (delay) { index_1 ("1, 3"); values ("2, 10"); }
        rise_transition (scalar) { values ("nan"); }
        output_current_rise () {
          vector (wave) {
            reference_time : nan;
            index_1 ("1"); index_2 ("3"); index_3 ("2, 4");
            values ("nan, nan");
          }
          vector (wave) {
            reference_time : 1;
            index_1 ("1"); index_2 ("4"); index_3 ("2, 4");
            values ("nan, 5");
          }
        }
        ccsn_first_stage () {
          dc_current (resistance) {
            index_1 ("0, 1"); index_2 ("0, 1");
            values ("nan, 2", "3, 4");
          }
        }
      }
    }
  }
}"""


@pytest.fixture
def viewer_values(tmp_path):
    path = tmp_path / "units.lib"
    path.write_text(VIEWER_VALUES)
    return LibertyData.load(str(path))


def test_viewer_units_retain_raw_sample_multipliers(viewer_values):
    result = viewer_values.table("buf", "Y", "timing", 0, "cell_fall")
    assert result["labels"]["index_1"] == "load (0.1 pf)"
    assert result["index_1"] == [1, 3]
    assert result["labels"]["value"] == "cell_fall (10 ps)"
    assert result["values"] == [2, 10]
    assert viewer_values.unit_by_kind["energy"] == "100 fJ"
    assert viewer_values.meta()["energy_unit_joules"] == pytest.approx(1e-13)
    dc = viewer_values.table("buf", "Y", "ccsn", 0, "0:dc_current")
    assert dc["labels"]["value"] == "dc_current (10 mA)"
    assert dc["r_scale_kohm"] == pytest.approx(0.1)


def test_viewer_cell_tree_serializes_missing_leakage_values(tmp_path):
    path = tmp_path / "leakage.lib"
    path.write_text("library (lib) { cell (C) { leakage_power () { value : nan; } } }")
    data = LibertyData.load(str(path))
    missing = data.doc.cell("C").leakage_powers()[0].value
    assert missing is not None and math.isnan(missing)
    tree = json.loads(json.dumps(data.cell_tree("C"), allow_nan=False))
    assert tree["children"][0]["leakage"]["rows"][0]["values"] == {"value": None}


def test_viewer_serializes_missing_samples_as_json_null(monkeypatch, viewer_values):
    monkeypatch.setattr(server, "_data", viewer_values)

    # Exercise the actual ASGI route and JSON serializer in this event loop.
    # The separate concurrency test exercises the cache from multiple threads.
    async def call_inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(routing, "run_in_threadpool", call_inline)

    async def request(table, group="timing"):
        messages = []

        async def receive():
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)

        await server.app(
            {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.4"},
                "http_version": "1.1",
                "method": "GET",
                "path": "/api/table",
                "headers": [],
                "query_string": urlencode(
                    {"cell": "buf", "pin": "Y", "group": group, "arc_index": 0, "table": table}
                ).encode(),
            },
            receive,
            send,
        )
        assert messages[0]["status"] == 200
        return json.loads(b"".join(message.get("body", b"") for message in messages))

    async def requests():
        return [
            await request("cell_rise"),
            await request("rise_transition"),
            await request("0:dc_current", "ccsn"),
            await request("output_current_rise"),
        ]

    line, scalar, dc, ccs = asyncio.run(asyncio.wait_for(requests(), timeout=5))
    assert line["values"] == [None, 3]
    assert scalar["scalar"] is None and scalar["values"] == [None]
    assert dc["values"] == [[None, 2], [3, 4]]
    assert ccs["grid"][0][0] == {
        "current": [None, None], "time": [2, 4], "reference_time": None, "t_peak": None
    }
    assert ccs["grid"][0][1]["t_peak"] == 4
    tbl = viewer_values.doc.cell("buf").pin("Y").timing_arcs()[0].table("cell_rise")
    assert math.isnan(tbl.values[0])


def test_viewer_reuses_one_cell_across_tree_table_and_concurrent_requests(monkeypatch):
    data = LibertyData.load(str(DEV))
    calls = []

    def count_calls(index):
        cell = index.cell

        def counted(name):
            calls.append(name)
            return cell(name)

        monkeypatch.setattr(index, "cell", counted)

    count_calls(data.doc)
    assert data.cell_source("DevBuffer")["text"]
    assert calls == []
    ready = Barrier(4)

    def tree(name):
        ready.wait()
        return data.cell_tree(name)["label"]

    with ThreadPoolExecutor(3) as pool:
        requests = [pool.submit(tree, "DevBuffer") for _ in range(3)]
        ready.wait()
        assert [request.result() for request in requests] == ["DevBuffer"] * 3

    assert data.table("DevBuffer", "Y", "timing", 0, "cell_rise")["ndim"] == 2
    assert data.table("DevBuffer", "Y", "timing", 0, "cell_fall")["ndim"] == 2
    assert calls == ["DevBuffer"]
    assert data.cell_tree("DevFlipFlop")["label"] == "DevFlipFlop"
    assert data.cell_tree("DevBuffer")["label"] == "DevBuffer"
    assert calls == ["DevBuffer", "DevFlipFlop", "DevBuffer"]

    reload = LibertyData.load(str(DEV))
    count_calls(reload.doc)
    assert reload.cell_tree("DevBuffer")["label"] == "DevBuffer"
    assert calls[-2:] == ["DevBuffer", "DevBuffer"]

    ready = Barrier(3)
    with ThreadPoolExecutor(2) as pool:
        names = ["DevFlipFlop", "DevBuffer"]
        requests = [pool.submit(tree, name) for name in names]
        ready.wait()
        assert [request.result() for request in requests] == names


def test_cell_source_cap_counts_characters(tmp_path):
    source = "cell (c) { /*" + "µ" * 1_000_025 + "*/ }"
    path = tmp_path / "source.lib"
    path.write_text("library (t) {" + source + "}", encoding="utf-8")
    data = LibertyData.load(str(path))
    assert data.cell_source("c") == {
        "cell": "c",
        "text": source[:1_000_000],
        "length": len(source),
        "truncated": True,
    }


def test_ready_warms_index_without_building_metadata(monkeypatch):
    data = LibertyData.load(str(DEV))
    monkeypatch.setattr(server, "_data", None)
    monkeypatch.setenv("LIBERTY_FILE", str(DEV))
    monkeypatch.setattr(LibertyData, "load", lambda _path: data)

    def unexpected():
        pytest.fail("readiness built metadata")

    monkeypatch.setattr(data, "meta", unexpected)
    assert server.ready().status_code == 204
    assert server.get_data() is data
    assert server.ready().body == b""
