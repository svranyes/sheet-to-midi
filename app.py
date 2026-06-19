import os
import sys
import uuid
import shutil
import subprocess
import threading
import traceback
import time
from pathlib import Path
from flask import Flask, render_template, request, jsonify, send_file

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024  # 50 MB

BASE_DIR = Path(__file__).parent
UPLOAD_DIR = BASE_DIR / "uploads"
OUTPUT_DIR = BASE_DIR / "outputs"
ALLOWED_EXTS = {".png", ".jpg", ".jpeg", ".pdf"}

jobs: dict[str, dict] = {}

AUDIVERIS = "/Applications/Audiveris.app/Contents/MacOS/Audiveris"


def _fail(job: dict, step: str, exc: Exception, extra: str = ""):
    tb = traceback.format_exc()
    msg = f"[{step}] {type(exc).__name__}: {exc}"
    if extra:
        msg += f"\n\n{extra}"
    msg += f"\n\nTraceback:\n{tb}"
    job["status"] = "error"
    job["error"] = msg
    print(msg, flush=True)


def _run_job(job_id: str, input_path: Path):
    job = jobs[job_id]
    out_dir = OUTPUT_DIR / job_id
    out_dir.mkdir(parents=True, exist_ok=True)

    # --- Step 1: Collect input pages ---
    try:
        if input_path.suffix.lower() == ".pdf":
            job["status"] = "Converting PDF pages to images…"
            from pdf2image import convert_from_path
            pages = convert_from_path(str(input_path), dpi=300)
            image_paths = []
            for i, page in enumerate(pages):
                p = out_dir / f"page_{i+1}.png"
                page.save(str(p))
                image_paths.append(p)
        else:
            image_paths = [input_path]
    except Exception as exc:
        _fail(job, "PDF→image", exc)
        return

    # --- Step 2: Run Audiveris on each page ---
    # Each page may produce multiple MXL files (movements); collect all of them.
    xml_paths = []
    for i, img_path in enumerate(image_paths):
        job["status"] = f"Recognising page {i+1} of {len(image_paths)}…"
        page_out = out_dir / f"page_{i+1}"
        page_out.mkdir(parents=True, exist_ok=True)
        for attempt in range(1, 3):  # retry once on timeout (JVM cold-start hang)
            try:
                result = subprocess.run(
                    [AUDIVERIS, "-batch", "-export", "-output", str(page_out), str(img_path)],
                    capture_output=True, text=True, timeout=600,
                )
                candidates = sorted(
                    list(page_out.glob("*.mxl")) +
                    list(page_out.glob("*.musicxml")) +
                    list(page_out.glob("*.xml"))
                )
                if not candidates:
                    stderr_tail = result.stderr[-1500:] if result.stderr else "(no stderr)"
                    raise FileNotFoundError(
                        f"Audiveris produced no output.\nReturn code: {result.returncode}\n{stderr_tail}"
                    )
                xml_paths.extend(candidates)
                break
            except subprocess.TimeoutExpired:
                if attempt == 2:
                    _fail(job, f"Audiveris page {i+1}", TimeoutError(f"Audiveris timed out twice on page {i+1}"))
                    return
                job["status"] = f"Page {i+1} timed out, retrying…"
            except Exception as exc:
                _fail(job, f"Audiveris page {i+1}", exc)
                return

    # --- Step 3: Parse and merge all MXL files ---
    job["status"] = "Parsing score…"
    try:
        import music21
        import copy

        scores = []
        for x in xml_paths:
            try:
                scores.append(music21.converter.parse(str(x)))
            except Exception as exc:
                raise RuntimeError(f"Failed to parse {x.name}: {exc}") from exc

        if len(scores) == 1:
            score = scores[0]
        else:
            score = scores[0]
            page_offset = score.duration.quarterLength
            for extra in scores[1:]:
                for part_idx, extra_part in enumerate(extra.parts):
                    if part_idx >= len(score.parts):
                        continue
                    target = score.parts[part_idx]
                    for el in extra_part.flat.notesAndRests:
                        new_el = copy.deepcopy(el)
                        new_el.activeSite = None
                        target.insert(page_offset + el.offset, new_el)
                page_offset += extra.duration.quarterLength
    except Exception as exc:
        _fail(job, "Score parsing", exc)
        return

    # --- Step 4: Write notes markdown ---
    job["status"] = "Extracting notes…"
    try:
        safe_stem = job.get("safe_stem", job_id)
        md_path = UPLOAD_DIR / f"{safe_stem}.md"
        lines = [f"# Detected Notes: {safe_stem}\n"]
        for part_idx, part in enumerate(score.parts):
            part_name = part.partName or f"Part {part_idx + 1}"
            lines.append(f"\n## {part_name}\n")
            lines.append("| Measure | Beat | Note | Duration | Octave |")
            lines.append("|---------|------|------|----------|--------|")
            for el in part.flat.notesAndRests:
                measure = el.measureNumber or "?"
                beat = round(float(el.beat), 2) if el.beat else "?"
                dur = el.duration.type
                if el.isRest:
                    lines.append(f"| {measure} | {beat} | Rest | {dur} | — |")
                elif el.isChord:
                    pitches = " + ".join(p.nameWithOctave for p in el.pitches)
                    octaves = " + ".join(str(p.octave) for p in el.pitches)
                    lines.append(f"| {measure} | {beat} | {pitches} | {dur} | {octaves} |")
                else:
                    lines.append(f"| {measure} | {beat} | {el.pitch.name} | {dur} | {el.pitch.octave} |")
        md_path.write_text("\n".join(lines))
        job["md_path"] = md_path.name
    except Exception as exc:
        _fail(job, "Notes markdown", exc)
        return

    # --- Step 5: MusicXML → MIDI ---
    job["status"] = "Converting to MIDI…"
    try:
        midi_path = UPLOAD_DIR / f"{safe_stem}.mid"
        score.write("midi", fp=str(midi_path))
    except Exception as exc:
        _fail(job, "MIDI export", exc)
        return

    # --- Done ---
    elapsed = time.time() - job["started_at"]
    try:
        duration = score.seconds
        if not duration or duration != duration:
            tempos = score.flat.getElementsByClass("MetronomeMark")
            bpm = tempos[0].number if tempos else 72
            duration = score.duration.quarterLength / bpm * 60
        duration = round(duration)
    except Exception:
        duration = None

    job["status"] = "done"
    job["midi"] = str(midi_path)
    job["filename"] = midi_path.name
    job["elapsed"] = round(elapsed)
    job["duration"] = duration


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/convert", methods=["POST"])
def convert():
    if "file" not in request.files:
        return jsonify(error="No file uploaded"), 400

    f = request.files["file"]
    original_path = Path(f.filename)
    suffix = original_path.suffix.lower()
    if suffix not in ALLOWED_EXTS:
        return jsonify(error=f"Unsupported file type '{suffix}'. Use PNG, JPG, or PDF."), 400

    safe_stem = Path(original_path.name).stem
    safe_stem = "".join(c for c in safe_stem if c.isalnum() or c in "-_ ()") or "upload"

    job_id = str(uuid.uuid4())
    upload_path = UPLOAD_DIR / f"{job_id}{suffix}"
    UPLOAD_DIR.mkdir(exist_ok=True)
    f.save(str(upload_path))

    jobs[job_id] = {"status": "Queued…", "midi": None, "error": None, "started_at": time.time(), "safe_stem": safe_stem}
    threading.Thread(target=_run_job, args=(job_id, upload_path), daemon=True).start()

    return jsonify(job_id=job_id)


@app.route("/status/<job_id>")
def status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify(error="Unknown job"), 404
    return jsonify(
        status=job["status"],
        filename=job.get("filename"),
        error=job.get("error"),
        elapsed=job.get("elapsed"),
        duration=job.get("duration"),
        midi_path=job.get("filename"),
        md_path=job.get("md_path"),
    )


@app.route("/notes/<job_id>")
def notes(job_id):
    job = jobs.get(job_id)
    if not job or not job.get("md_path"):
        return "Not ready", 404
    return send_file(
        UPLOAD_DIR / job["md_path"],
        as_attachment=True,
        download_name=job["md_path"],
        mimetype="text/markdown",
    )


@app.route("/download/<job_id>")
def download(job_id):
    job = jobs.get(job_id)
    if not job or not job.get("midi"):
        return "Not ready", 404
    return send_file(
        job["midi"],
        as_attachment=True,
        download_name=job["filename"],
        mimetype="audio/midi",
    )


if __name__ == "__main__":
    print("Sheet Music → MIDI converter running at http://localhost:5050")
    app.run(host="0.0.0.0", port=5050, debug=False)
