"""Check all word boxes against each other, fills, and buffered PDF paths."""

import os
import re
import shutil
import subprocess
from itertools import combinations
from pathlib import Path

import fitz
from shapely.geometry import LineString, Polygon, box
from shapely.ops import unary_union

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[1] / "runs/scheduling_gym"
MM = 72 / 25.4


def geometry(drawing: dict):
    lines = []
    for segment in drawing["items"]:
        cmd, *p = segment
        if cmd == "re":
            lines.append(box(*p[0]).exterior)
        elif cmd == "l":
            lines.append(LineString(p))
        elif cmd == "c":

            def point(t):
                return tuple(
                    sum(
                        weight * pt[axis]
                        for pt, weight in zip(
                            p, ((1 - t) ** 3, 3 * (1 - t) ** 2 * t, 3 * (1 - t) * t * t, t**3)
                        )
                    )
                    for axis in (0, 1)
                )

            lines.append(LineString([point(i / 64) for i in range(65)]))
        else:
            raise ValueError(cmd)
    coords = [xy for line in lines for xy in line.coords]
    if drawing.get("closePath"):
        lines.append(LineString([coords[-1], coords[0]]))
    elements = []
    if drawing["fill"] is not None:
        elements.append(Polygon(coords).buffer(0))
    if drawing.get("width"):
        elements.append(unary_union(lines).buffer(drawing["width"] / 2))
    return unary_union(elements)


def compile_slide() -> None:
    work = OUT / "tex"
    work.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, TEXINPUTS=f"{HERE}//:")
    # Initialize Beamer's auxiliary navigation files before measuring the two passes.
    passes = (
        ("warmup", "pass1", "pass2") if not (work / "slides.aux").exists() else ("pass1", "pass2")
    )
    for name in passes:
        with (work / f"{name}.txt").open("w") as log:
            subprocess.run(
                ["pdflatex", "-interaction=nonstopmode", "-halt-on-error", "slides.tex"],
                env=env,
                cwd=work,
                stdout=log,
                stderr=subprocess.STDOUT,
                check=True,
            )
    shutil.copyfile(work / "slides.pdf", HERE / "slides.pdf")


def main() -> None:
    compile_slide()
    doc = fitz.open(HERE / "slides.pdf")
    assert len(doc) == 1
    page = doc[0]
    preview = OUT / "previews_01"
    preview.mkdir(parents=True, exist_ok=True)
    page.get_pixmap(dpi=150).save(preview / "slide-1.png")
    frame = box(*page.rect)
    words = [(word[4], box(*word[:4])) for word in page.get_text("words")]
    drawings = [
        geometry(d)
        for d in page.get_drawings()
        if not (d["rect"] == page.rect and d["fill"] == (1, 1, 1) and d["type"] == "f")
    ]
    collisions = [(a, b) for (a, x), (b, y) in combinations(words, 2) if x.intersection(y).area > 0]
    gaps = sorted((x.distance(y) / MM, a, i) for a, x in words for i, y in enumerate(drawings))
    outside = sum(not frame.covers(x) for x in [*(x for _, x in words), *drawings])
    images = len(page.get_image_info())
    banned = len(re.findall("Light-?HLS", page.get_text(), re.I))
    touches = sum(d == 0 for d, _, _ in gaps)
    logs = [(OUT / "tex" / f"pass{i}.txt").read_text() for i in (1, 2)]
    counts = {
        key: sum(len(re.findall(key, log, re.I)) for log in logs)
        for key in ("error", "warning", "overfull", "underfull")
    }
    passed = not (
        any(counts.values()) or outside or images or collisions or banned or gaps[0][0] < 0.50
    )
    report = [
        "PASS" if passed else "FAIL",
        "pages=1",
        f"images={images}",
        f"outside={outside}",
        f"text_text={len(collisions)}",
        f"text_vector={touches}",
        f"minimum_word_to_vector_mm={gaps[0][0]:.5f}",
        f"forbidden_names={banned}",
        f"words={len(words)}",
        f"vectors={len(drawings)}",
        "pdflatex_passes=2",
        *(f"{k}={v}" for k, v in counts.items()),
    ]
    text = "\n".join(report) + "\n"
    print(text)
    (OUT / "qa_slide_01.txt").write_text(text)
    if not passed:
        print(collisions[:10], gaps[:12])
        raise SystemExit(1)


if __name__ == "__main__":
    main()
