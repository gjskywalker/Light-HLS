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
    # Refresh Beamer's navigation files even if a previous deck had a different page count.
    for name in ("warmup", "pass1", "pass2"):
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


def measure(page: fitz.Page, preview: Path) -> dict:
    page.get_pixmap(dpi=150).save(preview / f"slide-{page.number + 1}.png")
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
    if collisions or gaps[0][0] < 0.50:
        print(f"Page {page.number + 1}", collisions[:10], gaps[:12])
    return dict(
        images=images,
        outside=outside,
        text_text=len(collisions),
        text_vector=touches,
        forbidden_names=banned,
        words=len(words),
        vectors=len(drawings),
        minimum_word_to_vector_mm=gaps[0][0],
    )


def main() -> None:
    compile_slide()
    preview = OUT / "previews"
    preview.mkdir(parents=True, exist_ok=True)
    with fitz.open(HERE / "slides.pdf") as doc:
        pages = [measure(page, preview) for page in doc]
    logs = [(OUT / "tex" / f"pass{i}.txt").read_text() for i in (1, 2)]
    counts = {
        key: sum(len(re.findall(key, log, re.I)) for log in logs)
        for key in ("error", "warning", "overfull", "underfull")
    }
    issues = ("images", "outside", "text_text", "text_vector", "forbidden_names")
    totals = {k: sum(page[k] for page in pages) for k in (*issues, "words", "vectors")}
    gap = "minimum_word_to_vector_mm"
    minimum = min(page[gap] for page in pages)
    passed = len(pages) == 2 and minimum >= 0.50 and not any(counts.values())
    passed &= not any(totals[k] for k in issues)
    report = [
        "PASS" if passed else "FAIL",
        f"pages={len(pages)}",
        *(f"{k}={v}" for k, v in totals.items()),
        f"{gap}={minimum:.5f}",
        "pdflatex_passes=2",
        *(f"{k}={v}" for k, v in counts.items()),
    ]
    for i, page in enumerate(pages, 1):
        status = "PASS" if page[gap] >= 0.50 and not any(page[k] for k in issues) else "FAIL"
        report.append(f"page={i} {status} {gap}={page[gap]:.5f}")
    text = "\n".join(report) + "\n"
    print(text)
    (OUT / "qa_slides.txt").write_text(text)
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
