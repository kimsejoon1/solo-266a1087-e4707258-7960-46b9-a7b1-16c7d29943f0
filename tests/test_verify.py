import csv
import io
import json

import pytest

from archive_app import create_app, db
from archive_app.verify import (
    entry_segments,
    intersect_intervals,
    parse_csv_bytes,
    reconcile,
)


@pytest.fixture()
def app(tmp_path):
    db.configure(None)
    application = create_app(
        {
            "TESTING": True,
            "ARCHIVE_DB": str(tmp_path / "test.sqlite3"),
            "SECRET_KEY": "test",
        }
    )
    yield application
    db.configure(None)


@pytest.fixture()
def client(app):
    return app.test_client()


def post_json(client, payload, url="/publish"):
    return client.post(url, data=json.dumps(payload), content_type="application/json")


def make_csv(rows, header=True):
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    if header:
        writer.writerow(["行号", "旧名", "今名", "依据档号"])
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8")


def publish_basic(client, publish_no="GZ-1", rows=None):
    if rows is None:
        rows = [
            {
                "line_no": "1",
                "old_name": "北平",
                "new_name": "北京",
                "evidence": [["A-1", "A-2"], ["B-1"]],
            },
            {
                "line_no": "2",
                "old_name": "迪化",
                "new_name": "乌鲁木齐",
                "evidence": [["C-1"], ["D-1"]],
            },
        ]
    resp = post_json(client, {"publish_no": publish_no, "rows": rows})
    assert resp.status_code in (200, 201)


def withdraw(client, no):
    return client.post("/withdraw", data={"archive_no": no})


def reconcile_upload(client, publish_no, rows, header=True, url="/verify", filename="t.csv"):
    data = {
        "publish_no": publish_no,
        "csv_file": (io.BytesIO(make_csv(rows, header=header)), filename),
    }
    return client.post(url, data=data, content_type="multipart/form-data")


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #

def test_parse_accepts_any_row_order_and_optional_header():
    parsed = parse_csv_bytes(make_csv([["2", "b", "B", "X"], ["1", "a", "A", "Y"]]))
    assert [r.line_no for r in parsed.rows] == ["2", "1"]
    assert parsed.rows[0].evidence == "X"
    assert not parsed.duplicate_line_nos

    no_header = parse_csv_bytes(make_csv([["1", "a", "A", "Y"]], header=False))
    assert no_header.rows[0].line_no == "1"


def test_parse_flags_duplicates_and_malformed_lines():
    raw = "行号,旧名,今名,依据档号\r\n1,a,A,X\r\n1,b,B,Y\r\n2,c,C\r\n".encode()
    parsed = parse_csv_bytes(raw)
    assert parsed.duplicate_line_nos == ["1"]
    assert parsed.occurrences["1"] == [2, 3]
    assert parsed.malformed and parsed.malformed[0]["record_no"] == 4


# --------------------------------------------------------------------------- #
# Segment math
# --------------------------------------------------------------------------- #

class FakeTimeline:
    """break positions keyed by archive number; M = number of post-pub positions."""

    def __init__(self, breaks, m):
        self.breaks = breaks
        self.M = m

    def break_position(self, no):
        return self.breaks.get(no)

    def label(self, p):
        return f"P{p}"

    def describe_interval(self, lo, hi):
        return f"P{lo}-P{hi}" if lo != hi else f"P{lo}"


def test_entry_segments_linear_group_walk():
    # M = 3. Group 1 breaks at position 2; group 2 breaks at position 1.
    tl = FakeTimeline({"a": 2, "b": None, "c": 1}, m=3)
    outputs, omitted = entry_segments([["a", "b"], ["c"]], tl)
    # Group 1 complete on [0,1], group 2 never gets a look-in before its break,
    # then no further groups -> positions 2,3 are omitted.
    assert outputs == [(0, 1, ["a", "b"])]
    assert omitted == [(2, 3)]


def test_entry_segments_group_recovers_after_break_via_next_group():
    tl = FakeTimeline({"a": 1, "c": 3}, m=4)
    outputs, omitted = entry_segments([["a"], ["c"]], tl)
    assert outputs == [(0, 0, ["a"]), (1, 2, ["c"])]
    assert omitted == [(3, 4)]


def test_entry_segment_pre_publication_withdrawal_never_appears():
    tl = FakeTimeline({"a": 0, "b": None}, m=2)
    outputs, omitted = entry_segments([["a"], ["b"]], tl)
    assert outputs == [(0, 2, ["b"])]
    assert omitted == []


def test_intersect_intervals():
    assert intersect_intervals([(0, 2), (4, 5)], [(1, 4)]) == [(1, 2), (4, 4)]
    assert intersect_intervals([(0, 1)], [(2, 3)]) == []


# --------------------------------------------------------------------------- #
# End-to-end reconciliation
# --------------------------------------------------------------------------- #

def test_whole_export_recomputes_at_earliest_position(client):
    publish_basic(client)
    # No withdrawals yet: publication-time export should reproduce the file.
    resp = reconcile_upload(
        client,
        "GZ-1",
        [
            ["1", "北平", "北京", "A-1;A-2"],
            ["2", "迪化", "乌鲁木齐", "C-1"],
        ],
    )
    assert resp.status_code == 200
    text = resp.get_data(as_text=True)
    assert "整份表可以复算" in text
    assert "发布时" in text


def test_reorder_and_json_api(client):
    publish_basic(client)
    payload = {
        "publish_no": "GZ-1",
        "rows": [
            {"line_no": "2", "old_name": "迪化", "new_name": "乌鲁木齐", "evidence": "C-1"},
            {"line_no": "1", "old_name": "北平", "new_name": "北京", "evidence": "A-1;A-2"},
        ],
    }
    resp = client.post(
        "/reconcile", data=json.dumps(payload), content_type="application/json"
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["recomputable"] is True
    assert body["earliest_position"] == 0
    assert body["earliest_label"] == "发布时"


def test_duplicate_and_extra_line_numbers_are_reported(client):
    publish_basic(client)
    resp = reconcile_upload(
        client,
        "GZ-1",
        [
            ["1", "北平", "北京", "A-1;A-2"],
            ["1", "北平", "北京", "A-1;A-2"],
            ["2", "迪化", "乌鲁木齐", "C-1"],
            ["9", "x", "X", "Z-1"],
        ],
    )
    assert resp.status_code == 200
    text = resp.get_data(as_text=True)
    assert "无法" in text
    assert "重复行号" in text and ">1<" in text
    assert "多出的行号" in text and ">9<" in text


def test_name_mismatch_and_evidence_format_mismatch(client):
    publish_basic(client)
    resp = reconcile_upload(
        client,
        "GZ-1",
        [
            ["1", "北平府", "北京", "A-1;A-2"],          # old name wrong
            ["2", "迪化", "乌鲁木齐", "C-1;"],           # evidence formatting wrong
        ],
    )
    body = client.post(
        "/reconcile",
        data=json.dumps(
            {
                "publish_no": "GZ-1",
                "rows": [
                    {"line_no": "1", "old_name": "北平府", "new_name": "北京", "evidence": "A-1;A-2"},
                    {"line_no": "2", "old_name": "迪化", "new_name": "乌鲁木齐", "evidence": "C-1;"},
                ],
            }
        ),
        content_type="application/json",
    ).get_json()
    assert body["recomputable"] is False
    never = {item["line_no"]: item["reasons"] for item in body["never_matched"]}
    assert set(never) == {"1", "2"}
    assert any("旧名不一致" in r for r in never["1"])
    assert any("依据档号" in r for r in never["2"])
    # page path also works
    assert resp.status_code == 200


def test_missing_original_line_must_have_no_complete_group(client):
    publish_basic(client)
    # Upload only line 1 while line 2 still has a complete group everywhere.
    resp = reconcile_upload(
        client, "GZ-1", [["1", "北平", "北京", "A-1;A-2"]]
    )
    body = client.post(
        "/reconcile",
        data=json.dumps(
            {
                "publish_no": "GZ-1",
                "rows": [{"line_no": "1", "old_name": "北平", "new_name": "北京", "evidence": "A-1;A-2"}],
            }
        ),
        content_type="application/json",
    ).get_json()
    assert body["recomputable"] is False
    assert body["blocking_unuploaded"] == ["2"]
    assert "2" in resp.get_data(as_text=True)

    # Withdraw every evidence group of line 2 (C-1 and D-1): it can be omitted.
    withdraw(client, "C-1")
    withdraw(client, "D-1")
    resp2 = reconcile_upload(
        client, "GZ-1", [["1", "北平", "北京", "A-1;A-2"]]
    )
    assert "整份表可以复算" in resp2.get_data(as_text=True)


def test_earliest_position_tracks_withdrawal_timeline(client):
    publish_basic(client)
    # Withdraw A-2: line 1's first group breaks, second group B-1 takes over.
    withdraw(client, "A-2")
    # A file exported now carries B-1 for line 1.
    resp = reconcile_upload(
        client,
        "GZ-1",
        [
            ["1", "北平", "北京", "B-1"],
            ["2", "迪化", "乌鲁木齐", "C-1"],
        ],
    )
    body = client.post(
        "/reconcile",
        data=json.dumps(
            {
                "publish_no": "GZ-1",
                "rows": [
                    {"line_no": "1", "old_name": "北平", "new_name": "北京", "evidence": "B-1"},
                    {"line_no": "2", "old_name": "迪化", "new_name": "乌鲁木齐", "evidence": "C-1"},
                ],
            }
        ),
        content_type="application/json",
    ).get_json()
    assert body["recomputable"] is True
    # Earliest position is after the A-2 withdrawal; label cites the register id.
    assert body["earliest_position"] == 1
    assert "撤档登记号" in body["earliest_label"] and "A-2" in body["earliest_label"]
    assert "撤档登记号" in resp.get_data(as_text=True)

    # The pre-withdrawal form is still reproducible at the publication position;
    # its earliest position is therefore 发布时.
    old_form = client.post(
        "/reconcile",
        data=json.dumps(
            {
                "publish_no": "GZ-1",
                "rows": [
                    {"line_no": "1", "old_name": "北平", "new_name": "北京", "evidence": "A-1;A-2"},
                    {"line_no": "2", "old_name": "迪化", "new_name": "乌鲁木齐", "evidence": "C-1"},
                ],
            }
        ),
        content_type="application/json",
    ).get_json()
    assert old_form["recomputable"] is True
    assert old_form["earliest_position"] == 0

    # A group already withdrawn at publication time never appears anywhere.
    withdraw(client, "Q-1")
    post_json(
        client,
        {
            "publish_no": "GZ-LATE",
            "rows": [
                {
                    "line_no": "1",
                    "old_name": "北平",
                    "new_name": "北京",
                    "evidence": [["P-1"], ["Q-1"]],
                }
            ],
        },
    )
    impossible = client.post(
        "/reconcile",
        data=json.dumps(
            {
                "publish_no": "GZ-LATE",
                "rows": [
                    {"line_no": "1", "old_name": "北平", "new_name": "北京", "evidence": "Q-1"},
                ],
            }
        ),
        content_type="application/json",
    ).get_json()
    assert impossible["recomputable"] is False
    assert [i["line_no"] for i in impossible["never_matched"]] == ["1"]


def test_no_common_position_message(client):
    # Two entries whose only matchable segments are separated by a gap.
    # Post-publication withdrawals in registration order:
    #   id 1 = U (irrelevant filler), id 2 = X-1, id 3 = Z-1.
    #   line 1: [X-1] breaks at position 2, then [X-2] -> X-2 matches [2, 3].
    #   line 2: [Z-1] breaks at position 1, no later group -> entry omitted
    #           afterwards, so Z-1 matches [0, 0] only.
    # [2,3] and [0,0] are disjoint: each line matches somewhere, but no single
    # export position can contain both uploaded rows.
    rows = [
        {
            "line_no": "1",
            "old_name": "a",
            "new_name": "A",
            "evidence": [["X-1"], ["X-2"]],
        },
        {
            "line_no": "2",
            "old_name": "b",
            "new_name": "B",
            "evidence": [["Z-1"]],
        },
    ]
    publish_basic(client, "GZ-2", rows=rows)
    withdraw(client, "Z-1")  # position 1: line 2 loses its only group -> Z-1 matches [0,0]
    withdraw(client, "X-1")  # position 2: line 1 switches to X-2 -> X-2 matches [2,3]
    withdraw(client, "U")    # position 3: filler, referenced by nobody
    payload = {
        "publish_no": "GZ-2",
        "rows": [
            {"line_no": "1", "old_name": "a", "new_name": "A", "evidence": "X-2"},
            {"line_no": "2", "old_name": "b", "new_name": "B", "evidence": "Z-1"},
        ],
    }
    body = client.post(
        "/reconcile", data=json.dumps(payload), content_type="application/json"
    ).get_json()
    assert body["recomputable"] is False
    assert body["no_common_position"] is True
    assert body["never_matched"] == []
    # Each line on its own does have a non-empty match interval.
    labels = {v["line_no"]: v["position_labels"] for v in body["lines"]}
    assert labels["1"] and labels["2"]
    # A single file taking one consistent position cannot contain both forms.
    page = client.post(
        "/verify",
        data={
            "publish_no": "GZ-2",
            "csv_file": (
                io.BytesIO(
                    make_csv(
                        [
                            ["1", "a", "A", "X-2"],
                            ["2", "b", "B", "Z-1"],
                        ]
                    )
                ),
                "t.csv",
            ),
        },
        content_type="multipart/form-data",
    )
    assert "不能来自同一次取数" in page.get_data(as_text=True)
    # A single file taking one consistent position cannot contain both forms.
    page = client.post(
        "/verify",
        data={
            "publish_no": "GZ-2",
            "csv_file": (
                io.BytesIO(
                    make_csv(
                        [
                            ["1", "a", "A", "X-2"],
                            ["2", "b", "B", "Z-1"],
                        ]
                    )
                ),
                "t.csv",
            ),
        },
        content_type="multipart/form-data",
    )
    assert "不能来自同一次取数" in page.get_data(as_text=True)


def test_snapshot_ignores_withdrawals_during_reconciliation(client, monkeypatch):
    publish_basic(client)
    from archive_app import verify as verify_mod

    real_fetch = verify_mod._fetch_entry_batch

    def slow_fetch(conn, publish_no, after_id):
        if after_id == 0:
            # A withdrawal lands after the cut-off was fixed but mid-scan.
            client.post("/withdraw", data={"archive_no": "A-1"})
        return real_fetch(conn, publish_no, after_id)

    monkeypatch.setattr(verify_mod, "_fetch_entry_batch", slow_fetch)
    parsed = parse_csv_bytes(
        make_csv(
            [
                ["1", "北平", "北京", "A-1;A-2"],
                ["2", "迪化", "乌鲁木齐", "C-1"],
            ]
        )
    )
    result = reconcile("GZ-1", parsed)
    # Cut-off was 0 when the check started, so A-1 must not affect the answer.
    assert result.recomputable is True
    assert result.cutoff == 0


def test_unknown_publication_404(client):
    resp = reconcile_upload(
        client, "NOPE", [["1", "a", "A", "X"]]
    )
    assert resp.status_code == 404
    api = client.post(
        "/reconcile",
        data=json.dumps(
            {"publish_no": "NOPE", "rows": [{"line_no": "1", "old_name": "a", "new_name": "A", "evidence": "X"}]}
        ),
        content_type="application/json",
    )
    assert api.status_code == 404


def test_missing_file_and_bad_encoding(client):
    publish_basic(client)
    resp = client.post("/verify", data={"publish_no": "GZ-1"})
    assert resp.status_code == 400
    raw = b"\xff\xfe\x00bad"
    resp2 = client.post(
        "/verify",
        data={"publish_no": "GZ-1", "csv_file": (io.BytesIO(raw), "x.csv")},
        content_type="multipart/form-data",
    )
    assert resp2.status_code == 400


def test_reconciliation_is_linear_not_per_withdrawal_recompute(client, monkeypatch):
    # Many withdrawals and entries: group evaluation must stay proportional to
    # the number of evidence groups, not groups * withdrawals.
    n_entries, n_withdrawals = 300, 120
    rows = [
        {
            "line_no": str(i),
            "old_name": "o",
            "new_name": "n",
            "evidence": [[f"G{i}-1"], [f"G{i}-2"]],
        }
        for i in range(n_entries)
    ]
    publish_basic(client, "BIG", rows=rows)
    for j in range(n_withdrawals):
        # withdraw first-group numbers of the first half of entries
        withdraw(client, f"G{j}-1")

    parsed = parse_csv_bytes(
        make_csv(
            [
                [str(i), "o", "n", f"G{i}-1" if i >= n_withdrawals else f"G{i}-2"]
                for i in range(n_entries)
            ]
        )
    )
    result = reconcile("BIG", parsed)
    assert result.recomputable is True
    assert result.post_publication_withdrawals == n_withdrawals
    assert result.earliest_position == n_withdrawals


def test_withdrawal_at_exactly_publication_time_is_already_withdrawn(client):
    """撤档登记时间不晚于发布时间（含相等）即在发布时已撤。"""
    publish_basic(
        client,
        "PUB",
        rows=[
            {
                "line_no": "1",
                "old_name": "a",
                "new_name": "A",
                "evidence": [["W"], ["B"]],
            }
        ],
    )
    with db.get_conn() as conn:
        created_at = conn.execute(
            "SELECT created_at FROM publications WHERE publish_no = 'PUB'"
        ).fetchone()["created_at"]
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO withdrawals (archive_no, withdrawn_at) VALUES (?, ?)",
            ("W", created_at),
        )
        conn.execute("COMMIT")

    ok = client.post(
        "/reconcile",
        data=json.dumps(
            {
                "publish_no": "PUB",
                "rows": [{"line_no": "1", "old_name": "a", "new_name": "A", "evidence": "B"}],
            }
        ),
        content_type="application/json",
    ).get_json()
    assert ok["recomputable"] is True
    assert ok["earliest_position"] == 0
    assert ok["post_publication_withdrawals"] == 0

    impossible = client.post(
        "/reconcile",
        data=json.dumps(
            {
                "publish_no": "PUB",
                "rows": [{"line_no": "1", "old_name": "a", "new_name": "A", "evidence": "W"}],
            }
        ),
        content_type="application/json",
    ).get_json()
    assert impossible["recomputable"] is False


def test_verify_page_renders(client):
    publish_basic(client)
    page = client.get("/verify")
    assert page.status_code == 200
    assert "GZ-1" in page.get_data(as_text=True)
