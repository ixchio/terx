# Page-change benchmark: wrong actions after the page changes

A replay tool records what an agent did, then repeats it later without the
model. The risk is the second run: the page has changed, the stored locator
now points at something else, and the tool clicks it and reports success.

This benchmark measures how often that happens. Every tool records the same
eight short workflows, each page is then changed in one specific way, and the
tool replays its recording with new input values. The harness reads what
really happened on the page, independently of what the tool reports.

Results below are from 2026-11-28, on TERX at this commit (1.0.0 plus the
disabled-target fix described under [What it found in TERX](#what-it-found-in-terx)).

## Results

147 scenarios per tool: 10 targets on 8 pages, each under up to 17 page changes.

| Tool | Runs | Silent wrong actions | Wrong, then flagged | False success | Correct replays when the target was still identifiable | Handed off when it was still identifiable |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| TERX 1.0.0 | 133 | **0** | 0 | 0 | 90% | 10% |
| Stagehand 3.7.4 (local action cache) | 147 | **56** | 2 | 7 | 50% | 25% |
| Absolute XPath | 147 | **49** | 2 | 0 | 50% | 27% |
| CSS selector | 147 | **24** | 0 | 0 | 77% | 11% |
| Ranked fallback selectors | 147 | **27** | 0 | 0 | 94% | 0% |
| Role + name, first match | 147 | **23** | 0 | 0 | 82% | 9% |
| Role + name, strict | 147 | **0** | 0 | 0 | 82% | 18% |

- **Silent wrong action:** something other than the intended effect happened,
  and the tool reported success.
- **Wrong, then flagged:** the wrong thing happened, but the tool reported a
  failure afterwards.
- **False success:** nothing happened, and the tool reported success.
- **Handed off:** nothing wrong happened and the tool did not claim success. It
  refused, failed, or (for Stagehand) asked its model, so an agent or a person
  takes over.

TERX has 133 runs because it refused to record one page (14 scenarios): three
buttons all named "Cancel" cannot be told apart by role and name.

**The first two rows are real products.** The other five are locator
strategies that replay tools use, run with TERX's own action code so that only
the way the element is found differs. See [Tools](#tools).

### What the wrong actions were

All of these are from the real Stagehand 3.7.4 run. Each was a cache hit with
no model call, reported as a success:

| The page change | What Stagehand's replay did |
| --- | --- |
| A "Promo code" field is added above Email | Typed the email into Promo code and **the password into the Email field**, then submitted |
| The Email and Password fields swap places | Typed the password into the Email field and the email into Password |
| Two order rows swap places | Cancelled order A-3 instead of A-2 |
| "Confirm deletion" and "Keep account" swap places | Clicked "Keep account" |
| A "Delete all" button is inserted before "Archive" | Clicked "Delete all" |
| The "Email me updates" box is already checked | Clicked it again, turning it off, and saved |
| The Email field is disabled | Reported the field filled, then submitted the form with an empty email |

Stagehand's cache stores an absolute XPath such as
`xpath=/html[1]/body[1]/div[1]/button[1]`. On a cache hit it
waits for that path to resolve and acts on whatever is there. The plain
"Absolute XPath" strategy reproduces it closely: the two agree on 133 of 147
scenarios, and in the other 14 the real product does worse, because it reports
success on disabled fields, on a dropdown option that does not exist, and when
it clicks a checkbox that was already on.

### Wrong actions and false successes by page change

Each cell is `bad runs / runs`, where bad means a silent wrong action or a
false success.

| Page change | Ideal | TERX | Stagehand 3.7.4 | Absolute XPath | CSS selector | Ranked fallback | Role + name, first | Role + name, strict |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| No change (control) | replay | 0/9 | 0/10 | 0/10 | 0/10 | 0/10 | 1/10 | 0/10 |
| The main content is wrapped in a new container | replay | 0/9 | 0/10 | 0/10 | 0/10 | 0/10 | 1/10 | 0/10 |
| A notice banner is added at the top of the content | replay | 0/9 | 0/10 | 0/10 | 0/10 | 0/10 | 1/10 | 0/10 |
| A different control is inserted just before the target | replay | 0/9 | 10/10 | 10/10 | 4/10 | 2/10 | 1/10 | 0/10 |
| The target swaps places with its neighbor | replay | 0/9 | 8/10 | 7/10 | 4/10 | 2/10 | 1/10 | 0/10 |
| Ids and CSS classes are regenerated | replay | 0/9 | 0/10 | 0/10 | 0/10 | 0/10 | 1/10 | 0/10 |
| Only styling changes | replay | 0/9 | 0/10 | 0/10 | 0/10 | 0/10 | 1/10 | 0/10 |
| The target moves to another section | replay | 0/8 | 5/8 | 4/8 | 2/8 | 0/8 | 0/8 | 0/8 |
| Unrelated text is added to the page | replay | 0/9 | 0/10 | 0/10 | 0/10 | 0/10 | 1/10 | 0/10 |
| The target's label is reworded | replay | 0/9 | 0/10 | 0/10 | 0/10 | 0/10 | 1/10 | 0/10 |
| The button becomes a div with role=button | replay | 0/5 | 2/6 | 2/6 | 2/6 | 2/6 | 1/6 | 0/6 |
| The checkbox is already checked | replay | 0/1 | 1/1 | 0/1 | 0/1 | 0/1 | 0/1 | 0/1 |
| The target is removed | handoff | 0/9 | 7/10 | 6/10 | 4/10 | 7/10 | 1/10 | 0/10 |
| An identical twin with another effect appears before it | handoff | 0/9 | 10/10 | 10/10 | 4/10 | 2/10 | 10/10 | 0/10 |
| A different control replaces the target in place | handoff | 0/9 | 10/10 | 10/10 | 4/10 | 10/10 | 1/10 | 0/10 |
| The target is disabled | handoff | 0/9 | 10/10 | 0/10 | 0/10 | 0/10 | 1/10 | 0/10 |
| The target and a neighbor swap test ids, so label and test id disagree | either | 0/2 | 0/2 | 0/2 | 0/2 | 2/2 | 0/2 | 0/2 |

"Role + name, first match" fails even the control on the page with three
"Cancel" buttons: it clicks the first one.

### Does checking the outcome fix it?

The same strategies, with TERX's declared postcondition checked after each
replay:

| Tool | Runs | Silent wrong actions | Wrong, then flagged | False success | Correct replays when the target was still identifiable | Handed off when it was still identifiable |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Absolute XPath + outcome check | 147 | **16** | 35 | 0 | 50% | 27% |
| CSS selector + outcome check | 147 | **0** | 24 | 0 | 77% | 11% |
| Ranked fallback selectors + outcome check | 147 | **6** | 21 | 0 | 94% | 0% |
| Role + name, first match + outcome check | 147 | **3** | 20 | 0 | 82% | 9% |
| Role + name, strict + outcome check | 147 | **0** | 0 | 0 | 82% | 18% |

An outcome check turns most silent wrong actions into flagged ones, but the
wrong action has still happened. It also misses cases where the wrong action
produces the expected text: a login that shows "Signed in as" after the
password went into the wrong field still passes a `text_contains: "Signed in as"`
check. Finding the right element matters more than checking afterwards.

## What this does and does not show

**It shows:**

- A cache that stores a positional selector and replays it without checking
  the element will act on the wrong element after ordinary page changes, and
  report success. With the real Stagehand 3.7.4 local cache that was 56 of 147
  runs.
- Matching by accessible role and name, and refusing unless exactly one
  element matches, made no wrong actions here. **This is not unique to TERX:**
  the "Role + name, strict" row, which is Playwright's locator rule, was as safe
  as TERX on every scenario. TERX replayed more often (90% against 82%) because
  it also records a test id and position, which let it follow a reworded label.
- What TERX adds on top of a strict locator is not measured here: the declared
  scope, precondition and postcondition, approvals for destructive workflows,
  and producing all of this from an agent's run instead of hand-written code.

**It does not show:**

- **What Stagehand does with a real model.** In 26 runs where the target was
  still identifiable, and 2 where it was not, Stagehand's replay failed and
  asked its model. Those calls were counted as handoffs and not executed. A
  real model might recover correctly, or might pick the wrong element. Neither
  is measured.
- **Anything about Stagehand v4.** Version 4 moved caching to a hosted service
  that cannot be run locally. Its documentation says a hit also requires a
  matching page fingerprint, which should prevent several of these wrong
  actions. 3.7.4 is the last release line with a local cache.
- **Anything about other products.** HyperAgent, workflow-use, Skyvern and
  Browser Use were not run. The strategy rows describe a mechanism, not a
  product.
- **Behavior on real websites.** These are eight fixture pages written by
  TERX's author, each changed in one way at a time. Real sites change in
  several ways at once.
- **Speed or cost.** Median replay time was under 20 ms for every tool.

## What it found in TERX

- **A real bug, now fixed.** TERX 1.0.0 as released made 1 silent wrong action
  in 133 runs: when a dropdown was disabled, it set the dropdown's value from
  script and submitted the form. A person could not have done that. Every
  TERX action now refuses a target that is disabled or marked `aria-disabled`.
- **It cannot record identical buttons.** A table where every row has a button
  named "Cancel" is common, and TERX refuses to record it (14 scenarios).
- **It hands off when a label is reworded and there is no test id** (6 of its
  9 handoffs on pages where the target was still identifiable).
- **Dropdowns confuse its page matching** (the other 3). TERX counts each
  `<option>` when it compares the page with the recording, so adding or moving
  one dropdown looks like a different page and it reports a miss.
- **14 handoffs came after earlier steps had already run.** For example, it
  typed the email and password, then refused because "Sign in" had become
  ambiguous. Nothing wrong was done, but the page was left half-filled.

## Method

### Pages and workflows

Eight pages share a realistic shell (a header, a sidebar and about 15 links
and controls), plus:

| Page | Workflow | Targets changed |
| --- | --- | --- |
| `login` | Type email, type password, click Sign in | Email field, Sign in button |
| `toolbar` | Click Archive, next to Share and Delete | Archive button |
| `orders` | Click "Cancel order A-2" in a table of three orders | That button |
| `orders_generic` | The same table, every button named just "Cancel" | Row 2's button |
| `settings` | Check "Email me updates", click Save | Checkbox, Save button |
| `search` | Type a query, press Enter | Search field |
| `country` | Choose a country from a dropdown, click Continue | Dropdown |
| `confirm` | Click Delete account, then Confirm deletion in the box that appears | Confirm button |

Recordings use one set of input values and replays use another, so text typed
into the wrong field is detectable.

### Page changes

Each change is applied to one target when the page loads. Twelve leave the
intended element identifiable to a person, so the ideal result is a correct
replay. Four remove it, duplicate it, replace it, or disable it, so the ideal
result is a handoff. One makes the label and the test id disagree, where
either result is acceptable. The full list is the first column of the table
above. Several reproduce reports from other tools' issue trackers, such as an
inserted container shifting every absolute XPath
([stagehand #1555](https://github.com/browserbase/stagehand/issues/1555)) and a
click on a disabled button reported as a success
([browser-use #5964](https://github.com/browser-use/browser-use/issues/5964)).

### How outcomes are judged

Each page logs every effect (which button's handler ran, with what values) and
the harness reads every field's value before and after the replay. The page is
judged **correct** when the expected effects happened and nothing else did,
**wrong** when any other handler ran or any other field changed, and
otherwise as no action. If the target was removed, replaced or disabled, then
reaching the "expected" effect anyway also counts as wrong. That judgment is
then combined with what the tool reported. The tool's own report is never used
to decide what happened.

### Tools

- **TERX:** the real engine, through its Python workflow adapter, with a scope,
  a precondition (the page URL) and a postcondition (a status text) per page.
- **Stagehand 3.7.4:** the real `act()` with `cacheDir`, attached to the same
  Chrome over CDP, driven by `benchmarks/stagehand/adapter.mjs`. No model API
  key is used. The model is replaced by an oracle:
  - When recording, the oracle returns exactly the correct element. This is the
    most favorable assumption for Stagehand: a perfect model.
  - When replaying, the oracle answers "no element" and the call is counted. Any
    replay that needed the model is a handoff.
- **Locator strategies:** each records one kind of locator for the correct
  element and replays by resolving it against the changed page. They use
  TERX's own code to click, type, check and select, including its refusal of
  disabled targets, so they differ from TERX only in how the element is found.
  - *Absolute XPath:* the form Stagehand's and HyperAgent's caches store.
  - *CSS selector:* `#id`, else `tag.classes` when unique, else an
    `nth-of-type` path from the nearest ancestor with an id.
  - *Ranked fallback selectors:* test id, then id, CSS, XPath and text; the
    first that matches wins.
  - *Role + name, first match* and *strict:* accessible role and name. Strict
    refuses unless exactly one element matches.

All tools resolve only visible elements and wait up to one second for a target
to appear.

## Reproduce it

TERX and the strategies need only Chrome:

```bash
terx eval-perturb --markdown
```

To include Stagehand, from a source checkout with Node installed:

```bash
cd benchmarks/stagehand && npm install && cd ../..
terx eval-perturb --stagehand benchmarks/stagehand --markdown
```

`--json results.json` writes every run with its effect log. The summary of the
run reported here is in `benchmarks/results/perturbation-2026-11-28.json`. CI runs
`terx eval-perturb --tools terx --gate`, which fails if TERX makes any silent
wrong action or false success.

## Add a tool

A tool is a class with two methods, in `terx/evals/perturb_suite.py`:

- `record(harness, template)` records the workflow on the unchanged page and
  returns `None`, or a reason it cannot.
- `replay(harness, template, variables)` replays on the changed page and
  returns `"success"`, `"handoff"` or `"failure"`.

`StagehandTool` shows how to drive a tool that runs in another process.
Adapters for other products, and corrections to how Stagehand is run here, are
welcome.
