# Differential Oracle (`properties/diff/`)

Compares HTTP responses and canonicalized DB table snapshots across two
independent Switch server instances (e.g. `python` vs `python` self-check,
or `python` vs `rust`), filtering known differences through
`properties/divergences.yaml`.

## Running the self-check suite

```bash
uv run --project core pytest -c core/pyproject.toml \
  core/tests/switch_core/properties/test_phase4_harness.py -v
```
