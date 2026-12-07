import os, re, time, csv, base64, shutil, socket, subprocess, threading, queue
from urllib.parse import quote, urljoin
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import requests
from bs4 import BeautifulSoup

IMPPAT = "https://cb.imsc.res.in/imppat"
SEARCH_URL = IMPPAT + "/basicsearch/phytochemical"
DETAIL_URL = IMPPAT + "/phytochemical-detailedpage/{}"
# Direct IMPPAT 3D SDF file (confirmed: .../images/3D/SDF/IMPPAT3_PHYID000003_3D.sdf)
FALLBACK_3D = [IMPPAT + "/images/3D/SDF/{}_3D.sdf"]
PUG = "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound"
PORT = 9222
# Current IMPPAT ids look like IMPPAT3_PHYID000003 (older ones: IMPHY000003)
ID_RE = r"(?:IMPPAT\d*_PHYID\d+|IMPHY\d{6})"
PROFILE = os.path.abspath("chrome_profile")
CHALLENGE = ("just a moment", "attention required", "verify you are human",
             "security verification")

FETCH_JS = """
const url = arguments[0], done = arguments[arguments.length - 1];
fetch(url, {credentials: 'include'}).then(async r => {
  const b = new Uint8Array(await r.arrayBuffer());
  let s = '';
  for (let i = 0; i < b.length; i += 32768)
    s += String.fromCharCode.apply(null, b.subarray(i, i + 32768));
  done({status: r.status, b64: btoa(s)});
}).catch(e => done({status: 0, err: String(e)}));
"""
# Find the "Indian medicinal plant" box on the search page (falls back to 3rd box)
JS_BOX = """
const ins = [...document.querySelectorAll('input')].filter(e => e.offsetParent &&
  ['text', 'search', ''].includes((e.type || '').toLowerCase()));
const rowText = e => { let n = e;
  while (n.parentElement && n.parentElement.querySelectorAll('input').length <= 1) n = n.parentElement;
  return n.innerText || ''; };
return ins.find(e => /indian medicinal plant/i.test(rowText(e))) || ins[2] || null;
"""
JS_LIST = """
return [...document.querySelectorAll('input')].filter(e => e.offsetParent)
  .map(e => (e.type || 'text') + ' id=' + e.id + ' name=' + e.name + ' ph=' + (e.placeholder || '')).join(' | ');
"""
JS_SUBMIT = """
const pick = [...document.querySelectorAll('button, input[type=submit], input[type=button]')]
  .find(b => b.offsetParent && /^\\s*search\\s*$/i.test((b.innerText || b.value || '')));
if (pick) { pick.click(); return true; } return false;
"""
JS_PRESS = """
const b = arguments[0];
['mousedown', 'mouseup', 'click'].forEach(t => b.dispatchEvent(
  new MouseEvent(t, {bubbles: true, cancelable: true, view: window})));
if (window.jQuery) { try { window.jQuery(b).trigger('mousedown'); } catch (e) {} }
"""
JS_AUTOCOMPLETE = """
const it = document.querySelector('.ui-menu-item, .tt-suggestion, .autocomplete-suggestion, .typeahead li');
if (it && it.offsetParent) { it.click(); return true; } return false;
"""
JS_ROWS = """
const ID = /(?:IMPPAT\\d*_PHYID\\d+|IMPHY\\d{6})/;
const IDG = /(?:IMPPAT\\d*_PHYID\\d+|IMPHY\\d{6})/g;
const out = {};
document.querySelectorAll('tr').forEach(tr => {
  const tds = [...tr.querySelectorAll('td')];
  const k = tds.findIndex(td => ID.test(td.innerText));
  if (k < 0) return;
  out[tds[k].innerText.match(ID)[0]] = [
    tds[0] && k > 0 ? tds[0].innerText.replace(/\\s+/g, ' ').trim() : '',
    tds[k + 1] ? tds[k + 1].innerText.trim() : ''];
});
(document.body.innerText.match(IDG) || []).forEach(i => { if (!(i in out)) out[i] = ['', '']; });
return out;
"""
JS_PAGE_LEN = """
const s = document.querySelector('select[name$="_length"]');
if (s) { const v = [...s.options].map(o => o.value);
  s.value = v.includes('-1') ? '-1' : v.sort((a, b) => b - a)[0];
  s.dispatchEvent(new Event('change', {bubbles: true})); }
"""
JS_NEXT = """
const n = document.querySelector('.paginate_button.next:not(.disabled), li.next:not(.disabled) a, a.next:not(.disabled)');
if (!n) return false; n.click(); return true;
"""


def safe(s):
    return re.sub(r"[^\w\-.]+", "_", s.strip())[:80] or "unknown"


def find_chrome():
    c = [os.path.join(os.environ.get(k, ""), r"Google\Chrome\Application\chrome.exe")
         for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
    c += ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
    for p in c:
        if os.path.exists(p):
            return p
    return shutil.which("google-chrome") or shutil.which("chrome")


class Resp:
    def __init__(self, status, content):
        self.status_code, self.content = status, content
        self.text = content.decode("utf-8", "ignore")


class Browser:
    """Normal Chrome (started without Selenium) that you verify by hand. Selenium
    attaches afterwards and works inside that same trusted window."""

    def __init__(self, log):
        self.log, self.drv = log, None
        self.should_stop = lambda: False

    @staticmethod
    def port_open():
        with socket.socket() as s:
            s.settimeout(0.5)
            return s.connect_ex(("127.0.0.1", PORT)) == 0

    def launch(self):
        if self.port_open():
            self.log("Chrome is already open. Finish the check there.")
            return
        chrome = find_chrome()
        if not chrome:
            raise RuntimeError("Google Chrome was not found. Install it first.")
        subprocess.Popen([chrome, f"--remote-debugging-port={PORT}",
                          f"--user-data-dir={PROFILE}", "--no-first-run",
                          "--no-default-browser-check", SEARCH_URL])
        self.log("Chrome opened. Click the check once, wait 10-20 s until the IMPPAT "
                 "search page shows, then keep Chrome open and use the other buttons.")

    def wait_clear(self, timeout=30):
        t0 = time.time()
        while time.time() - t0 < timeout:
            if not any(c in (self.drv.title or "").lower() for c in CHALLENGE):
                return
            time.sleep(1)
        raise PermissionError("The Cloudflare check is not finished in the Chrome "
                              "window. Complete it, then try again.")

    def attach(self):
        if self.drv:
            try:
                self.drv.current_url
                return
            except Exception:
                self.drv = None
        if not self.port_open():
            raise RuntimeError("Chrome is not open. Press '1. Open Chrome' first.")
        from selenium import webdriver
        o = webdriver.ChromeOptions()
        o.debugger_address = f"127.0.0.1:{PORT}"
        self.drv = webdriver.Chrome(options=o)
        self.drv.set_script_timeout(90)
        if "cb.imsc.res.in" not in self.drv.current_url:
            self.drv.get(SEARCH_URL)
        self.wait_clear()

    def get(self, url):
        res = self.drv.execute_async_script(FETCH_JS, url)
        if res["status"] == 0:
            raise RuntimeError(res.get("err", "fetch failed"))
        r = Resp(res["status"], base64.b64decode(res["b64"]))
        if r.status_code in (403, 503) and "Just a moment" in r.text[:5000]:
            raise PermissionError("Cloudflare challenged the request. Solve it in "
                                  "the Chrome window and try again.")
        return r

    # ----- search page -----
    def read_results(self):
        """Read every IMPHY id (and name) from the results table, all pages."""
        d = self.drv
        d.execute_script(JS_PAGE_LEN)
        time.sleep(1.5)
        found = {}
        for _ in range(300):
            before = len(found)
            for k, v in d.execute_script(JS_ROWS).items():
                old = found.get(k, ["", ""])
                found[k] = [v[0] or old[0], v[1] or old[1]]
            if not d.execute_script(JS_NEXT):
                break
            time.sleep(0.8)
            if len(found) == before and _ > 1:
                break
        return [(found[k][0], k, found[k][1]) for k in sorted(found)]  # (plant, id, name)

    def _plant_box(self):
        """The input in the 'Indian medicinal plant' row."""
        return self.drv.execute_script(JS_BOX)

    def search_plant(self, plant):
        from selenium.webdriver.common.by import By
        from selenium.webdriver.common.keys import Keys
        from selenium.webdriver.common.action_chains import ActionChains
        d = self.drv
        d.get(SEARCH_URL)
        self.wait_clear()
        time.sleep(3)
        self.log("  inputs on page: " + str(d.execute_script(JS_LIST)))
        box = self._plant_box()
        if box is None:
            raise RuntimeError("Could not find the plant search box. Search manually "
                               "in Chrome, then press 'Read results from Chrome'.")
        d.execute_script("arguments[0].scrollIntoView({block:'center'})", box)
        try:
            box.click()
        except Exception:
            pass
        box.send_keys(Keys.CONTROL, "a")
        box.send_keys(Keys.DELETE)
        box.send_keys(plant)
        time.sleep(1)
        if (box.get_attribute("value") or "").strip() != plant:  # force it in
            d.execute_script("const e = arguments[0]; e.focus(); e.value = arguments[1];"
                             "['input','change','keyup'].forEach(t => e.dispatchEvent("
                             "new Event(t, {bubbles: true})));", box, plant)
            time.sleep(0.5)
        val = (box.get_attribute("value") or "").strip()
        self.log(f"  box id='{box.get_attribute('id')}' name='{box.get_attribute('name')}' "
                 f"now holds '{val}'")
        if val != plant:
            raise RuntimeError("The plant name could not be typed into the box (see "
                               "the 'inputs on page' line above). Search manually in "
                               "Chrome, then press 'Read results from Chrome'.")
        btn = None
        try:
            btn = d.find_element(By.ID, "edit-submit-basic-search-phytochemical")
        except Exception:
            for b in d.find_elements(By.XPATH,
                                     "//button[normalize-space()='Search'] | "
                                     "//input[(@type='submit' or @type='button') and @value='Search']"):
                if b.is_displayed():
                    btn = b
                    break

        def got_results(seconds):
            for _ in range(seconds):
                if self.should_stop():
                    raise RuntimeError("Stopped.")
                if re.search(ID_RE, d.execute_script("return document.body.innerText")):
                    return True
                time.sleep(1)
            return False

        def real_click():
            box.send_keys(Keys.ESCAPE)  # close any suggestion list covering the button
            d.execute_script("arguments[0].scrollIntoView({block:'center'})", btn)
            ActionChains(d).move_to_element(btn).pause(0.3).click().perform()

        def mouse_events():
            d.execute_script(JS_PRESS, btn)

        def enter_key():
            box.send_keys(Keys.ENTER)

        def submit_form():
            d.execute_script("const b = arguments[0]; if (b.form && b.form.requestSubmit) "
                             "b.form.requestSubmit(b); else if (b.form) b.form.submit();", btn)

        attempts = []
        if btn is not None:
            attempts += [("full mouse events", mouse_events), ("real mouse click", real_click)]
        attempts.append(("Enter key", enter_key))
        if btn is not None:
            attempts.append(("form submit", submit_form))
        for label, fn in attempts:
            try:
                fn()
            except Exception as e:
                self.log(f"  {label} failed: {str(e).splitlines()[0]}")
                continue
            self.log(f"  tried: {label}")
            if got_results(12):
                self.log(f"  results appeared after: {label}")
                time.sleep(1.5)
                return self.read_results()
        snippet = d.execute_script("return document.body.innerText").strip()[:200].replace("\n", " ")
        self.log(f"  page said: {snippet}")
        raise RuntimeError("No results appeared. Search manually in Chrome, then "
                           "press 'Read results from Chrome'.")


class Downloader:
    def __init__(self, log):
        self.log, self.b = log, Browser(log)

    def pubchem_3d(self, cid):
        r = requests.get(f"{PUG}/cid/{cid}/SDF?record_type=3d", timeout=40)
        time.sleep(0.25)  # PubChem allows ~5 requests/second
        return r.content if r.status_code == 200 and r.text.strip() else None

    def pubchem_cid_lookup(self, inchikey):
        if inchikey:
            try:
                r = requests.get(f"{PUG}/inchikey/{quote(inchikey)}/cids/JSON", timeout=30)
                if r.status_code == 200:
                    return str(r.json()["IdentifierList"]["CID"][0])
            except Exception:
                pass
        return ""

    def fetch_compound(self, imp_id, outdir, plant, name=""):
        url = DETAIL_URL.format(imp_id)
        r = self.b.get(url)
        cid, sdf_url, inchikey = "", None, ""
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "html.parser")
            text = soup.get_text("\n")
            if not name:
                mn = re.search(r"Phytochemical name:\s*(.+)", text)
                name = mn.group(1).strip() if mn else ""
            m = re.search(r"CID:\s*(?:CID_)?(\d+)", text)
            cid = m.group(1) if m else ""
            if not cid:  # or take it from a PubChem link on the page
                for a in soup.find_all("a", href=True):
                    m = re.search(r"pubchem\.ncbi\.nlm\.nih\.gov/\S*?(?:compound/|cid=|CID_?)(\d+)", a["href"])
                    if m:
                        cid = m.group(1)
                        break
            m = re.search(r"\b[A-Z]{14}-[A-Z]{10}-[A-Z]\b", text)
            inchikey = m.group(0) if m else ""
            for a in soup.find_all("a", href=True):
                if re.search(r"3D\s*SDF", a.get_text(" ", strip=True), re.I) \
                        and not a["href"].startswith(("#", "javascript")):
                    sdf_url = urljoin(url, a["href"])
        else:
            self.log(f"  detail page HTTP {r.status_code}")

        # 1) PubChem 3D conformer by CID
        data, source = None, ""
        if not cid:
            cid = self.pubchem_cid_lookup(inchikey)
        if cid:
            data = self.pubchem_3d(cid)
            source = f"PubChem CID {cid}"
        # 2) fallback: the IMPPAT 3D SDF on the phytochemical page
        if data is None:
            self.log("  no PubChem 3D conformer -> IMPPAT 3D SDF")
            for u in ([sdf_url] if sdf_url else []) + [x.format(imp_id) for x in FALLBACK_3D]:
                rr = self.b.get(u)
                if rr.status_code == 200 and len(rr.content) > 50 \
                        and b"<html" not in rr.content[:300].lower():
                    data, source = rr.content, "IMPPAT 3D SDF"
                    break
        if data is None:
            return None, cid, "", name
        parts = [safe(plant), imp_id, safe(name)[:50] if name else "", f"CID{cid}" if cid else ""]
        fname = "_".join(x for x in parts if x) + ".sdf"
        with open(os.path.join(outdir, fname), "wb") as f:
            f.write(data)
        return fname, cid, source, name


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("IMPPAT 3D Conformer Downloader")
        self.geometry("820x760")
        self.q, self.busy, self.stop_flag = queue.Queue(), False, False
        self.items = []  # [(plant, id, name)] currently listed
        self.dl = Downloader(lambda m: self.q.put(("log", m)))
        self.dl.b.should_stop = lambda: self.stop_flag
        self.out_var = tk.StringVar(value=os.path.abspath("conformers"))
        self.delay = tk.DoubleVar(value=1.0)

        f = ttk.Frame(self, padding=10)
        f.pack(fill="both", expand=True)
        f.columnconfigure(1, weight=1)
        ttk.Label(f, text="Scientific name(s)\n(one per line):").grid(row=0, column=0, sticky="nw")
        self.names = tk.Text(f, height=3)
        self.names.grid(row=0, column=1, sticky="ew", padx=5)
        self.names.insert("1.0", "Azadirachta indica")
        ttk.Label(f, text="Output folder:").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Entry(f, textvariable=self.out_var).grid(row=1, column=1, sticky="ew", padx=5)
        ttk.Button(f, text="Browse", command=self.pick_out).grid(row=1, column=2)
        ttk.Label(f, text="Delay (s):").grid(row=2, column=0, sticky="w")
        ttk.Spinbox(f, from_=0, to=30, increment=0.5, textvariable=self.delay,
                    width=6).grid(row=2, column=1, sticky="w", padx=5)

        b = ttk.Frame(f)
        b.grid(row=3, column=0, columnspan=3, pady=6, sticky="w")
        for t, c in [("1. Open Chrome & verify", self.open_chrome),
                     ("2. Search plant", self.find),
                     ("2b. Read results from Chrome", self.read_chrome)]:
            ttk.Button(b, text=t, command=c).pack(side="left", padx=3)
        b2 = ttk.Frame(f)
        b2.grid(row=4, column=0, columnspan=3, sticky="w")
        for t, c in [("3. Download SELECTED", self.dl_selected),
                     ("Batch: ALL plants, ALL compounds", self.dl_batch),
                     ("Stop", lambda: setattr(self, "stop_flag", True))]:
            ttk.Button(b2, text=t, command=c).pack(side="left", padx=3)

        ttk.Label(f, text="Phytochemicals found (select the ones you want):").grid(
            row=5, column=0, columnspan=3, sticky="w", pady=(8, 0))
        lf = ttk.Frame(f)
        lf.grid(row=6, column=0, columnspan=3, sticky="nsew")
        self.lb = tk.Listbox(lf, selectmode="extended", height=9, exportselection=False)
        sb = ttk.Scrollbar(lf, command=self.lb.yview)
        self.lb.config(yscrollcommand=sb.set)
        self.lb.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        ttk.Button(f, text="Select all", command=lambda: self.lb.select_set(0, "end")).grid(
            row=7, column=0, sticky="w", pady=3)

        self.pb = ttk.Progressbar(f, mode="determinate")
        self.pb.grid(row=8, column=0, columnspan=3, sticky="ew")
        self.logbox = tk.Text(f, state="disabled", height=12)
        self.logbox.grid(row=9, column=0, columnspan=3, sticky="nsew", pady=6)
        f.rowconfigure(6, weight=1)
        f.rowconfigure(9, weight=2)
        self.after(150, self.pump)

    # ---------- GUI plumbing ----------
    def pick_out(self):
        p = filedialog.askdirectory()
        if p:
            self.out_var.set(p)

    def plants(self):
        return [n.strip() for n in re.split(r"[\n;]+", self.names.get("1.0", "end")) if n.strip()]

    def pump(self):
        while not self.q.empty():
            kind, val = self.q.get()
            if kind == "log":
                self.logbox.config(state="normal")
                self.logbox.insert("end", val + "\n")
                self.logbox.see("end")
                self.logbox.config(state="disabled")
            elif kind == "max":
                self.pb["maximum"], self.pb["value"] = max(val, 1), 0
            elif kind == "step":
                self.pb["value"] = val
            elif kind == "list":
                self.items = val
                self.lb.delete(0, "end")
                for pl, i, n in val:
                    self.lb.insert("end", f"{pl}  |  {i}   {n}")
                self.lb.select_set(0, "end")
        self.after(150, self.pump)

    def log(self, m):
        self.q.put(("log", m))

    def run(self, fn, *args):
        if self.busy:
            return self.log("Busy: wait for the current task or press Stop.")
        self.busy, self.stop_flag = True, False

        def wrap():
            try:
                self.dl.b.attach()
                fn(*args)
            except Exception as e:
                self.log(f"Error: {e}")
            finally:
                self.busy = False
        threading.Thread(target=wrap, daemon=True).start()

    # ---------- buttons ----------
    def open_chrome(self):
        try:
            self.dl.b.launch()
        except Exception as e:
            self.log(f"Error: {e}")

    def find(self):
        p = self.plants()
        if not p:
            return messagebox.showerror("Error", "Enter at least one scientific name.")
        self.run(self._find, p)

    def _find(self, plants):
        allitems = []
        for plant in plants:
            if self.stop_flag:
                break
            self.log(f"Searching IMPPAT for {plant} ...")
            try:
                res = self.dl.b.search_plant(plant)
            except Exception as e:
                self.log(f"  {plant}: {e}")
                continue
            found = [(pl or plant, i, n) for pl, i, n in res]
            self.log(f"  {plant}: {len(found)} phytochemicals.")
            allitems += found
        self.q.put(("list", allitems))
        self.log(f"{len(allitems)} phytochemicals listed in total. Select some "
                 f"(or all) and press 3.")

    def read_chrome(self):
        p = self.plants()
        self.run(self._read, p[0] if p else "unknown_plant")

    def _read(self, default_plant):
        res = self.dl.b.read_results()
        self.q.put(("list", [(pl or default_plant, i, n) for pl, i, n in res]))
        self.log(f"{len(res)} phytochemicals read from Chrome.")

    def dl_selected(self):
        sel = [self.items[i] for i in self.lb.curselection()]
        if not sel:
            return messagebox.showerror("Error", "Search first, then select compounds.")
        self.run(self._download_items, sel)

    def _download_items(self, items):
        groups = {}
        for pl, i, n in items:
            groups.setdefault(pl, []).append((i, n))
        for pl, its in groups.items():
            if self.stop_flag:
                break
            self._download(pl, its)

    def dl_batch(self):
        p = self.plants()
        if not p:
            return messagebox.showerror("Error", "Enter at least one scientific name.")
        self.run(self._batch, p)

    def _batch(self, plants):
        for plant in plants:
            if self.stop_flag:
                break
            self.log(f"Searching IMPPAT for {plant} ...")
            try:
                res = self.dl.b.search_plant(plant)
            except Exception as e:
                self.log(f"  {plant}: {e}")
                continue
            items = [(pl or plant, i, n) for pl, i, n in res]
            self.q.put(("list", items))
            self._download_items(items)

    # ---------- download loop ----------
    def _download(self, plant, items):
        outdir = os.path.join(self.out_var.get(), safe(plant))
        os.makedirs(outdir, exist_ok=True)
        report = os.path.join(self.out_var.get(), "download_report.csv")
        new = not os.path.exists(report)
        self.q.put(("max", len(items)))
        ok = 0
        with open(report, "a", newline="", encoding="utf-8") as rf:
            w = csv.writer(rf)
            if new:
                w.writerow(["plant", "imppat_id", "compound", "pubchem_cid", "source", "file"])
            for n, (imp, name) in enumerate(items, 1):
                if self.stop_flag:
                    self.log("Stopped.")
                    break
                try:
                    fn, cid, src, name = self.dl.fetch_compound(imp, outdir, plant, name)
                except PermissionError as e:
                    self.log(str(e))
                    break
                except Exception as e:
                    fn, cid, src = None, "", ""
                    self.log(f"  error: {e}")
                self.log(f"[{n}/{len(items)}] {imp} {name[:30]} " +
                         (f"OK -> {fn} ({src})" if fn else "NOT FOUND"))
                w.writerow([plant, imp, name, cid, src, fn or ""])
                rf.flush()
                ok += bool(fn)
                self.q.put(("step", n))
                time.sleep(self.delay.get())
        self.log(f"{plant}: {ok}/{len(items)} downloaded. Report: {report}")


if __name__ == "__main__":
    App().mainloop()