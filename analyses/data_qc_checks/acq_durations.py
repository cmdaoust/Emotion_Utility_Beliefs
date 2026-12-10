#!/usr/bin/env python3
"""
acq_durations.py
-----------------------------------------------------------------------------
Recording duration of every BIOPAC AcqKnowledge (.acq) file in a folder,
paired per participant (untrimmed vs trimmed), with mean / min / max.

Participant ID = filename text before the first underscore.
Version        = detected from the filename text AFTER the participant ID:
                 contains "untrim" -> untrimmed, else contains "trim" ->
                 trimmed (case-insensitive). "untrim" is checked first
                 because "untrimmed" also contains "trim".
Duration       = samples / sampling rate, per channel. The file duration is
                 the longest channel (channels can be sampled at different
                 rates; downsampled channels can be a fraction of a second
                 shorter because of rounding).

Only file headers are read (bioread.read_headers), so it is fast even for
large recordings.

SETUP (once)
    pip install bioread pandas

HOW TO RUN
    python acq_durations.py "/path/to/acq/folder"
    python acq_durations.py "/path/to/acq/folder" --out "/path/to/output"

    Options:
      --out DIR                 where to write the CSVs (default: acq folder)
      --recursive               also search sub-folders
      --untrimmed-regex REGEX   default "untrim"
      --trimmed-regex REGEX     default "trim"
      --unlabelled-as untrimmed|trimmed
                                use this if one version has no label in its
                                filename (e.g. P01_task.acq next to
                                P01_task_trimmed.acq). Without it, unlabelled
                                files are flagged and left out of the stats.

OUTPUT (printed, and saved as CSV)
    acq_durations_per_file.csv         one row per file, incl. errors/notes
    acq_durations_per_participant.csv  wide: untrimmed vs trimmed + flags
    acq_durations_summary.csv          n, mean, sd, min, max per version
-----------------------------------------------------------------------------
"""

import argparse
import re
import sys
from pathlib import Path

import pandas as pd

try:
    import bioread
except ImportError:
    sys.exit("Python package 'bioread' not found. Install it with:\n"
             "    pip install bioread")


# ---- Helpers ----------------------------------------------------------------
def participant_id(filename: str) -> str:
    return Path(filename).stem.split("_", 1)[0]


def classify_version(filename, untrimmed_re, trimmed_re, unlabelled_as):
    # Only look after the participant ID, so an ID can't trigger a match.
    stem = Path(filename).stem
    rest = stem.split("_", 1)[1] if "_" in stem else ""
    if re.search(untrimmed_re, rest, flags=re.IGNORECASE):
        return "untrimmed"
    if re.search(trimmed_re, rest, flags=re.IGNORECASE):
        return "trimmed"
    return unlabelled_as  # None unless set


def read_acq_duration(path: Path) -> dict:
    """Read one file's headers. Never raises: an unreadable file gets NaN
    durations and the error message in `note`."""
    out = dict(n_channels=None, base_rate_hz=None, channel_rates_hz=None,
               duration_s=float("nan"), channel_spread_s=float("nan"),
               note=None)
    try:
        reader = getattr(bioread, "read_headers", bioread.read_file)
        acq = reader(str(path))
        chans = list(acq.channels)
        if not chans:
            raise ValueError("file has no channels")

        rates = [float(c.samples_per_second) for c in chans]
        counts = [float(c.point_count) for c in chans]
        durs = [n / r for n, r in zip(counts, rates) if r > 0]
        if not durs:
            raise ValueError("no channel has a valid sampling rate")

        spread = max(durs) - min(durs)
        # Allow one sample of the slowest channel (+ 0.1 s) for rounding.
        tolerance = 1 / min(r for r in rates if r > 0) + 0.1
        notes = []
        if max(durs) == 0:
            notes.append("file contains 0 samples")
        if spread > tolerance:
            notes.append(f"channel durations differ by {spread:.2f} s")

        out.update(
            n_channels=len(chans),
            base_rate_hz=float(acq.samples_per_second),
            channel_rates_hz="; ".join(
                f"{r:g}" for r in sorted(set(rates), reverse=True)),
            duration_s=max(durs),
            channel_spread_s=spread,
            note="; ".join(notes) or None,
        )
    except Exception as e:  # noqa: BLE001 - report any failure, keep going
        out["note"] = f"UNREADABLE: {type(e).__name__}: {e}"
    return out


def add_note(existing, new):
    if not new:
        return existing
    return new if not existing else f"{existing}; {new}"


# ---- Main ---------------------------------------------------------------------
def summarise_acq_durations(acq_dir, out_dir=None, recursive=False,
                            untrimmed_re="untrim", trimmed_re="trim",
                            unlabelled_as=None):
    acq_dir = Path(acq_dir).expanduser()
    out_dir = Path(out_dir).expanduser() if out_dir else acq_dir
    if not acq_dir.is_dir():
        sys.exit(f"Folder not found: {acq_dir}")

    pattern = "**/*" if recursive else "*"
    files = sorted(p for p in acq_dir.glob(pattern)
                   if p.is_file() and p.suffix.lower() == ".acq")
    if not files:
        sys.exit(f"No .acq files in: {acq_dir}")
    print(f"Found {len(files)} .acq file(s). Reading headers...")

    # Per-file table ------------------------------------------------------------
    rows = []
    for p in files:
        info = read_acq_duration(p)
        note = info.pop("note")
        if "_" not in p.stem:
            note = add_note(note, "no underscore in filename")
        version = classify_version(p.name, untrimmed_re, trimmed_re,
                                   unlabelled_as)
        if version is None:
            note = add_note(
                note, "could not tell trimmed/untrimmed from filename")
        rows.append(dict(participant_id=participant_id(p.name),
                         version=version, file=p.name, **info,
                         note=note, path=str(p)))
    per_file = pd.DataFrame(rows)
    per_file["n_channels"] = per_file["n_channels"].astype("Int64")
    per_file.insert(4, "duration_min", per_file["duration_s"] / 60)

    # Flag more than one file of the same version for a participant.
    counts = per_file.groupby(["participant_id", "version"])["file"] \
        .transform("count")
    for i in per_file.index[(counts > 1) & per_file["version"].notna()]:
        per_file.at[i, "note"] = add_note(
            per_file.at[i, "note"],
            f"{int(counts[i])} {per_file.at[i, 'version']} files "
            "for this participant")
    per_file = per_file.sort_values(["participant_id", "version", "file"],
                                    na_position="last", ignore_index=True)

    # Wide per-participant table --------------------------------------------------
    # Duplicated participant/version combos are left blank (not silently
    # picked) and flagged.
    classified = per_file[per_file["version"].notna()]
    unique = classified[~classified.duplicated(
        ["participant_id", "version"], keep=False)]
    wide = unique.pivot(index="participant_id", columns="version",
                        values="duration_s")
    ids = sorted(per_file["participant_id"].unique())
    wide = wide.reindex(index=ids, columns=["untrimmed", "trimmed"])
    wide.columns = ["untrimmed_s", "trimmed_s"]
    wide.index.name = "participant_id"
    wide = wide.reset_index()

    wide["untrimmed_min"] = wide["untrimmed_s"] / 60
    wide["trimmed_min"] = wide["trimmed_s"] / 60
    wide["removed_by_trim_s"] = wide["untrimmed_s"] - wide["trimmed_s"]

    issues = (per_file.dropna(subset=["note"])
              .groupby("participant_id")["note"]
              .agg(lambda s: " | ".join(dict.fromkeys(s))))
    wide["file_issues"] = wide["participant_id"].map(issues)

    has = classified.groupby("participant_id")["version"].agg(set)

    def flag(row):
        v = has.get(row["participant_id"], set())
        if not v:
            return "no classifiable file"
        if "untrimmed" not in v:
            return "MISSING untrimmed file"
        if "trimmed" not in v:
            return "MISSING trimmed file"
        if pd.notna(row["file_issues"]):
            return "check file_issues"
        if row["removed_by_trim_s"] < 0:
            return "trimmed is LONGER than untrimmed"
        return "ok"

    wide["flag"] = wide.apply(flag, axis=1)
    per_participant = wide[["participant_id", "untrimmed_s", "trimmed_s",
                            "untrimmed_min", "trimmed_min",
                            "removed_by_trim_s", "flag", "file_issues"]]

    # Summary (one row per version) -----------------------------------------------
    long = per_participant.rename(columns={
        "untrimmed_s": "untrimmed", "trimmed_s": "trimmed",
        "removed_by_trim_s": "removed_by_trim"})
    summary = (long[["untrimmed", "trimmed", "removed_by_trim"]]
               .agg(["count", "mean", "std", "min", "max"]).T)
    summary.columns = ["n", "mean_s", "sd_s", "min_s", "max_s"]
    summary["n"] = summary["n"].astype(int)
    for c in ["mean", "sd", "min", "max"]:
        summary[f"{c}_min"] = summary[f"{c}_s"] / 60
    summary.index.name = "version"
    summary = summary.reset_index()

    # Save and print ----------------------------------------------------------------
    out_dir.mkdir(parents=True, exist_ok=True)
    per_file.to_csv(out_dir / "acq_durations_per_file.csv", index=False)
    per_participant.to_csv(out_dir / "acq_durations_per_participant.csv",
                           index=False)
    summary.to_csv(out_dir / "acq_durations_summary.csv", index=False)

    with pd.option_context("display.width", 200,
                           "display.max_columns", None,
                           "display.max_rows", None):
        print("\n== Per participant ==")
        print(per_participant.drop(columns=["removed_by_trim_s",
                                            "file_issues"])
              .round(2).to_string(index=False))
        print("\n== Summary ==")
        print(summary.round(2).to_string(index=False))

    n_flagged = int((per_participant["flag"] != "ok").sum())
    if n_flagged:
        print(f"\n{n_flagged} participant(s) flagged. See `flag` and "
              f"`file_issues` in "
              f"{out_dir / 'acq_durations_per_participant.csv'}")
    print(f"\nCSV files written to: {out_dir.resolve()}")
    return per_file, per_participant, summary


def main():
    ap = argparse.ArgumentParser(
        description="Recording durations of .acq files, untrimmed vs "
                    "trimmed, per participant.")
    ap.add_argument("acq_dir", help="folder containing the .acq files")
    ap.add_argument("--out", default=None,
                    help="output folder for CSVs (default: acq_dir)")
    ap.add_argument("--recursive", action="store_true",
                    help="also search sub-folders")
    ap.add_argument("--untrimmed-regex", default="untrim")
    ap.add_argument("--trimmed-regex", default="trim")
    ap.add_argument("--unlabelled-as", choices=["untrimmed", "trimmed"],
                    default=None)
    a = ap.parse_args()
    summarise_acq_durations(a.acq_dir, a.out, a.recursive,
                            a.untrimmed_regex, a.trimmed_regex,
                            a.unlabelled_as)


if __name__ == "__main__":
    main()
