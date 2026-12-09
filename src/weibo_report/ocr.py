"""Dual-engine OCR assessment for image-only posts.

RapidOCR runs in a real Python 3.14 process because its wheels are only
available there; the project itself stays on 3.12. The runner is a plain
subprocess so the OCR packages never have to live in the main environment,
and a missing runner simply leaves the post for manual inspection.
"""

import json
import subprocess
import sys
from dataclasses import dataclass, field

@dataclass(frozen=True)
class OcrBox:
    text: str
    score: float | None = None

    def __iter__(self):
        yield self.text
        yield self.score


@dataclass(frozen=True)
class OcrResult:
    boxes: tuple = ()
    windows_lines: tuple = ()
    min_score: float | None = None
    n_boxes: int = 0
    error: str | None = None


@dataclass(frozen=True)
class OcrAssessment:
    verdict: str
    passed: bool
    needs_manual_review: bool
    hit_words: tuple = field(default_factory=tuple)
    min_score: float | None = None
    n_boxes: int = 0
    agree: bool = False
    engine: str = "RapidOCR+Windows"


PASS_MIN_SCORE = 0.80
LOW_MIN_SCORE = 0.60


def _normalize(text):
    return "".join(str(text or "").split())


def _box_parts(box):
    if isinstance(box, dict):
        return str(box.get("text") or ""), box.get("score")
    text = getattr(box, "text", None)
    if text is not None:
        return str(text), getattr(box, "score", None)
    return str(box[0]), box[1]


def assess_ocr(result):
    """Apply the calibrated dual-evidence gate.

    A pass needs both a high RapidOCR score on a keyword box and the same
    word read by Windows. Anything less keeps the hit visible but caps it
    as manual review instead of letting score alone promote it.
    """
    boxes = list(result.boxes or ())
    windows = tuple(_normalize(line) for line in (result.windows_lines or ()))
    windows_text = "".join(windows)
    return _assess(boxes, windows, windows_text, result)


def _assess(boxes, windows, windows_text, result):
    if result.error or not boxes:
        return OcrAssessment("manual", False, True, (), result.min_score, result.n_boxes or len(boxes), False)
    parsed = []
    for box in boxes:
        text, score = _box_parts(box)
        try:
            value = float(score) if score is not None else None
        except (TypeError, ValueError):
            value = None
        parsed.append((text, value))
    hit_scores = [score for text, score in parsed if score is not None]
    min_score = result.min_score
    if min_score is None and hit_scores:
        min_score = min(hit_scores)
    words = tuple(text for text, _score in parsed if text)
    agree = bool(words and windows_text and all(_normalize(word) in windows_text for word in words))
    top_hit = max((score for _text, score in parsed if score is not None), default=None)
    if top_hit is None:
        return OcrAssessment("manual", False, True, words, min_score, len(boxes), False)
    if top_hit < LOW_MIN_SCORE or not windows_text:
        return OcrAssessment("manual", False, True, words, min_score, len(boxes), agree)
    if top_hit >= PASS_MIN_SCORE and agree:
        return OcrAssessment("pass", True, False, words, min_score, len(boxes), True)
    return OcrAssessment("capped", False, True, words, min_score, len(boxes), agree)


def run_ocr(image_path, *, python="py", version="-3.14", timeout=30, runner=None):
    """Run the OCR helper in the 3.14 interpreter and return an OcrResult."""
    if runner is None:
        runner = _subprocess_runner
    result = runner(image_path, python=python, version=version, timeout=timeout)
    boxes = []
    for item in result.get("boxes", []) or []:
        try:
            boxes.append(OcrBox(item["text"], float(item["score"])))
        except Exception:
            continue
    return OcrResult(
        boxes=tuple(boxes),
        windows_lines=tuple(result.get("windows_lines", []) or ()),
        min_score=result.get("min_score"),
        n_boxes=int(result.get("n_boxes", len(boxes))),
        error=result.get("error"),
    )


def _subprocess_runner(image_path, *, python, version, timeout):
    script_lines = [
        "import json,sys,asyncio;",
        "from rapidocr_onnxruntime import RapidOCR;",
        "engine=RapidOCR();",
        "out,_=engine(sys.argv[1]);",
        "boxes=[{'text':str(item[1]),'score':float(item[2])} for item in (out or [])];",
        "async def win(path):",
        "    from winrt.windows.graphics.imaging import BitmapDecoder;",
        "    from winrt.windows.globalization import Language;",
        "    from winrt.windows.media.ocr import OcrEngine;",
        "    from winrt.windows.storage import FileAccessMode, StorageFile;",
        "    eng=OcrEngine.try_create_from_language(Language('zh-Hans-CN'));",
        "    if eng is None: return []",
        "    handle=await StorageFile.get_file_from_path_async(str(path));",
        "    stream=await handle.open_async(FileAccessMode.READ);",
        "    dec=await BitmapDecoder.create_async(stream);",
        "    bmp=await dec.get_software_bitmap_async();",
        "    res=await eng.recognize_async(bmp);",
        "    return [ln.text for ln in res.lines];",
        "try:",
        "    win_lines=asyncio.run(win(sys.argv[1]))",
        "except Exception:",
        "    win_lines=[];",
        "scores=[b['score'] for b in boxes];",
        "print(json.dumps({'boxes':boxes,'windows_lines':win_lines,'min_score':min(scores) if scores else None,'n_boxes':len(boxes)},ensure_ascii=False))"
    ]
    script = chr(10).join(script_lines)
    completed = subprocess.run(
        [python, version, "-c", script, str(image_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        return {"error": (completed.stderr or "OCR runner failed")[-500:]}
    try:
        lines = [line for line in completed.stdout.splitlines() if line.strip()]
        return json.loads(lines[-1]) if lines else {"error": "empty OCR output"}
    except ValueError as error:
        return {"error": f"bad OCR output: {error}"}


def _windows_lines(path):
    try:
        from winrt.windows.graphics.imaging import BitmapDecoder
        from winrt.windows.globalization import Language
        from winrt.windows.media.ocr import OcrEngine
        from winrt.windows.storage import FileAccessMode, StorageFile
    except Exception:
        return ()
    import asyncio

    async def read():
        engine = OcrEngine.try_create_from_language(Language("zh-Hans-CN"))
        if engine is None:
            return ()
        handle = await StorageFile.get_file_from_path_async(str(path))
        stream = await handle.open_async(FileAccessMode.READ)
        decoder = await BitmapDecoder.create_async(stream)
        bitmap = await decoder.get_software_bitmap_async()
        result = await engine.recognize_async(bitmap)
        return tuple(line.text for line in result.lines)

    try:
        return asyncio.run(read())
    except Exception:
        return ()
