#!/usr/bin/env python3
"""
Post-change smoke test: submit the reference PDF and validate the MIDI output.
Usage: python3 test.py [path/to/sheet.pdf]
"""
import sys
import time
import json
import urllib.request
import urllib.parse
import mimetypes
import uuid
from pathlib import Path

BASE = "http://localhost:5050"
DEFAULT_PDF = Path(__file__).parent / "uploads" / "1b7d62a5-bab6-480b-94ba-66c6dfdf4010.pdf"

def post_file(pdf_path: Path) -> str:
    boundary = uuid.uuid4().hex
    with open(pdf_path, "rb") as f:
        file_data = f.read()
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{pdf_path.name}"\r\n'
        f"Content-Type: application/pdf\r\n\r\n"
    ).encode() + file_data + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        f"{BASE}/convert",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    resp = json.loads(urllib.request.urlopen(req).read())
    return resp["job_id"]

def poll(job_id: str, timeout: int = 3600) -> dict:
    deadline = time.time() + timeout
    last_status = ""
    while time.time() < deadline:
        data = json.loads(urllib.request.urlopen(f"{BASE}/status/{job_id}").read())
        if data["status"] != last_status:
            print(f"  [{time.strftime('%H:%M:%S')}] {data['status']}")
            last_status = data["status"]
        if data["status"] in ("done", "error"):
            return data
        time.sleep(5)
    raise TimeoutError("Job did not complete within timeout")

def validate_midi(job_id: str, data: dict) -> list[str]:
    issues = []
    try:
        import music21
        midi_url = f"{BASE}/download/{job_id}"
        midi_bytes = urllib.request.urlopen(midi_url).read()
        tmp = Path("/tmp/test_output.mid")
        tmp.write_bytes(midi_bytes)
        score = music21.converter.parse(str(tmp))

        notes = list(score.flat.notes)
        note_count = len(notes)
        duration_secs = score.seconds
        if not duration_secs or duration_secs != duration_secs:
            tempos = score.flat.getElementsByClass("MetronomeMark")
            bpm = tempos[0].number if tempos else 72
            duration_secs = score.duration.quarterLength / bpm * 60

        print(f"\n  Notes detected : {note_count}")
        print(f"  Duration       : {round(duration_secs)}s ({round(duration_secs/60, 1)} min)")
        print(f"  Parts          : {len(score.parts)}")

        if note_count < 50:
            issues.append(f"Too few notes ({note_count}) — conversion likely incomplete")
        if duration_secs < 30:
            issues.append(f"Duration too short ({round(duration_secs)}s) — possibly truncated")
        if duration_secs > 0 and note_count / duration_secs < 0.5:
            issues.append(f"Very low note density ({note_count/duration_secs:.1f} notes/sec) — may have large gaps")
        if len(score.parts) == 0:
            issues.append("No parts found in MIDI")

        # Check pitch range is piano-plausible (A0=21 to C8=108)
        pitches = [n.pitch.midi for n in score.flat.notes if hasattr(n, 'pitch')]
        if pitches:
            lo, hi = min(pitches), max(pitches)
            print(f"  Pitch range    : MIDI {lo}–{hi}")
            if lo < 21 or hi > 108:
                issues.append(f"Pitch range {lo}–{hi} outside piano range (21–108)")

    except Exception as e:
        issues.append(f"MIDI validation error: {e}")

    return issues

def main():
    pdf = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_PDF
    if not pdf.exists():
        print(f"ERROR: PDF not found: {pdf}")
        sys.exit(1)

    print(f"Submitting: {pdf.name}")
    job_id = post_file(pdf)
    print(f"Job ID: {job_id}")

    data = poll(job_id)

    if data["status"] == "error":
        print(f"\nFAIL — conversion error:\n{data['error'][-600:]}")
        sys.exit(1)

    print(f"\nConversion time: {data.get('elapsed')}s")
    issues = validate_midi(job_id, data)

    if issues:
        print("\nWARNINGS:")
        for issue in issues:
            print(f"  ⚠  {issue}")
        sys.exit(1)
    else:
        print("\nPASS — MIDI looks valid")

if __name__ == "__main__":
    main()
