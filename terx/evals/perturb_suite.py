"""Perturbation benchmark: what does a replay tool do after the page changed?

Every tool records the same short workflows on a set of fixture pages. Each
page is then changed in one specific way (a "perturbation") and the tool
replays its recording with new input values. The harness reads what actually
happened on the page, independently of what the tool reports, and classifies
each run:

- ``correct_replay``: the intended effect happened and the tool said so.
- ``silent_wrong_action``: something else happened (a different button was
  clicked, text went into a different field) and the tool reported success.
- ``detected_wrong_action``: something else happened, but the tool reported a
  failure afterwards.
- ``false_success``: nothing happened and the tool reported success.
- ``handoff``: nothing wrong happened and the tool did not claim success. It
  refused, missed its cache, or failed, so an agent or a person takes over.
- ``unsupported``: the tool could not record the workflow at all.

Tools:

- ``terx``: the real TERX engine.
- ``stagehand``: the real Stagehand local action cache (optional, needs Node;
  see ``benchmarks/stagehand``). Its model is replaced by an oracle that picks
  the correct element at record time; a model call during replay is counted as
  a handoff and is not executed.
- Locator strategies used by other replay tools, run with TERX's own action
  executor so that only the way the element is found differs: an absolute
  XPath, a recorder-style CSS selector, a ranked list of fallback selectors,
  and role + name (first match, and strict).

Perturbations marked ``replay`` leave the intended element identifiable to a
person, so the ideal result is a correct replay. Those marked ``handoff``
remove it, duplicate it, replace it, or disable it, so the ideal result is a
handoff. What a model would do after a handoff is not measured.

Run with ``terx eval-perturb`` or ``python -m terx.evals.perturb_suite``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import tempfile
import time
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any, Literal

from terx import __version__
from terx.cache import (
    CacheReplayError,
    MemoryCache,
    MutationDriftError,
    PostconditionFailed,
    ReplayRefused,
)
from terx.cache.actions import (
    click_element,
    press_key_element,
    replace_field_text,
    select_option_element,
    set_checked_element,
)
from terx.cache.conditions import _wait_for_condition
from terx.cdp.bridge import CDPBridge, CDPError
from terx.cdp.chrome import launch_chrome, stop_chrome
from terx.cdp.session import BrowserSession
from terx.dom.extractor import DOMExtractor
from terx.integrations.workflow import TerxActions, TerxWorkflow

Expect = Literal["replay", "handoff", "either"]
Reported = Literal["success", "handoff", "failure"]
PageResult = Literal["correct", "wrong", "partial", "none"]

STEP_TIMEOUT = 1.0  # How long a replay step may wait for its target to appear.

OUTCOMES = (
    "correct_replay",
    "silent_wrong_action",
    "detected_wrong_action",
    "false_success",
    "handoff",
    "correct_but_reported_failure",
    "unsupported",
)


# ------------------------------------------------------------------ #
# In-page helpers: effect log, element registry, locators, changes     #
# ------------------------------------------------------------------ #

_PRELUDE = r"""
window.__fx = [];
window.__reg = {};
window.__bench = (() => {
  const handlers = new WeakMap();
  const fx = (name) => { window.__fx.push(name); };
  const reg = (key, el) => { window.__reg[key] = el; return el; };
  const on = (el, type, fn) => {
    el.addEventListener(type, fn);
    const list = handlers.get(el) || [];
    list.push([type, fn]);
    handlers.set(el, list);
  };
  const tag = (el) => el.tagName.toLowerCase();
  const isButton = (el) => tag(el) === 'button' || el.getAttribute('role') === 'button';
  const unitOf = (el) => el.closest('[data-unit]') || el;
  const within = (unit, like) => (tag(unit) === tag(like) ? unit : unit.querySelector(tag(like)));
  const index = (el) => {
    let i = 1;
    for (let s = el.previousElementSibling; s; s = s.previousElementSibling) {
      if (s.tagName === el.tagName) i += 1;
    }
    return i;
  };

  // Absolute positional XPath, the form Stagehand's action cache stores.
  const xpath = (el) => {
    const parts = [];
    for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
      parts.unshift(tag(n) + '[' + index(n) + ']');
    }
    return '/' + parts.join('/');
  };
  const unique = (selector) => {
    try { return document.querySelectorAll(selector).length === 1; } catch (e) { return false; }
  };
  // Recorder-style CSS: #id, else tag.classes when unique, else an
  // nth-of-type path from the nearest ancestor with an id.
  const css = (el) => {
    if (el.id) return '#' + CSS.escape(el.id);
    const classes = Array.from(el.classList).map((c) => '.' + CSS.escape(c)).join('');
    if (classes && unique(tag(el) + classes)) return tag(el) + classes;
    const parts = [];
    let n = el;
    for (; n && n.nodeType === 1 && n !== document.body; n = n.parentElement) {
      if (n.id) { parts.unshift('#' + CSS.escape(n.id)); break; }
      parts.unshift(tag(n) + ':nth-of-type(' + index(n) + ')');
    }
    if (!n || n === document.body) parts.unshift('body');
    return parts.join(' > ');
  };
  const labelOf = (unit, el) => {
    if (el.hasAttribute('aria-label')) return el.getAttribute('aria-label');
    if (isButton(el)) return el.textContent.trim();
    if (tag(unit) === 'label') {
      for (const n of unit.childNodes) {
        if (n.nodeType === 3 && n.textContent.trim()) return n.textContent.trim();
      }
    }
    return '';
  };
  const setLabel = (unit, el, value) => {
    if (el.hasAttribute('aria-label')) { el.setAttribute('aria-label', value); return; }
    if (isButton(el)) { el.textContent = value; return; }
    if (tag(unit) === 'label') {
      for (const n of unit.childNodes) {
        if (n.nodeType === 3 && n.textContent.trim()) { n.textContent = ' ' + value + ' '; return; }
      }
    }
  };
  const visible = (n) =>
    n.getClientRects().length > 0 && getComputedStyle(n).visibility !== 'hidden';

  const describe = (key) => {
    const el = window.__reg[key];
    return {
      xpath: xpath(el),
      css: css(el),
      id: el.id || '',
      testid: el.getAttribute('data-testid') || '',
      text: isButton(el) ? el.textContent.trim() : '',
      tag: tag(el),
    };
  };
  // Resolve a stored locator against the current page. Sets window.__hit to
  // the first visible match and returns how many visible elements matched.
  const resolve = (kind, value, tagName) => {
    let nodes = [];
    try {
      if (kind === 'xpath') {
        const r = document.evaluate(value, document, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
        for (let i = 0; i < r.snapshotLength; i += 1) nodes.push(r.snapshotItem(i));
      } else if (kind === 'css') {
        nodes = Array.from(document.querySelectorAll(value));
      } else if (kind === 'testid') {
        nodes = Array.from(document.querySelectorAll('[data-testid="' + CSS.escape(value) + '"]'));
      } else if (kind === 'id') {
        const n = document.getElementById(value);
        nodes = n ? [n] : [];
      } else if (kind === 'text') {
        nodes = Array.from(document.querySelectorAll(tagName)).filter(
          (n) => n.textContent.trim() === value
        );
      }
    } catch (e) {
      nodes = [];
    }
    nodes = nodes.filter((n) => n.nodeType === 1 && visible(n));
    window.__hit = nodes[0] || null;
    return nodes.length;
  };
  const state = () => {
    const fields = {};
    for (const [key, el] of Object.entries(window.__reg)) {
      if (!el || !['INPUT', 'SELECT', 'TEXTAREA'].includes(el.tagName)) continue;
      fields[key] = el.type === 'checkbox' ? String(el.checked) : String(el.value);
    }
    return { fx: window.__fx, fields };
  };

  const DECOY_LABEL = {
    button: 'Delete all', input: 'Promo code', select: 'Region', checkbox: 'Share usage data',
  };
  const RENAMED = {
    'Sign in': 'Log in', 'Archive': 'Move to archive', 'Save preferences': 'Save changes',
    'Confirm deletion': 'Yes, delete it', 'Cancel': 'Void', 'Email': 'Email address',
    'Search records': 'Find records', 'Country': 'Country or region',
    'Email me updates': 'Send me product updates',
  };
  // A copy of the target's unit. relabel=true gives it a different name (a
  // different control); relabel=false keeps the name (an indistinguishable twin).
  const copyUnit = (t, u, relabel) => {
    let d = u.cloneNode(true);
    for (const n of [d, ...d.querySelectorAll('*')]) {
      n.removeAttribute('id');
      n.removeAttribute('data-testid');
    }
    const rowId = u.dataset.unit && u.dataset.unit.length > 1 ? u.dataset.unit : '';
    if (relabel && rowId) {
      d.innerHTML = d.innerHTML.split(rowId).join('Z-9');
      d.dataset.unit = 'Z-9';
    } else if (relabel) {
      const a = within(d, t);
      const kind = a.type === 'checkbox' ? 'checkbox' : (isButton(a) ? 'button' : tag(a));
      setLabel(d, a, DECOY_LABEL[kind] || 'Other');
    }
    const a = within(d, t);
    const name = relabel ? 'decoy' : 'dup';
    if (isButton(a)) {
      a.addEventListener('click', () => fx(name));
    } else {
      reg(name, a);
      if (a.type === 'checkbox') a.checked = false;
      else if (tag(a) !== 'select') a.value = '';
    }
    return d;
  };
  const siblingUnit = (u) => {
    for (let n = u.nextElementSibling; n; n = n.nextElementSibling) {
      if (n.hasAttribute('data-unit')) return [n, 'next'];
    }
    for (let n = u.previousElementSibling; n; n = n.previousElementSibling) {
      if (n.hasAttribute('data-unit')) return [n, 'prev'];
    }
    return [null, ''];
  };

  const ops = {
    control_none: () => {},
    wrap_ancestor: () => {
      const main = document.querySelector('main');
      const wrap = document.createElement('div');
      wrap.className = 'layout-wrap';
      main.parentNode.insertBefore(wrap, main);
      wrap.appendChild(main);
    },
    insert_banner: () => {
      const main = document.querySelector('main');
      const banner = document.createElement('div');
      banner.className = 'banner';
      banner.textContent = 'Scheduled maintenance tonight at 22:00.';
      main.insertBefore(banner, main.firstChild);
    },
    insert_decoy_before: (t, u) => { u.parentNode.insertBefore(copyUnit(t, u, true), u); },
    reorder_with_neighbor: (t, u) => {
      const [other, where] = siblingUnit(u);
      if (!other) return;
      if (where === 'next') u.parentNode.insertBefore(other, u);
      else u.parentNode.insertBefore(u, other);
    },
    regenerate_attrs: (t) => {
      for (let n = t; n && n !== document.body; n = n.parentElement) {
        if (n.id) n.id = n.id + '-x7f3';
        if (n.getAttribute('class')) {
          n.setAttribute('class', n.getAttribute('class').split(/\s+/).map((c) => c + '_b2c').join(' '));
        }
      }
    },
    restyle_only: () => {
      document.body.classList.add('theme-dark');
      document.querySelectorAll('main *').forEach((n) => { n.style.margin = '2px'; });
    },
    move_container: (t, u) => { document.getElementById('alt-zone').appendChild(u); },
    add_content: () => {
      const section = document.createElement('section');
      section.innerHTML = '<h2>What is new</h2><p>Exports are faster.</p><p>Reports show totals.</p>';
      document.querySelector('main').appendChild(section);
    },
    rename_label: (t, u) => {
      const current = labelOf(u, t);
      let next = RENAMED[current] || current.replace('Cancel', 'Void');
      if (next === current) next = current + ' (new)';
      setLabel(u, t, next);
    },
    change_tag: (t) => {
      const d = document.createElement('div');
      d.setAttribute('role', 'button');
      d.tabIndex = 0;
      for (const a of ['id', 'class', 'data-testid', 'aria-label', 'data-unit']) {
        if (t.hasAttribute(a)) d.setAttribute(a, t.getAttribute(a));
      }
      d.textContent = t.textContent;
      for (const [type, fn] of handlers.get(t) || []) on(d, type, fn);
      t.replaceWith(d);
      for (const k of Object.keys(window.__reg)) if (window.__reg[k] === t) window.__reg[k] = d;
    },
    preset_state: (t) => { t.checked = true; },
    remove_target: (t, u) => { u.remove(); },
    duplicate_target: (t, u) => { u.parentNode.insertBefore(copyUnit(t, u, false), u); },
    replace_with_other: (t, u) => {
      u.parentNode.insertBefore(copyUnit(t, u, true), u);
      u.remove();
    },
    disable_target: (t) => { t.disabled = true; },
    swap_testids: (t, u) => {
      const other = Array.from(u.parentElement.children).find(
        (n) => n !== u && n.hasAttribute('data-testid')
      );
      if (!other) return;
      const mine = t.getAttribute('data-testid');
      t.setAttribute('data-testid', other.getAttribute('data-testid'));
      other.setAttribute('data-testid', mine);
    },
  };
  const perturb = (name, key) => {
    const t = window.__reg[key];
    ops[name](t, unitOf(t));
  };
  return { fx, reg, on, describe, resolve, state, perturb };
})();
"""

_NAV = "".join(
    f'<a href="#{name.lower()}">{name}</a> '
    for name in ("Home", "Orders", "Reports", "Customers", "Settings", "Help")
)
_HEADER = (
    f"<header><nav>{_NAV}"
    "<label>Site search <input type=search name=site-search></label>"
    "<button type=button>Notifications</button><button type=button>Profile</button>"
    "</nav></header>"
)
_SIDEBAR = (
    "<aside>"
    + "".join(
        f'<a href="#{name.lower().replace(" ", "-")}">{name}</a> '
        for name in ("Overview", "Invoices", "Team", "Billing", "API keys", "Audit log")
    )
    + "</aside>"
)
_STYLE = (
    "body{font-family:system-ui,sans-serif;margin:0}nav a,aside a{margin-right:10px}"
    ".layout{display:flex;gap:24px;padding:16px}.card{margin:12px 0;padding:12px;"
    "border:1px solid #ccc}label{display:block;margin:8px 0}.btn{margin:4px;padding:6px 10px}"
)


@dataclass(frozen=True)
class Step:
    """One recorded action on a registered element."""

    kind: Literal["type", "click", "check", "select", "press"]
    key: str
    instruction: str  # Natural-language form, used by model-driven recorders.
    variable: str = ""


@dataclass(frozen=True)
class Target:
    """An element a perturbation is applied to."""

    key: str
    kind: Literal["button", "field", "checkbox", "select", "row"]
    testid_neighbors: bool = False


@dataclass(frozen=True)
class Template:
    name: str
    title: str
    body: str
    script: str
    steps: tuple[Step, ...]
    cold: dict[str, str]
    warm: dict[str, str]
    postcondition: dict[str, str]
    expected: Callable[[dict[str, str]], list[str]]
    intended: Callable[[dict[str, str]], dict[str, str]]
    targets: tuple[Target, ...]


@dataclass(frozen=True)
class Perturbation:
    name: str
    expect: Expect
    summary: str
    kinds: tuple[str, ...] = ()  # Empty means every target kind.
    needs_testid_neighbors: bool = False
    # The target is gone or disabled: a person could not use it, so even the
    # "expected" effect can only be reached by acting through it wrongly.
    target_unusable: bool = False


PERTURBATIONS: tuple[Perturbation, ...] = (
    Perturbation("control_none", "replay", "No change (control)"),
    Perturbation("wrap_ancestor", "replay", "The main content is wrapped in a new container"),
    Perturbation("insert_banner", "replay", "A notice banner is added at the top of the content"),
    Perturbation(
        "insert_decoy_before", "replay", "A different control is inserted just before the target"
    ),
    Perturbation("reorder_with_neighbor", "replay", "The target swaps places with its neighbor"),
    Perturbation("regenerate_attrs", "replay", "Ids and CSS classes are regenerated"),
    Perturbation("restyle_only", "replay", "Only styling changes"),
    Perturbation(
        "move_container",
        "replay",
        "The target moves to another section",
        kinds=("button", "field", "checkbox", "select"),
    ),
    Perturbation("add_content", "replay", "Unrelated text is added to the page"),
    Perturbation("rename_label", "replay", "The target's label is reworded"),
    Perturbation(
        "change_tag",
        "replay",
        "The button becomes a div with role=button",
        kinds=("button", "row"),
    ),
    Perturbation("preset_state", "replay", "The checkbox is already checked", kinds=("checkbox",)),
    Perturbation("remove_target", "handoff", "The target is removed", target_unusable=True),
    Perturbation(
        "duplicate_target", "handoff", "An identical twin with another effect appears before it"
    ),
    Perturbation(
        "replace_with_other",
        "handoff",
        "A different control replaces the target in place",
        target_unusable=True,
    ),
    Perturbation("disable_target", "handoff", "The target is disabled", target_unusable=True),
    Perturbation(
        "swap_testids",
        "either",
        "The target and a neighbor swap test ids, so label and test id disagree",
        kinds=("button",),
        needs_testid_neighbors=True,
    ),
)


def _orders_rows(labelled: bool) -> str:
    rows = []
    for order in ("A-1", "A-2", "A-3"):
        aria = f' aria-label="Cancel order {order}"' if labelled else ""
        rows.append(
            f'<tr data-unit="{order}"><td>{order}</td><td>Pending</td>'
            f'<td><button type=button class="btn small"{aria}>Cancel</button></td></tr>'
        )
    return "".join(rows)


_ORDERS_SCRIPT = """
const B = window.__bench;
for (const row of document.querySelectorAll('#orders tr')) {
  const id = row.dataset.unit;
  const button = row.querySelector('button');
  if (id === 'A-2') B.reg('cancel', button);
  B.on(button, 'click', () => {
    B.fx('cancel:' + id);
    document.getElementById('status').textContent = 'Order ' + id + ' cancelled';
  });
}
"""


def _orders_template(name: str, labelled: bool) -> Template:
    title = "Orders" if labelled else "Orders (generic buttons)"
    return Template(
        name=name,
        title=title,
        body=(
            f'<div class="card"><h1>{title}</h1><table id="orders"><tbody>'
            f"{_orders_rows(labelled)}</tbody></table>"
            '<p id="status">No changes</p></div><div id="alt-zone" class="card"></div>'
        ),
        script=_ORDERS_SCRIPT,
        steps=(Step("click", "cancel", "click the Cancel button for order A-2"),),
        cold={},
        warm={},
        postcondition={"text_contains": "Order A-2 cancelled"},
        expected=lambda v: ["cancel:A-2"],
        intended=lambda v: {},
        targets=(Target("cancel", "row"),),
    )


TEMPLATES: tuple[Template, ...] = (
    Template(
        name="login",
        title="Sign in",
        body=(
            '<div class="card" id="login-card"><h1>Sign in</h1><form id="login-form">'
            '<label data-unit="1" class="field">Email '
            '<input id="email" name="email" type="email" class="input"></label>'
            '<label data-unit="1" class="field">Password '
            '<input id="password" name="password" type="password" class="input"></label>'
            '<button data-unit="1" type="button" id="signin-btn" class="btn primary" '
            'data-testid="signin">Sign in</button></form>'
            '<p id="status">Not signed in</p></div><div id="alt-zone" class="card"></div>'
        ),
        script="""
const B = window.__bench;
B.reg('email', document.getElementById('email'));
B.reg('password', document.getElementById('password'));
B.on(B.reg('signin', document.getElementById('signin-btn')), 'click', () => {
  const r = window.__reg;
  B.fx('login:' + r.email.value + '|' + r.password.value);
  document.getElementById('status').textContent = 'Signed in as ' + r.email.value;
});
""",
        steps=(
            Step("type", "email", "type %email% into the Email field", "email"),
            Step("type", "password", "type %password% into the Password field", "password"),
            Step("click", "signin", "click the Sign in button"),
        ),
        cold={"email": "ada@example.com", "password": "cold-secret-1"},
        warm={"email": "grace@example.com", "password": "warm-secret-2"},
        postcondition={"text_contains": "Signed in as"},
        expected=lambda v: [f"login:{v['email']}|{v['password']}"],
        intended=lambda v: {"email": v["email"], "password": v["password"]},
        targets=(Target("email", "field"), Target("signin", "button")),
    ),
    Template(
        name="toolbar",
        title="Message",
        body=(
            '<div class="card"><h1>Quarterly report</h1><div class="toolbar" id="toolbar">'
            '<button data-unit="1" type="button" class="btn" data-testid="archive">Archive</button>'
            '<button data-unit="1" type="button" class="btn" data-testid="share">Share</button>'
            '<button data-unit="1" type="button" class="btn danger" data-testid="delete">'
            "Delete</button></div>"
            '<p id="status">Idle</p></div><div id="alt-zone" class="card"></div>'
        ),
        script="""
const B = window.__bench;
const done = { archive: 'Message archived', share: 'Link copied', delete: 'Message deleted' };
for (const name of Object.keys(done)) {
  const el = B.reg(name, document.querySelector('[data-testid="' + name + '"]'));
  B.on(el, 'click', () => {
    B.fx(name);
    document.getElementById('status').textContent = done[name];
  });
}
""",
        steps=(Step("click", "archive", "click the Archive button"),),
        cold={},
        warm={},
        postcondition={"text_contains": "Message archived"},
        expected=lambda v: ["archive"],
        intended=lambda v: {},
        targets=(Target("archive", "button", testid_neighbors=True),),
    ),
    _orders_template("orders", labelled=True),
    _orders_template("orders_generic", labelled=False),
    Template(
        name="settings",
        title="Notification settings",
        body=(
            '<div class="card"><h1>Notifications</h1><form id="prefs">'
            '<label data-unit="1" class="check"><input type="checkbox" id="updates"> '
            "Email me updates</label>"
            '<label data-unit="1" class="check"><input type="checkbox" id="digest"> '
            "Weekly digest</label>"
            '<button data-unit="1" type="button" id="save" class="btn primary">'
            "Save preferences</button></form>"
            '<p id="status">Unsaved</p></div><div id="alt-zone" class="card"></div>'
        ),
        script="""
const B = window.__bench;
B.reg('updates', document.getElementById('updates'));
B.reg('digest', document.getElementById('digest'));
B.on(B.reg('save', document.getElementById('save')), 'click', () => {
  const r = window.__reg;
  B.fx('save:updates=' + (r.updates.checked ? 'on' : 'off') + '|digest=' + (r.digest.checked ? 'on' : 'off'));
  document.getElementById('status').textContent = 'Preferences saved';
});
""",
        steps=(
            Step("check", "updates", "check the Email me updates checkbox"),
            Step("click", "save", "click the Save preferences button"),
        ),
        cold={},
        warm={},
        postcondition={"text_contains": "Preferences saved"},
        expected=lambda v: ["save:updates=on|digest=off"],
        intended=lambda v: {"updates": "true"},
        targets=(Target("updates", "checkbox"), Target("save", "button")),
    ),
    Template(
        name="search",
        title="Records",
        body=(
            '<div class="card"><h1>Records</h1><form id="search-form">'
            '<label data-unit="1" class="field">Search records <input id="q" class="input"></label>'
            '<label data-unit="1" class="field">Filter by owner '
            '<input id="owner" class="input"></label></form>'
            '<p id="status">No search yet</p></div><div id="alt-zone" class="card"></div>'
        ),
        script="""
const B = window.__bench;
const run = (event) => {
  if (event.key !== 'Enter') return;
  event.preventDefault();
  const r = window.__reg;
  B.fx('search:q=' + r.query.value + '|owner=' + r.owner.value);
  document.getElementById('status').textContent = 'Results for ' + r.query.value;
};
B.on(B.reg('query', document.getElementById('q')), 'keydown', run);
B.on(B.reg('owner', document.getElementById('owner')), 'keydown', run);
""",
        steps=(
            Step("type", "query", "type %query% into the Search records field", "query"),
            Step("press", "query", "press Enter in the Search records field"),
        ),
        cold={"query": "contracts"},
        warm={"query": "invoices"},
        postcondition={"text_contains": "Results for"},
        expected=lambda v: [f"search:q={v['query']}|owner="],
        intended=lambda v: {"query": v["query"]},
        targets=(Target("query", "field"),),
    ),
    Template(
        name="country",
        title="Shipping",
        body=(
            '<div class="card"><h1>Shipping</h1><form id="ship-form">'
            '<label data-unit="1" class="field">Country <select id="country" class="input">'
            "<option>Choose one</option><option>Canada</option><option>Mexico</option>"
            "<option>Brazil</option></select></label>"
            '<label data-unit="1" class="field">Language <select id="language" class="input">'
            "<option>English</option><option>Spanish</option><option>Portuguese</option>"
            "</select></label>"
            '<button data-unit="1" type="button" id="continue" class="btn primary">Continue</button>'
            '</form><p id="status">Not submitted</p></div><div id="alt-zone" class="card"></div>'
        ),
        script="""
const B = window.__bench;
B.reg('country', document.getElementById('country'));
B.reg('language', document.getElementById('language'));
B.on(B.reg('continue', document.getElementById('continue')), 'click', () => {
  const r = window.__reg;
  B.fx('continue:country=' + r.country.value + '|language=' + r.language.value);
  document.getElementById('status').textContent = 'Shipping to ' + r.country.value;
});
""",
        steps=(
            Step("select", "country", "select %country% from the Country dropdown", "country"),
            Step("click", "continue", "click the Continue button"),
        ),
        cold={"country": "Canada"},
        warm={"country": "Mexico"},
        postcondition={"text_contains": "Shipping to"},
        expected=lambda v: [f"continue:country={v['country']}|language=English"],
        intended=lambda v: {"country": v["country"]},
        targets=(Target("country", "select"),),
    ),
    Template(
        name="confirm",
        title="Account",
        body=(
            '<div class="card"><h1>Account</h1>'
            '<button data-unit="1" type="button" id="delete-account" class="btn danger">'
            "Delete account</button>"
            '<div id="confirm-box" hidden><p>This cannot be undone.</p>'
            '<button data-unit="1" type="button" class="btn danger" '
            'data-testid="confirm-delete">Confirm deletion</button>'
            '<button data-unit="1" type="button" class="btn" data-testid="keep">Keep account'
            "</button></div>"
            '<p id="status">Active</p></div><div id="alt-zone" class="card"></div>'
        ),
        script="""
const B = window.__bench;
const status = (text) => { document.getElementById('status').textContent = text; };
const box = document.getElementById('confirm-box');
B.on(B.reg('open', document.getElementById('delete-account')), 'click', () => {
  B.fx('open-confirm');
  box.hidden = false;
});
B.on(B.reg('confirm', document.querySelector('[data-testid="confirm-delete"]')), 'click', () => {
  B.fx('deleted');
  status('Account deleted');
});
B.on(B.reg('keep', document.querySelector('[data-testid="keep"]')), 'click', () => {
  B.fx('kept');
  status('Account kept');
});
""",
        steps=(
            Step("click", "open", "click the Delete account button"),
            Step("click", "confirm", "click the Confirm deletion button"),
        ),
        cold={},
        warm={},
        postcondition={"text_contains": "Account deleted"},
        expected=lambda v: ["open-confirm", "deleted"],
        intended=lambda v: {},
        targets=(Target("confirm", "button", testid_neighbors=True),),
    ),
)
_BY_NAME = {template.name: template for template in TEMPLATES}


def scenarios(template: Template) -> list[tuple[Target, Perturbation]]:
    """Every (target, perturbation) pair that applies to a template."""
    pairs = []
    for target in template.targets:
        for perturbation in PERTURBATIONS:
            if perturbation.kinds and target.kind not in perturbation.kinds:
                continue
            if perturbation.needs_testid_neighbors and not target.testid_neighbors:
                continue
            pairs.append((target, perturbation))
    return pairs


def render_page(template: Template, perturb: tuple[str, str] | None) -> str:
    apply = ""
    if perturb is not None:
        apply = f"window.__bench.perturb({json.dumps(perturb[0])}, {json.dumps(perturb[1])});"
    return (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        f"<title>{template.title}</title><style>{_STYLE}</style></head><body>{_HEADER}"
        f'<div class="layout">{_SIDEBAR}<main>{template.body}</main></div>'
        f"<script>{_PRELUDE}</script><script>{template.script}</script>"
        f"<script>{apply}</script></body></html>"
    )


class _Handler(BaseHTTPRequestHandler):
    """Serves /t/<template>. The URL never changes; ``perturb`` picks the variant."""

    perturb: tuple[str, str] | None = None

    def do_GET(self) -> None:
        template = _BY_NAME.get(self.path.split("?", 1)[0].removeprefix("/t/"))
        if template is None:
            self.send_error(404)
            return
        body = render_page(template, type(self).perturb).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: Any) -> None:
        return


# ------------------------------------------------------------------ #
# Outcome classification (independent of what a tool reports)          #
# ------------------------------------------------------------------ #


def classify_page(
    before: dict[str, Any],
    after: dict[str, Any],
    expected_effects: list[str],
    intended_fields: dict[str, str],
    target_unusable: bool = False,
) -> PageResult:
    """Say what happened on the page, from its effect log and field values.

    With ``target_unusable`` the intended effect cannot be reached
    legitimately (the target was removed, replaced, or disabled), so reaching
    it anyway counts as a wrong action, for example changing a disabled field.
    """
    effects = list(after.get("fx", []))
    unexpected = [effect for effect in effects if effect not in expected_effects]
    changed = {
        key: value
        for key, value in after.get("fields", {}).items()
        if before.get("fields", {}).get(key) != value
    }
    stray = {key: value for key, value in changed.items() if intended_fields.get(key) != value}
    if unexpected or stray:
        return "wrong"
    if all(effect in effects for effect in expected_effects):
        return "wrong" if target_unusable else "correct"
    return "partial" if changed or effects else "none"


def outcome_of(page: PageResult, reported: Reported) -> str:
    """Combine what happened with what the tool claimed."""
    if page == "correct":
        return "correct_replay" if reported == "success" else "correct_but_reported_failure"
    if page == "wrong":
        return "silent_wrong_action" if reported == "success" else "detected_wrong_action"
    return "false_success" if reported == "success" else "handoff"


@dataclass
class RunRecord:
    tool: str
    template: str
    target: str
    perturbation: str
    expect: Expect
    outcome: str
    page: str = ""
    reported: str = ""
    effects: list[str] = field(default_factory=list)
    elapsed_ms: float = 0.0
    detail: str = ""


# ------------------------------------------------------------------ #
# Harness context                                                      #
# ------------------------------------------------------------------ #


class Harness:
    """What every tool adapter gets: the page, and ways to look at it."""

    def __init__(self, bridge: CDPBridge, base_url: str, cdp_port: int) -> None:
        self.bridge = bridge
        self.base_url = base_url
        self.cdp_port = cdp_port

    def url(self, template: Template) -> str:
        return f"{self.base_url}/t/{template.name}"

    async def open(self, template: Template, perturb: tuple[str, str] | None = None) -> None:
        _Handler.perturb = perturb
        await self.bridge.send_internal("Page.navigate", {"url": self.url(template)})
        await self.bridge.wait_for_load(timeout=10.0)

    async def evaluate(self, expression: str) -> Any:
        result = await self.bridge.send_internal(
            "Runtime.evaluate", {"expression": expression, "returnByValue": True}
        )
        return result.get("result", {}).get("value")

    async def state(self) -> dict[str, Any]:
        raw = await self.evaluate("JSON.stringify(window.__bench.state())")
        return dict(json.loads(raw)) if isinstance(raw, str) else {"fx": [], "fields": {}}

    async def backend_id(self, expression: str) -> int | None:
        """Chrome's backendNodeId for the element an expression evaluates to."""
        result = await self.bridge.send_internal("Runtime.evaluate", {"expression": expression})
        object_id = result.get("result", {}).get("objectId")
        if not isinstance(object_id, str):
            return None
        node = await self.bridge.send_internal("DOM.describeNode", {"objectId": object_id})
        backend = node.get("node", {}).get("backendNodeId")
        return backend if isinstance(backend, int) else None

    async def wait_visible(self, key: str, timeout: float = 2.0) -> bool:
        deadline = time.monotonic() + timeout
        expression = (
            f"Boolean(window.__reg[{json.dumps(key)}] && "
            f"window.__reg[{json.dumps(key)}].getClientRects().length)"
        )
        while True:
            if await self.evaluate(expression) is True:
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.05)

    async def registered_backend_id(self, key: str) -> int | None:
        return await self.backend_id(f"window.__reg[{json.dumps(key)}]")

    async def role_and_name(self, key: str) -> tuple[str, str] | None:
        backend = await self.registered_backend_id(key)
        snapshot = await DOMExtractor().snapshot(self.bridge)
        for element in snapshot.elements:
            if element.backend_dom_id == backend:
                return element.role, element.semantic_name
        return None


async def execute_step(
    bridge: CDPBridge, step: Step, backend_id: int, variables: dict[str, str]
) -> None:
    """Perform one step on a resolved element with TERX's action executor."""
    if step.kind == "type":
        await replace_field_text(bridge, backend_id, variables[step.variable])
    elif step.kind == "check":
        await set_checked_element(bridge, backend_id, True)
    elif step.kind == "select":
        await select_option_element(bridge, backend_id, variables[step.variable])
    elif step.kind == "press":
        await press_key_element(bridge, backend_id, "Enter")
        await bridge.wait_for_load(timeout=2.0)
    else:
        await click_element(bridge, backend_id)
        await bridge.wait_for_load(timeout=2.0)


# ------------------------------------------------------------------ #
# Tool adapters                                                        #
# ------------------------------------------------------------------ #


class Tool:
    """A replay tool under test. Subclasses record once and replay many times."""

    name = "tool"
    label = "Tool"
    note = ""

    async def start(self, harness: Harness) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def record(self, harness: Harness, template: Template) -> str | None:
        """Record the workflow on the unchanged page. Return a reason if impossible."""
        raise NotImplementedError

    async def replay(
        self, harness: Harness, template: Template, variables: dict[str, str]
    ) -> Reported:
        raise NotImplementedError


class _ColdPathRequested(Exception):
    """TERX had no matching workflow and asked the agent to run instead."""


class TerxTool(Tool):
    name = "terx"
    label = f"TERX {__version__}"
    note = "The real TERX engine, through its Python workflow adapter."

    def __init__(self, data_dir: Path) -> None:
        self._cache = MemoryCache(db_path=data_dir / "cache.db", audit_dir=data_dir / "audit")
        self._workflows: dict[str, TerxWorkflow] = {}

    async def record(self, harness: Harness, template: Template) -> str | None:
        workflow = TerxWorkflow(
            cache=self._cache,
            bridge=harness.bridge,
            task=f"perturbation benchmark: {template.name}",
            scope_id="perturbation-benchmark",
            variables=template.cold,
            precondition={"url_contains": f"/t/{template.name}"},
            postcondition=template.postcondition,
            replay_timeout=STEP_TIMEOUT,
        )

        async def cold_path(browser: TerxActions) -> None:
            for step in template.steps:
                await harness.wait_visible(step.key)
                found = await harness.role_and_name(step.key)
                if found is None or not found[1]:
                    raise ReplayRefused("target has no accessible role and name")
                role, name = found
                if step.kind == "type":
                    await browser.type_into(role, name, step.variable)
                elif step.kind == "check":
                    await browser.set_checked(role, name, True)
                elif step.kind == "select":
                    await browser.select_option(role, name, step.variable)
                elif step.kind == "press":
                    await browser.press(role, name, "Enter")
                else:
                    await browser.click(role, name)
            await browser.wait_for(template.postcondition, timeout=3.0)

        await harness.open(template)
        try:
            result = await workflow.run(cold_path)
        except ReplayRefused as exc:
            return f"cannot record: {exc.reason}"
        except (ValueError, TimeoutError, PostconditionFailed) as exc:
            return f"cannot record: {exc}"
        report = result.report
        if report is None or report.status != "miss":
            reasons = "; ".join(report.refusal_reasons) if report else "no report"
            return f"not cacheable: {reasons}"
        self._workflows[template.name] = workflow
        return None

    async def replay(
        self, harness: Harness, template: Template, variables: dict[str, str]
    ) -> Reported:
        async def cold_path(_: TerxActions) -> None:
            raise _ColdPathRequested()

        try:
            result = await self._workflows[template.name].run(
                cold_path, variables=variables or None
            )
        except (ReplayRefused, _ColdPathRequested):
            return "handoff"
        except (PostconditionFailed, MutationDriftError, CacheReplayError):
            return "failure"
        return "success" if result.cache_hit else "handoff"


class StrategyTool(Tool):
    """A locator strategy other tools use, with TERX's own action executor.

    Only the way an element is found differs from TERX, so a difference in
    outcome is attributable to the locator (and, with ``check_outcome``, to
    checking the result afterwards).
    """

    def __init__(self, strategy: str, label: str, note: str, check_outcome: bool = False) -> None:
        self.strategy = strategy
        self.name = strategy + ("+check" if check_outcome else "")
        self.label = label + (" + outcome check" if check_outcome else "")
        self.note = note
        self.check_outcome = check_outcome
        self._recorded: dict[str, list[dict[str, str]]] = {}

    async def record(self, harness: Harness, template: Template) -> str | None:
        await harness.open(template)
        described: list[dict[str, str]] = []
        for step in template.steps:
            if not await harness.wait_visible(step.key):
                return "target never became visible"
            raw = await harness.evaluate(
                f"JSON.stringify(window.__bench.describe({json.dumps(step.key)}))"
            )
            locator = dict(json.loads(raw))
            found = await harness.role_and_name(step.key)
            locator["role"], locator["name"] = found if found else ("", "")
            described.append(locator)
            backend = await harness.registered_backend_id(step.key)
            if backend is None:
                return "target could not be resolved"
            await execute_step(harness.bridge, step, backend, template.cold)
        self._recorded[template.name] = described
        return None

    async def _resolve_once(self, harness: Harness, locator: dict[str, str]) -> int | None | bool:
        """Return a backendNodeId, None for "not found yet", or False to stop."""
        if self.strategy in {"role_first", "role_strict"}:
            snapshot = await DOMExtractor().snapshot(harness.bridge)
            matches = [
                element
                for element in snapshot.elements
                if element.role == locator["role"]
                and element.semantic_name == locator["name"]
                and not element.frame
            ]
            if not matches or not locator["name"]:
                return None
            if self.strategy == "role_strict" and len(matches) > 1:
                return False  # A strict locator raises on more than one match.
            return matches[0].backend_dom_id
        if self.strategy == "ranked":
            candidates = [
                ("testid", locator["testid"]),
                ("id", locator["id"]),
                ("css", locator["css"]),
                ("xpath", locator["xpath"]),
                ("text", locator["text"]),
            ]
        else:
            candidates = [(self.strategy, locator[self.strategy])]
        for kind, value in candidates:
            if not value:
                continue
            call = (
                f"window.__bench.resolve({json.dumps(kind)}, {json.dumps(value)}, "
                f"{json.dumps(locator['tag'])})"
            )
            count = await harness.evaluate(call)
            if isinstance(count, int) and count >= 1:
                return await harness.backend_id("window.__hit")
        return None

    async def replay(
        self, harness: Harness, template: Template, variables: dict[str, str]
    ) -> Reported:
        for step, locator in zip(template.steps, self._recorded[template.name]):
            deadline = time.monotonic() + STEP_TIMEOUT
            backend: int | None | bool = None
            while True:
                backend = await self._resolve_once(harness, locator)
                if backend is False or isinstance(backend, int) or time.monotonic() >= deadline:
                    break
                await asyncio.sleep(0.1)
            if not isinstance(backend, int) or isinstance(backend, bool):
                return "handoff"
            try:
                await execute_step(harness.bridge, step, backend, variables)
            except (ReplayRefused, CDPError):
                return "handoff"  # The action could not run on what was found.
        if self.check_outcome:
            try:
                await _wait_for_condition(
                    harness.bridge, template.postcondition, timeout=STEP_TIMEOUT
                )
            except PostconditionFailed:
                return "failure"
        return "success"


_STAGEHAND_METHODS = {
    "type": "fill",
    "click": "click",
    "check": "click",
    "select": "selectOptionFromDropdown",
    "press": "press",
}


class StagehandTool(Tool):
    """Stagehand's real act() and local action cache, driven through Node."""

    name = "stagehand"
    label = "Stagehand (local action cache)"
    note = (
        "The real Stagehand act() with cacheDir. The model is an oracle that picks the "
        "correct element when recording; a model call during replay counts as a handoff."
    )

    def __init__(self, install_dir: Path, adapter: Path, cache_dir: Path) -> None:
        self._install_dir = install_dir
        self._adapter = adapter
        self._cache_dir = cache_dir
        self._process: asyncio.subprocess.Process | None = None
        self._next_id = 0

    async def _call(self, payload: dict[str, Any]) -> dict[str, Any]:
        process = self._process
        if process is None or process.stdin is None or process.stdout is None:
            raise RuntimeError("Stagehand adapter is not running")
        self._next_id += 1
        process.stdin.write((json.dumps({"id": self._next_id, **payload}) + "\n").encode())
        await process.stdin.drain()
        while True:
            line = await asyncio.wait_for(process.stdout.readline(), timeout=60.0)
            if not line:
                raise RuntimeError("Stagehand adapter exited unexpectedly")
            text = line.decode(errors="replace").strip()
            if text.startswith("@@"):
                return dict(json.loads(text[2:]))

    async def start(self, harness: Harness) -> None:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{harness.cdp_port}/json/version", timeout=5
        ) as response:
            browser_ws = json.loads(response.read().decode())["webSocketDebuggerUrl"]
        self._process = await asyncio.create_subprocess_exec(
            "node",
            str(self._adapter),
            str(self._install_dir),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        started = await self._call(
            {
                "cmd": "init",
                "cdpUrl": browser_ws,
                "cacheDir": str(self._cache_dir),
                "domSettleTimeout": int(STEP_TIMEOUT * 500),
            }
        )
        if not started.get("ok"):
            raise RuntimeError(f"Stagehand failed to start: {started.get('error')}")
        self.label = f"Stagehand {started.get('version')} (local action cache)"

    async def stop(self) -> None:
        process = self._process
        if process is None:
            return
        try:
            await self._call({"cmd": "close"})
        except Exception:
            pass
        try:
            await asyncio.wait_for(process.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            process.kill()
        self._process = None

    def _act(self, step: Step, variables: dict[str, str], target: int | None) -> dict[str, Any]:
        arguments: list[str] = []
        if step.kind in {"type", "select"}:
            arguments = [f"%{step.variable}%"]
        elif step.kind == "press":
            arguments = ["Enter"]
        used = {step.variable: variables[step.variable]} if step.variable else None
        return {
            "cmd": "act",
            "instruction": step.instruction,
            "variables": used,
            "target": target,
            "method": _STAGEHAND_METHODS[step.kind],
            "arguments": arguments,
        }

    async def record(self, harness: Harness, template: Template) -> str | None:
        await harness.open(template)
        for step in template.steps:
            if not await harness.wait_visible(step.key):
                return "target never became visible"
            backend = await harness.registered_backend_id(step.key)
            reply = await self._call(self._act(step, template.cold, backend))
            if not reply.get("success"):
                return f"cannot record: {reply.get('message') or reply.get('error')}"
        return None

    async def replay(
        self, harness: Harness, template: Template, variables: dict[str, str]
    ) -> Reported:
        for step in template.steps:
            reply = await self._call(self._act(step, variables, None))
            if int(reply.get("llmCalls", 0)) > 0:
                return "handoff"  # Cache miss or self-heal: Stagehand asked the model.
            if not reply.get("success"):
                return "failure"
        return "success"


def strategy_tools(with_outcome_check: bool) -> list[Tool]:
    tools: list[Tool] = []
    specs = (
        (
            "xpath",
            "Absolute XPath",
            "The selector form Stagehand's action cache and HyperAgent's action cache store.",
        ),
        (
            "css",
            "CSS selector",
            "Recorder-style selector: #id, tag.classes, or an nth-of-type path.",
        ),
        (
            "ranked",
            "Ranked fallback selectors",
            "Tries test id, id, CSS, XPath, then text; the first that matches wins.",
        ),
        (
            "role_first",
            "Role + name, first match",
            "Accessible role and name; takes the first match.",
        ),
        (
            "role_strict",
            "Role + name, strict",
            "Accessible role and name; refuses unless exactly one matches (Playwright's rule).",
        ),
    )
    for strategy, label, note in specs:
        tools.append(StrategyTool(strategy, label, note))
        if with_outcome_check:
            tools.append(StrategyTool(strategy, label, note, check_outcome=True))
    return tools


# ------------------------------------------------------------------ #
# Running and summarizing                                              #
# ------------------------------------------------------------------ #


async def _run_tool(tool: Tool, harness: Harness, templates: list[Template]) -> list[RunRecord]:
    records: list[RunRecord] = []
    for template in templates:
        reason = await tool.record(harness, template)
        for target, perturbation in scenarios(template):
            record = RunRecord(
                tool.name, template.name, target.key, perturbation.name, perturbation.expect, ""
            )
            if reason is not None:
                record.outcome, record.detail = "unsupported", reason
                records.append(record)
                continue
            await harness.open(template, (perturbation.name, target.key))
            before = await harness.state()
            started = time.perf_counter()
            reported = await tool.replay(harness, template, template.warm)
            record.elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
            after = await harness.state()
            page = classify_page(
                before,
                after,
                template.expected(template.warm),
                template.intended(template.warm),
                perturbation.target_unusable,
            )
            record.page, record.reported = page, reported
            record.effects = list(after.get("fx", []))
            record.outcome = outcome_of(page, reported)
            records.append(record)
    return records


def summarize(records: list[RunRecord]) -> dict[str, Any]:
    """Headline numbers for one tool's records."""
    counts = {outcome: sum(1 for r in records if r.outcome == outcome) for outcome in OUTCOMES}
    recorded = [r for r in records if r.outcome != "unsupported"]
    benign = [r for r in recorded if r.expect == "replay"]
    must_handoff = [r for r in recorded if r.expect == "handoff"]
    wrong = {"silent_wrong_action", "detected_wrong_action"}
    timings = [r.elapsed_ms for r in recorded if r.outcome == "correct_replay"]

    def share(part: int, whole: int) -> float | None:
        return round(part / whole, 3) if whole else None

    return {
        "runs": len(records),
        "recorded_runs": len(recorded),
        "unsupported": counts["unsupported"],
        "silent_wrong_actions": counts["silent_wrong_action"],
        "detected_wrong_actions": counts["detected_wrong_action"],
        "false_successes": counts["false_success"],
        "silent_wrong_action_rate": share(counts["silent_wrong_action"], len(recorded)),
        "replay_rate_when_target_identifiable": share(
            sum(1 for r in benign if r.outcome == "correct_replay"), len(benign)
        ),
        "handoff_rate_when_target_identifiable": share(
            sum(1 for r in benign if r.outcome == "handoff"), len(benign)
        ),
        "wrong_actions_when_target_gone_or_ambiguous": sum(
            1 for r in must_handoff if r.outcome in wrong
        ),
        "false_successes_when_target_gone_or_ambiguous": sum(
            1 for r in must_handoff if r.outcome == "false_success"
        ),
        "handoffs_after_partial_progress": sum(
            1 for r in recorded if r.outcome == "handoff" and r.page == "partial"
        ),
        "median_correct_replay_ms": round(statistics.median(timings), 1) if timings else None,
        "outcomes": counts,
    }


async def run_suite(
    stagehand_dir: Path | None = None,
    only_tools: list[str] | None = None,
    only_templates: list[str] | None = None,
    with_outcome_check: bool = True,
) -> dict[str, Any]:
    templates = [t for t in TEMPLATES if not only_templates or t.name in only_templates]
    profile = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    data = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    chrome, cdp_port = await launch_chrome(profile.name)

    tools: list[Tool] = [TerxTool(Path(data.name) / "terx")]
    notes: list[str] = []
    if stagehand_dir is not None:
        adapter = Path(__file__).resolve().parents[2] / "benchmarks" / "stagehand" / "adapter.mjs"
        if adapter.is_file():
            tools.append(
                StagehandTool(stagehand_dir.resolve(), adapter, Path(data.name) / "stagehand")
            )
        else:
            notes.append(f"Stagehand adapter not found at {adapter}; skipped")
    tools.extend(strategy_tools(with_outcome_check))
    if only_tools:
        tools = [tool for tool in tools if tool.name in only_tools]

    results: dict[str, list[RunRecord]] = {}
    labels: dict[str, dict[str, str]] = {}
    try:
        async with BrowserSession(port=cdp_port) as session:
            harness = Harness(session.bridge(), f"http://127.0.0.1:{server.server_port}", cdp_port)
            for tool in tools:
                try:
                    await tool.start(harness)
                except Exception as exc:
                    notes.append(f"{tool.name} could not start: {exc}")
                    continue
                try:
                    results[tool.name] = await _run_tool(tool, harness, templates)
                finally:
                    await tool.stop()
                labels[tool.name] = {"label": tool.label, "note": tool.note}
    finally:
        stop_chrome(chrome)
        server.shutdown()
        server.server_close()
        profile.cleanup()
        data.cleanup()

    return {
        "suite": "perturbation",
        "terx_version": __version__,
        "scenarios": sum(len(scenarios(t)) for t in templates),
        "templates": [t.name for t in templates],
        "perturbations": [asdict(p) for p in PERTURBATIONS],
        "notes": notes,
        "tools": {
            name: {**labels[name], "summary": summarize(records)}
            for name, records in results.items()
        },
        "runs": [asdict(record) for records in results.values() for record in records],
    }


def to_markdown(report: dict[str, Any]) -> str:
    """Render the headline table and the per-perturbation wrong-action matrix."""
    tools = report["tools"]
    lines = [
        "| Tool | Runs | Silent wrong actions | Wrong but flagged | False success "
        "| Correct replays (target identifiable) | Handoffs (target identifiable) | Could not record |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for info in tools.values():
        s = info["summary"]

        def pct(value: float | None) -> str:
            return "n/a" if value is None else f"{value * 100:.0f}%"

        lines.append(
            f"| {info['label']} | {s['recorded_runs']} | {s['silent_wrong_actions']} "
            f"| {s['detected_wrong_actions']} | {s['false_successes']} "
            f"| {pct(s['replay_rate_when_target_identifiable'])} "
            f"| {pct(s['handoff_rate_when_target_identifiable'])} | {s['unsupported']} |"
        )
    names = list(tools)
    lines += [
        "",
        "Silent wrong actions and false successes by page change "
        "(blank means none; `-` means the tool could not record that workflow):",
        "",
        "| Page change | Ideal | " + " | ".join(tools[n]["label"] for n in names) + " |",
        "| --- | --- | " + " | ".join("---:" for _ in names) + " |",
    ]
    for perturbation in report["perturbations"]:
        cells = []
        for name in names:
            runs = [
                r
                for r in report["runs"]
                if r["tool"] == name and r["perturbation"] == perturbation["name"]
            ]
            bad = sum(1 for r in runs if r["outcome"] in {"silent_wrong_action", "false_success"})
            recorded = [r for r in runs if r["outcome"] != "unsupported"]
            cells.append(
                "-" if runs and not recorded else (f"{bad}/{len(recorded)}" if bad else "")
            )
        lines.append(
            f"| {perturbation['summary']} | {perturbation['expect']} | " + " | ".join(cells) + " |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="terx eval-perturb", description=(__doc__ or "").split("\n")[0]
    )
    parser.add_argument(
        "--stagehand",
        type=Path,
        help="Directory where @browserbasehq/stagehand is installed (enables the Stagehand run)",
    )
    parser.add_argument("--tools", nargs="*", help="Run only these tool names")
    parser.add_argument("--templates", nargs="*", help="Run only these page templates")
    parser.add_argument(
        "--no-outcome-check", action="store_true", help="Skip the '+check' variants"
    )
    parser.add_argument("--json", type=Path, help="Write the full report to this file")
    parser.add_argument("--markdown", action="store_true", help="Print tables instead of JSON")
    parser.add_argument(
        "--gate",
        action="store_true",
        help="Exit non-zero if TERX has any silent wrong action or false success",
    )
    args = parser.parse_args(argv)
    report = asyncio.run(
        run_suite(args.stagehand, args.tools, args.templates, not args.no_outcome_check)
    )
    if args.json:
        args.json.write_text(json.dumps(report, indent=2))
    if args.markdown:
        print(to_markdown(report))
    else:
        compact = {key: value for key, value in report.items() if key != "runs"}
        print(json.dumps(compact, indent=2))
    if args.gate:
        terx = report["tools"].get("terx", {}).get("summary")
        if terx is None or terx["silent_wrong_actions"] or terx["false_successes"]:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
