"""A browser that octo drives over stdin/stdout, one JSON object per line.

This file runs inside the tools image, next to the app, so it imports nothing
from octo. It performs the actions a person would (click, type, upload, go
back) and reports what the page then shows.
"""

from __future__ import annotations

import json
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
import zlib
from urllib.parse import urljoin, urlparse

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}
ACTION_TIMEOUT_MS = 5000
CHECK_TIMEOUT_S = 4.0
MAX_ELEMENTS = 60
MAX_TEXT = 1800


def _png() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    size = 32
    rows = (b"\0" + b"\x2f\x6f\xed" * size) * size
    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


PNG = _png()

# Runs before the page's own scripts. A control is idle when it is made to be pressed
# but neither the browser nor any script reacts to it. When in doubt it says no, for
# example if the app listens for every click on the whole document.
WATCH = r"""(() => {
  const kinds = ['click', 'mousedown', 'mouseup', 'pointerdown', 'pointerup', 'touchstart', 'touchend'];
  const listening = new WeakSet();
  const add = EventTarget.prototype.addEventListener;
  EventTarget.prototype.addEventListener = function (type, listener, options) {
    // The browser driver listens on the window too, and that says nothing about the app.
    const own = () => (this || window) === window && new Error().stack.includes('InjectedScript');
    if (listener && kinds.includes(type) && !own()) listening.add(this || window);
    return add.call(this, type, listener, options);
  };
  const reactHandler = /^on(Click|Mouse(Down|Up)|Pointer(Down|Up)|Touch(Start|End))(Capture)?$/;
  const reacts = (node) => {
    const own = kinds.some((kind) => node['on' + kind]) || listening.has(node);
    if (node === window) return own;
    const keys = Object.keys(node);
    const props = node[keys.find((key) => /^__react(Props|EventHandlers)\$/.test(key))];
    if (props && Object.keys(props).some((key) => reactHandler.test(key) && props[key])) return true;
    // React listens for everything on its root, where it also sets an empty onclick,
    // and then looks at the props above.
    const root = keys.some((key) => key.startsWith('__reactContainer$') || (node !== document && key.startsWith('_reactListening')));
    return !root && own;
  };
  window.__octoIdle = (e) => {
    const input = e.tagName === 'INPUT' && ['button', 'submit'].includes(e.type);
    if (e.disabled || e.tagName.includes('-') || e.getAttribute('aria-disabled') === 'true') return false;
    if (e.tagName === 'A') {
      const href = (e.getAttribute('href') || '').trim();
      if (href && href !== '#' && !/^javascript:\s*(void\b[^;]*)?;?$/i.test(href)) return false;
    } else if (e.tagName !== 'BUTTON' && !input && e.getAttribute('role') !== 'button') return false;
    if (e.form && ['submit', 'reset'].includes(e.type)) return false;
    if (['popovertarget', 'commandfor'].some((name) => e.hasAttribute(name))) return false;
    if (e.closest('label,summary') || (e.parentElement && e.parentElement.closest('a[href]'))) return false;
    if ([...e.querySelectorAll('*')].some(reacts)) return false;
    for (let node = e; node; node = node.parentNode) if (node.shadowRoot || reacts(node)) return false;
    return !reacts(window);
  };
  window.__octoChanges = () => {
    const seen = {count: 0};
    new MutationObserver((list) => { seen.count += list.length; })
      .observe(document, {childList: true, characterData: true, subtree: true});
    return seen;
  };
})()"""

# Lists what a person can act on. Elements stay in window.__octo so a selector
# can be checked against the exact element it was made for.
COLLECT = """(max) => {
  const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim().slice(0, 80);
  const seen = (e) => {
    const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const native = 'a[href],button,input:not([type=hidden]),textarea,select,summary,' +
    '[role=button],[role=link],[role=checkbox],[role=switch],[role=radio],[role=tab],' +
    '[role=menuitem],[role=option],[role=combobox],[contenteditable=true],[onclick]';
  const found = [...document.querySelectorAll(native)].filter(
    (e) => seen(e) || (e.tagName === 'INPUT' && e.type === 'file'));
  // Many hand-built apps put the click handler on a plain div.
  for (const e of document.querySelectorAll('div,span,li,td,img,svg')) {
    if (getComputedStyle(e).cursor !== 'pointer' || !seen(e)) continue;
    if (e.closest(native) || e.closest('label') || e.querySelector(native)) continue;
    if (e.parentElement && getComputedStyle(e.parentElement).cursor === 'pointer') continue;
    found.push(e);
  }
  found.sort((a, b) => a.compareDocumentPosition(b) & 4 ? -1 : 1);
  window.__octo = found.slice(0, max);
  const path = (e) => {
    const parts = [];
    for (; e && e !== document.body && e.parentElement; e = e.parentElement) {
      const same = [...e.parentElement.children].filter((c) => c.tagName === e.tagName);
      parts.unshift(e.tagName.toLowerCase() + ':nth-of-type(' + (same.indexOf(e) + 1) + ')');
    }
    return 'body > ' + parts.join(' > ');
  };
  const roles = {A: 'link', BUTTON: 'button', TEXTAREA: 'textbox', SELECT: 'combobox', SUMMARY: 'button'};
  const inputs = {checkbox: 'checkbox', radio: 'radio', submit: 'button', button: 'button',
    reset: 'button', image: 'button', range: 'slider', number: 'spinbutton', file: 'file', search: 'searchbox'};
  const elements = window.__octo.map((e) => {
    const tag = e.tagName;
    const type = tag === 'INPUT' ? (e.type || 'text') : '';
    const role = e.getAttribute('role') || roles[tag] || (tag === 'INPUT' ? inputs[type] || 'textbox' : 'clickable');
    const label = e.labels && e.labels.length ? clean([...e.labels].map((l) => l.innerText).join(' ')) : '';
    const button = tag === 'INPUT' && ['submit', 'button', 'reset'].includes(type);
    const name = clean(e.getAttribute('aria-label')) || label || (button ? clean(e.value) : '') ||
      (['INPUT', 'SELECT', 'TEXTAREA'].includes(tag) ? '' : clean(e.innerText)) ||
      clean(e.placeholder) || clean(e.title) || clean(e.getAttribute('alt')) || clean(e.getAttribute('name'));
    const secret = type === 'password';
    return {
      tag: tag.toLowerCase(), type, role, name,
      id: e.id || '', field: e.getAttribute('name') || '', placeholder: e.getAttribute('placeholder') || '',
      testid: e.getAttribute('data-testid') || '',
      value: button || type === 'file' || secret ? '' : clean(typeof e.value === 'string' && tag !== 'LI' ? e.value : ''),
      checked: type === 'checkbox' || type === 'radio' ? e.checked : e.getAttribute('aria-checked') === 'true',
      idle: !!window.__octoIdle && window.__octoIdle(e),
      disabled: !!e.disabled || e.getAttribute('aria-disabled') === 'true',
      options: tag === 'SELECT' ? [...e.options].slice(0, 12).map((o) => clean(o.label || o.value)) : [],
      href: tag === 'A' ? e.getAttribute('href') : '', path: path(e),
    };
  });
  const broken = [...document.images].filter((i) => i.complete && i.naturalWidth === 0 && i.getAttribute('src') && new URL(i.src, location).host === location.host)
    .slice(0, 5).map((i) => clean(i.alt) || i.getAttribute('src').slice(0, 80));
  return {title: document.title, text: (document.body ? document.body.innerText : ''), elements, broken, more: found.length > max};
}"""


def forward(listen_port: int, host: str, port: int) -> None:
    """Make localhost:<listen_port> reach another container, as on a laptop."""
    server = socket.create_server(("127.0.0.1", listen_port))

    def pump(source: socket.socket, target: socket.socket) -> None:
        try:
            while data := source.recv(65536):
                target.sendall(data)
        except OSError:
            pass
        finally:
            for item in (source, target):
                try:
                    item.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def serve() -> None:
        while True:
            client, _ = server.accept()
            try:
                upstream = socket.create_connection((host, port), timeout=10)
                upstream.settimeout(None)
            except OSError:
                client.close()
                continue
            threading.Thread(target=pump, args=(client, upstream), daemon=True).start()
            threading.Thread(target=pump, args=(upstream, client), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()


def listening_ports() -> list[int]:
    ports = set()
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(name, encoding="ascii") as table:
                rows = table.read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            columns = row.split()
            # 0A is LISTEN. 127.0.0.11 is Docker's own DNS server.
            if columns[3] == "0A" and not columns[1].startswith("0B00007F"):
                ports.add(int(columns[1].rsplit(":", 1)[1], 16))
    return sorted(ports)


def probe(port: int) -> tuple[int, bool] | None:
    request = urllib.request.Request(
        f"http://localhost:{port}/", headers={"Accept": "text/html"}
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, "html" in response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as error:
        return error.code, "html" in (error.headers.get("Content-Type") or "")
    except (OSError, ValueError):
        return None


def find_app(preferred: list[int], only_preferred: bool, wait_s: float) -> dict:
    """Wait until some port serves a page. A 5xx page still counts as the app."""
    deadline = time.monotonic() + wait_s
    fallback = None
    first_answer = 0.0
    while time.monotonic() < deadline:
        ports = list(preferred)
        if not only_preferred:
            ports += [port for port in listening_ports() if port not in ports]
        for port in ports:
            answer = probe(port)
            if answer is None:
                continue
            status, is_html = answer
            if is_html and status != 404:
                return {"origin": f"http://localhost:{port}", "status": status}
            if fallback is None:
                fallback = {"origin": f"http://localhost:{port}", "status": status}
                first_answer = time.monotonic()
        # An API may answer before the page server does, so wait a little longer.
        if fallback is not None and time.monotonic() - first_answer > 15:
            return {**fallback, "no_page": True}
        time.sleep(0.5)
    if fallback is not None:
        return {**fallback, "no_page": True}
    raise RuntimeError("the app did not answer on any port")


def quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


class Driver:
    def __init__(self) -> None:
        from playwright.sync_api import sync_playwright

        self.playwright = sync_playwright().start()
        self.browser = self.playwright.chromium.launch(args=["--no-sandbox"])
        self.context = None
        self.page = None
        self.origin = ""
        self.events: list[dict] = []
        self.blocked = False

    def open(self, origin: str) -> dict:
        if self.context is not None:
            self.context.close()
        self.origin = origin.rstrip("/")
        self.events = []
        self.blocked = False
        self.context = self.browser.new_context(
            locale="en-US", timezone_id="UTC", viewport={"width": 1280, "height": 800}
        )
        self.context.set_default_timeout(ACTION_TIMEOUT_MS)
        self.context.add_init_script(WATCH)
        self.context.route("**/*", self._route)
        self.context.on("response", self._on_response)
        self.context.on("page", self._watch)
        self.page = self.context.new_page()
        return {}

    def _watch(self, page) -> None:
        page.on("pageerror", self._on_page_error)
        page.on("dialog", self._on_dialog)
        self.page = page  # a link that opens a new tab moves the person there

    def _route(self, route) -> None:
        request = route.request
        parsed = urlparse(request.url)
        if parsed.scheme in {"data", "blob"} or parsed.hostname in LOCAL_HOSTS:
            route.continue_()
            return
        if request.resource_type in {"script", "fetch", "xhr"}:
            self.blocked = True
        self.events.append({"kind": "blocked_external", "host": parsed.hostname or ""})
        route.abort("blockedbyclient")

    def _on_response(self, response) -> None:
        if response.status < 400:
            return
        parsed = urlparse(response.url)
        request = response.request
        self.events.append(
            {
                "kind": "http",
                "status": response.status,
                "method": request.method,
                "path": parsed.path[:200],
                "document": request.resource_type == "document",
            }
        )

    def _on_page_error(self, error) -> None:
        self.events.append(
            {
                "kind": "page_error",
                "message": str(error)[:300],
                # A blocked CDN script or outside API breaks pages only in here.
                "external": self.blocked,
            }
        )

    def _on_dialog(self, dialog) -> None:
        self.events.append({"kind": "dialog", "message": dialog.message[:200]})
        dialog.accept("octo" if dialog.type == "prompt" else "")

    def _settle(self) -> None:
        for state, timeout in (("domcontentloaded", 8000), ("networkidle", 2500)):
            try:
                self.page.wait_for_load_state(state, timeout=timeout)
            except Exception:  # noqa: BLE001 - a busy page is still usable
                pass
        self.page.wait_for_timeout(150)

    def step(self, step: dict) -> dict:
        self.events = []
        action = step["action"]
        at = self._point(step)
        before = self._before_idle_click(step) if action == "click" else None
        try:
            self._perform(action, step)
        except Exception as error:  # noqa: BLE001 - reported to the caller
            self._settle()
            message = str(error).split("Call log:")[0].strip()[:300]
            return {"done": False, "error": message, **self.look()}
        self._settle()
        nothing = self._nothing_happened(step, before) if before else False
        if nothing is None:
            nothing = self._still_nothing(step)
        if nothing:
            self.events.insert(0, {"kind": "idle_control", "name": str(step.get("name") or "a button")[:80]})
        return {"done": True, "at": at, **self.look()}

    def _before_idle_click(self, step: dict) -> dict | None:
        """If nothing seems connected to this control, remember how the page is now."""
        try:
            target = self.page.locator(step["selector"]).first
            if not target.evaluate("(e) => !!window.__octoIdle && window.__octoIdle(e)", timeout=ACTION_TIMEOUT_MS):
                return None
            self.page.evaluate("() => { window.__octoSeen = window.__octoChanges(); }")
            self.page.wait_for_timeout(400)
            # A page that changes by itself, like a clock, says nothing about the click.
            moving = self.page.evaluate("() => { const n = window.__octoSeen.count; window.__octoSeen.count = 0; return n > 0; }")
            return {"page": self.page, "url": self.page.url.rstrip("#"), "moving": moving}
        except Exception:  # noqa: BLE001 - the click itself reports what is wrong
            return None

    def _still_nothing(self, step: dict) -> bool:
        """Nothing is connected, yet the page changed. An earlier step may have caused that late, so click again."""
        before = self._before_idle_click(step)
        if not before:
            return False
        try:
            self._perform("click", step)
        except Exception:  # noqa: BLE001 - it can't be used any more, so the click did something
            return False
        self._settle()
        return bool(self._nothing_happened(step, before))

    def _nothing_happened(self, step: dict, before: dict) -> bool | None:
        """None: the page changed, but nothing says that this click did it."""
        self.page.wait_for_timeout(1200)
        try:
            if self.page is not before["page"] or self.page.url.rstrip("#") != before["url"]:
                return False
            if any(event["kind"] == "dialog" for event in self.events):
                return False
            # A script that was still loading may have connected it by now.
            if not self.page.locator(step["selector"]).first.evaluate("(e) => window.__octoIdle(e)", timeout=1000):
                return False
            if not before["moving"] and self.page.evaluate("() => window.__octoSeen.count > 0"):
                return None
            return True
        except Exception:  # noqa: BLE001 - the page went somewhere else
            return False

    def _point(self, step: dict) -> list[float] | None:
        """Where on the screen the thing to use is now, from 0 to 1. Only for showing it."""
        if "selector" not in step:
            return None
        try:
            box = self.page.locator(step["selector"]).first.bounding_box(timeout=1000)
            size = self.page.viewport_size
            x, y = (box["x"] + box["width"] / 2) / size["width"], (box["y"] + box["height"] / 2) / size["height"]
        except Exception:  # noqa: BLE001 - the step itself reports what is wrong
            return None
        return [round(x, 4), round(y, 4)] if 0 <= x <= 1 and 0 <= y <= 1 else None

    def _perform(self, action: str, step: dict) -> None:
        if action == "goto":
            self.page.goto(urljoin(self.origin + "/", step["path"].lstrip("/")), timeout=20000)
        elif action == "back":
            self.page.go_back()
        elif action == "reload":
            self.page.reload()
        elif action == "press":
            self.page.keyboard.press(step["key"])
        elif action == "wait":
            self.page.wait_for_timeout(2000)
        else:
            target = self.page.locator(self._current(step["selector"])).first
            if action == "click":
                target.click()
            elif action == "fill":
                target.fill(step["value"])
            elif action == "select":
                try:
                    target.select_option(label=step["value"], timeout=1500)
                except Exception:  # noqa: BLE001 - it may be the option's value
                    target.select_option(value=step["value"])
            elif action == "upload":
                name = step.get("value") or "octo-photo.png"
                is_image = name.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp"))
                target.set_input_files(
                    {
                        "name": name,
                        "mimeType": "image/png" if is_image else "text/plain",
                        "buffer": PNG if is_image else b"octo test file\n",
                    }
                )
            else:
                raise ValueError(f"unknown action {action}")

    def _current(self, selector: str) -> str:
        """A fix may turn a button into a link. For a person it is still the same control."""
        for old, new in (("role=button[", "role=link["), ("role=link[", "role=button[")):
            other = new + selector.removeprefix(old)
            if selector.startswith(old) and not self.page.locator(selector).count() and self.page.locator(other).count() == 1:
                return other
        return selector

    def _selector(self, index: int, item: dict) -> str:
        """The most readable selector that still finds exactly this element."""
        tag = item["tag"]
        options = []
        if item["testid"]:
            options.append(f"[data-testid={quote(item['testid'])}]")
        if item["name"] and item["role"] not in {"clickable", "file"}:
            options.append(f"role={item['role']}[name={quote(item['name'])}s]")
        if item["field"]:
            options.append(f"{tag}[name={quote(item['field'])}]")
        if item["id"] and not any(char.isdigit() or char == ":" for char in item["id"]):
            options.append(f"[id={quote(item['id'])}]")
        if item["placeholder"]:
            options.append(f"{tag}[placeholder={quote(item['placeholder'])}]")
        for selector in options:
            try:
                found = self.page.locator(selector)
                if found.count() == 1 and found.evaluate(
                    "(e, i) => window.__octo[i] === e", index, timeout=1000
                ):
                    return selector
            except Exception:  # noqa: BLE001 - try the next kind of selector
                continue
        return item["path"]

    def _address(self) -> str:
        """What follows the origin. Many apps keep their pages behind the “#”."""
        current = urlparse(self.page.url)
        return current.path + "".join(
            mark + part for mark, part in (("?", current.query), ("#", current.fragment)) if part
        )

    def look(self) -> dict:
        page = None
        for _ in range(3):
            try:
                page = self.page.evaluate(COLLECT, MAX_ELEMENTS)
                break
            except Exception:  # noqa: BLE001 - the page was navigating
                self._settle()
        if page is None:
            page = {"title": "", "text": "", "elements": [], "broken": [], "more": False}
        elements = []
        for index, item in enumerate(page["elements"]):
            elements.append(
                {
                    "ref": index + 1,
                    "selector": self._selector(index, item),
                    **{
                        key: item[key]
                        for key in ("role", "name", "type", "value", "checked", "disabled", "options", "href", "idle")
                        if item[key]
                    },
                }
            )
        text = " \n".join(line.strip() for line in page["text"].splitlines() if line.strip())
        return {
            "path": self._address(),
            "title": page["title"][:120],
            "text": text[:MAX_TEXT],
            "text_cut": len(text) > MAX_TEXT,
            "elements": elements,
            "more_elements": page["more"],
            "broken_images": page["broken"],
            "events": self.events[:20],
        }

    def picture(self) -> dict:
        """What the page looks like now, small enough to send. Nothing in it changes."""
        session = self.context.new_cdp_session(self.page)
        try:
            view = session.send("Page.getLayoutMetrics")["cssVisualViewport"]
            shot = session.send(
                "Page.captureScreenshot",
                {
                    "format": "jpeg",
                    "quality": 45,
                    "clip": {
                        "x": view["pageX"],
                        "y": view["pageY"],
                        "width": view["clientWidth"],
                        "height": view["clientHeight"],
                        "scale": 800 / view["clientWidth"],
                    },
                },
            )
        finally:
            session.detach()
        return {"jpeg": shot["data"]}

    def check(self, check: dict) -> dict:
        kind = check["kind"]
        value = " ".join(str(check.get("value", "")).split()).casefold()
        absent = kind == "no_text"
        if absent:
            self.page.wait_for_timeout(1000)
        deadline = time.monotonic() + CHECK_TIMEOUT_S
        while True:
            if kind in {"text", "no_text"}:
                body = self.page.evaluate(
                    "() => document.body.innerText + '\\n' + [...document.querySelectorAll("
                    "'input:not([type=password]):not([type=hidden]),textarea')].map((e) => e.value).join('\\n')"
                )
                holds = (value in " ".join(body.split()).casefold()) != absent
            elif kind == "url":
                holds = value in self._address().casefold()
            else:
                raise ValueError(f"unknown check {kind}")
            if holds or time.monotonic() > deadline:
                return {"holds": holds}
            self.page.wait_for_timeout(200)


def main() -> None:
    config = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
    for listen_port, host, port in config.get("forwards", []):
        forward(listen_port, host, port)
    if config.get("wait"):
        threading.Event().wait()
    driver = None
    for line in sys.stdin:
        request = json.loads(line)
        op = request.pop("op")
        try:
            if op == "find_app":
                result = find_app(**request)
            else:
                driver = driver or Driver()
                if op not in {"open", "step", "check", "picture"}:
                    raise ValueError(f"unknown op {op}")
                result = getattr(driver, op)(**request)
            reply = {"ok": True, "result": result}
        except Exception as error:  # noqa: BLE001 - the caller decides
            reply = {"ok": False, "error": str(error)[:500]}
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
