#!/usr/bin/env python3
"""
Hellcase - Ouverture automatique des caisses gratuites quotidiennes.
- Authentification Steam via QR Code (dans le terminal)
- Refresh automatique des cookies dès que la session expire
- Caisses lues sur /fr/dailyfree : état de chaque carte (délai, niveau requis)

v4.0 (2026-10-21) — refonte après la nouvelle interface Hellcase du 16/10 :
  * bouton d'ouverture dans `_controls_ › _idle_ › button._button_*`
    (l'ancien conteneur `_open-button_` n'existe plus) ;
  * délai d'attente affiché par `_cooldown_*` (et non plus `_timer_*`) ;
  * le lien « Premium » ajouté au menu n'est plus pris pour une restriction ;
  * garde-fous : uniquement les cartes de /fr/dailyfree (jamais d'autre page),
    refus de cliquer sur un bouton qui affiche un prix ou une quantité ≠ 1 ;
  * ouverture vérifiée (la caisse doit repasser en délai d'attente) ;
  * si une caisse se libère dans moins de 15 min, le run l'attend ;
  * verrou anti-double exécution, minuteur global, profil Chrome jetable.

Options : --dry-run (aucun clic, aucun fichier écrit), --no-wait,
          --probe-case <slug> (avec --dry-run : diagnostic d'une page caisse).
"""

import argparse
import fcntl
import json
import os
import re
import shutil
import signal
import sys
import tempfile
import time
from datetime import datetime, timedelta
from io import BytesIO
from urllib.parse import urlparse

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.common.exceptions import NoSuchElementException

import discord_notify


VERSION = "4.1"
BASE_URL = "https://hellcase.com"
LANG = "fr"
COOKIES_FILE = "cookies.json"
LAST_RUN_JSON = "last_run.json"
LOCK_FILE = os.path.join(tempfile.gettempdir(), "hellcase_auto.lock")

# Caisses gratuites connues : seulement si /fr/dailyfree ne répond pas. Chaque
# page caisse est de toute façon revérifiée (garde-fou prix) avant tout clic.
KNOWN_FREE_SLUGS = ("newbie", "gamer", "semi-pro")
SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")

PAGE_TIMEOUT = 30            # attente max qu'une page Nuxt affiche son contenu (s)
OPEN_VERIFY_TIMEOUT = 40     # attente max de la confirmation d'ouverture (s)
COOLDOWN_WAIT_MAX = 15 * 60  # une caisse qui se libère dans moins de 15 min est attendue
RUN_TIMEOUT = 45 * 60        # minuteur global (Chrome bloqué, réseau…)

# Statuts caisse dans last_run.json (compact) — codes lus par le widget Glance
_CASE_ST_SHORT = {"opened": "o", "skipped": "s", "error": "e"}


def write_last_run_json(payload: dict) -> None:
    """Réécrit last_run.json sur une seule ligne (léger)."""
    with open(LAST_RUN_JSON, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))


_COUNTDOWN_RE = re.compile(
    r"(\d+)\s*(jours?|days?|j|d|heures?|hours?|h|minutes?|min|m|secondes?|seconds?|sec|s)\b", re.I
)


def parse_countdown(text):
    """« 0jour : 04h : 44min », « 0DAY : 04H : 44MIN », « 22d : 14h : 59m » → secondes."""
    total, found = 0, False
    for num, unit in _COUNTDOWN_RE.findall(text or ""):
        u, n = unit.lower(), int(num)
        if u[0] in "jd":
            total += n * 86400
        elif u[0] == "h":
            total += n * 3600
        elif u.startswith("m"):
            total += n * 60
        else:
            total += n
        found = True
    return total if found else None


def fmt_duration(seconds):
    seconds = max(0, int(seconds))
    h, m = divmod(seconds // 60, 60)
    return f"{h} h {m:02d}" if h else f"{m} min"


def _to_float(raw):
    try:
        return float(str(raw).replace("\xa0", "").replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        return None


# Mapping des caractères "masqués" de la font Hellcase "Currencies" vers leur
# vrai symbole. Hellcase obfusque l'icône devise (un caractère ASCII différent
# pour chaque devise) pour empêcher le scraping ; ce mapping a été fourni par
# l'utilisateur après test visuel.
CURRENCY_MAP = {
    "1": "$",    # USD
    "2": "€",    # EUR
    "3": "£",    # GBP
    "9": "R$",   # BRL
    "50": "zł",  # PLN
    "80": "lei", # RON
}


def hellcase_currency_codes_for_symbol(currency_symbol):
    """Codes font « Currencies » pour un symbole (du plus long au plus court)."""
    if not currency_symbol:
        return []
    return sorted(
        [k for k, v in CURRENCY_MAP.items() if v == currency_symbol],
        key=len,
        reverse=True,
    )


def hellcase_strip_leading_currency_code(text, currency_symbol):
    """Retire le préfixe code devise collé au montant (ex. € → «2», «22.29» → «2.29»)."""
    if not text or not currency_symbol:
        return (text or "").strip()
    s = str(text).strip().replace("\xa0", " ")
    for code in hellcase_currency_codes_for_symbol(currency_symbol):
        if s.startswith(code):
            rest = s[len(code):].lstrip(" \t")
            if rest and rest[0].isdigit():
                return rest
    return s

# =========================================================================
# Steam QR Authentication
# =========================================================================

def _click_first(driver, selectors, timeout=5):
    """Essaie plusieurs sélecteurs (By, valeur) et clique le premier trouvé."""
    wait = WebDriverWait(driver, timeout)
    for by, sel in selectors:
        try:
            el = wait.until(EC.element_to_be_clickable((by, sel)))
            el.click()
            return True
        except Exception:
            continue
    return False


def _steam_navigate(driver):
    """Navigue depuis hellcase jusqu'à la page de login Steam OpenID.

    Flux sur Hellcase 2026 :
    1) Home → click "CONNEXION" (ouvre un modal)
    2) Modal → click "CONNECTEZ-VOUS AVEC STEAM" → redirection Steam
    """
    for url in (f"{BASE_URL}/fr", BASE_URL, f"{BASE_URL}/en"):
        driver.get(url)
        time.sleep(4)

        # Étape 1 : ouvrir le modal de connexion (textes case-insensitive)
        opened = _click_first(driver, [
            (By.XPATH, "//button[contains(translate(.,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'connexion')]"),
            (By.XPATH, "//button[contains(translate(.,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'sign in')]"),
            (By.XPATH, "//button[contains(translate(.,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'log in')]"),
            (By.XPATH, "//button[contains(translate(.,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'login')]"),
        ], timeout=15)
        if not opened:
            continue
        time.sleep(2)

        # Étape 2 : cliquer sur le bouton Steam dans le modal
        _click_first(driver, [
            (By.XPATH, "//a[contains(@href,'/auth/steam') or contains(@href,'steampowered') or contains(@href,'steamcommunity')]"),
            (By.XPATH, "//button[contains(translate(.,'STEAM','steam'),'steam')]"),
            (By.XPATH, "//*[self::a or self::button][.//*[contains(translate(.,'STEAM','steam'),'steam')]]"),
            (By.XPATH, "//img[contains(@src,'steam')]/ancestor::*[self::a or self::button][1]"),
        ], timeout=6)

        # Attendre la redirection vers Steam (jusqu'à 15s)
        for _ in range(15):
            time.sleep(1)
            if 'steampowered.com' in driver.current_url or 'steamcommunity.com' in driver.current_url:
                return True

    return False


def _steam_enable_qr(driver):
    """Active le mode QR Code sur la page Steam (ancienne UI seulement).

    Sur la nouvelle page Sign In (2024+), le QR est déjà visible par défaut,
    donc on tente les sélecteurs rapidement et on ignore les échecs.
    """
    return _click_first(driver, [
        (By.CLASS_NAME, "login_qrcode_link"),
        (By.ID, "login_qrcode_link"),
        (By.XPATH, "//a[contains(@class,'qrcode')]"),
    ], timeout=1)


def _steam_qr_candidates(driver):
    """Liste les <img> susceptibles de contenir le QR Steam, toutes UI confondues.

    Sign In 2026 (classes CSS-modules hashées) : le QR est un
    <img src="data:image/gif;base64,..."> (41x41) sous le libellé
    « Or sign in with QR ». Les anciennes UI utilisaient blob:/classes
    qr_code, on garde ces sélecteurs en secours.
    """
    selectors = [
        # Steam Sign In 2026
        (By.XPATH, "//img[starts-with(@src,'data:image/gif;base64,')]"),
        # Variantes blob
        (By.CSS_SELECTOR, "img[src^='blob:']"),
        (By.XPATH, "//img[starts-with(@src,'blob:')]"),
        # Anciennes versions
        (By.XPATH, "//div[contains(@class,'qr_code')]//img"),
        (By.XPATH, "//div[contains(@class,'responsive_login_qrcode')]//img"),
        (By.XPATH, "//div[contains(@class,'qrcode')]//img"),
        (By.CSS_SELECTOR, ".qr_code img"),
        (By.CSS_SELECTOR, ".responsive_login_qrcode img"),
        (By.XPATH, "//img[contains(@class,'qrcode') or contains(@class,'qr_code')]"),
    ]

    # Attendre une seule fois l'apparition d'un QR (15 s max au total),
    # puis collecter tous les candidats sans attendre.
    wait = WebDriverWait(driver, 15)
    for by, sel in selectors[:3]:
        try:
            wait.until(EC.presence_of_element_located((by, sel)))
            break
        except Exception:
            continue

    found = []
    for by, sel in selectors:
        try:
            for el in driver.find_elements(by, sel):
                if el not in found:
                    found.append(el)
        except Exception:
            continue
    return found


def _decode_qr(img_element):
    """Screenshot de l'élément et décodage du QR Code."""
    try:
        from PIL import Image
        from pyzbar.pyzbar import decode
    except ImportError as e:
        pkg = "Pillow" if "PIL" in str(e) else "pyzbar"
        print(f"\n  ✗ Dépendance manquante : {pkg}")
        print("  Installez les dépendances requises :")
        print("    sudo apt install libzbar0")
        print("    pip install --break-system-packages Pillow pyzbar qrcode")
        sys.exit(1)
    img = Image.open(BytesIO(img_element.screenshot_as_png))
    results = decode(img)
    if not results:
        # QR natif 41x41 (UI 2026) : trop petit pour pyzbar, on agrandit.
        big = img.convert("L").resize(
            (img.size[0] * 8, img.size[1] * 8), Image.NEAREST
        )
        results = decode(big)
    return results[0].data.decode() if results else None


def _print_qr(data):
    """Affiche un QR Code en ASCII dans le terminal."""
    try:
        import qrcode
    except ImportError:
        print("  ✗ qrcode manquant. Installez-le : pip install --break-system-packages qrcode")
        sys.exit(1)
    qr = qrcode.QRCode(border=2)
    qr.add_data(data)
    qr.make(fit=True)
    print()
    qr.print_ascii(invert=True)
    print()


def steam_qr_auth(driver, cookies_file):
    """Lance le flux d'authentification Steam via QR Code.

    Affiche le QR Code dans le terminal, attend le scan, sauvegarde les cookies.
    Retourne True en cas de succès.
    """
    print("\n" + "=" * 60)
    print("  AUTHENTIFICATION STEAM via QR Code")
    print("=" * 60)

    print("\n  → Navigation vers Steam...")
    if not _steam_navigate(driver):
        print(f"  ✗ Redirection Steam non détectée ({driver.current_url})")
        return False
    print("  ✓ Page Steam atteinte")

    print("  → Recherche du QR Code...")
    # Sur la nouvelle page Steam Sign In (2024+), le QR est affiché par défaut.
    # On tente l'ancien bouton d'activation pour compatibilité, avec un timeout court.
    _steam_enable_qr(driver)
    time.sleep(1)

    last_data = None

    def show_qr():
        nonlocal last_data
        candidates = _steam_qr_candidates(driver)
        decodes = []
        for el in candidates:
            data = _decode_qr(el)
            if data:
                decodes.append(data)
        # Priorité au vrai QR Steam (les autres <img> ne décodent pas, mais
        # on reste tolérant si le format d'URL change).
        data = next((d for d in decodes if 's.team' in d), None) \
            or (decodes[0] if decodes else None)
        if not data:
            return False
        if data != last_data:
            last_data = data
            print("\n  📱 Scannez ce QR Code avec l'application Steam Mobile :")
            _print_qr(data)
        return True

    if not show_qr():
        print("  ✗ QR Code introuvable sur la page Steam")
        return False

    print("  ⏳ En attente de la connexion (scan du QR sur Steam Mobile)...")
    deadline = time.time() + 180
    last_refresh = time.time()
    last_url = driver.current_url

    while time.time() < deadline:
        time.sleep(1)
        url = driver.current_url

        if url != last_url:
            print(f"     ↪ {url[:100]}")
            last_url = url

        # Étape intermédiaire : page de confirmation OpenID (après scan du QR)
        # → /openid/login affiche un bouton "Sign In" à cliquer pour autoriser.
        if 'steamcommunity.com' in url and '/openid/login' in url and '/loginform' not in url:
            clicked = _click_first(driver, [
                (By.ID, "imageLogin"),
                (By.XPATH, "//input[@type='submit' and contains(@value,'Sign In')]"),
                (By.XPATH, "//input[@type='submit']"),
                (By.XPATH, "//button[contains(translate(.,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'sign in')]"),
                (By.XPATH, "//a[contains(translate(.,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'sign in')]"),
            ], timeout=2)
            if clicked:
                print("     ✓ Confirmation OpenID validée")
                time.sleep(2)
                continue

        # Étape 1 : on est toujours sur la page de login Steam
        on_steam_loginform = (
            'steamcommunity.com' in url and '/openid/loginform' in url
        ) or 'steampowered.com/login' in url

        # Étape 2 : on a quitté la page login Steam → la redirection OpenID
        # passe par steam.loginhell.com puis revient sur hellcase.com.
        # Dans tous les cas, on considère qu'on est authentifié quand on
        # atterrit sur hellcase.com (peu importe le path).
        on_hellcase = 'hellcase.com' in urlparse(url).netloc

        if on_hellcase:
            # Laisser la page finir son chargement (cookies de session posés)
            time.sleep(4)
            try:
                driver.get(f"{BASE_URL}/fr")
                time.sleep(3)
            except Exception:
                pass
            cookies = driver.get_cookies()
            with open(cookies_file, 'w') as f:
                json.dump(cookies, f, indent=2)
            print(f"\n  ✓ Connexion réussie ! {len(cookies)} cookies sauvegardés dans '{cookies_file}'\n")
            return True

        # Rafraîchir le QR s'il a expiré (~25s) seulement si on est encore sur le loginform
        if time.time() - last_refresh > 25 and on_steam_loginform:
            show_qr()
            last_refresh = time.time()

    print("  ✗ Timeout (3 min) — Connexion non détectée")
    return False



# =========================================================================
# Hellcase Opener
# =========================================================================

# Lecture du DOM en un seul aller-retour (l'interface Nuxt change de classes
# CSS-modules à chaque build : on ne s'appuie que sur les préfixes stables).
_JS_HELPERS = r"""
const vis = e => { if (!e) return false; const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
  return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
const txt = e => ((e && (e.innerText || e.textContent)) || '').replace(/\s+/g, ' ').trim();
"""

SESSION_STATE_JS = _JS_HELPERS + r"""
const els = [...document.querySelectorAll('header a, header button')].filter(vis);
const low = e => txt(e).toLowerCase();
if (els.some(e => /\/profile/.test(e.getAttribute('href') || '')) ||
    els.some(e => /^(recharger|deposit|dépôt|déposer|top up)$/.test(low(e)))) return 'in';
if (document.querySelector('a[href*="/auth/steam"]') ||
    els.some(e => /connexion|se connecter|sign in|log in|login/.test(low(e)))) return 'out';
return null;
"""

DAILYFREE_JS = _JS_HELPERS + r"""
return [...document.querySelectorAll('a[href*="/open/"][class*="_box-"]')].map(a => ({
  href: a.getAttribute('href') || '',
  cls: String(a.className || ''),
  timer: txt(a.querySelector('[class*="_timer_"]')),
  level: txt(a.querySelector('[class*="_level_"]')),
  notAvailable: !!a.querySelector('[class*="_notAvailable_"]'),
}));
"""

CASE_STATE_JS = _JS_HELPERS + r"""
const controls = document.querySelector('[class*="_controls_"]');
const idle = (controls || document).querySelector('[class*="_idle_"]');
const res = {url: location.href, note: txt(document.querySelector('[class*="_note_"]')).slice(0, 160)};
if (!idle) { res.state = controls ? 'busy' : 'loading'; return res; }
const cd = idle.querySelector('[class*="_cooldown_"]');
if (cd && vis(cd)) { res.state = 'cooldown'; res.text = txt(cd); return res; }
const btn = [...idle.querySelectorAll('button[class*="_button_"]')]
  .find(b => vis(b) && !b.closest('[class*="_count_"]'));
if (!btn) { res.state = 'nobutton'; res.text = txt(idle).slice(0, 120); return res; }
const count = idle.querySelector('[class*="_count_"]');
res.state = 'ready';
res.el = btn;
res.text = txt(btn);
res.disabled = !!btn.disabled || btn.getAttribute('aria-disabled') === 'true';
res.prices = [...btn.querySelectorAll('[class*="_price_"]')].map(txt).filter(Boolean);
res.priceIcon = !!btn.querySelector('[data-price-icon]');
res.count = count ? txt(count.querySelector('[class*="_active_"]')) : null;
return res;
"""

DROP_JS = _JS_HELPERS + r"""
const slot = document.querySelector('[class*="_dropSlot_"]');
if (!slot || !vis(slot)) return null;
const t = txt(slot);
if (!t) return null;
const p = slot.querySelector('[class*="_price_"]');
return {text: t.slice(0, 160), price: p ? txt(p) : null};
"""

# Textes qui ne peuvent pas être le bouton d'ouverture d'une caisse gratuite
_BUTTON_DENY = ("recharg", "deposit", "dépos", "connexion", "login", "sign in", "steam")


class HellcaseAutoOpener:
    def __init__(self, cookies_file=COOKIES_FILE, headless=True, dry_run=False, wait_cooldown=True):
        self.cookies_file = cookies_file
        self.dry_run = dry_run
        self.wait_cooldown = wait_cooldown
        self._cookies_file_existed = os.path.exists(self.cookies_file)
        self._session_valid_at_start = False
        self._cookies_saved_after_run = None
        self._profile_dir = None
        self.driver = None
        print("🚀 Initialisation du navigateur...")
        try:
            self._setup_driver(headless)
            self._ensure_session()
        except BaseException:
            self.close()
            raise

    def _session_stats_dict(self):
        """Stats session / cookies pour Discord (résumé court)."""
        return {
            "cookies_file_present": self._cookies_file_existed,
            "session_valid_at_start": self._session_valid_at_start,
            "cookies_saved_after_run": self._cookies_saved_after_run,
        }

    def _write_last_run_compact(
        self,
        *,
        status: str,
        discord_sent: bool,
        results=None,
        inventory=None,
        next_at=None,
        errors=None,
    ):
        """Écrit last_run.json minimaliste : `status` ok | abort_tty | abort_qr."""
        if self.dry_run:
            return
        at = datetime.now().isoformat(timespec="seconds")
        payload = {
            "at": at,
            "status": status,
            "version": VERSION,
            "login_ok_start": self._session_valid_at_start,
            "cookie_file": self._cookies_file_existed,
            "cookies_saved": self._cookies_saved_after_run,
            "discord": discord_sent,
        }
        if status == "ok" and results is not None:
            payload["cases"] = {
                r["name"]: _CASE_ST_SHORT.get(r.get("status"), "?")
                for r in results
            }
            if next_at:
                payload["next_at"] = next_at
            if errors:
                payload["error"] = "; ".join(errors)[:300]
            if inventory:
                curr = inventory.get("currency")
                payload["balance"] = inventory.get("balance")
                iv = inventory.get("items_value")
                if iv is not None:
                    payload["items_value"] = (
                        float(iv)
                        if isinstance(iv, (int, float))
                        else discord_notify._to_float(iv)
                    )
                if curr:
                    payload["currency"] = curr
        write_last_run_json(
            {k: v for k, v in payload.items() if v is not None}
        )

    def _setup_driver(self, headless):
        chrome_options = Options()
        if headless:
            chrome_options.add_argument('--headless=new')
            chrome_options.add_argument('--window-size=1400,1000')
        chrome_options.add_argument('--no-sandbox')
        chrome_options.add_argument('--disable-dev-shm-usage')
        # Stabilité sur VPS sans GPU (options validées sur zgabi depuis juillet)
        chrome_options.add_argument('--disable-gpu')
        chrome_options.add_argument('--disable-software-rasterizer')
        chrome_options.add_argument('--disable-extensions')
        chrome_options.add_argument('--disable-background-networking')
        chrome_options.add_argument('--disable-features=UseOzonePlatform,Vulkan')
        chrome_options.add_argument('--disable-blink-features=AutomationControlled')
        chrome_options.add_argument(
            '--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
            'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
        )
        # Profil jetable par run : pas de verrou « profile in use » ni d'état
        # résiduel ; la session vient uniquement de cookies.json.
        self._profile_dir = tempfile.mkdtemp(prefix="hellcase-chrome-")
        chrome_options.add_argument(f'--user-data-dir={self._profile_dir}')

        for binary in ('/usr/bin/chromium', '/usr/bin/chromium-browser', '/usr/bin/google-chrome'):
            if os.path.exists(binary):
                chrome_options.binary_location = binary
                break

        driver_path = None
        for candidate in ('/usr/bin/chromedriver', '/usr/lib/chromium/chromedriver'):
            if os.path.exists(candidate):
                driver_path = candidate
                break

        try:
            if driver_path:
                self.driver = webdriver.Chrome(
                    service=Service(driver_path), options=chrome_options
                )
            else:
                self.driver = webdriver.Chrome(options=chrome_options)
        except Exception as e:
            print(f"✗ Chrome introuvable : {e}")
            print("   Installation : sudo apt install chromium chromium-driver")
            self.close()
            sys.exit(1)

        self.driver.set_page_load_timeout(90)
        self.wait = WebDriverWait(self.driver, 10)

    def close(self):
        """Ferme Chrome et supprime le profil jetable (idempotent)."""
        if self.driver is not None:
            try:
                self.driver.quit()
            except Exception:
                pass
            self.driver = None
        if self._profile_dir:
            shutil.rmtree(self._profile_dir, ignore_errors=True)
            self._profile_dir = None

    def _ensure_session(self):
        """Charge les cookies s'ils sont valides, sinon Steam QR auth."""
        if os.path.exists(self.cookies_file):
            print("  → Chargement des cookies existants...")
            self._load_cookies()
            if self._is_logged_in():
                print("  ✓ Session valide")
                self._session_valid_at_start = True
                return
            print("  ⚠ Session expirée — nouvelle authentification Steam requise")
        else:
            print(f"  ⚠ '{self.cookies_file}' absent — authentification Steam requise")

        if self.dry_run:
            print("  ✗ --dry-run : pas d'authentification interactive.")
            self.close()
            sys.exit(2)

        # Si le script est lancé sans TTY (cron, systemd, etc.), on ne peut pas
        # afficher de QR interactivement. On notifie Discord et on sort proprement.
        if not sys.stdin.isatty():
            print("  ✗ Pas de terminal interactif → impossible d'afficher le QR.")
            print("    Lancer à la main dans un terminal : sudo python3 hellcase_auto.py")
            sess = self._session_stats_dict()
            discord_sent = False
            try:
                discord_sent = bool(discord_notify.notify_session_expired(session_info=sess))
                if discord_sent:
                    print("  📨 Alerte Discord envoyée (session expirée)")
            except Exception as e:
                print(f"  ⚠ Envoi Discord échoué : {e}")
            self._write_last_run_compact(
                status="abort_tty", discord_sent=discord_sent
            )
            self.close()
            sys.exit(2)

        if not steam_qr_auth(self.driver, self.cookies_file):
            sess = self._session_stats_dict()
            discord_sent = False
            try:
                discord_sent = bool(discord_notify.notify_session_expired(session_info=sess))
            except Exception:
                pass
            self._write_last_run_compact(
                status="abort_qr", discord_sent=discord_sent
            )
            self.close()
            sys.exit(1)
        self._session_valid_at_start = True

    def _load_cookies(self):
        with open(self.cookies_file, 'r') as f:
            cookies_data = json.load(f)
        self.driver.get(BASE_URL)
        time.sleep(2)

        if isinstance(cookies_data, dict):
            for name, value in cookies_data.items():
                try:
                    self.driver.add_cookie({
                        'name': name, 'value': value, 'domain': '.hellcase.com'
                    })
                except Exception:
                    pass
        elif isinstance(cookies_data, list):
            allowed = {'name', 'value', 'domain', 'path', 'secure', 'httpOnly', 'expiry', 'sameSite'}
            for cookie in cookies_data:
                try:
                    self.driver.add_cookie({k: v for k, v in cookie.items() if k in allowed})
                except Exception:
                    pass

        self.driver.refresh()
        time.sleep(2)

    def _poll(self, script, accept, timeout=PAGE_TIMEOUT, interval=0.7):
        """Exécute `script` jusqu'à ce que `accept(résultat)` soit vrai ; renvoie le dernier résultat."""
        deadline = time.time() + timeout
        last = None
        while True:
            try:
                last = self.driver.execute_script(script)
            except Exception:
                last = None
            if accept(last) or time.time() >= deadline:
                return last
            time.sleep(interval)

    def _is_logged_in(self):
        """Vérifie que la session actuelle est authentifiée sur hellcase."""
        self.driver.get(f"{BASE_URL}/{LANG}")
        state = self._poll(SESSION_STATE_JS, lambda s: s in ("in", "out"), timeout=25)
        if state == "in":
            return True
        if state == "out":
            return False
        print("  ⚠ État de session indéterminé (page lente ?) — on suppose la session valide")
        return '/login' not in self.driver.current_url

    # ---- Caisses gratuites : liste et état depuis /fr/dailyfree ----

    def _scan_daily_free(self):
        """Cartes de /fr/dailyfree : [{name, slug, url, accessible, timer, level}].

        Uniquement les cartes `a[class*="_box-"]` de cette page : jamais les liens
        /open/ d'une autre page (le 20/10, l'ancien repli avait ramassé 12 caisses
        payantes). Renvoie None si la page n'affiche pas ses cartes.
        """
        self.driver.get(f"{BASE_URL}/{LANG}/dailyfree")
        cards = self._poll(DAILYFREE_JS, lambda r: bool(r))
        if not urlparse(self.driver.current_url).path.rstrip("/").endswith("/dailyfree"):
            print(f"  ⚠ Redirigé vers {self.driver.current_url} — liste ignorée")
            return None
        if not cards:
            return None
        cases, seen = [], set()
        for c in cards:
            path = urlparse(c.get("href") or "").path
            slug = path.rstrip("/").split("/open/")[-1]
            if not SLUG_RE.fullmatch(slug) or slug in seen:
                continue
            seen.add(slug)
            cases.append({
                "name": slug.replace("-", " ").upper(),
                "slug": slug,
                "url": f"/{LANG}/open/{slug}",
                "accessible": "_accessible_" in (c.get("cls") or ""),
                "timer": c.get("timer") or "",
                "level": c.get("level") or "",
            })
        return cases or None

    def _case_state(self, url):
        """Charge une page caisse et attend l'état de la zone d'ouverture."""
        self.driver.get(BASE_URL + url)
        return self._poll(
            CASE_STATE_JS,
            lambda s: bool(s) and s.get("state") in ("cooldown", "ready"),
        ) or {"state": "loading"}

    @staticmethod
    def _button_guard(st):
        """Raison de refuser le clic, ou None si c'est bien une ouverture gratuite."""
        text = (st.get("text") or "")
        low = text.lower()
        if st.get("disabled"):
            return f"bouton désactivé (« {text} »)"
        if any(bad in low for bad in _BUTTON_DENY):
            return f"bouton inattendu « {text} »"
        prices = st.get("prices") or []
        for p in prices:
            v = _to_float(p)
            if v is None or v > 0:
                return f"bouton payant détecté ({p}) — refus de cliquer"
        if st.get("priceIcon") and not prices:
            return "bouton avec icône de prix — refus de cliquer"
        if st.get("count") not in (None, "", "1"):
            return f"quantité {st.get('count')} sélectionnée — refus de cliquer"
        return None

    def _click(self, el):
        self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", el)
        time.sleep(0.5)
        try:
            el.click()
        except Exception:
            # Bandeau cookies ou animation par-dessus le bouton : clic DOM direct
            self.driver.execute_script("arguments[0].click();", el)

    def _verify_opened(self, url):
        """Après le clic : relève le drop puis confirme que la caisse est passée en délai."""
        drop = None
        deadline = time.time() + OPEN_VERIFY_TIMEOUT
        while time.time() < deadline:
            time.sleep(1.5)
            try:
                d = self.driver.execute_script(DROP_JS)
            except Exception:
                d = None
            if d:
                drop = d
            try:
                st = self.driver.execute_script(CASE_STATE_JS) or {}
            except Exception:
                st = {}
            if st.get("state") == "cooldown":
                return True, drop
            # Animation terminée et drop affiché : on confirme par un rechargement
            if drop and time.time() > deadline - OPEN_VERIFY_TIMEOUT + 12:
                break
        for _ in range(2):
            st = self._case_state(url)
            if st.get("state") == "cooldown":
                return True, drop
            time.sleep(5)
        return False, drop

    def _open_case(self, case):
        """Traite une caisse et retourne un dict de résultat.

        Format retourné :
          {"name": str, "status": "opened"|"skipped"|"error",
           "item": str|None, "price": str|None, "reason": str|None,
           "next_at": datetime|None}
        """
        name = case["name"]
        print(f"\n🎁 {name}")

        def result(status, reason=None, item=None, price=None, next_at=None):
            icon = {"opened": "✓", "skipped": "⏸ ", "error": "✗"}[status]
            print(f"  {icon} {reason or 'Ouvert'}")
            return {"name": name, "status": status, "item": item, "price": price,
                    "reason": reason, "next_at": next_at}

        if not case.get("accessible", True):
            return result("skipped", f"niveau requis non atteint ({case.get('level') or '?'})")

        st = self._case_state(case["url"])

        if st.get("state") == "cooldown":
            secs = parse_countdown(st.get("text"))
            if secs is not None and secs <= COOLDOWN_WAIT_MAX and self.wait_cooldown:
                print(f"  ⏳ se libère dans {fmt_duration(secs)} — attente dans ce run")
                time.sleep(secs + 20)
                st = self._case_state(case["url"])
            if st.get("state") == "cooldown":
                secs = parse_countdown(st.get("text"))
                if secs is None:
                    return result("skipped", f"déjà ouverte (délai : {st.get('text')})")
                when = datetime.now() + timedelta(seconds=secs)
                return result(
                    "skipped",
                    f"déjà ouverte — de nouveau disponible vers {when:%H:%M} (dans {fmt_duration(secs)})",
                    next_at=when,
                )

        if st.get("state") != "ready":
            detail = st.get("text") or st.get("note") or st.get("url") or ""
            return result("error", f"bouton d'ouverture introuvable (état « {st.get('state')} » {detail[:80]})".strip())

        refus = self._button_guard(st)
        if refus:
            return result("error", refus)

        if self.dry_run:
            return result("skipped", f"prête à ouvrir (bouton « {st.get('text')} ») — dry-run, pas de clic")

        try:
            self._click(st["el"])
        except Exception as e:
            return result("error", f"clic impossible : {str(e).splitlines()[0][:100]}")

        ok, drop = self._verify_opened(case["url"])
        item = price = None
        if drop:
            price = drop.get("price")
            item = drop.get("text")
            if price and item:
                item = item.replace(price, "").strip(" ·-") or item
        if not ok:
            return result("error", "clic sans effet (la caisse n'est pas passée en délai d'attente)",
                          item=item, price=price)
        label = "Ouvert" + (f" — {item}" if item else "") + (f" ({price})" if price else "")
        return result("opened", label, item=item, price=price)

    @staticmethod
    def _parse_price_text(raw, currency_symbol=None):
        """Extrait un nombre prix depuis le texte (ignore bruit / devise obfusquée)."""
        import re as _re
        if not raw:
            return None
        t = hellcase_strip_leading_currency_code(
            raw.strip().replace("\n", " "), currency_symbol
        )
        m = _re.search(r"(\d{1,7}(?:[.,]\d{1,2})?)", t.replace(",", "."))
        if not m:
            return None
        return m.group(1).replace(",", ".")

    @staticmethod
    def _parse_price_cell_display(raw, currency_symbol=None):
        """Prix affiché type inventaire Hellcase : priorité aux montants à 2 décimales.

        Évite de prendre le premier entier parasite dans une cellule plus large.
        """
        import re as _re
        if not raw:
            return None
        t = hellcase_strip_leading_currency_code(
            raw.replace("\xa0", " ").replace(" ", ""), currency_symbol
        )
        t = t.replace(",", ".")
        # Montants style 0.14 ou 12.50 (2 décimales, ce que les cartes inventaire affichent)
        ms = _re.findall(r"\d+\.\d{2}\b", t)
        if not ms:
            m = _re.search(r"(\d+\.\d{1,2})\b", t)
            return m.group(1) if m else None
        if len(ms) == 1:
            return ms[0]
        # Plusieurs nombres concaténés / bruit : le prix affiché est en général le dernier token
        return ms[-1]

    @staticmethod
    def _element_text_without_currency_icons(driver, el):
        """Texte du nœud sans les spans d'icône devise (évite « 2 » collé à 1.00 → 21)."""
        try:
            return driver.execute_script(
                r"""
                function walk(n) {
                  let s = '';
                  if (n.nodeType === 3) return n.textContent || '';
                  if (n.nodeType !== 1) return '';
                  if (n.classList && n.classList.contains('core-currency-icon')) return '';
                  if (n.hasAttribute && n.hasAttribute('data-price-icon')) return '';
                  for (const c of n.childNodes) s += walk(c);
                  return s;
                }
                return (walk(arguments[0]) || '').replace(/\s+/g, ' ').trim();
                """,
                el,
            )
        except Exception:
            return (el.text or "").replace("\n", " ").strip()

    def _sell_all_items_value_str(self, your_section=None, currency_symbol=None):
        """Montant « vendre tous les articles » : priorité au span ._price_* dans le bouton."""
        roots = [your_section] if your_section is not None else []
        roots.append(self.driver.find_element(By.TAG_NAME, "body"))
        for root in roots:
            try:
                for el in root.find_elements(By.CSS_SELECTOR, "button, a, [role='button']"):
                    t_raw = (el.text or "").replace("\xa0", " ").replace("\n", " ")
                    if len(t_raw) > 120:
                        continue
                    lo = t_raw.lower()
                    bulk_fr = "vendre" in lo and ("tous" in lo or "tout" in lo)
                    bulk_en = "sell" in lo and "all" in lo
                    if not (bulk_fr or bulk_en):
                        continue
                    # Ex. <span class="_price_11qqy_12">1.00</span> — montant nu, sans icône devise
                    try:
                        span = el.find_element(
                            By.CSS_SELECTOR, "span[class*='_price_']"
                        )
                        raw = (span.text or "").strip().replace(",", ".")
                        if raw:
                            parsed = HellcaseAutoOpener._parse_price_cell_display(
                                raw.replace(" ", ""),
                                currency_symbol=currency_symbol,
                            )
                            if not parsed:
                                parsed = HellcaseAutoOpener._parse_price_text(
                                    raw, currency_symbol=currency_symbol
                                )
                            if parsed:
                                return str(parsed).replace(",", ".")
                    except NoSuchElementException:
                        pass
                    t = HellcaseAutoOpener._element_text_without_currency_icons(
                        self.driver, el
                    )
                    if not t:
                        t = t_raw
                    if currency_symbol:
                        t = hellcase_strip_leading_currency_code(t, currency_symbol)
                    parsed = HellcaseAutoOpener._parse_price_cell_display(
                        t.replace(",", ".").replace(" ", ""),
                        currency_symbol=currency_symbol,
                    )
                    if not parsed:
                        parsed = HellcaseAutoOpener._parse_price_text(
                            t, currency_symbol=currency_symbol
                        )
                    if parsed:
                        return str(parsed).replace(",", ".")
            except Exception:
                continue
        return None

    def run(self, probe_slug=None):
        print("=" * 60)
        print(f"🎮 HELLCASE - Ouverture automatique des caisses gratuites (v{VERSION})")
        print("=" * 60)
        print(f"⏰ {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}" + ("  [DRY-RUN : aucun clic]" if self.dry_run else ""))

        if probe_slug:
            if not self.dry_run or not SLUG_RE.fullmatch(probe_slug):
                print("✗ --probe-case exige --dry-run et un slug valide")
                return
            cases = [{"name": probe_slug.replace("-", " ").upper(), "slug": probe_slug,
                      "url": f"/{LANG}/open/{probe_slug}", "accessible": True}]
        else:
            print("\n🔍 Caisses gratuites du compte (/dailyfree)...")
            cases = self._scan_daily_free()
            if cases:
                for c in cases:
                    etat = ("niveau requis" if not c["accessible"]
                            else f"délai {c['timer']}" if c["timer"] else "disponible")
                    print(f"  • {c['name']:<10} {c['level']:<10} {etat}")
            else:
                print("  ⚠ Liste illisible — repli sur les caisses connues "
                      f"({', '.join(KNOWN_FREE_SLUGS)}), chaque page sera revérifiée")
                cases = [{"name": s.replace("-", " ").upper(), "slug": s,
                          "url": f"/{LANG}/open/{s}", "accessible": True}
                         for s in KNOWN_FREE_SLUGS]

        results = []
        for case in cases:
            try:
                results.append(self._open_case(case))
            except Exception as e:
                print(f"  ✗ Erreur inattendue : {e}")
                results.append({"name": case["name"], "status": "error", "item": None,
                                "price": None, "reason": f"erreur inattendue : {str(e)[:100]}",
                                "next_at": None})
            time.sleep(2)

        opened = sum(1 for r in results if r["status"] == "opened")
        errors = [f"{r['name']}: {r['reason']}" for r in results if r["status"] == "error"]
        waits = [r["next_at"] for r in results if r.get("next_at")]
        next_at = min(waits).isoformat(timespec="minutes") if waits else None

        print("\n" + "=" * 60)
        print(f"📊 Résultat : {opened}/{len(results)} caisse(s) ouverte(s)"
              + (f", {len(errors)} erreur(s)" if errors else ""))
        if next_at:
            print(f"⏭  Prochaine caisse disponible : {min(waits):%d/%m %H:%M}")
        print("=" * 60)

        if probe_slug:
            return

        print("\n📦 Récupération de l'inventaire Hellcase...")
        inventory = self._fetch_inventory_summary()
        if inventory:
            curr = inventory.get("currency")
            if curr:
                print(f"  🏳  Devise détectée : {curr}")
            raw_balance = discord_notify._to_float(inventory.get("balance"))
            raw_items = discord_notify._to_float(inventory.get("items_value"))
            balance = discord_notify._fmt_price(raw_balance, currency=curr)
            if balance:
                print(f"  💵 Solde   : {balance}")
            if inventory.get("items_value") is not None:
                items_val = discord_notify._fmt_price(raw_items or 0, currency=curr)
                print(f"  📦 Inventaire (reprise) : {items_val}")
            total = (raw_balance or 0) + (raw_items or 0)
            if total > 0 or raw_balance is not None or raw_items is not None:
                print(f"  💎 Valeur  : {discord_notify._fmt_price(total, currency=curr)}")
        else:
            print("  ⚠ Profil illisible (solde et inventaire inconnus)")

        if self.dry_run:
            print("\n(dry-run : cookies, last_run.json et Discord non modifiés)")
            return

        self._cookies_saved_after_run = self._persist_cookies()
        sess = self._session_stats_dict()

        discord_sent = False
        try:
            discord_sent = bool(
                discord_notify.notify_run_summary(
                    results, inventory, session_info=sess
                )
            )
            if discord_sent:
                print("\n📨 Rapport envoyé sur Discord")
        except Exception as e:
            print(f"\n⚠ Envoi Discord échoué : {e}")

        self._write_last_run_compact(
            status="ok",
            discord_sent=discord_sent,
            results=results,
            inventory=inventory,
            next_at=next_at,
            errors=errors,
        )

    def _fetch_inventory_summary(self):
        """Scrape le profil : solde + valeur inventaire (bouton reprise « vendre tout »).

        Retourne None si la page est inaccessible. Sinon un dict :
          {"balance": str, "items_value": str, "currency": str|None}
        """
        try:
            self.driver.get(f"{BASE_URL}/{LANG}/profile")
            # L'inventaire joueur est sur …/profile/{id}/items : la page y redirige
            # d'elle-même (sinon on suit le lien).
            for _ in range(int(PAGE_TIMEOUT / 0.7)):
                if re.search(r"/profile/\d+/items", self.driver.current_url):
                    break
                links = [
                    (l.get_attribute("href") or "")
                    for l in self.driver.find_elements(By.CSS_SELECTOR, "a[href*='/profile/'][href*='/items']")
                ]
                link = next((h for h in links if re.search(r"/profile/\d+/items", h)), None)
                if link:
                    self.driver.get(link)
                    break
                time.sleep(0.7)
        except Exception:
            return None

        info = {"balance": None, "items_value": None, "currency": None}

        # Solde : <div class="_balances_*"><div data-price-icon>2</div><span class="_price_*">0.33</span></div>
        # Le code devise (police Hellcase « Currencies ») se traduit via CURRENCY_MAP.
        bal = self._poll(
            _JS_HELPERS + r"""
            const b = document.querySelector('[class*="_balances_"]');
            if (!b) return null;
            const icon = b.querySelector('[data-price-icon], .core-currency-icon');
            const p = b.querySelector('[class*="_price_"] span[class*="_price_"], span[class*="_price_"]');
            return {icon: icon ? txt(icon) : null, price: p ? txt(p) : null, text: txt(b)};
            """,
            lambda r: bool(r) and bool(r.get("price") or r.get("text")),
        )
        if bal:
            info["currency"] = CURRENCY_MAP.get((bal.get("icon") or "").strip())
            raw = bal.get("price")
            if not raw:
                txt = bal.get("text") or ""
                if not info["currency"] and txt:
                    info["currency"] = CURRENCY_MAP.get(txt.split(maxsplit=1)[0])
                raw = hellcase_strip_leading_currency_code(txt, info["currency"])
            nums = re.findall(r"\d+(?:[.,]\d{1,2})?", raw or "")
            if nums:
                with_dec = [n for n in nums if "." in n or "," in n]
                info["balance"] = (with_dec[-1] if with_dec else nums[-1]).replace(",", ".")

        # Valeur inventaire = montant affiché sur « Vendre tous les articles » (reprise bulk).
        your_section = None
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                your_section = self.driver.find_element(
                    By.XPATH,
                    "//div[contains(@class,'profile-tab-items-new__section')"
                    "   and .//div[contains(@class,'profile-tab-items-new__title')"
                    "              and (normalize-space(.)='Vos objets'"
                    "                   or normalize-space(.)='Your items'"
                    "                   or normalize-space(.)='Ваши вещи'"
                    "                   or normalize-space(.)='Seus itens')]]"
                )
                break
            except NoSuchElementException:
                time.sleep(1)

        if your_section is not None:
            section_text = (your_section.text or "")
            empty_markers = ("pas d'objet", "no items", "нет предметов")
            if any(m in section_text.lower() for m in empty_markers):
                info["items_value"] = "0.00"
                return info

        sell_all = None
        for attempt in range(3):
            sell_all = self._sell_all_items_value_str(
                your_section, currency_symbol=info.get("currency")
            )
            if sell_all is not None:
                break
            if attempt < 2:
                time.sleep(2)
        if sell_all is not None:
            info["items_value"] = sell_all

        if info["balance"] is None and info["items_value"] is None:
            return None
        return info

    def _persist_cookies(self):
        """Sauvegarde les cookies courants pour garder la session fraîche
        entre les runs (évite de re-scanner un QR tant que Hellcase ne
        révoque pas la session côté serveur). Écriture atomique."""
        try:
            cookies = self.driver.get_cookies()
            if cookies:
                tmp = self.cookies_file + ".tmp"
                with open(tmp, 'w') as f:
                    json.dump(cookies, f, indent=2)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.cookies_file)
                print(f"💾 {len(cookies)} cookies rafraîchis dans '{self.cookies_file}'")
                return True
        except Exception as e:
            print(f"⚠ Impossible de sauvegarder les cookies : {e}")
        return False


def _on_timeout(signum, frame):
    raise TimeoutError(f"run interrompu après {RUN_TIMEOUT // 60} min (minuteur global)")


def main():
    parser = argparse.ArgumentParser(description="Ouvre les caisses gratuites quotidiennes Hellcase.")
    parser.add_argument("--dry-run", action="store_true",
                        help="aucun clic, aucun fichier écrit (cookies, last_run.json), pas de Discord")
    parser.add_argument("--no-wait", action="store_true",
                        help="ne pas attendre une caisse qui se libère dans moins de 15 min")
    parser.add_argument("--probe-case", metavar="SLUG",
                        help="avec --dry-run : diagnostic d'une seule page caisse (ex. newbie)")
    parser.add_argument("--headful", action="store_true", help="fenêtre Chrome visible (débogage)")
    parser.add_argument("--version", action="version", version=f"hellcase_auto {VERSION}")
    args = parser.parse_args()

    # Chemins relatifs (cookies.json, last_run.json) toujours dans le dossier du script
    os.chdir(os.path.dirname(os.path.abspath(__file__)))

    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("⏸ Un autre run hellcase_auto est en cours — abandon.")
        return

    signal.signal(signal.SIGALRM, _on_timeout)
    signal.alarm(RUN_TIMEOUT)
    opener = None
    try:
        opener = HellcaseAutoOpener(
            COOKIES_FILE,
            headless=not args.headful,
            dry_run=args.dry_run,
            wait_cooldown=not args.no_wait,
        )
        opener.run(probe_slug=args.probe_case)
    finally:
        signal.alarm(0)
        if opener is not None:
            opener.close()


if __name__ == '__main__':
    main()
