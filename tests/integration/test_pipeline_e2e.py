"""Integration tests: the main pipeline end to end, across layer boundaries.

Unlike the unit tests (one module each, hermetic tmp stores), these chain the
real entry points the README documents -- the `python -m src...` commands and
the heating `main(argv)` functions -- against the COMMITTED knowledge base,
batches, gold set and synthetic fixture. Nothing here reads data/raw/ or any
gitignored file, so the suite runs identically on a fresh clone and in CI.

Assertions are deliberately invariants (counts add up, everything validates,
labels survive verbatim), not snapshots of today's KB: growing the knowledge
base must not break them.

    python -m pytest tests/integration -q
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.common.io_utils import read_json, read_jsonl
from src.validate.schema_validator import build_validator, validate_instance

ROOT = Path(__file__).resolve().parents[2]
BATCHES = ROOT / "data" / "eval" / "batches"
HEATING_FIXTURE = ROOT / "tests" / "fixtures" / "collectief_mini"
JUNK_LABEL = "lorem ipsum dolor sit amet"

# b001's gold rows live in the validated store, so the deterministic decode
# should replay them (README quick start). Kept as a floor, not ==1.0, so a
# deliberate KB correction does not have to touch this file.
B001_MIN_EXACT_MATCH = 0.9


def run_module(module, *args):
    """Run `python -m <module> <args>` from the repo root, as a user would."""
    proc = subprocess.run(
        [sys.executable, "-m", module, *map(str, args)],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert proc.returncode == 0, (
        f"{module} exited {proc.returncode}\n--- stdout\n{proc.stdout}"
        f"\n--- stderr\n{proc.stderr}"
    )
    return proc.stdout


def batch_labels(batch):
    return [r["raw_label"] for r in read_jsonl(BATCHES / batch / "input.jsonl")]


# --- 1. CSV -> unique labels -> batch -> deterministic decode -----------------

def test_csv_to_decoded_outputs_via_cli(tmp_path):
    """Layer 1 + 2: a raw `label,timestamp,value` CSV becomes schema-valid
    decodes plus an LLM residue, with no label lost or invented on the way."""
    labels = batch_labels("b_synth_s01") + [JUNK_LABEL]
    csv_path = tmp_path / "building.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        for i, label in enumerate(labels):
            for minute in (0, 10):          # duplicates must collapse to one label
                fh.write(f"{label},2025-01-31 12:{minute:02d}:00,{20 + i}.5\n")

    labels_txt = tmp_path / "labels.txt"
    input_jsonl = tmp_path / "batch" / "input.jsonl"
    out_dir = tmp_path / "run"
    run_module("src.extract.unique_labels", csv_path, "-o", labels_txt)
    run_module("src.extract.build_batch", labels_txt,
               "--source-type", "bacnet", "-o", input_jsonl)
    run_module("src.decode.deterministic_batch",
               "--input", input_jsonl, "--out-dir", out_dir)

    batch_rows = read_jsonl(input_jsonl)
    assert sorted(r["raw_label"] for r in batch_rows) == sorted(set(labels))

    outputs = read_jsonl(out_dir / "outputs.jsonl")
    residue = read_jsonl(out_dir / "residue.jsonl")
    decoded = [r["raw_label"] for r in outputs]
    left = [r["raw_label"] for r in residue]
    assert len(decoded) == len(set(decoded))                 # one decode per label
    assert sorted(decoded + left) == sorted(set(labels))     # nothing lost/invented
    assert outputs, "deterministic layer decoded nothing"
    assert JUNK_LABEL in left                                # junk goes to the LLM leg

    validator = build_validator()
    for row in outputs:                                      # the output contract
        assert validate_instance(row, validator) == [], row["raw_label"]
        assert 0.0 <= row["confidence"] <= 1.0
        assert row["reasoning"]

    meta = read_json(out_dir / "run_meta.json")
    assert meta["n"] == len(batch_rows)
    assert meta["decoded"] + meta["residue"] == meta["n"]
    assert (out_dir / "coverage.md").exists()


# --- 2. committed batch -> decode -> score against committed gold -------------

def test_committed_batch_scores_against_gold(tmp_path):
    """The README quick start: `run_eval --batch b001` with the real KB."""
    out_dir = tmp_path / "eval"
    summary = run_module("src.eval.run_eval", "--batch", "b001", "--out-dir", out_dir)

    n_gold = len(read_jsonl(ROOT / "tests" / "gold" / "b001" / "gold.jsonl"))
    report = read_json(out_dir / "report.json")
    assert report["n_matched"] == n_gold
    assert report["schema_validity_rate"] == 1.0
    assert report["exact_match_rate"] >= B001_MIN_EXACT_MATCH
    assert report["integrity"]["missing_in_outputs"] == []
    assert report["integrity"]["extra_in_outputs"] == []
    assert report["integrity"]["duplicate_output_keys"] == []

    for artifact in ("summary.md", "coverage.md", "showcase.md", "report.md",
                     "errors.jsonl", "outputs.jsonl", "residue.jsonl"):
        assert (out_dir / artifact).exists(), artifact
    assert "Eval summary -- b001" in summary


# --- 3. decoded outputs -> Brick graphs + readiness report --------------------

def test_decoded_batch_becomes_brick_graphs(tmp_path):
    """Layer 2 -> Brick: every decoded label lands in exactly one parseable
    Turtle graph, raw label intact, and the readiness report covers them all."""
    from rdflib import Graph, Namespace, RDF, RDFS

    from src.brick.mapping import BRICK

    run_dir = tmp_path / "run"
    graph_dir = tmp_path / "graphs"
    run_module("src.decode.deterministic_batch",
               "--input", BATCHES / "b001" / "input.jsonl", "--out-dir", run_dir)
    outputs_path = run_dir / "outputs.jsonl"
    run_module("src.brick.emit_graph", "--outputs", outputs_path,
               "--site", "itest", "--out-dir", graph_dir)
    run_module("src.brick.readiness_report", "--outputs", outputs_path,
               "--out-dir", run_dir)

    outputs = read_jsonl(outputs_path)
    assert outputs
    meta = read_json(graph_dir / "emit_meta.json")
    assert meta["rows_in"] == len(outputs)
    assert sum(f["points"] for f in meta["files"].values()) == len(outputs)

    brick = Namespace(BRICK)
    labels_in_graphs = []
    for stem in meta["files"]:
        g = Graph()
        g.parse(str(graph_dir / f"{stem}.ttl"), format="turtle")  # must re-parse
        assert len(list(g.subjects(RDF.type, brick.Site))) == 1
        labels_in_graphs += [str(o) for o in g.objects(None, RDFS.label)]
    for row in outputs:                       # traceability: verbatim, exactly once
        assert labels_in_graphs.count(row["raw_label"]) == 1, row["raw_label"]

    readiness = read_json(run_dir / "graph_readiness.json")
    assert readiness["n_rows"] == len(outputs)
    assert sum(readiness["brick_class_counts"].values()) == len(outputs)
    assert (run_dir / "graph_readiness.md").exists()


# --- 4 + 5. room-heating pipeline on the synthetic COLLECTiEF fixture ---------

@pytest.fixture(scope="module")
def heating_run(tmp_path_factory):
    """Zone table -> regimes -> energy proxy/orientation -> step response ->
    heating type -> flexibility map, chained through the real CLIs."""
    from src.heating import (build_zone_table, energy_proxy, flexibility,
                             gain_regime, heating_type, step_response)

    runs = tmp_path_factory.mktemp("heating")
    root = str(HEATING_FIXTURE)
    steps = [
        (build_zone_table, ["--root", root, "-o", runs / "zone_table.jsonl",
                            "--cache", runs / "scan_cache.jsonl"]),
        (gain_regime, [runs / "zone_table.jsonl", "-o", runs / "regimes.jsonl"]),
        (energy_proxy, ["--root", root, "--out-dir", runs / "proxy",
                        "--orientation-out", runs / "orientation.jsonl"]),
        (step_response, ["--root", root, "--events-dir", runs / "step_events",
                         "--summary", runs / "step_summary.jsonl",
                         "--report", runs / "step_response_report.md"]),
        (heating_type, [runs / "regimes.jsonl", runs / "step_summary.jsonl",
                        "-o", runs / "heating_types.jsonl"]),
        (flexibility, ["--runs-dir", runs, "-o", runs / "flexibility_map.md"]),
    ]
    for module, argv in steps:
        assert module.main([str(a) for a in argv]) == 0, module.__name__
    return runs


def test_heating_pipeline_derives_zone_facts(heating_run):
    """Timeseries in, per-zone verdicts out -- and every phase agrees on which
    zones exist."""
    table = read_jsonl(heating_run / "zone_table.jsonl")
    triples = {r["zone"] for r in table if r["kind"] == "t_triple"}
    assert len(table) == 8 and len(triples) == 6

    regimes = {r["zone"]: r for r in read_jsonl(heating_run / "regimes.jsonl")}
    types = {r["zone"]: r for r in read_jsonl(heating_run / "heating_types.jsonl")}
    assert set(regimes) == triples == set(types)

    # Facts the fixture was built to carry survive the whole chain.
    assert regimes["B90-MA-A-1-1"]["regime"] == "binary"
    assert regimes["B90-MA-A-1-2"]["regime"] == "modulating"
    assert regimes["B90-MA-A-1-3"]["regime"] == "dead"
    assert regimes["B90-MA-A-1-4"]["regime"] == "no_data"
    for zone in ("B90-MA-A-1-3", "B90-MA-A-1-4"):       # no live signal -> excluded
        assert types[zone]["verdict"] == "excluded"

    # Output contract (CLAUDE.md section 5): verdict + calibrated confidence + reasoning.
    for row in types.values():
        assert row["regime"] == regimes[row["zone"]]["regime"]
        assert 0.0 <= row["confidence"] <= 1.0
        assert row["reasoning"]

    orientation = {r["zone"]: r["orientation"]
                   for r in read_jsonl(heating_run / "orientation.jsonl")}
    assert orientation["B90-MA-A-1-1"] == "heating"
    assert orientation["B90-MA-A-1-3"] == "idle"

    flex_map = (heating_run / "flexibility_map.md").read_text(encoding="utf-8")
    for zone in triples:
        assert zone in flex_map


def test_heating_pipeline_emits_enriched_graphs(heating_run, tmp_path):
    """Ontology index + derived facts -> one enriched Turtle graph per building."""
    from rdflib import Graph, Namespace, RDF

    from src.heating import graph_enrich, ontology_join

    index_dir, graph_dir = tmp_path / "index", tmp_path / "graphs"
    assert ontology_join.main(["--root", str(HEATING_FIXTURE),
                               "--out-dir", str(index_dir)]) == 0
    assert graph_enrich.main(["--index-dir", str(index_dir),
                              "--runs-dir", str(heating_run),
                              "--out-dir", str(graph_dir)]) == 0

    bldg = Namespace("urn:example#")
    rec = Namespace("https://w3id.org/rec#")
    brick = Namespace("https://brickschema.org/schema/1.4/Brick#")
    hlab = Namespace("urn:hlab#")
    regimes = {r["zone"]: r["regime"]
               for r in read_jsonl(heating_run / "regimes.jsonl")}

    graphs = {}
    for building in ("B90", "B91"):
        g = Graph()
        g.parse(str(graph_dir / f"{building}.ttl"), format="turtle")
        graphs[building] = g

    g = graphs["B90"]
    zone = bldg["B90-MA-A-1-1"]
    assert (zone, RDF.type, rec.Zone) in g                         # spatial skeleton
    assert (bldg["B90_TestBuilding"], RDF.type, rec.Building) in g
    assert (bldg["B90-MA-A-1-1_sensor"], RDF.type, brick.Temperature_Sensor) in g
    assert (bldg["B90-MA-A-1-1_setpoint"], RDF.type, brick.Temperature_Setpoint) in g
    # Derived facts in the graph are the ones the analysis phases produced.
    for zone_id in ("B90-MA-A-1-1", "B90-MA-A-1-2", "B90-MA-A-1-3"):
        assert [str(o) for o in g.objects(bldg[zone_id], hlab.gainRegime)] \
            == [regimes[zone_id]]
    assert "dead_gain" in {str(o) for o in
                           g.objects(bldg["B90-MA-A-1-3"], hlab.qualityFlag)}

    # B91 ships no ontology: the graph is still emitted, honestly flagged.
    missing = list(graphs["B91"].objects(bldg["B91-MA-A-1-1"], hlab.locationMissing))
    assert missing and str(missing[0]).lower() == "true"
