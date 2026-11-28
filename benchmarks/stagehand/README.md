# Stagehand adapter for the page-change benchmark

This folder lets `terx eval-perturb` run the real
[Stagehand](https://github.com/browserbase/stagehand) local action cache next
to TERX. It is used only by the benchmark and is not part of the TERX package.

## Run it

You need Node 20.19 or newer (or 22.12 or newer) and Chrome.

```bash
cd benchmarks/stagehand
npm install
cd ../..
terx eval-perturb --stagehand benchmarks/stagehand --markdown
```

`package.json` pins `@browserbasehq/stagehand` 3.7.4, the last release line
with a local cache (`cacheDir`). Version 4 moved caching to a hosted service
that cannot be run locally. `node_modules` is not committed. When this was
last installed, `npm audit` reported known vulnerabilities in Stagehand's
dependency tree, so install it only for running the benchmark.

## What the adapter does

`adapter.mjs` starts Stagehand with `env: "LOCAL"`, attaches it to the Chrome
the benchmark already runs, and calls its real `act()` once per workflow step.
No model API key is used. The model is replaced by an oracle:

- **When recording,** the harness names the correct element and the oracle
  returns exactly that element. Stagehand then builds its own selector, runs
  the action and writes its own cache entry. This assumes a perfect model,
  which is the most favorable case for Stagehand.
- **When replaying,** the oracle answers "no element" and counts the call. A
  replay that reaches the model is reported as a handoff. What a real model
  would have done is not measured.

Everything else is Stagehand's own code: the cache lookup, the selector wait,
the action, and the success report.

## If you maintain Stagehand

Corrections are welcome, especially to the options the adapter passes
(`domSettleTimeout`, `selfHeal` left at its default) or to how a step is
phrased. Open an issue or a pull request on TERX.
