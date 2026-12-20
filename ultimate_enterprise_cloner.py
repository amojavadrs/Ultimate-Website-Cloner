# ultimate_enterprise_cloner.py
# Fixed / hardened version based on your uploaded file. Improved stabilization,
# normalization of URLs for mapping, safer error handling, and clearer logs.

import os
import re
import sys
import time
import hashlib
import threading
import socket
import shutil  # Added missing import
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urljoin, urlparse
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from bs4 import BeautifulSoup

# Playwright sync API
try:
    from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError
except Exception as e:
    print("ERROR: playwright not available or failed to import. Please run 'pip install playwright' and 'playwright install'.")
    raise

try:
    from PyQt6 import QtCore, QtGui, QtWidgets
except Exception as e:
    print("ERROR: PyQt6 not available. Install with 'pip install PyQt6'.")
    raise

# ---- Configuration ----
MAX_WORKERS = 24
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
DOWNLOAD_TIMEOUT = 30
NETWORK_IDLE_SECONDS = 3  # wait this long after last request to consider network idle

# ---- Utilities ----
def safe_filename_from_url(url):
    parsed = urlparse(url)
    path = parsed.path or ""
    if path.endswith("/") or path == "":
        name = "index"
    else:
        name = os.path.basename(path)
    name = name.split("?")[0].split("#")[0]
    if not name:
        name = "file"
    name = re.sub(r"[^0-9A-Za-z._-]", "_", name)
    return name

def ensure_dir(path):
    os.makedirs(path, exist_ok=True)

def sha1_of_file(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()

def normalize_key(u):
    """Normalize URL for mapping lookup: remove query, fragment, and trailing slash."""
    if not u:
        return u
    try:
        p = urlparse(u)
        base = p._replace(query="", fragment="").geturl()
        if base.endswith("/"):
            base = base[:-1]
        return base
    except Exception:
        return u.split("?")[0].split("#")[0].rstrip("/")

# ---- Downloader ----
class AssetDownloader:
    def __init__(self, output_folder, max_workers=MAX_WORKERS, logger=None):
        self.output_folder = output_folder
        self.asset_folder = os.path.join(output_folder, "assets")
        ensure_dir(self.asset_folder)
        self.max_workers = max_workers
        self.logger = logger or (lambda s: None)
        self.seen_urls = set()
        self.hash_index = {}  # sha -> relpath
        self.lock = threading.Lock()

    def log(self, msg):
        try:
            self.logger(msg)
        except Exception:
            pass

    def download_one(self, url, timeout=DOWNLOAD_TIMEOUT):
        try:
            if not url or url.startswith("data:"):
                return None

            with self.lock:
                if url in self.seen_urls:
                    return None
                self.seen_urls.add(url)

            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https"):
                self.log(f"Skipping non-http url: {url}")
                return None

            filename = safe_filename_from_url(url)
            candidate = os.path.join(self.asset_folder, filename)
            base, ext = os.path.splitext(filename)
            idx = 1
            while os.path.exists(candidate):
                candidate = os.path.join(self.asset_folder, f"{base}_{idx}{ext}")
                idx += 1

            self.log(f"Downloading: {url}")
            r = SESSION.get(url, stream=True, timeout=timeout)
            r.raise_for_status()
            with open(candidate, "wb") as f:
                for chunk in r.iter_content(8192):
                    if chunk:
                        f.write(chunk)

            h = sha1_of_file(candidate)
            with self.lock:
                if h in self.hash_index:
                    existing = self.hash_index[h]
                    try:
                        os.remove(candidate)
                    except Exception:
                        pass
                    self.log(f"Deduped: {url} -> {existing}")
                    return existing
                else:
                    ext2 = os.path.splitext(candidate)[1]
                    stable_name = f"{h[:16]}{ext2}"
                    stable_path = os.path.join(self.asset_folder, stable_name)
                    try:
                        os.replace(candidate, stable_path)
                    except Exception:
                        # fallback to move/copy if replace fails
                        try:
                            os.rename(candidate, stable_path)
                        except Exception:
                            shutil.copy(candidate, stable_path)
                            try:
                                os.remove(candidate)
                            except Exception:
                                pass
                    rel = os.path.relpath(stable_path, self.output_folder).replace("\\", "/")
                    self.hash_index[h] = rel
                    return rel
        except Exception as e:
            self.log(f"Failed to download {url}: {e}")
            return None

    def download_many(self, urls, progress_callback=None):
        results = {}
        urls = [u for u in urls if u and not u.startswith("data:")]
        with ThreadPoolExecutor(max_workers=self.max_workers) as ex:
            future_to_url = {ex.submit(self.download_one, url): url for url in urls}
            for fut in as_completed(future_to_url):
                url = future_to_url[fut]
                try:
                    local = fut.result()
                    results[url] = local
                    if progress_callback:
                        progress_callback(url, local)
                except Exception as e:
                    results[url] = None
                    self.log(f"Error downloading {url}: {e}")
        return results

# ---- CSS/Font extraction ----
CSS_URL_RE = re.compile(r"url\(([^)]+)\)", flags=re.IGNORECASE)
IMPORT_RE = re.compile(r"@import\s+(?:url\()?['\"]?([^'\"\)]+)['\"]?\)?", flags=re.IGNORECASE)
FONT_FACE_RE = re.compile(r"@font-face\s*{[^}]*}", flags=re.IGNORECASE | re.DOTALL)

def extract_urls_from_css(css_text, base_url):
    urls = set()
    for m in CSS_URL_RE.findall(css_text):
        u = m.strip().strip('"').strip("'")
        if u:
            urls.add(urljoin(base_url, u))
    for m in IMPORT_RE.findall(css_text):
        urls.add(urljoin(base_url, m.strip()))
    # also extract src: url(...) inside @font-face blocks
    for block in FONT_FACE_RE.findall(css_text):
        for m in CSS_URL_RE.findall(block):
            u = m.strip().strip('"').strip("'")
            if u:
                urls.add(urljoin(base_url, u))
    return urls

# ---- Engine ----
class ClonerEngine(QtCore.QObject):
    log_signal = QtCore.pyqtSignal(str)
    progress_signal = QtCore.pyqtSignal(int)
    finished_signal = QtCore.pyqtSignal(bool, str)

    def __init__(self):
        super().__init__()
        self._stop_event = threading.Event()

    def log(self, msg):
        ts = time.strftime("%H:%M:%S")
        try:
            self.log_signal.emit(f"[{ts}] {msg}")
        except Exception:
            # fallback to print if signals are not connected
            print(f"[{ts}] {msg}")

    def stop(self):
        self._stop_event.set()

    def is_stopped(self):
        return self._stop_event.is_set()

    def collect_from_html(self, html, base_url):
        soup = BeautifulSoup(html, "html.parser")
        urls = set()
        mapping = {
            "img": ["src", "srcset"],
            "script": ["src"],
            "link": ["href"],
            "audio": ["src"],
            "video": ["src", "poster"],
            "source": ["src", "srcset"],
            "iframe": ["src"],
        }
        for tag, attrs in mapping.items():
            for el in soup.find_all(tag):
                for a in attrs:
                    val = el.get(a)
                    if not val:
                        continue
                    if a == "srcset":
                        parts = [p.strip().split(" ")[0] for p in val.split(",") if p.strip()]
                        for p in parts:
                            urls.add(urljoin(base_url, p))
                    else:
                        urls.add(urljoin(base_url, val))
        # inline styles / style tags
        for el in soup.find_all(style=True):
            st = el.get("style")
            if st:
                for m in CSS_URL_RE.findall(st):
                    u = m.strip().strip('"').strip("'")
                    if u:
                        urls.add(urljoin(base_url, u))
        for st in soup.find_all("style"):
            txt = st.string or ""
            urls |= extract_urls_from_css(txt, base_url)
        # meta content images
        for meta in soup.find_all("meta"):
            v = meta.get("content")
            if v and v.startswith("http"):
                urls.add(v)
        return urls

    def smart_interactions(self, page):
        # multiple scrolls and simple click heuristics
        try:
            height = page.evaluate("() => document.body.scrollHeight") or 0
            steps = 6
            for i in range(steps):
                page.evaluate(f"window.scrollTo(0, {int((i+1)/steps*height)})")
                time.sleep(0.6)
            # click a few candidate selectors that commonly load content
            selectors = ['button.load-more', 'button#loadMore', '.load-more', '.show-more', '.see-more', 'a[data-load]']
            for sel in selectors:
                try:
                    els = page.query_selector_all(sel)
                    for el in els[:3]:
                        try:
                            el.click()
                            time.sleep(0.4)
                        except Exception:
                            pass
                except Exception:
                    pass
        except Exception as e:
            self.log(f"Interactions error: {e}")

    def run_clone(self, start_url, output_folder, register_service_worker=False):
        try:
            ensure_dir(output_folder)
            downloader = AssetDownloader(output_folder, max_workers=MAX_WORKERS, logger=self.log)
            self._stop_event.clear()
            self.log(f"Starting clone for: {start_url}")

            network_urls = set()
            last_request_time = {"t": time.time()}

            def mark_request(u):
                try:
                    if u and not u.startswith("data:"):
                        network_urls.add(u)
                        last_request_time["t"] = time.time()
                except Exception:
                    pass

            page_html = ""

            # Launch Playwright in the worker thread (sync API)
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=False,
                    args=["--disable-dev-shm-usage"]
                )

                context = browser.new_context(
                    ignore_https_errors=True
                )

                page = context.new_page()

                # capture many events
                page.on("requestfinished", lambda req: mark_request(req.url))
                page.on("requestfailed", lambda req: mark_request(req.url))
                page.on("request", lambda req: mark_request(req.url))

                self.log("Navigating (network-first)...")
                try:
                    page.goto(start_url, wait_until="networkidle", timeout=60000)
                except PlaywrightTimeoutError:
                    self.log("Initial navigation timeout, continuing.")

                # smart interactions (multiple scrolls & clicks)
                try:
                    self.smart_interactions(page)
                except Exception as e:
                    self.log(f"Smart interactions failed: {e}")

                # Wait until network is idle for NETWORK_IDLE_SECONDS or until timeout
                timeout = time.time() + 45  # allow extra time for complex pages
                while time.time() < timeout:
                    if time.time() - last_request_time["t"] >= NETWORK_IDLE_SECONDS:
                        break
                    time.sleep(0.25)

                try:
                    page_html = page.content()
                except Exception as e:
                    self.log(f"Failed to get page.content(): {e}")
                    page_html = ""

                # extra short wait to capture late assets
                time.sleep(0.6)
                try:
                    page_html = page.content()
                except Exception:
                    pass

                self.log(f"Captured ~{len(network_urls)} network requests")
                try:
                    context.close()
                except Exception:
                    pass
                try:
                    browser.close()
                except Exception:
                    pass

            if self.is_stopped():
                self.log("Stopped by user before downloads")
                try:
                    self.finished_signal.emit(False, "Stopped")
                except Exception:
                    pass
                return

            # collect asset candidates
            html_urls = self.collect_from_html(page_html, start_url)
            candidates = set(u for u in (network_urls | html_urls) if u and u.startswith("http"))

            # fetch linked CSS and parse for url(...) and @import and font-face
            soup = BeautifulSoup(page_html, "html.parser")
            css_sources = set()
            for link in soup.find_all("link", rel=lambda x: x and "stylesheet" in x.lower()):
                href = link.get("href")
                if href:
                    u = urljoin(start_url, href)
                    css_sources.add(u)
            # download and scan CSS files
            for css_url in list(css_sources):
                try:
                    r = SESSION.get(css_url, timeout=10)
                    if r.ok:
                        for u in extract_urls_from_css(r.text, css_url):
                            candidates.add(u)
                except Exception:
                    pass

            # final filter
            filtered = [u for u in candidates if u.startswith("http")]
            self.log(f"Total candidate assets: {len(filtered)}")

            # save network list for debugging
            try:
                with open(os.path.join(output_folder, "network_requests.txt"), "w", encoding="utf-8") as nf:
                    for u in sorted(network_urls):
                        nf.write(u + "\n")
            except Exception:
                pass

            # download assets
            total = len(filtered)
            done = 0
            def progress_cb(u, local):
                nonlocal done
                done += 1
                try:
                    pct = int(done * 100 / max(1, total))
                    self.progress_signal.emit(pct)
                except Exception:
                    pass
                if local:
                    self.log(f"Saved: {u} -> {local}")
                else:
                    self.log(f"Failed/Skipped: {u}")

            self.log("Starting parallel download of assets...")
            results = downloader.download_many(filtered, progress_cb)

            # build mapping orig -> local (normalized keys)
            mapping = {}
            for orig, local in results.items():
                if local:
                    mapping[normalize_key(orig)] = local
                    mapping[normalize_key(orig.split("?")[0])] = local

            # rewrite only attributes we downloaded
            soup = BeautifulSoup(page_html, "html.parser")
            tags_attrs = {
                "img": ["src", "srcset"],
                "script": ["src"],
                "link": ["href"],
                "audio": ["src"],
                "video": ["src", "poster"],
                "source": ["src", "srcset"],
                "iframe": ["src"],
            }

            def replace_attr(el, attr):
                val = el.get(attr)
                if not val:
                    return
                if attr == "srcset":
                    parts = [p.strip() for p in val.split(",") if p.strip()]
                    new_parts = []
                    for part in parts:
                        candidate = part.split(" ")[0]
                        norm1 = normalize_key(candidate)
                        norm2 = normalize_key(urljoin(start_url, candidate))
                        local = mapping.get(norm1) or mapping.get(norm2)
                        suffix = (" " + " ".join(part.split(" ")[1:])) if len(part.split(" "))>1 else ""
                        if local:
                            new_parts.append(local + suffix)
                        else:
                            new_parts.append(candidate + suffix)
                    el[attr] = ", ".join(new_parts)
                else:
                    norm1 = normalize_key(val)
                    norm2 = normalize_key(urljoin(start_url, val))
                    local = mapping.get(norm1) or mapping.get(norm2)
                    if local:
                        el[attr] = local

            for tag, attrs in tags_attrs.items():
                for el in soup.find_all(tag):
                    for a in attrs:
                        try:
                            replace_attr(el, a)
                        except Exception:
                            pass

            final_html = str(soup)

            # Do NOT auto-inject service-worker by default (can break some sites)
            if register_service_worker:
                try:
                    sw_path = os.path.join(output_folder, "service-worker.js")
                    with open(sw_path, "w", encoding="utf-8") as swf:
                        swf.write("// service worker placeholder\n")
                    reg_snip = "<script>if('serviceWorker' in navigator){navigator.serviceWorker.register('/service-worker.js').catch(()=>{});}</script>"
                    if "serviceWorker.register" not in final_html:
                        final_html = final_html.replace("</body>", reg_snip + "</body>")
                    self.log("Service worker written (disabled by default)")
                except Exception as e:
                    self.log(f"Failed to write service worker: {e}")

            # final save
            index_file = os.path.join(output_folder, "index.html")
            with open(index_file, "w", encoding="utf-8") as f:
                f.write(final_html)

            self.log(f"Saved cloned site to: {output_folder}")
            try:
                self.finished_signal.emit(True, output_folder)
            except Exception:
                pass

        except Exception as e:
            # top-level error handler
            self.log(f"Unhandled error in run_clone: {e}")
            try:
                self.finished_signal.emit(False, str(e))
            except Exception:
                pass

# ---- Preview server ----
class PreviewServer(threading.Thread):
    def __init__(self, folder, host='127.0.0.1', port=8000, logger=None):
        super().__init__(daemon=True)
        self.folder = folder
        self.host = host
        self.port = port
        self.logger = logger or (lambda s: None)
        self.httpd = None

    def run(self):
        try:
            os.chdir(self.folder)
            handler = SimpleHTTPRequestHandler
            ThreadingHTTPServer.allow_reuse_address = True
            self.httpd = ThreadingHTTPServer((self.host, self.port), handler)
            self.logger(f"Preview server running at http://{self.host}:{self.port}")
            self.httpd.serve_forever()
        except Exception as e:
            self.logger(f"Preview server error: {e}")

    def stop(self):
        try:
            if self.httpd:
                self.httpd.shutdown()
                self.logger("Preview server stopped")
        except Exception as e:
            self.logger(f"Error stopping server: {e}")

# ---- PyQt6 UI (keeps same look) ----
class MainWindow(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Ultimate Cloner - Dark Mode (upgraded, stable)")
        self.resize(900, 700)
        self.engine = ClonerEngine()
        self.preview_server = None

        cw = QtWidgets.QWidget()
        self.setCentralWidget(cw)
        layout = QtWidgets.QVBoxLayout()
        cw.setLayout(layout)

        form = QtWidgets.QHBoxLayout()
        self.url_input = QtWidgets.QLineEdit()
        self.url_input.setPlaceholderText("https://example.com  ")
        form.addWidget(QtWidgets.QLabel("Website URL:"))
        form.addWidget(self.url_input)
        layout.addLayout(form)

        form2 = QtWidgets.QHBoxLayout()
        self.folder_input = QtWidgets.QLineEdit()
        self.folder_input.setPlaceholderText("/path/to/output/folder")
        btn_browse = QtWidgets.QPushButton("Choose Folder")
        btn_browse.clicked.connect(self.choose_folder)
        form2.addWidget(QtWidgets.QLabel("Output Folder:"))
        form2.addWidget(self.folder_input)
        form2.addWidget(btn_browse)
        layout.addLayout(form2)

        btn_layout = QtWidgets.QHBoxLayout()
        self.btn_start = QtWidgets.QPushButton("Start Cloning")
        self.btn_stop = QtWidgets.QPushButton("Stop")
        self.btn_open = QtWidgets.QPushButton("Open Preview")
        self.btn_stop.setEnabled(False)
        self.btn_open.setEnabled(False)
        self.btn_start.clicked.connect(self.start_clone)
        self.btn_stop.clicked.connect(self.stop_clone)
        self.btn_open.clicked.connect(self.open_preview)
        btn_layout.addWidget(self.btn_start)
        btn_layout.addWidget(self.btn_stop)
        btn_layout.addWidget(self.btn_open)
        layout.addLayout(btn_layout)

        self.progress = QtWidgets.QProgressBar()
        self.progress.setRange(0, 100)
        layout.addWidget(self.progress)

        self.log_view = QtWidgets.QPlainTextEdit()
        self.log_view.setReadOnly(True)
        layout.addWidget(self.log_view, 1)

        # Connect signals
        self.engine.log_signal.connect(self.append_log)
        self.engine.progress_signal.connect(self.progress.setValue)
        self.engine.finished_signal.connect(self.clone_finished)

        self.apply_dark_theme()

    def apply_dark_theme(self):
        pal = QtGui.QPalette()
        pal.setColor(QtGui.QPalette.ColorRole.Window, QtGui.QColor(30,30,30))
        pal.setColor(QtGui.QPalette.ColorRole.WindowText, QtGui.QColor(220,220,220))
        pal.setColor(QtGui.QPalette.ColorRole.Base, QtGui.QColor(25,25,25))
        pal.setColor(QtGui.QPalette.ColorRole.AlternateBase, QtGui.QColor(33,33,33))
        pal.setColor(QtGui.QPalette.ColorRole.ToolTipBase, QtGui.QColor(220,220,220))
        pal.setColor(QtGui.QPalette.ColorRole.ToolTipText, QtGui.QColor(220,220,220))
        pal.setColor(QtGui.QPalette.ColorRole.Text, QtGui.QColor(220,220,220))
        pal.setColor(QtGui.QPalette.ColorRole.Button, QtGui.QColor(45,45,45))
        pal.setColor(QtGui.QPalette.ColorRole.ButtonText, QtGui.QColor(220,220,220))
        pal.setColor(QtGui.QPalette.ColorRole.BrightText, QtGui.QColor(255,0,0))
        self.setPalette(pal)

    def append_log(self, msg):
        try:
            self.log_view.appendPlainText(msg)
        except Exception:
            print(msg)

    def choose_folder(self):
        d = QtWidgets.QFileDialog.getExistingDirectory(self, "Choose output folder")
        if d:
            self.folder_input.setText(d)

    def start_clone(self):
        url = self.url_input.text().strip()
        folder = self.folder_input.text().strip()
        if not url:
            QtWidgets.QMessageBox.warning(self, "Error", "Please enter a website URL")
            return
        if not folder:
            QtWidgets.QMessageBox.warning(self, "Error", "Please choose an output folder")
            return
        ensure_dir(folder)
        self.log_view.clear()
        self.progress.setValue(0)
        self.btn_start.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.btn_open.setEnabled(False)

        # run engine in separate thread
        self.worker_thread = threading.Thread(target=self.engine.run_clone, args=(url, folder, False), daemon=True)
        self.worker_thread.start()

    def stop_clone(self):
        self.engine.stop()
        self.btn_stop.setEnabled(False)
        self.append_log("Stop requested. Waiting for current operations to finish...")

    def clone_finished(self, success, details):
        if success:
            self.append_log(f"Clone finished successfully: {details}")
            QtWidgets.QMessageBox.information(self, "Success", f"Cloned to: {details}")
            try:
                port = self.find_free_port(8000)
                self.preview_server = PreviewServer(details, host='127.0.0.1', port=port, logger=self.append_log)
                self.preview_server.start()
                self.preview_url = f"http://127.0.0.1:{port}"
                self.append_log(f"Preview server started at: {self.preview_url}")
                self.btn_open.setEnabled(True)
            except Exception as e:
                self.append_log(f"Failed to start preview server: {e}")
        else:
            self.append_log(f"Clone failed: {details}")
            QtWidgets.QMessageBox.critical(self, "Error", str(details))

        self.btn_start.setEnabled(True)
        self.btn_stop.setEnabled(False)

    def open_preview(self):
        import webbrowser
        if hasattr(self, 'preview_url'):
            webbrowser.open(self.preview_url)

    def find_free_port(self, start_port=8000):
        port = start_port
        while port < 65535:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                try:
                    s.bind(("127.0.0.1", port))
                    return port
                except OSError:
                    port += 1
        raise RuntimeError("No free port found")

def main():
    app = QtWidgets.QApplication(sys.argv)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())

if __name__ == '__main__':
    main()