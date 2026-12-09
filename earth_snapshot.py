#!/usr/bin/env python3
"""
earth_snapshot.py

For each URL in config.toml, opens the Google Earth Web view (camera
position, angle and tilt all come from the URL), waits for the 3D tiles to
load, takes a screenshot and saves it as an A4 landscape PDF with the
date/time on top and the URL at the bottom.

Each location gets its own folder inside OUTPUT_DIR, named after the
coordinates in its URL (e.g. snapshots/-5.5546_29.8476/).

The URLs and the interval between snapshots come from config.toml. The
interval is counted per location: a location whose newest PDF is younger
than the interval is skipped (set EARTH_FORCE=1 to capture all anyway).
`python earth_snapshot.py --check` only prints "true"/"false" for whether
at least one location is due.

`python earth_snapshot.py --setup` opens a visible browser: close every popup
and tip by hand, then close the tab. Only Earth's localStorage (no cookies) is
saved to earth_state.json and loaded on every capture, so Earth remembers the
popups were already seen. Commit earth_state.json so CI uses it too.

Setup (once):
    pip install playwright
    playwright install chromium

Run manually to test:
    python earth_snapshot.py
"""

import base64
import html
import json
import os
import re
import sys
import time
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# -- CONFIG ----------------------------------------------------------------------------

CONFIG_FILE = Path(__file__).with_name("config.toml") 
with CONFIG_FILE.open("rb") as f:
    CONFIG = tomllib.load(f)

EARTH_URLS: list[str] = CONFIG["earth_urls"]
EVERY_HOURS = float(CONFIG["every_hours"])

DUE_TOLERANCE = timedelta(minutes=30)

OUTPUT_DIR = Path(os.environ.get("EARTH_OUTPUT_DIR", Path.home() / "earth_snapshots")) 
TIMEZONE = "America/Sao_Paulo"
VIEWPORT = {"width": 1920, "height": 1080}

LOAD_WAIT_SECONDS = int(os.environ.get("EARTH_LOAD_WAIT", "120"))  # teto da espera pela imagem 3d; aumentar se borrado
QUIET_SECONDS = 8  # sem baixar imagem por esse tempo = carregou
SETTLE_MS = 3000   # depois de carregar, tempo pro navegador desenhar os últimos pedaços
# pedaços da imagem 3d (kh.google.com) e rótulos/ícones do mapa (maps/vt)
TILE_RE = re.compile(r"kh\.google\.com/rt/earth/|google\.com/maps/vt/")
HEADLESS = True          
CROP_TOP_PX = 0     
FORCE = os.environ.get("EARTH_FORCE") == "1"
STATE_FILE = Path(__file__).with_name("earth_state.json")  # popups já vistos, gerado com --setup
LOCAL_STORAGE_SKIP = {"earth.CameraStateUrlPath"}  # última câmera do setup, não deve influenciar as capturas
BROWSER_ARGS = ["--ignore-gpu-blocklist", "--enable-unsafe-swiftshader"]  # WebGL sem GPU
MAX_ATTEMPTS = 3  # tentativas por localidade quando o Earth não abre na câmera do link

# -- SCRIPT -----------------------------------------------------------------------------

COORDS_RE = re.compile(r"@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)")
DATA_RE = re.compile(r"/data=[^?#]*")


def clean_url(url: str) -> str:
    return DATA_RE.sub("", url)

def camera_coords(url: str) -> tuple[float, float] | None:
    m = COORDS_RE.search(url)
    return (float(m[1]), float(m[2])) if m else None


def location_folder(url: str) -> Path:
    coords = camera_coords(url)
    if coords is None:
        raise ValueError(f"URL has no @lat,lon camera position: {url}")
    lat, lon = coords
    return OUTPUT_DIR / f"{lat:.4f}_{lon:.4f}"


def at_target(page, url: str) -> bool:
    current, target = camera_coords(page.url), camera_coords(url)
    if current is None or target is None:
        return False
    return all(abs(a - b) < 1e-3 for a, b in zip(current, target))


def last_snapshot_time(folder: Path) -> datetime | None:
    pdfs = sorted(folder.glob("google_earth_*.pdf"))
    if not pdfs:
        return None
    naive = datetime.strptime(pdfs[-1].stem, "google_earth_%Y-%m-%d_%H%M")
    return naive.replace(tzinfo=ZoneInfo(TIMEZONE))


def is_due(now: datetime, folder: Path) -> bool:
    last = last_snapshot_time(folder)
    if FORCE or last is None:
        return True
    return now >= last + timedelta(hours=EVERY_HOURS) - DUE_TOLERANCE


# botões que fecham popups/dicas do Earth (pt-BR e en)
DISMISS_RE = re.compile(r"^\s*(Fechar|Dispensar|Close|Dismiss)\s*$")
MAX_POPUPS = 8  # trava de segurança caso um popup não feche
POPUP_WATCH_SECONDS = 20  # tempo vigiando popups depois do carregamento (o do Gemini demora ~15 s)
SEMANTIC_BUTTONS = "flt-semantics[role=button]"  # botões do Flutter com a acessibilidade ligada


def enable_accessibility(page) -> None:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    a11y = page.get_by_role("button", name="Enable accessibility")
    try:
        a11y.wait_for(state="attached", timeout=30_000)
        a11y.dispatch_event("click")
    except PlaywrightTimeoutError:
        print("  accessibility toggle not found; popups may stay open", file=sys.stderr)


def find_dismiss_button(page):
    # compara o texto visível no Python, igual à lista do log. get_by_role e
    # filter(has_text=...) não achavam o Dispensar do popup do Gemini (EUA),
    # mesmo ele aparecendo na lista
    for handle in page.query_selector_all(SEMANTIC_BUTTONS):
        try:
            name = (handle.inner_text() or "").strip()
        except Exception:
            continue  # nó sumiu no meio da leitura (animação)
        if DISMISS_RE.match(name):
            return handle, name
    return None, None


def is_gone(handle) -> bool:
    try:
        return not handle.evaluate("el => el.isConnected")
    except Exception:
        return True  # nó já foi descartado


def click_until_gone(page, handle, name: str) -> bool:
    box = handle.bounding_box()  # None quando o nó não tem posição na tela
    attempts = []
    if box and box["width"] > 0 and box["height"] > 0:
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        # clique de mouse real na posição; quem recebe é o canvas (funciona nas dicas)
        attempts.append((f"mouse at ({x:.0f}, {y:.0f})", lambda: page.mouse.click(x, y)))
    # evento direto no nó, não depende de posição (funcionou no Fechar do modal)
    attempts.append(("dispatch_event", lambda: handle.dispatch_event("click")))

    for how, click in attempts:
        click()
        page.wait_for_timeout(2000)
        gone = is_gone(handle)
        print(f"  popup: {name!r} box={box} -> {how}: {'closed' if gone else 'still there'}")
        if gone:
            return True
    return False


def dismiss_popups(page) -> None:
    # vigia em vez de passadas fixas: o popup do Gemini (só nos runners dos EUA)
    # aparece uns 10-15 s depois do carregamento, depois das passadas antigas
    closed = 0
    deadline = time.monotonic() + POPUP_WATCH_SECONDS
    while time.monotonic() < deadline and closed < MAX_POPUPS:
        handle, name = find_dismiss_button(page)
        if handle is None:
            page.wait_for_timeout(1000)
            continue
        if not click_until_gone(page, handle, name):
            print(f"  popup: could not close {name!r}", file=sys.stderr)
            break  # não adianta insistir no mesmo botão
        closed += 1

    # se um popup novo não fechar, o nome dos botões dele aparece aqui no log
    names = [n.strip()[:40] for n in page.locator(SEMANTIC_BUTTONS).all_inner_texts() if n.strip()]
    print(f"  popup: closed {closed}; buttons on screen: {names}")
    # flags de aviso já visto: a do Gemini, quando aparecer aqui, vai pro earth_state.json
    flags = page.evaluate(
        "() => Object.keys(localStorage).filter(k => k.startsWith('earth.promotions'))"
        ".map(k => k + '=' + localStorage.getItem(k))"
    )
    print(f"  popup: localStorage flags: {flags}")


class TileTracker:
    # acompanha as requisições de imagem pra saber quando o Earth parou de baixar.
    # medido localmente: o tráfego para em ~20 s, e a imagem de 20 s é igual à de 120 s
    def __init__(self, page):
        self.pending = 0
        self.total = 0
        self.last_activity = time.monotonic()
        page.on("request", self._started)
        page.on("requestfinished", self._ended)
        page.on("requestfailed", self._ended)

    def _started(self, request) -> None:
        if TILE_RE.search(request.url):
            self.pending += 1
            self.total += 1
            self.last_activity = time.monotonic()

    def _ended(self, request) -> None:
        if TILE_RE.search(request.url):
            self.pending = max(0, self.pending - 1)
            self.last_activity = time.monotonic()

    def quiet_for(self) -> float:
        return 0.0 if self.pending else time.monotonic() - self.last_activity


def wait_until_loaded(page, url: str, tiles: TileTracker) -> bool:
    for second in range(1, LOAD_WAIT_SECONDS + 1):
        page.wait_for_timeout(1000)
        # às vezes o Google redireciona (?authuser=0) e a câmera vai pro globo
        # inteiro (@0,0); desiste cedo pra tentar de novo
        if camera_coords(page.url) == (0.0, 0.0):
            return False
        # tiles.total exige que algo tenha sido baixado: logo após o goto a
        # rede também está "quieta"
        if tiles.total and tiles.quiet_for() >= QUIET_SECONDS:
            print(f"  loaded in {second}s ({tiles.total} tile requests)")
            page.wait_for_timeout(SETTLE_MS)
            break
    else:
        print(f"  still loading after {LOAD_WAIT_SECONDS}s ({tiles.total} tile requests), capturing anyway")
    return at_target(page, url)


def capture_screenshot(browser, url: str) -> bytes:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    for attempt in range(1, MAX_ATTEMPTS + 1):
        # contexto novo (sem cookies) a cada tentativa: com o perfil
        # persistente o reset pro globo acontecia bem mais
        context = browser.new_context(
            viewport=VIEWPORT,
            locale="pt-BR",
            timezone_id=TIMEZONE,
            storage_state=STATE_FILE if STATE_FILE.exists() else None,
        )
        try:
            page = context.new_page()
            tiles = TileTracker(page)  # antes do goto, pra não perder as primeiras requisições
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=120_000)
            except PlaywrightTimeoutError:
                # falha de rede conta como tentativa, não derruba a localidade
                print(f"  attempt {attempt}/{MAX_ATTEMPTS}: page did not load (network?)", file=sys.stderr)
                continue
            enable_accessibility(page)

            if wait_until_loaded(page, url, tiles):
                dismiss_popups(page)
                # confere de novo: um clique errado no mapa moveria a câmera
                if at_target(page, url):
                    clip = None
                    if CROP_TOP_PX > 0:
                        clip = {
                            "x": 0,
                            "y": CROP_TOP_PX,
                            "width": VIEWPORT["width"],
                            "height": VIEWPORT["height"] - CROP_TOP_PX,
                        }
                    return page.screenshot(type="jpeg", quality=92, clip=clip)

            print(f"  attempt {attempt}/{MAX_ATTEMPTS}: camera not at the URL position (now {page.url})", file=sys.stderr)
        finally:
            context.close()

    # nunca salva PDF de uma captura errada
    raise RuntimeError(f"Earth did not open at the URL camera after {MAX_ATTEMPTS} attempts")


def build_html(image_bytes: bytes, stamp: str, url: str) -> str:
    img_b64 = base64.b64encode(image_bytes).decode()
    url = html.escape(url)
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
  @page {{ size: A4 landscape; margin: 6mm 8mm; }}
  html, body {{ margin: 0; height: 100%; font-family: Arial, sans-serif; font-size: 9pt; }}
  body {{ display: flex; flex-direction: column; height: 198mm; }}
  .row {{ display: flex; justify-content: space-between; padding: 1mm 0; }}
  .row .mid {{ position: absolute; left: 0; right: 0; text-align: center; pointer-events: none; }}
  .header {{ position: relative; }}
  .imgbox {{ flex: 1; min-height: 0; display: flex; align-items: center; justify-content: center; }}
  .imgbox img {{ max-width: 100%; max-height: 100%; object-fit: contain; }}
  .url {{ word-break: break-all; padding-right: 6mm; }}
</style></head><body>
  <div class="row header"><span>{stamp}</span><span class="mid">Google Earth</span><span></span></div>
  <div class="imgbox"><img src="data:image/jpeg;base64,{img_b64}"></div>
  <div class="row"><span class="url">{url}</span><span>1/1</span></div>
</body></html>"""


def keep_local_storage(state: dict) -> dict:
    # os avisos já vistos ficam no localStorage (earth.promotions.*). o resto sai:
    # cookies são os suspeitos do redirect pro globo, e o arquivo vai pro repo
    origins = []
    for origin in state.get("origins", []):
        items = [i for i in origin.get("localStorage", []) if i["name"] not in LOCAL_STORAGE_SKIP]
        origins.append({"origin": origin["origin"], "localStorage": items})
    return {"cookies": [], "origins": origins}


def setup_state() -> int:
    from playwright.sync_api import sync_playwright

    url = clean_url(EARTH_URLS[0])
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False, args=BROWSER_ARGS)
        context = browser.new_context(viewport=VIEWPORT, locale="pt-BR", timezone_id=TIMEZONE)
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=120_000)
        print("Close every popup and tip in the browser, then close the tab.")

        # salva a cada segundo; quando a aba fecha, fica o último estado
        state = None
        while not page.is_closed():
            try:
                # só cookies + localStorage (sem IndexedDB: lá ficam ids e tokens do Google)
                state = context.storage_state()
            except Exception:
                break
            time.sleep(1)
        browser.close()

    if state is None:
        print("No state captured", file=sys.stderr)
        return 1

    state = keep_local_storage(state)
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False))

    print(f"Saved {STATE_FILE} ({STATE_FILE.stat().st_size // 1024} KB)")
    for origin in state.get("origins", []):
        keys = [item["name"] for item in origin.get("localStorage", [])]
        print(f"  {origin['origin']}: localStorage={keys}")
    return 0


def main() -> int:
    if "--setup" in sys.argv:
        return setup_state()

    now = datetime.now(ZoneInfo(TIMEZONE))

    # Resolve every folder up front so a bad URL fails before any capture.
    locations = [(clean_url(url), location_folder(url)) for url in EARTH_URLS]
    folders = [folder for _, folder in locations]
    if len(set(folders)) != len(folders):
        print("Two URLs share the same coordinates (same folder)", file=sys.stderr)
        return 1

    due = [(url, folder) for url, folder in locations if is_due(now, folder)]

    if "--check" in sys.argv:
        print("true" if due else "false")
        return 0
    if not due:
        print(f"No location due yet (every {EVERY_HOURS:g} h)")
        return 0

    # Imported here so --check works without Playwright installed.
    from playwright.sync_api import sync_playwright

    stamp = now.strftime("%d/%m/%Y, %H:%M")
    failures = 0

    with sync_playwright() as p:
        # Google Earth needs WebGL. These flags let Chromium fall back to
        # software rendering when there is no GPU (headless, servers, CI).
        earth_browser = p.chromium.launch(headless=HEADLESS, args=BROWSER_ARGS)
        # Renders the layout page and prints it to PDF (needs headless
        # Chromium, so it is a separate browser). Opened once for all URLs.
        pdf_browser = p.chromium.launch(headless=True)
        try:
            for url, folder in due:
                # One broken URL must not stop the others.
                try:
                    folder.mkdir(parents=True, exist_ok=True)
                    out_file = folder / f"google_earth_{now:%Y-%m-%d_%H%M}.pdf"
                    image = capture_screenshot(earth_browser, url)
                    pdf_page = pdf_browser.new_page()
                    pdf_page.set_content(build_html(image, stamp, url), wait_until="load")
                    pdf_page.pdf(path=str(out_file), print_background=True, prefer_css_page_size=True)
                    pdf_page.close()
                    print(f"Saved {out_file}")
                except Exception as e:
                    failures += 1
                    print(f"Failed {url}: {e}", file=sys.stderr)
        finally:
            pdf_browser.close()
            earth_browser.close()

    if failures:
        print(f"{failures} of {len(due)} location(s) failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
