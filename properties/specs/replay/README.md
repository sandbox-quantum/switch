# Quint ITF Trace Replay (`properties/specs/replay/`)

Deterministic model-to-implementation conformance runner (Property Testing v2, Pillar 3).

## Generating seeded ITF traces

```bash
quint run --mbt --seed=42 --max-steps=20 --max-samples=1 \
  --out-itf=properties/specs/replay/traces/steering-steer-seed42.itf.json \
  properties/specs/configs.qnt --main=steering_steer
```

## Replaying traces against Switch

```bash
uv run --project core pytest -c core/pyproject.toml \
  core/tests/switch_core/properties/test_phase4_harness.py -v
```
