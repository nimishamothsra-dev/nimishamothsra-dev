# FCE evals on Arize AX

Phoenix Cloud (`app.phoenix.arize.com`) stopped answering its API on 28–29 Nov 2026. Arize's hosted product is now **Arize AX** (https://app.arize.com). This folder moves the FCE evaluation setup there.

## What's where

| In Arize AX | Comes from (n8n) |
|---|---|
| Dataset `fce-test-cases` | data table `fce_test_cases` |
| Project `fce-content-engine` (traces) | data tables `fce_eval_events` and `fce_runs`, live via **FCE \| Eval Export** |
| Span annotations (one per check result) | the `decision` / `passed` / `score` fields of each eval event |

Annotation names follow the event type:
- `OUTPUT_SCHEMA_CHECK`, `SOURCE_COVERAGE`, … are scores from 0 to 1
- `<name>.count` holds other numeric scores, such as `DESK_SHORTLIST.count`
- `<name>.label` holds results that are only a label, such as `MODEL_CALL.label`

Trace IDs match the ones sent to Langfuse, so the same run can be found in both tools.

## Script

`ax_setup.py` needs only the Python standard library.

```bash
export ARIZE_API_KEY=...        # AX: Settings -> API Keys
export ARIZE_SPACE_ID=...       # top of the AX home page
export N8N_BASE_URL=https://<you>.app.n8n.cloud
export N8N_API_KEY=...          # n8n: Settings -> n8n API
python3 ax_setup.py check            # list projects, datasets, annotation configs
python3 ax_setup.py dataset          # upload fce_test_cases (skips if the dataset exists)
python3 ax_setup.py backfill --dry-run
python3 ax_setup.py backfill         # replay saved eval events (run once: re-running duplicates spans)
```

## n8n

**FCE \| Eval Export** sends to Langfuse and Arize AX. The AX steps use the Header Auth credential **Arize AX FCE**:
- Name: `Authorization`
- Value: `Bearer <AX API key>`

It is restricted to `api.arize.com` and `otlp.arize.com`.

A run now fails if a service answers with a web page instead of its API. That is how the Phoenix shutdown went unnoticed: Phoenix Cloud kept returning HTTP 200 with its landing page.
