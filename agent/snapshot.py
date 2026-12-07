"""DOM -> PageSnapshot: the page's visible text plus numbered controls the model may use.

Each control gets a data-agent-ref attribute so an action's ref maps back to exactly one element.
Hidden inputs and every control inside the site profile's money containers are left out, so the
model cannot click Pay or fill the payment OTP: it never sees them.
"""

from agent.schemas import Element, PageSnapshot

TEXT_LIMIT = 3000

_JS = r"""
(hidden) => {
  document.querySelectorAll('[data-agent-ref]').forEach(e => e.removeAttribute('data-agent-ref'));
  const squash = s => (s || '').replace(/\s+/g, ' ').trim();
  const excluded = el => hidden.some(sel => el.closest(sel));
  const visible = el => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const nodes = document.querySelectorAll('a[href], button, input, select, textarea, [role=button]');
  const out = [];
  let ref = 0;
  for (const el of nodes) {
    if (el.type === 'hidden' || el.disabled || !visible(el) || excluded(el)) continue;
    const tag = el.tagName.toLowerCase();
    let role = tag === 'a' ? 'link' : tag, label;
    if (tag === 'input' || tag === 'textarea') {
      role = el.type === 'submit' || el.type === 'button' ? 'button' : 'textbox';
      label = squash(el.getAttribute('aria-label') || el.placeholder || el.name || el.value);
      if (role === 'textbox' && el.value) label += ` (current value: '${el.value}')`;
    } else {
      label = squash(el.innerText || el.getAttribute('aria-label') || el.title || el.value);
    }
    let context = '';
    for (let p = el.parentElement; p && p !== document.body; p = p.parentElement) {
      const t = squash(p.innerText);
      if (t.length > label.length + 2) { context = t.slice(0, 160); break; }
    }
    ref += 1;
    el.setAttribute('data-agent-ref', String(ref));
    out.push({ref, role, label: label.slice(0, 80), context});
  }
  const text = (document.body.innerText || '').replace(/\n\s*\n+/g, '\n').trim();
  return {url: location.href, title: document.title, text, elements: out};
}
"""


def take(page, hidden_selectors) -> PageSnapshot:
    data = page.evaluate(_JS, list(hidden_selectors))
    text = data["text"]
    if len(text) > TEXT_LIMIT:
        text = text[:TEXT_LIMIT] + "\n…(truncated)"
    return PageSnapshot(url=data["url"], title=data["title"], text=text,
                        elements=[Element(**e) for e in data["elements"]])
