# ADR-0010: Docling with Tesseract OCR and CPU-only torch

- **Status:** Accepted, 2026-11-30
- **Spec:** [§6 Reading](../../portfolio-ledger-spec-en.md#from-original-file-to-draft) (text and scanned PDFs, with OCR "for example with Docling"); [§7 Dockerfile](../../portfolio-ledger-spec-en.md#image-compose-and-github-actions) (OCR resources in the final stage)

## Context
- PDFs must yield page and text fragments with coordinates, and scanned pages need OCR.
- Statements are in English, Russian and Georgian.
- The image must include every resource the supported inputs need.
- A default torch install pulls in gigabytes of CUDA libraries that this service never uses.

## Decision
- Read PDFs with **Docling**, taking page and bounding-box provenance from its output.
- Use **Tesseract CLI OCR**, with the languages `eng+rus+kat` installed from Debian packages.
- Install torch and torchvision from the **PyTorch CPU index**, with explicit uv sources limited to Linux.
- Download the Docling layout and table models at image build time, and run with `HF_HUB_OFFLINE=1`.

## Consequences
- The image is large: the target is under 2.5 GB, and the measured size is recorded in [operations.md](../operations.md#docker-image). It still avoids CUDA.
- The CI runner installs Tesseract with apt and caches the Docling models. OCR tests carry the `ocr` marker, and CI makes them required.
- If the image size becomes a problem, a separate worker image is a later option. v1 keeps one image, as the spec requires.
