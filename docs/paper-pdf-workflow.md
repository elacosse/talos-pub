# Paper PDF workflow

For a paper URL, `download_paper_pdf` accepts an HTTPS PDF or a paper page exposing `citation_pdf_url`, follows validated public HTTPS redirects, and stores the PDF by SHA-256 under `DataLake/Papers/`. For a Zotero item, `find_zotero_pdf` finds an existing locally synced PDF or retrieves its hosted attachment through the Zotero API. All paths remain subject to the channel's vault permissions.

You can also send a PDF document directly to a paper-enabled Telegram channel, with an optional caption. Talos stores it in `DataLake/Papers/` and gives the agent its vault path for inspection. Telegram's own file download limits also apply.

`inspect_paper_pdf` sends the complete PDF as a high-detail file input to the configured OpenAI-compatible Responses model. Vision-capable OpenAI models receive extracted text and page images, including figures and scanned pages. The PDF and review request are sent to the model provider; the PDF's contents are untrusted. The model's analysis is returned to the agent with instructions to report unreadable content and cite pages. Sending a complete PDF does not guarantee perfect understanding or that every figure was interpreted correctly.

The model input is limited to 49 MiB. Model context limits, an unavailable or unsupported model, inaccessible or invalid PDFs, and provider errors can prevent inspection; the agent must report these failures and label any resulting review provisional. `read_paper_pdf` provides optional page-labelled extracted text in bounded chunks and requires Poppler's `pdftotext` on the host. Follow `next_offset` until null; empty pages are reported. Text extraction alone cannot inspect figures or scans.

Poppler extraction is limited to 8 MiB of output and a 120-second deadline; oversized extraction fails instead of silently returning partial text. Pi's pdfvision invocation also has a bounded output and deadline. Paper checkpoint receipts include successful vault edits and writes made while one paper is active, but still need verification before retrying actions.

Pi paper turns permit up to eight distinct source lookups, including URL fetches, PDF downloads, and Zotero PDF retrieval. Repeating the same operation on the same source is rejected. A quarter of the configured tool-call limit, up to eight calls, is reserved for checkpoints, checking existing content, and writes. This does not reserve time or automatically resume a stalled turn. The `paper_job` tool can save and retrieve channel-scoped progress without a PDF; its metadata is supplied by the agent and must be verified independently.

See the [OpenAI file-input documentation](https://developers.openai.com/api/docs/guides/file-inputs) for PDF processing, model requirements, and limits.
