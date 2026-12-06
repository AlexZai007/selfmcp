# installer/filter

Purpose: phase 7 (ARCH §13.6). Finds secrets and personal numbers in every text the scan
returns and identity-document images; the owner reviews; nothing leaves the computer.

Text (`text.detect`): validators (PEM, token prefixes, bot tokens, `otpauth://`, JWT,
Luhn cards, IBAN, SNILS/INN checksums, US SSN, RU passport by keyword), URL credentials,
`Bearer`, named values (`password:`, `Пароль от X:`, `label - x`, `**Password:**`,
`login / pw`, table columns, Wi-Fi password/PIN/passcode labels (bare `Wi-Fi:` report-only), `"API_KEY": ...`, `--api-key=x`, `"--api-key", "x"`),
curated `detect-secrets` format plugins. Entropy-only hits are report-only (O20), also a short mixed token after `label:`;
`.canvas`, Excalidraw, fenced code skip entropy; data URIs skip everything.
Images (`images`): name/folder words, ID-1/passport-page aspect, camera EXIF, flat
background, unreadable -> review; OCR (`ocr.ensure_ocr`, extra `rapidocr`, `onnxruntime`,
`pillow-heif`, lazily `uv pip install --target ~/.selfmcp/ocr/py<X.Y>`) reads every image
not already a document (cap 2000). Placeholders and images > 50 MB: review, unread.
`>= 0.8` document, `0.4-0.8` review (thumbnail), else none.

Interface: `run_filter(scan, reader, ocr_loader=...) -> FilterPlan` (no values; JSON in
`~/.selfmcp/filter-plan.json`; `.with_choices(ids)`, `.summary()`), `FilterPhase`
(review: one screen of counts; "Show details" lists every item by file, masked, with
Vault / Keep / Skip file via `ReviewRows`; a changed review gets a check screen; ADR 0110).
Gate: precision >= 0.9, recall >= 0.95 on both synthetic homes (`tests/filter`).

Test: `uv run pytest packages/installer/tests/filter -q`.
