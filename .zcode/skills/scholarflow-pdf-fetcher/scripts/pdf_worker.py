"""Private worker for bounded local PDF extraction; uses only stdin/stdout."""
from __future__ import annotations

import io
import json
import logging
import re
import sys


MAX_PDF_BYTES = 25 * 1024 * 1024
MAX_PAGES = 1_000
MAX_PAGE_CHARS = 120_000
MAX_TEXT_CHARS = 1_500_000
MAX_EXTRACT_SECONDS = 35
MAX_WORKER_RESPONSE = 6 * MAX_PAGE_CHARS + 1024

_BAD_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]")


def _extract(data: bytes) -> dict:
    if len(data) > MAX_PDF_BYTES:
        return {"error": "pdf_too_large"}
    if not data.startswith(b"%PDF-"):
        return {"error": "invalid_pdf"}

    from pypdf import PdfReader, apply_configuration
    from pypdf.errors import FileNotDecryptedError, LimitReachedError

    stream_limit = 12 * 1024 * 1024
    try:
        # The pinned pypdf version provides budgets for decompressing streams,
        # parsing page trees, and repeated forms. No external image decoder is run.
        with apply_configuration(
            maximum_declared_stream_length=MAX_PDF_BYTES,
            array_based_stream_maximum_output_length=stream_limit,
            jbig2_maximum_output_length=stream_limit,
            lzw_maximum_output_length=stream_limit,
            run_length_maximum_output_length=stream_limit,
            zlib_maximum_output_length=stream_limit,
            brotli_maximum_output_length=stream_limit,
            image_maximum_buffer_size=stream_limit,
            stream_decoding_work_maximum_length=2 * stream_limit,
            stream_parsing_work_maximum_count=700_000,
            page_tree_maximum_entries=4 * MAX_PAGES,
            page_tree_maximum_page_entries=150_000,
            xform_maximum_invocations_per_extraction=1_500,
            jbig2dec_binary=None,
            disable_legacy_handling=True,
        ):
            reader = PdfReader(io.BytesIO(data), strict=False)
            if reader.is_encrypted:
                return {"error": "encrypted_pdf"}
            count = len(reader.pages)
            if not count:
                return {"error": "invalid_pdf"}
            if count > MAX_PAGES:
                return {"error": "pdf_parse_limit"}

            first_page = ""
            total = 0
            for i, page in enumerate(reader.pages):
                text = _BAD_TEXT.sub("\ufffd", (page.extract_text() or "").replace("\r\n", "\n").replace("\r", "\n")).strip()
                total += len(text)
                if len(text) > MAX_PAGE_CHARS or total > MAX_TEXT_CHARS:
                    return {"error": "pdf_parse_limit"}
                # Parse every page within the budget but send back only the
                # text needed to check the first page's DOI and title.
                if i == 0:
                    first_page = text
            if not any(char.isalpha() for char in first_page):
                return {"error": "needs_ocr"}
            return {"pages": count, "first_page": first_page}
    except FileNotDecryptedError:
        return {"error": "encrypted_pdf"}
    except (LimitReachedError, MemoryError, RecursionError):
        return {"error": "pdf_parse_limit"}
    except Exception:
        # Parser traces can contain content or local machine details.
        return {"error": "invalid_pdf"}


def main() -> None:
    logging.disable(logging.CRITICAL)
    # Best-effort additional process memory cap on platforms that support it.
    # Windows uses the pypdf work budgets plus the parent's hard timeout.
    try:
        import resource

        ceiling = 512 * 1024 * 1024
        _, hard = resource.getrlimit(resource.RLIMIT_AS)
        resource.setrlimit(resource.RLIMIT_AS, (ceiling if hard < 0 else min(ceiling, hard), hard))
    except (ImportError, AttributeError, OSError, ValueError):
        pass
    result = _extract(sys.stdin.buffer.read(MAX_PDF_BYTES + 1))
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    main()
