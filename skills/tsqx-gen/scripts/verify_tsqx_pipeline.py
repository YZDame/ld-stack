#!/usr/bin/env python3
"""
Compile and verify one or more TSQX files through the local tsqx -> asy -> pdf (+ PNG) pipeline.

Supports zero-boilerplate CSS-like ldgeo.asy theme injection, standalone ASY export,
in-process tsqx.transpile() fast path, parallel batch verification (-j/--jobs),
SHA256 PDF caching, PDF bounding-box sanity checks, and optional PNG rendering.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import os
import re
import shlex
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

SKILL_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LDGEO = SKILL_ROOT / "assets" / "ldgeo.asy"
DEFAULT_TSQX_CMD = "python3 -m tsqx"

VALID_THEMES = ("none", "classic", "print", "flexoki", "colormath", "slides")
SCALE_SIZES = {
    "compact": "5.5cm",
    "standard": "7.5cm",
    "wide": "11.5cm",
}

SEMANTIC_TOKEN_RE = re.compile(
    r"(?:/\s*[^#\n]*\b(?:given|aux|aux2|key|accent|circ|circ2|mark|fill1|fill2|fillkey)\b)"
    r"|\b(?:otherPt|other|perpPt|paraPt|bisectorPt|extBisectorPt|tangentPt|tangentPtR|"
    r"rightanglemark|anglemark|pathtick|radicalAxis|"
    r"check_perp|check_parallel|check_collinear|check_cyclic|check_on_circle|check_equal_dist)\b"
)
PDFINFO_PAGE_SIZE_RE = re.compile(r"Page size:\s*([0-9.]+)\s*x\s*([0-9.]+)\s*pts")


def run(
    cmd: list[str],
    *,
    stdin_path: Path | None = None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    if stdin_path is None:
        return subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=True, check=False)
    with stdin_path.open("r", encoding="utf-8") as fh:
        return subprocess.run(cmd, stdin=fh, cwd=cwd, env=env, text=True, capture_output=True, check=False)


_ORIGINAL_RUN = run


def uses_ldgeo_features(source_text: str) -> bool:
    return bool(SEMANTIC_TOKEN_RE.search(source_text))


def inline_ldgeo_into_asy(asy_source: str, ldgeo_path: Path, theme: str) -> str:
    ldgeo_code = ldgeo_path.read_text(encoding="utf-8").strip()
    ldgeo_code = re.sub(
        r"applytheme\(_ldgeo_init_theme\(\)\);",
        f'applytheme("{theme}");',
        ldgeo_code,
    )
    block = (
        f"\n// --- Begin inlined ldgeo.asy (theme: {theme}) ---\n"
        f"{ldgeo_code}\n"
        f"// --- End inlined ldgeo.asy ---\n"
    )
    size_match = re.search(r"^size\([^)]*\);\s*$", asy_source, flags=re.MULTILINE)
    if size_match:
        return asy_source[: size_match.end()] + block + asy_source[size_match.end() :]
    return block + "\n" + asy_source


def inspect_pdf_geometry(pdf_path: Path) -> list[str]:
    warnings: list[str] = []
    if shutil.which("pdfinfo") is None:
        return warnings
    proc = run(["pdfinfo", str(pdf_path)])
    if proc.returncode != 0:
        return warnings
    match = PDFINFO_PAGE_SIZE_RE.search(proc.stdout)
    if not match:
        return warnings
    w_pt, h_pt = float(match.group(1)), float(match.group(2))
    if w_pt <= 0 or h_pt <= 0:
        warnings.append(f"Degenerate PDF dimensions: {w_pt:.1f}x{h_pt:.1f} pt")
        return warnings
    ratio = max(w_pt, h_pt) / min(w_pt, h_pt)
    if ratio > 4.0:
        warnings.append(
            f"Extreme PDF aspect ratio ({ratio:.2f}:1, {w_pt:.0f}x{h_pt:.0f} pt); "
            "check for runaway intersections or overly long extensions."
        )
    if min(w_pt, h_pt) < 25:
        warnings.append(f"Very narrow PDF dimension ({min(w_pt, h_pt):.1f} pt); possible collinear degeneracy.")
    return warnings


def _try_in_process_transpile(source: str, *, pre: bool, size: str | None) -> str | None:
    try:
        tsqx = importlib.import_module("tsqx")
    except ImportError:
        return None
    transpile_fn = getattr(tsqx, "transpile", None)
    if callable(transpile_fn):
        return str(transpile_fn(source, preamble=pre, size=size or "8cm"))
    return None


def _cache_dir() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "tsqx-gen-verify"


def _asy_cache_key(
    asy_text: str,
    asy_flags: list[str],
    ldgeo_bytes: bytes | None,
) -> str:
    h = hashlib.sha256()
    h.update(b"v2\0")
    h.update("\0".join(asy_flags).encode("utf-8"))
    h.update(b"\0")
    if ldgeo_bytes is not None:
        h.update(hashlib.sha256(ldgeo_bytes).digest())
    h.update(b"\0")
    h.update(asy_text.encode("utf-8"))
    return h.hexdigest()


def _verify_one(
    raw_input: str,
    *,
    theme: str,
    ldgeo_arg: str,
    output_dir_arg: str | None,
    tsqx_cmd: list[str],
    raw_tsqx_cmd: str,
    asy_cmd: list[str],
    no_pdf: bool,
    pre: bool,
    size: str | None,
    standalone: bool,
    check_png: bool,
    use_cache: bool,
) -> tuple[int, list[str], list[str]]:
    stdout_lines: list[str] = []
    stderr_lines: list[str] = []

    input_path = Path(raw_input).expanduser().resolve()
    if not input_path.exists():
        return 1, [], [f"[ERROR] Input not found: {input_path}"]

    source_text = input_path.read_text(encoding="utf-8")
    if theme == "auto":
        effective_theme = "classic" if uses_ldgeo_features(source_text) else "none"
    else:
        effective_theme = theme

    use_ldgeo = effective_theme != "none"
    ldgeo_path = Path(ldgeo_arg).expanduser().resolve()
    if use_ldgeo and not ldgeo_path.is_file():
        return 1, [], [f"[ERROR] ldgeo.asy not found: {ldgeo_path}"]

    output_dir = (
        Path(output_dir_arg).expanduser().resolve()
        if output_dir_arg
        else input_path.parent
    )
    output_dir.mkdir(parents=True, exist_ok=True)

    out_asy = output_dir / f"{input_path.stem}.asy"
    out_pdf = output_dir / f"{input_path.stem}.pdf"
    out_png = output_dir / f"{input_path.stem}.png"

    allow_fast_path = run is _ORIGINAL_RUN
    with TemporaryDirectory(prefix=f".{input_path.stem}-verify-", dir=output_dir) as workdir:
        staging = Path(workdir)
        staged_asy = staging / f"{input_path.stem}.asy"
        staged_pdf = staging / f"{input_path.stem}.pdf"

        asy_text: str | None = None
        if allow_fast_path and raw_tsqx_cmd == DEFAULT_TSQX_CMD:
            try:
                asy_text = _try_in_process_transpile(source_text, pre=pre, size=size)
            except (SyntaxError, ValueError, RuntimeError, TypeError, AssertionError) as exc:
                return 1, [], ["[ERROR] tsqx step failed", str(exc)]

        if asy_text is None:
            tsqx_full = [*tsqx_cmd]
            if pre:
                tsqx_full.append("-p")
            if size:
                tsqx_full.extend(["-s", size])
            tsqx_result = run(tsqx_full, stdin_path=input_path)
            if tsqx_result.returncode != 0:
                stderr_lines.append("[ERROR] tsqx step failed")
                if tsqx_result.stderr.strip():
                    stderr_lines.append(tsqx_result.stderr.strip())
                return tsqx_result.returncode, [], stderr_lines
            asy_text = tsqx_result.stdout

        if not asy_text.strip():
            return 1, [], ["[ERROR] tsqx reported success but generated empty ASY"]

        if use_ldgeo and standalone:
            asy_text = inline_ldgeo_into_asy(asy_text, ldgeo_path, effective_theme)

        staged_asy.write_text(asy_text, encoding="utf-8")

        if not no_pdf:
            env = os.environ.copy()
            asy_prefix = [*asy_cmd]
            ldgeo_bytes: bytes | None = None
            if use_ldgeo and not standalone:
                existing = env.get("ASYMPTOTE_DIR", "")
                ldgeo_dir = str(ldgeo_path.parent)
                env["ASYMPTOTE_DIR"] = f"{ldgeo_dir}{os.pathsep}{existing}" if existing else ldgeo_dir
                asy_prefix.extend(["-autoimport", ldgeo_path.stem, "-u", effective_theme])
                ldgeo_bytes = ldgeo_path.read_bytes()

            cache_hit = False
            cache_file: Path | None = None
            if use_cache and allow_fast_path:
                cache_file = _cache_dir() / f"{_asy_cache_key(asy_text, asy_prefix, ldgeo_bytes)}.pdf"
                if cache_file.is_file() and cache_file.stat().st_size > 0:
                    with cache_file.open("rb") as fh:
                        if fh.read(5) == b"%PDF-":
                            shutil.copy2(cache_file, staged_pdf)
                            cache_hit = True

            if not cache_hit:
                asy_full = [*asy_prefix, "-f", "pdf", "-o", str(staged_pdf.with_suffix("")), str(staged_asy)]
                asy_result = run(asy_full, cwd=input_path.parent, env=env)
                if asy_result.returncode != 0:
                    stderr_lines.append("[ERROR] asy step failed")
                    detail = (asy_result.stderr or asy_result.stdout).strip()
                    if detail:
                        stderr_lines.append(detail)
                    return asy_result.returncode, [], stderr_lines
                if not staged_pdf.is_file() or staged_pdf.stat().st_size == 0:
                    return 1, [], ["[ERROR] asy reported success but did not produce a nonempty PDF"]
                with staged_pdf.open("rb") as stream:
                    if stream.read(5) != b"%PDF-":
                        return 1, [], ["[ERROR] generated file is not a PDF"]
                if cache_file is not None:
                    try:
                        cache_file.parent.mkdir(parents=True, exist_ok=True)
                        tmp_cache = cache_file.with_suffix(".pdf.tmp")
                        shutil.copy2(staged_pdf, tmp_cache)
                        tmp_cache.replace(cache_file)
                    except OSError:
                        pass

            for warning in inspect_pdf_geometry(staged_pdf):
                stderr_lines.append(f"[WARN] {warning}")

        staged_asy.replace(out_asy)
        stdout_lines.append(f"[OK] Generated ASY ({effective_theme}): {out_asy}")
        if not no_pdf:
            staged_pdf.replace(out_pdf)
            stdout_lines.append(f"[OK] Generated PDF ({effective_theme}): {out_pdf}")

            if check_png:
                if shutil.which("pdftoppm") is None:
                    stderr_lines.append("[WARN] pdftoppm not found; skipped PNG rendering.")
                else:
                    png_res = run(["pdftoppm", "-png", "-r", "180", "-singlefile", str(out_pdf), str(out_png.with_suffix(""))])
                    if png_res.returncode != 0:
                        stderr_lines.append(f"[WARN] pdftoppm failed: {png_res.stderr.strip()}")
                    else:
                        stdout_lines.append(f"[OK] Generated PNG: {out_png}")
    return 0, stdout_lines, stderr_lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify TSQX files with local tools.")
    parser.add_argument("inputs", nargs="+", help="Path(s) to .tsqx file(s)")
    parser.add_argument("--tsqx-cmd", default=DEFAULT_TSQX_CMD, help="Command used to run tsqx")
    parser.add_argument("--asy-cmd", default="asy", help="Command used to run Asymptote")
    parser.add_argument(
        "--output-dir",
        help="Directory for generated .asy/.pdf/.png files; defaults to each input file directory",
    )
    parser.add_argument("--no-pdf", action="store_true", help="Stop after generating .asy")
    parser.add_argument("--pre", action="store_true", help="Pass -p/--pre to tsqx")
    parser.add_argument(
        "--theme",
        choices=("auto", *VALID_THEMES),
        default="auto",
        help="ldgeo.asy theme preset ('auto' injects 'classic' when ldgeo tokens/helpers appear)",
    )
    parser.add_argument(
        "--ldgeo",
        default=str(DEFAULT_LDGEO),
        help="Path to ldgeo.asy (defaults to bundled assets/ldgeo.asy)",
    )
    parser.add_argument(
        "--scale",
        choices=tuple(SCALE_SIZES.keys()),
        default=None,
        help="Preset physical canvas width (compact=5.5cm, standard=7.5cm, wide=11.5cm)",
    )
    parser.add_argument("--size", default=None, help="Explicit -s/--size value for tsqx")
    parser.add_argument(
        "--standalone",
        action="store_true",
        help="Inline ldgeo.asy and the selected theme into the generated .asy file",
    )
    parser.add_argument(
        "--check-png",
        action="store_true",
        help="Render a 180 DPI PNG alongside the PDF for visual inspection",
    )
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=0,
        help="Parallel worker count for multiple inputs (default: min(cpu_count, len(inputs)))",
    )
    parser.add_argument("--no-cache", action="store_true", help="Disable SHA256 PDF cache")
    args = parser.parse_args(argv)

    try:
        tsqx_cmd = shlex.split(args.tsqx_cmd)
        asy_cmd = shlex.split(args.asy_cmd)
    except ValueError as error:
        print(f"[ERROR] Invalid command argument: {error}", file=sys.stderr)
        return 1

    if not tsqx_cmd or shutil.which(tsqx_cmd[0]) is None:
        print(f"[ERROR] tsqx command not found: {args.tsqx_cmd}", file=sys.stderr)
        return 1
    if not args.no_pdf and (not asy_cmd or shutil.which(asy_cmd[0]) is None):
        print(f"[ERROR] asy command not found: {args.asy_cmd}", file=sys.stderr)
        return 1

    size = args.size or (SCALE_SIZES[args.scale] if args.scale else None)
    workers = args.jobs if args.jobs > 0 else min(os.cpu_count() or 2, len(args.inputs))
    workers = max(1, workers)
    use_cache = not args.no_cache

    def run_task(raw_input: str) -> tuple[int, list[str], list[str]]:
        return _verify_one(
            raw_input,
            theme=args.theme,
            ldgeo_arg=args.ldgeo,
            output_dir_arg=args.output_dir,
            tsqx_cmd=tsqx_cmd,
            raw_tsqx_cmd=args.tsqx_cmd,
            asy_cmd=asy_cmd,
            no_pdf=args.no_pdf,
            pre=args.pre,
            size=size,
            standalone=args.standalone,
            check_png=args.check_png,
            use_cache=use_cache,
        )

    if len(args.inputs) == 1 or workers == 1:
        results = [run_task(item) for item in args.inputs]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(run_task, args.inputs))

    exit_code = 0
    for code, out_lines, err_lines in results:
        for line in out_lines:
            print(line)
        for line in err_lines:
            print(line, file=sys.stderr)
        if code != 0 and exit_code == 0:
            exit_code = code
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
