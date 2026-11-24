"""Whole-table reconciliation against the archive holdings.

The gazetteer office receives a transferred four-column CSV (行号, 旧名, 今名,
依据档号) and needs to know whether the *whole* file could have been produced by
one export of this service, and at which point in history.

A "position" is a consistent withdrawal state an export could have seen:

* position ``0`` is publication time — only withdrawals registered at or before
  the publication's ``created_at`` are effective;
* every later withdrawal (in registration order) opens a new position ``k``;
  position ``k`` honours the first ``k`` post-publication withdrawals.

For an evidence group we only need the *first* position at which it stops being
complete (the minimum break position of its archive numbers).  Walking the
groups in registration order then yields, in linear time, the position segments
on which each entry appears — and with which first complete group — plus the
segments on which it is omitted.  The whole withdrawal register is therefore
processed once per entry instead of re-running the full table for every
withdrawal.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from datetime import datetime

from . import db

CSV_HEADER = ("行号", "旧名", "今名", "依据档号")
NUM_SEPARATOR = ";"
ENTRY_BATCH = 200

_ENTRY_BATCH_SQL = """
SELECT id, line_no, old_name, new_name
FROM entries
WHERE publish_no = ? AND id > ?
ORDER BY id
LIMIT ?
"""

_EVIDENCE_SQL = """
SELECT ev.entry_id    AS entry_id,
       ev.group_no    AS group_no,
       ev.pos         AS pos,
       ev.archive_no  AS archive_no
FROM evidence ev
WHERE ev.entry_id IN ({placeholders})
ORDER BY ev.entry_id, ev.group_no, ev.pos
"""


class VerificationError(ValueError):
    """The verification request itself is malformed (no file, bad encoding…)."""


class UnknownPublication(Exception):
    def __init__(self, publish_no: str):
        super().__init__(f"未找到发布号：{publish_no}")
        self.publish_no = publish_no


# --------------------------------------------------------------------------- #
# Upload parsing
# --------------------------------------------------------------------------- #

@dataclass
class UploadedRow:
    line_no: str
    old_name: str
    new_name: str
    evidence: str  # the raw 依据档号 cell, compared verbatim with the export text


@dataclass
class ParsedUpload:
    rows: list[UploadedRow]
    # line_no -> list of 1-based CSV record numbers where it appears
    occurrences: dict[str, list[int]] = field(default_factory=dict)
    duplicate_line_nos: list[str] = field(default_factory=list)
    malformed: list[dict] = field(default_factory=list)

    @property
    def unique_rows(self) -> list[UploadedRow]:
        seen: set[str] = set()
        unique: list[UploadedRow] = []
        for row in self.rows:
            if row.line_no not in seen:
                seen.add(row.line_no)
                unique.append(row)
        return unique


def parse_csv_bytes(raw: bytes) -> ParsedUpload:
    """Parse the uploaded four-column CSV.

    Row order is irrelevant to reconciliation.  A header row is accepted but
    optional; rows that are not exactly four columns are reported as malformed
    instead of aborting the whole check.
    """
    if not raw or not raw.strip():
        raise VerificationError("上传的 CSV 文件为空")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise VerificationError("CSV 文件必须是 UTF-8 编码")

    reader = csv.reader(io.StringIO(text))
    rows: list[UploadedRow] = []
    occurrences: dict[str, list[int]] = {}
    duplicate_line_nos: list[str] = []
    malformed: list[dict] = []

    for record_no, record in enumerate(reader, start=1):
        if not record or all(not cell.strip() for cell in record):
            continue  # blank line
        cells = [cell.strip() for cell in record]
        if record_no == 1 and tuple(cells) == CSV_HEADER:
            continue
        if len(cells) != 4:
            malformed.append(
                {
                    "record_no": record_no,
                    "reason": f"应为 4 列，实际为 {len(cells)} 列",
                    "raw": ",".join(cells),
                }
            )
            continue
        line_no, old_name, new_name, evidence = cells
        if not line_no:
            malformed.append(
                {
                    "record_no": record_no,
                    "reason": "行号为空",
                    "raw": ",".join(cells),
                }
            )
            continue
        row = UploadedRow(line_no, old_name, new_name, evidence)
        rows.append(row)
        spots = occurrences.setdefault(line_no, [])
        spots.append(record_no)
        if len(spots) == 2:
            duplicate_line_nos.append(line_no)

    if not rows and not malformed:
        raise VerificationError("CSV 中没有可核对的数据行")
    return ParsedUpload(rows, occurrences, duplicate_line_nos, malformed)


def rows_from_json(payload) -> ParsedUpload:
    """Build a ParsedUpload from a JSON client (rows of four fields)."""
    if payload is None:
        raise VerificationError("没有收到 JSON 数据")
    if isinstance(payload, list):
        payload = {"rows": payload}
    if not isinstance(payload, dict):
        raise VerificationError("JSON 顶层必须是对象或行数组")
    raw_rows = payload.get("rows") or payload.get("行")
    if not isinstance(raw_rows, list) or not raw_rows:
        raise VerificationError("缺少行数据（rows）")

    keys_line = ("line_no", "lineNo", "行号", "序号")
    keys_old = ("old_name", "oldName", "旧名", "旧地名")
    keys_new = ("new_name", "newName", "今名", "新名", "现名")
    keys_ev = ("evidence", "依据档号", "档号")

    def first(mapping, names):
        for name in names:
            if name in mapping and mapping[name] is not None:
                return mapping[name]
        return None

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    malformed: list[dict] = []
    for idx, item in enumerate(raw_rows, start=1):
        if not isinstance(item, dict):
            malformed.append({"record_no": idx, "reason": "行必须是对象", "raw": str(item)})
            continue
        line = first(item, keys_line)
        old = first(item, keys_old)
        new = first(item, keys_new)
        ev = first(item, keys_ev)
        if line is None or old is None or new is None or ev is None:
            malformed.append(
                {"record_no": idx, "reason": "缺少行号、旧名、今名或依据档号", "raw": str(item)}
            )
            continue
        if isinstance(ev, (list, tuple)):
            ev = NUM_SEPARATOR.join(str(part).strip() for part in ev)
        writer.writerow([str(line), str(old), str(new), str(ev)])
    parsed = parse_csv_bytes(buf.getvalue().encode("utf-8"))
    parsed.malformed = malformed + parsed.malformed
    return parsed


# --------------------------------------------------------------------------- #
# Timeline of withdrawal positions
# --------------------------------------------------------------------------- #

class Timeline:
    """Positions 0..M and the withdrawal state effective at each position."""

    def __init__(self, withdrawal_rows, published_at: datetime, cutoff: int):
        self.cutoff = cutoff
        self.published_at = published_at
        self.pre_pub: set[str] = set()
        self.post_pub: list = []  # rows in registration order, positions 1..M
        self._by_archive: dict[str, object] = {}
        for row in withdrawal_rows:
            self._by_archive[row["archive_no"]] = row
            if datetime.fromisoformat(row["withdrawn_at"]) <= published_at:
                self.pre_pub.add(row["archive_no"])
            else:
                self.post_pub.append(row)
        self.M = len(self.post_pub)
        # withdrawal id -> 1-based post-publication position
        self._position_by_id = {row["id"]: i + 1 for i, row in enumerate(self.post_pub)}

    def break_position(self, archive_no: str) -> int | None:
        """First position at which this archive number is withdrawn.

        ``None``  = never withdrawn within the snapshot (always available);
        ``0``     = withdrawn by publication time (never available);
        ``k >= 1`` = withdrawn when post-publication withdrawal k takes effect.
        """
        row = self._by_archive.get(archive_no)
        if row is None:
            return None
        if archive_no in self.pre_pub:
            return 0
        return self._position_by_id[row["id"]]

    def label(self, position: int) -> str:
        if position == 0:
            return "发布时"
        row = self.post_pub[position - 1]
        return f"撤档登记号 {row['id']}（档号 {row['archive_no']}）"

    def describe_interval(self, lo: int, hi: int) -> str:
        if lo == hi:
            return self.label(lo)
        return f"{self.label(lo)} 起至 {self.label(hi)} 止"


# --------------------------------------------------------------------------- #
# Per-entry segment computation — linear in the number of evidence groups
# --------------------------------------------------------------------------- #

def _complement(intervals, m: int) -> list[tuple[int, int]]:
    """Positions in [0, m] not covered by the sorted disjoint intervals."""
    missing: list[tuple[int, int]] = []
    cursor = 0
    for lo, hi in intervals:
        if cursor < lo:
            missing.append((cursor, lo - 1))
        cursor = max(cursor, hi + 1)
    if cursor <= m:
        missing.append((cursor, m))
    return missing


def entry_segments(
    groups: list[list[str]], timeline: Timeline
) -> tuple[list[tuple[int, int, list[str]]], list[tuple[int, int]]]:
    """Return (output segments, omitted segments) for one entry.

    An output segment is ``(lo, hi, first_complete_group_numbers)``.  Groups are
    walked once; a group contributes at most one segment because withdrawals are
    permanent.  This never iterates over the withdrawal register per group.
    """
    m = timeline.M
    cursor = 0
    outputs: list[tuple[int, int, list[str]]] = []
    for group in groups:
        breaks = [timeline.break_position(no) for no in group]
        break_at = min((b for b in breaks if b is not None), default=None)
        if break_at == 0:
            continue  # incomplete already at publication time, never recovers
        if break_at is None:
            if cursor <= m:
                outputs.append((cursor, m, list(group)))
            cursor = m + 1
            break
        # break_at >= 1: complete at positions < break_at
        if cursor < break_at:
            outputs.append((cursor, break_at - 1, list(group)))
            cursor = break_at
        # break_at <= cursor: the group was already unusable before its turn.
    output_intervals = [(lo, hi) for lo, hi, _ in outputs]
    omitted = _complement(output_intervals, m)
    return outputs, omitted


def intersect_intervals(
    a: list[tuple[int, int]], b: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    i = j = 0
    while i < len(a) and j < len(b):
        lo = max(a[i][0], b[j][0])
        hi = min(a[i][1], b[j][1])
        if lo <= hi:
            out.append((lo, hi))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return out


# --------------------------------------------------------------------------- #
# Result container
# --------------------------------------------------------------------------- #

@dataclass
class LineVerdict:
    line_no: str
    uploaded_old: str
    uploaded_new: str
    uploaded_evidence: str
    matched: bool
    intervals: list[tuple[int, int]]
    interval_labels: list[str]
    reasons: list[str]


@dataclass
class ReconcileResult:
    publish_no: str
    cutoff: int
    post_publication_withdrawals: int
    recomputable: bool
    earliest_position: int | None
    earliest_label: str | None
    common_intervals: list[tuple[int, int]]
    common_labels: list[str]
    duplicate_line_nos: list[str]
    extra_line_nos: list[str]
    malformed_rows: list[dict]
    never_matched: list[dict]
    blocking_unuploaded: list[str]
    no_common_position: bool
    line_verdicts: list[LineVerdict]
    total_entry_lines: int
    uploaded_line_count: int

    def to_dict(self) -> dict:
        return {
            "ok": True,
            "publish_no": self.publish_no,
            "cutoff": self.cutoff,
            "post_publication_withdrawals": self.post_publication_withdrawals,
            "recomputable": self.recomputable,
            "earliest_position": self.earliest_position,
            "earliest_label": self.earliest_label,
            "common_positions": [list(iv) for iv in self.common_intervals],
            "common_labels": self.common_labels,
            "duplicate_line_nos": self.duplicate_line_nos,
            "extra_line_nos": self.extra_line_nos,
            "malformed_rows": self.malformed_rows,
            "never_matched": self.never_matched,
            "blocking_unuploaded": self.blocking_unuploaded,
            "no_common_position": self.no_common_position,
            "lines": [
                {
                    "line_no": v.line_no,
                    "matched": v.matched,
                    "positions": [list(iv) for iv in v.intervals],
                    "position_labels": v.interval_labels,
                    "reasons": v.reasons,
                }
                for v in self.line_verdicts
            ],
        }


# --------------------------------------------------------------------------- #
# Reconciliation
# --------------------------------------------------------------------------- #

def _fetch_entry_batch(conn, publish_no: str, after_id: int):
    return conn.execute(
        _ENTRY_BATCH_SQL, (publish_no, after_id, ENTRY_BATCH)
    ).fetchmany(ENTRY_BATCH)


def _fetch_groups(conn, entry_ids: list[int]) -> dict[int, list[list[str]]]:
    """Evidence groups (registration order) for one batched set of entries.

    Withdrawal state is not joined here: the :class:`Timeline` already knows
    each archive number's first effective withdrawal position.
    """
    if not entry_ids:
        return {}
    placeholders = ",".join("?" for _ in entry_ids)
    cursor = conn.execute(
        _EVIDENCE_SQL.format(placeholders=placeholders), entry_ids
    )
    grouped: dict[int, list[list[str]]] = {}
    current_entry = None
    current_group = None
    while True:
        rows = cursor.fetchmany(ENTRY_BATCH * 8)
        if not rows:
            break
        for row in rows:
            if row["entry_id"] != current_entry:
                current_entry = row["entry_id"]
                current_group = row["group_no"]
                grouped[current_entry] = [[row["archive_no"]]]
            elif row["group_no"] != current_group:
                current_group = row["group_no"]
                grouped[current_entry].append([row["archive_no"]])
            else:
                grouped[current_entry][-1].append(row["archive_no"])
    return grouped


def reconcile(
    publish_no: str,
    upload: ParsedUpload,
    *,
    conn=None,
    cutoff: int | None = None,
) -> ReconcileResult:
    """Recompute every possible export state and intersect what each line allows.

    The snapshot boundary (highest committed withdrawal id) is fixed before any
    data is read, so withdrawals registered while reconciliation runs do not
    affect the answer.
    """
    own_conn = conn is None
    conn = conn or db.connect()
    try:
        publication = conn.execute(
            "SELECT created_at FROM publications WHERE publish_no = ?", (publish_no,)
        ).fetchone()
        if publication is None:
            raise UnknownPublication(publish_no)
        published_at = datetime.fromisoformat(publication["created_at"])

        if cutoff is None:
            cutoff = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM withdrawals"
            ).fetchone()[0]
        withdrawal_rows = conn.execute(
            "SELECT id, archive_no, withdrawn_at FROM withdrawals "
            "WHERE id <= ? ORDER BY id",
            (cutoff,),
        ).fetchall()
        timeline = Timeline(withdrawal_rows, published_at, cutoff)

        upload_by_line = {row.line_no: row for row in upload.unique_rows}
        matched_uploaded: set[str] = set()
        line_verdicts: list[LineVerdict] = []
        never_matched: list[dict] = []
        blocking_unuploaded: list[str] = []
        common: list[tuple[int, int]] = [(0, timeline.M)]
        total_entries = 0

        after_id = 0
        while True:
            batch = _fetch_entry_batch(conn, publish_no, after_id)
            if not batch:
                break
            groups_by_entry = _fetch_groups(conn, [row["id"] for row in batch])
            for entry in batch:
                total_entries += 1
                line_no = entry["line_no"]
                groups = groups_by_entry.get(entry["id"], [])
                outputs, omitted = entry_segments(groups, timeline)
                uploaded = upload_by_line.get(line_no)

                if uploaded is None:
                    # An absent original line is only legal where it has no
                    # complete group and would therefore be omitted.
                    candidates = omitted
                    if not omitted:
                        blocking_unuploaded.append(line_no)
                else:
                    matched_uploaded.add(line_no)
                    reasons: list[str] = []
                    if uploaded.old_name != entry["old_name"]:
                        reasons.append(
                            f"旧名不一致：原表为「{entry['old_name']}」，"
                            f"上传为「{uploaded.old_name}」"
                        )
                    if uploaded.new_name != entry["new_name"]:
                        reasons.append(
                            f"今名不一致：原表为「{entry['new_name']}」，"
                            f"上传为「{uploaded.new_name}」"
                        )
                    candidates = []
                    expected_options: list[str] = []
                    for lo, hi, numbers in outputs:
                        expected = NUM_SEPARATOR.join(numbers)
                        expected_options.append(expected)
                        if (
                            uploaded.old_name == entry["old_name"]
                            and uploaded.new_name == entry["new_name"]
                            and uploaded.evidence == expected
                        ):
                            candidates.append((lo, hi))
                    if not candidates:
                        if not outputs:
                            reasons.append("该行在所有可取数位置都缺少完整组，不会出现在导出中")
                        elif uploaded.evidence not in expected_options:
                            reasons.append(
                                "依据档号与首个完整组的现有格式输出不符；"
                                f"可能的取值：{'；'.join(sorted(set(expected_options)))}"
                            )
                    verdict = LineVerdict(
                        line_no=line_no,
                        uploaded_old=uploaded.old_name,
                        uploaded_new=uploaded.new_name,
                        uploaded_evidence=uploaded.evidence,
                        matched=bool(candidates),
                        intervals=candidates,
                        interval_labels=[
                            timeline.describe_interval(lo, hi) for lo, hi in candidates
                        ],
                        reasons=reasons,
                    )
                    line_verdicts.append(verdict)
                    if not candidates:
                        never_matched.append(
                            {"line_no": line_no, "reasons": reasons}
                        )

                common = intersect_intervals(common, candidates)

            after_id = batch[-1]["id"]

        extra_line_nos = [
            row.line_no for row in upload.unique_rows if row.line_no not in matched_uploaded
        ]
        for line_no in extra_line_nos:
            never_matched.append(
                {"line_no": line_no, "reasons": ["原表中不存在该行号"]}
            )

        structural_issues = bool(
            upload.duplicate_line_nos or extra_line_nos or upload.malformed
        )
        recomputable = bool(common) and not structural_issues and not never_matched
        earliest = common[0][0] if common else None

        uploaded_lines_matchable = all(v.matched for v in line_verdicts) and not (
            extra_line_nos or upload.duplicate_line_nos or upload.malformed
        )
        no_common_position = (
            not common and bool(line_verdicts) and uploaded_lines_matchable
        )

        return ReconcileResult(
            publish_no=publish_no,
            cutoff=cutoff,
            post_publication_withdrawals=timeline.M,
            recomputable=recomputable,
            earliest_position=earliest,
            earliest_label=timeline.label(earliest) if earliest is not None else None,
            common_intervals=common,
            common_labels=[
                timeline.describe_interval(lo, hi) for lo, hi in common
            ],
            duplicate_line_nos=list(upload.duplicate_line_nos),
            extra_line_nos=extra_line_nos,
            malformed_rows=list(upload.malformed),
            never_matched=never_matched,
            blocking_unuploaded=blocking_unuploaded,
            no_common_position=no_common_position,
            line_verdicts=line_verdicts,
            total_entry_lines=total_entries,
            uploaded_line_count=len(upload.rows),
        )
    finally:
        if own_conn:
            conn.close()
