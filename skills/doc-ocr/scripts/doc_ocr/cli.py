from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .providers import PROVIDERS, ProviderError, ProviderResult
from .router import BACKENDS, choose_backends, inspect_document

DEFAULT_CONFIG = Path(__file__).with_name("ocr-router.example.json")
PAGE_RE = re.compile(r"<!--\s*[Pp]age:\s*(\d+)\s*-->")
IMAGE_RE = re.compile(r'(?:src="|]\()(?:assets/)?imgs/([^")]+)')
CHUNK_RE = re.compile(r"pages-(\d+)-(\d+)\.pdf$")


def load_config(path: Path | None) -> dict[str, Any]:
    candidate = path or DEFAULT_CONFIG
    if not candidate.exists():
        return {"providers": {}}
    with candidate.open(encoding="utf-8") as handle:
        return json.load(handle)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="doc-ocr", description="Unified document OCR router and assembler")
    parser.add_argument("--config", type=Path, help="JSON configuration file")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("doctor", help="check provider configuration without uploading files")

    route = subparsers.add_parser("route", help="inspect a file and explain backend ranking")
    _add_profile_arguments(route)

    run = subparsers.add_parser("run", help="route and run OCR")
    _add_profile_arguments(run)
    run.add_argument("--backend", choices=("auto",) + BACKENDS, default="auto")
    run.add_argument("--fallbacks", type=int, default=1, choices=range(4))
    run.add_argument("--project-id", "--craft-id", dest="project_id", required=True)
    run.add_argument("--output-root", type=Path, default=Path("projects"))
    run.add_argument(
        "--run-root",
        type=Path,
        help="write timestamped runs directly below this directory (for example, project/runs/full)",
    )
    run.add_argument("--allow-upload", action="store_true", help="confirm third-party upload")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--chunk-pages", type=int, default=0, help="split large PDFs into chunks of N pages for parallel upload")
    run.add_argument("--concurrency", type=int, default=4, help="max parallel chunk workers when --chunk-pages is set")
    run.add_argument("--cache-dir", type=Path, help="override SHA256 CAS OCR result cache directory")
    run.add_argument("--no-cache", action="store_true", help="bypass SHA256 CAS OCR result cache")

    assemble = subparsers.add_parser("assemble", help="assemble pagewise/chunked OCR runs into unified Markdown")
    assemble.add_argument("ocr_root", type=Path, help="Directory containing timestamped or per-backend OCR runs")
    assemble.add_argument("output_root", type=Path, help="Destination root directory for assembled outputs")
    assemble.add_argument(
        "--layout",
        choices=("standard", "lecture"),
        default="standard",
        help="Output layout: standard (combined.md + assets/) or lecture (extraction/ocr/ + figures/)",
    )
    return parser


def _add_profile_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("input", type=Path)
    parser.add_argument(
        "--material",
        choices=("auto", "printed_pdf", "scanned_pdf", "photo", "handwritten", "mixed"),
        default="auto",
    )
    parser.add_argument("--language", default="zh")
    parser.add_argument("--formula-density", choices=("low", "medium", "high"), default="medium")
    parser.add_argument("--tables", action="store_true")
    parser.add_argument("--diagrams", action="store_true")
    parser.add_argument("--poor-quality", action="store_true")


def _profile(args: argparse.Namespace):
    return inspect_document(
        args.input,
        material=args.material,
        language=args.language,
        formula_density=args.formula_density,
        has_tables=args.tables,
        has_diagrams=args.diagrams,
        poor_quality=args.poor_quality,
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _split_pages(markdown: str) -> list[tuple[int, str]]:
    matches = list(PAGE_RE.finditer(markdown))
    if not matches:
        return [(1, markdown.strip() + "\n")] if markdown.strip() else []
    pages: list[tuple[int, str]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(markdown)
        pages.append((int(match.group(1)), markdown[match.start():end].strip() + "\n"))
    return pages


def _discover_runs(ocr_root: Path) -> list[tuple[int, int, Path, dict[str, Any]]]:
    metadata_files = sorted(ocr_root.rglob("metadata.json"))
    chunked: list[tuple[int, int, Path, dict[str, Any]]] = []
    sequential: list[tuple[str, Path, dict[str, Any]]] = []
    for metadata_path in metadata_files:
        run_dir = metadata_path.parent
        if not (run_dir / "output.md").is_file():
            continue
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        source_path = Path(metadata.get("source", {}).get("path", ""))
        match = CHUNK_RE.search(source_path.name)
        if match:
            chunked.append((int(match.group(1)), int(match.group(2)), run_dir, metadata))
        else:
            sequential.append((metadata.get("created_at", run_dir.name), run_dir, metadata))

    if chunked:
        chunked.sort(key=lambda item: (item[0], item[1]))
        return chunked

    if not sequential:
        raise RuntimeError(f"no OCR runs with metadata.json + output.md found under {ocr_root}")

    runs: list[tuple[int, int, Path, dict[str, Any]]] = []
    cursor = 1
    for _, run_dir, metadata in sorted(sequential, key=lambda item: item[0]):
        text = (run_dir / "output.md").read_text(encoding="utf-8")
        pages = _split_pages(text)
        count = max(len(pages), 1)
        runs.append((cursor, cursor + count - 1, run_dir, metadata))
        cursor += count
    return runs


def _cmd_assemble(ocr_root: Path, output_root: Path, layout: str) -> int:
    if not ocr_root.exists():
        raise FileNotFoundError(f"OCR root does not exist: {ocr_root}")

    if layout == "lecture":
        page_dir = output_root / "extraction" / "ocr" / "pages"
        chunk_dir = output_root / "extraction" / "ocr" / "chunks"
        figure_root = output_root / "figures" / "source-images"
        combined_path = output_root / "extraction" / "ocr" / "text.md"
        manifest_path = output_root / "figures" / "inventory" / "inventory.json"
    else:
        page_dir = output_root / "pages"
        chunk_dir = output_root / "chunks"
        figure_root = output_root / "assets"
        combined_path = output_root / "combined.md"
        manifest_path = output_root / "document_manifest.json"

    for directory in (page_dir, chunk_dir, figure_root, manifest_path.parent):
        directory.mkdir(parents=True, exist_ok=True)

    runs = _discover_runs(ocr_root)
    inventory: list[dict[str, Any]] = []
    merged_pages: list[str] = []
    seen_pages: set[int] = set()

    for chunk_start, chunk_end, run_dir, _ in runs:
        markdown_path = run_dir / "output.md"
        markdown = markdown_path.read_text(encoding="utf-8")
        shutil.copy2(markdown_path, chunk_dir / f"pages-{chunk_start:03d}-{chunk_end:03d}.md")
        local_pages = _split_pages(markdown)
        expected = chunk_end - chunk_start + 1
        if len(local_pages) != expected:
            raise RuntimeError(f"{run_dir.name}: expected {expected} pages, found {len(local_pages)}")

        for local_page, page_text in local_pages:
            global_page = chunk_start + local_page - 1
            if global_page in seen_pages:
                raise RuntimeError(f"duplicate global page {global_page}")
            seen_pages.add(global_page)
            page_figure_dir = figure_root / f"page-{global_page:03d}"
            page_figure_dir.mkdir(parents=True, exist_ok=True)

            names = IMAGE_RE.findall(page_text)
            for name in names:
                source = run_dir / "assets" / "imgs" / name
                if not source.exists():
                    alt_source = run_dir / "assets" / name
                    if alt_source.exists():
                        source = alt_source
                    else:
                        raise FileNotFoundError(source)
                target = page_figure_dir / Path(name).name
                shutil.copy2(source, target)
                inventory.append(
                    {
                        "id": f"p{global_page:03d}-{target.stem}",
                        "page": global_page,
                        "filename": target.name,
                        "path": str(target.relative_to(output_root)),
                        "sha256": _sha256(target),
                        "status": "PENDING_VECTOR_REVIEW",
                    }
                )

            header = f"<!-- page: {global_page:03d} -->"
            base_text = (
                PAGE_RE.sub(header, page_text, count=1)
                if PAGE_RE.search(page_text)
                else f"{header}\n\n{page_text}"
            )
            page_rel_prefix = "../../../figures/source-images" if layout == "lecture" else "../assets"
            merged_rel_prefix = "../../figures/source-images" if layout == "lecture" else "assets"

            def _rewrite(prefix: str, text: str, page_num: int = global_page) -> str:
                return IMAGE_RE.sub(
                    lambda match: (
                        f'src="{prefix}/page-{page_num:03d}/{Path(match.group(1)).name}"'
                        if 'src="' in match.group(0)
                        else f']({prefix}/page-{page_num:03d}/{Path(match.group(1)).name})'
                    ),
                    text,
                )

            (page_dir / f"page-{global_page:03d}.md").write_text(
                _rewrite(page_rel_prefix, base_text), encoding="utf-8"
            )
            merged_pages.append(_rewrite(merged_rel_prefix, base_text).rstrip())

    expected_pages = set(range(runs[0][0], runs[-1][1] + 1))
    if seen_pages != expected_pages:
        raise RuntimeError(f"page coverage mismatch: {sorted(seen_pages)}")

    combined_path.write_text("\n\n".join(merged_pages) + "\n", encoding="utf-8")
    manifest_path.write_text(json.dumps(inventory, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "ok",
                "layout": layout,
                "pages": len(seen_pages),
                "figures": len(inventory),
                "combined_markdown": str(combined_path),
                "manifest": str(manifest_path),
            },
            ensure_ascii=False,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "assemble":
        try:
            return _cmd_assemble(args.ocr_root.expanduser(), args.output_root.expanduser(), args.layout)
        except (OSError, RuntimeError, ValueError) as exc:
            print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 1

    config = load_config(args.config)
    provider_configs = config.get("providers", {})

    if args.command == "doctor":
        rows = []
        for name in BACKENDS:
            available, detail = PROVIDERS[name].available(provider_configs.get(name, {}))
            rows.append({"backend": name, "ready": available, "detail": detail})
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0 if any(row["ready"] for row in rows) else 2

    profile = _profile(args)
    decision = choose_backends(profile)
    if args.command == "route":
        print(json.dumps({"profile": profile.to_dict(), "decision": decision.to_dict()}, ensure_ascii=False, indent=2))
        return 0

    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", args.project_id):
        parser.error("--project-id must use 1-80 ASCII letters, digits, dots, underscores, or hyphens")
    selected = [args.backend] if args.backend != "auto" else list(decision.ranked_backends)
    readiness = {}
    for backend in selected:
        available, detail = PROVIDERS[backend].available(provider_configs.get(backend, {}))
        readiness[backend] = {"ready": available, "detail": detail}
    ready_order = [backend for backend in selected if readiness[backend]["ready"]]
    max_attempts = 1 if args.backend != "auto" else 1 + args.fallbacks
    plan = {
        "profile": profile.to_dict(),
        "decision": decision.to_dict(),
        "provider_readiness": readiness,
        "attempt_order": ready_order[:max_attempts],
    }
    if args.dry_run:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    if not args.allow_upload:
        parser.error("run uploads source material; pass --allow-upload after confirming permission")

    cache_root: Path | None = None
    if not args.no_cache:
        if args.cache_dir is not None:
            cache_root = args.cache_dir.expanduser().resolve()
        else:
            env_cache = os.getenv("DOC_OCR_CACHE_DIR")
            xdg = os.getenv("XDG_CACHE_HOME")
            cache_root = Path(env_cache) if env_cache else (Path(xdg) if xdg else Path.home() / ".cache") / "doc-ocr"

    input_path = args.input.resolve()
    source_hash = _sha256(input_path)

    errors: list[dict[str, str]] = []
    attempts = 0
    for backend in selected:
        provider = PROVIDERS[backend]
        backend_config = provider_configs.get(backend, {})
        available, detail = provider.available(backend_config)
        if not available:
            errors.append({"backend": backend, "error": f"not ready: {detail}"})
            continue
        if attempts >= max_attempts:
            break
        attempts += 1

        if (
            args.chunk_pages > 0
            and input_path.suffix.lower() == ".pdf"
            and profile.pages > args.chunk_pages
            and shutil.which("qpdf") is not None
        ):
            try:
                chunk_dirs = _run_chunked(
                    args,
                    input_path=input_path,
                    backend=backend,
                    provider=provider,
                    backend_config=backend_config,
                    profile=profile,
                    decision=decision,
                    prior_errors=errors,
                    cache_root=cache_root,
                )
            except (ProviderError, OSError, TimeoutError, subprocess.SubprocessError) as exc:
                errors.append({"backend": backend, "error": str(exc)})
                continue
            print(
                json.dumps(
                    {
                        "status": "ok",
                        "backend": backend,
                        "chunks": len(chunk_dirs),
                        "output_dirs": [str(d) for d in chunk_dirs],
                    },
                    ensure_ascii=False,
                )
            )
            return 0

        try:
            result, cache_hit = _run_or_cached(
                input_path=input_path,
                source_hash=source_hash,
                backend=backend,
                provider=provider,
                backend_config=backend_config,
                cache_root=cache_root,
            )
        except (ProviderError, OSError, TimeoutError) as exc:
            errors.append({"backend": backend, "error": str(exc)})
            continue
        output_dir = _save_result(
            args,
            backend,
            profile.to_dict(),
            decision.to_dict(),
            result,
            errors,
            source_hash=source_hash,
            cache_hit=cache_hit,
        )
        print(
            json.dumps(
                {"status": "ok", "backend": backend, "cache_hit": cache_hit, "output_dir": str(output_dir)},
                ensure_ascii=False,
            )
        )
        return 0
    print(json.dumps({"status": "failed", "errors": errors}, ensure_ascii=False, indent=2), file=sys.stderr)
    return 1


def _ocr_cache_dir(cache_root: Path, backend: str, source_hash: str, backend_config: dict[str, Any]) -> Path:
    key_material = json.dumps(
        {"backend": backend, "source_sha256": source_hash, "config": backend_config},
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    digest = hashlib.sha256(key_material).hexdigest()
    return cache_root / backend / digest


def _load_cached_result(entry_dir: Path) -> ProviderResult | None:
    md_path = entry_dir / "output.md"
    raw_path = entry_dir / "raw_response.json"
    meta_path = entry_dir / "provider_metadata.json"
    if not (md_path.is_file() and raw_path.is_file() and meta_path.is_file()):
        return None
    try:
        markdown = md_path.read_text(encoding="utf-8")
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
        metadata = json.loads(meta_path.read_text(encoding="utf-8"))
        assets: list[tuple[str, bytes]] = []
        assets_root = entry_dir / "assets"
        if assets_root.is_dir():
            for asset_file in sorted(p for p in assets_root.rglob("*") if p.is_file()):
                assets.append((asset_file.relative_to(assets_root).as_posix(), asset_file.read_bytes()))
        return ProviderResult(markdown=markdown, raw=raw, metadata=metadata, assets=assets)
    except (OSError, json.JSONDecodeError):
        return None


def _store_cached_result(entry_dir: Path, result: ProviderResult) -> None:
    try:
        entry_dir.parent.mkdir(parents=True, exist_ok=True)
        tmp_dir = entry_dir.parent / f".tmp-{entry_dir.name}-{os.getpid()}"
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        if result.assets:
            assets_root = tmp_dir / "assets"
            assets_root.mkdir()
            for name, content in result.assets:
                dest = assets_root / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)
        (tmp_dir / "output.md").write_text(result.markdown.rstrip() + "\n", encoding="utf-8")
        (tmp_dir / "raw_response.json").write_text(
            json.dumps(result.raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (tmp_dir / "provider_metadata.json").write_text(
            json.dumps(result.metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        if not entry_dir.exists():
            tmp_dir.replace(entry_dir)
        else:
            shutil.rmtree(tmp_dir)
    except OSError:
        pass


def _run_or_cached(
    *,
    input_path: Path,
    source_hash: str,
    backend: str,
    provider: Any,
    backend_config: dict[str, Any],
    cache_root: Path | None,
) -> tuple[ProviderResult, bool]:
    if cache_root is not None:
        entry_dir = _ocr_cache_dir(cache_root, backend, source_hash, backend_config)
        cached = _load_cached_result(entry_dir)
        if cached is not None:
            return cached, True
        result = provider.run(input_path, backend_config)
        _store_cached_result(entry_dir, result)
        return result, False
    return provider.run(input_path, backend_config), False


def _run_chunked(
    args: argparse.Namespace,
    *,
    input_path: Path,
    backend: str,
    provider: Any,
    backend_config: dict[str, Any],
    profile: Any,
    decision: Any,
    prior_errors: list[dict[str, str]],
    cache_root: Path | None,
) -> list[Path]:
    chunk_size = args.chunk_pages
    total_pages = profile.pages
    with TemporaryDirectory(prefix="doc-ocr-chunks-") as tmp_str:
        tmp_dir = Path(tmp_str)
        chunks: list[tuple[int, int, Path]] = []
        for start in range(1, total_pages + 1, chunk_size):
            end = min(total_pages, start + chunk_size - 1)
            chunk_pdf = tmp_dir / f"pages-{start:03d}-{end:03d}.pdf"
            proc = subprocess.run(
                ["qpdf", str(input_path), "--pages", ".", f"{start}-{end}", "--", str(chunk_pdf)],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0 or not chunk_pdf.is_file():
                raise ProviderError(f"qpdf chunk split failed ({start}-{end}): {proc.stderr.strip()}")
            chunks.append((start, end, chunk_pdf))

        def run_one(chunk: tuple[int, int, Path]) -> tuple[int, int, Path, str, ProviderResult, bool]:
            start, end, chunk_pdf = chunk
            chash = _sha256(chunk_pdf)
            res, hit = _run_or_cached(
                input_path=chunk_pdf,
                source_hash=chash,
                backend=backend,
                provider=provider,
                backend_config=backend_config,
                cache_root=cache_root,
            )
            return start, end, chunk_pdf, chash, res, hit

        workers = max(1, min(args.concurrency, len(chunks)))
        if workers == 1:
            outcomes = [run_one(chunk) for chunk in chunks]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                outcomes = list(pool.map(run_one, chunks))

        run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        output_dirs: list[Path] = []
        for start, end, chunk_pdf, chash, res, hit in outcomes:
            prof_dict = {**profile.to_dict(), "path": str(chunk_pdf), "pages": end - start + 1}
            out_dir = _save_result(
                args,
                backend,
                prof_dict,
                decision.to_dict(),
                res,
                prior_errors,
                source_hash=chash,
                cache_hit=hit,
                run_suffix=f"-pages-{start:03d}-{end:03d}",
                fixed_run_id=run_id,
            )
            output_dirs.append(out_dir)
        return output_dirs


def _save_result(
    args,
    backend,
    profile,
    decision,
    result,
    prior_errors,
    *,
    source_hash: str | None = None,
    cache_hit: bool = False,
    run_suffix: str = "",
    fixed_run_id: str | None = None,
):
    run_id = (fixed_run_id or datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")) + run_suffix
    run_root = args.run_root or (args.output_root / args.project_id)
    output_dir = run_root / "ocr" / backend / run_id
    assets_dir = output_dir / "assets"
    output_dir.mkdir(parents=True, exist_ok=False)
    if result.assets:
        assets_dir.mkdir()
        for name, content in result.assets:
            asset_path = assets_dir / name
            asset_path.parent.mkdir(parents=True, exist_ok=True)
            asset_path.write_bytes(content)
    resolved_hash = source_hash if source_hash is not None else _sha256(args.input)
    metadata = {
        "schema_version": 1,
        "created_at": datetime.now(UTC).isoformat(),
        "backend": backend,
        "cache_hit": cache_hit,
        "source": {**profile, "sha256": resolved_hash},
        "route": decision,
        "prior_attempt_errors": prior_errors,
        "provider": result.metadata,
        "environment_keys_present": {
            name: bool(os.getenv(name))
            for name in (
                "PADDLE_OCR_API_KEY",
                "MINERU_TOKEN",
                "MINERU_API_TOKEN",
                "MISTRAL_API_KEY",
                "GEMINI_API_KEY",
            )
        },
    }
    (output_dir / "output.md").write_text(result.markdown.rstrip() + "\n", encoding="utf-8")
    (output_dir / "raw_response.json").write_text(
        json.dumps(result.raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (output_dir / "metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return output_dir


if __name__ == "__main__":
    raise SystemExit(main())
