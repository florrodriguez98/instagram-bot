"""
VÍA 2: Playwright con sesión del navegador (sin login automático)
=================================================================
Este script NO guarda tu contraseña. En cambio:
  1. Abre un navegador con tu sesión ya iniciada (cookies exportadas).
  2. Navega a instagram.com/tu_usuario/followers para detectar nuevos seguidores.
  3. Envía DMs con delays aleatorios para no disparar los límites de Instagram.

LÍMITES SEGUROS:
  - Máximo 20 DMs por hora (configurable en .env)
  - Delays de 3-8 minutos entre cada DM
  - Pausa larga si hay muchos mensajes seguidos

SETUP INICIAL:
  Ejecuta primero:  python browser_approach.py --save-session
  Luego corre:      python browser_approach.py
"""

import os
import sys
import json
import time
import random
import argparse
from pathlib import Path
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
from db import (
    init_db, find_new_followers, save_known_followers,
    is_already_messaged, mark_as_messaged,
)

load_dotenv()

COOKIES_FILE  = Path(__file__).parent / "cookies.json"
WELCOME_MSG   = os.getenv("WELCOME_MESSAGE", "Hola {username}! Gracias por seguirme.")
MAX_DMS_HOUR  = int(os.getenv("MAX_DMS_PER_HOUR", "20"))
IG_USERNAME   = os.getenv("IG_USERNAME", "")  # tu @usuario sin arroba

DM_DELAY_MIN  = 180   # segundos mínimos entre DMs (3 min)
DM_DELAY_MAX  = 480   # segundos máximos entre DMs (8 min)


# ── Guardar sesión (ejecutar una sola vez) ────────────────────────────────────

def save_session():
    """
    Abre un navegador visible para que hagas login manualmente.
    Guarda las cookies en cookies.json para usos futuros.
    """
    print("Abriendo navegador... Inicia sesión en Instagram manualmente.")
    print("Cuando estés en el feed, presiona ENTER aquí para guardar la sesión.")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 800},
        )
        page = context.new_page()
        page.goto("https://www.instagram.com/accounts/login/")

        input("\n>>> Inicia sesión en el navegador y luego presiona ENTER <<<\n")

        cookies = context.cookies()
        COOKIES_FILE.write_text(json.dumps(cookies, indent=2))
        print(f"Sesión guardada en {COOKIES_FILE}")
        browser.close()


# ── Cargar sesión ─────────────────────────────────────────────────────────────

def load_context(playwright):
    browser = playwright.chromium.launch(
        headless=True,
        args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
    )
    context = browser.new_context(
        user_agent=(
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        viewport={"width": 1280, "height": 800},
    )

    if not COOKIES_FILE.exists():
        raise FileNotFoundError(
            "No se encontró cookies.json. Ejecuta primero:\n"
            "  python browser_approach.py --save-session"
        )

    cookies = json.loads(COOKIES_FILE.read_text())
    context.add_cookies(cookies)
    return browser, context


# ── Obtener seguidores via scraping ───────────────────────────────────────────

def get_followers_via_api(page) -> list[dict]:
    """
    Usa el endpoint no-oficial de Instagram (web API) para obtener seguidores.
    Este endpoint es el mismo que usa el navegador cuando abres la lista de seguidores.
    """
    followers = []

    # Primero navegar para obtener el user_id desde el perfil
    page.goto(f"https://www.instagram.com/{IG_USERNAME}/", wait_until="networkidle")
    time.sleep(random.uniform(2, 4))

    # Extraer user_id desde el HTML (está embebido en window._sharedData o en meta tags)
    user_id = page.evaluate("""() => {
        const scripts = [...document.querySelectorAll('script[type="application/json"]')];
        for (const s of scripts) {
            try {
                const d = JSON.parse(s.textContent);
                if (d?.props?.pageProps?.graphql?.user?.id) {
                    return d.props.pageProps.graphql.user.id;
                }
            } catch(e) {}
        }
        // Fallback: buscar en el link canónico del perfil
        const canonical = document.querySelector('meta[property="al:ios:url"]');
        if (canonical) {
            const match = canonical.content.match(/user\\?id=(\\d+)/);
            if (match) return match[1];
        }
        return null;
    }""")

    if not user_id:
        print("  ✗ No se pudo obtener el user_id. Verifica que la sesión esté activa.")
        return []

    print(f"  User ID encontrado: {user_id}")

    # Usar el endpoint de followers (paginado con cursor)
    max_id = None
    page_count = 0

    while True:
        url = f"https://www.instagram.com/api/v1/friendships/{user_id}/followers/?count=50"
        if max_id:
            url += f"&max_id={max_id}"

        response = page.request.get(url, headers={
            "X-IG-App-ID": "936619743392459",
            "X-Requested-With": "XMLHttpRequest",
        })

        if response.status != 200:
            print(f"  ✗ Error {response.status} obteniendo seguidores. Sesión expirada?")
            break

        data = response.json()
        users = data.get("users", [])
        followers.extend([{"id": str(u["pk"]), "username": u["username"]} for u in users])

        page_count += 1
        print(f"  → Página {page_count}: {len(users)} seguidores ({len(followers)} total)")

        if not data.get("next_max_id"):
            break

        max_id = data["next_max_id"]
        time.sleep(random.uniform(1.5, 3.0))  # pausa entre páginas

    return followers


# ── Enviar DM via navegador ───────────────────────────────────────────────────

def send_dm_via_browser(page, username: str, message: str) -> bool:
    """Navega al perfil del usuario y envía un DM."""
    try:
        # Ir al perfil
        page.goto(f"https://www.instagram.com/{username}/", wait_until="domcontentloaded")
        time.sleep(random.uniform(2, 4))

        # Buscar el botón "Mensaje" o "Message"
        msg_btn = page.locator("text=Mensaje").first
        if not msg_btn.is_visible(timeout=5000):
            msg_btn = page.locator("text=Message").first

        msg_btn.click()
        time.sleep(random.uniform(2, 3))

        # Escribir el mensaje en el input del DM
        msg_input = page.locator("div[role='textbox'][aria-label*='essage'], div[contenteditable='true']").first
        msg_input.wait_for(timeout=8000)

        # Simular escritura humana (letra por letra con delay)
        for char in message:
            msg_input.type(char, delay=random.uniform(30, 80))

        time.sleep(random.uniform(1, 2))

        # Enviar con Enter
        msg_input.press("Enter")
        time.sleep(random.uniform(2, 3))

        print(f"  ✓ DM enviado a @{username}")
        return True

    except PWTimeout:
        print(f"  ✗ Timeout al enviar DM a @{username} (perfil privado o botón no encontrado)")
        return False
    except Exception as e:
        print(f"  ✗ Error enviando DM a @{username}: {e}")
        return False


# ── Flujo principal ───────────────────────────────────────────────────────────

def run_once():
    print("\n[Browser] Iniciando ciclo de verificación...")

    with sync_playwright() as p:
        browser, context = load_context(p)
        page = context.new_page()

        print("[Browser] Obteniendo lista de seguidores...")
        current_followers = get_followers_via_api(page)
        print(f"[Browser] Total seguidores: {len(current_followers)}")

        new_followers = find_new_followers(current_followers)
        print(f"[Browser] Nuevos seguidores: {len(new_followers)}")

        dms_sent_this_run = 0

        for follower in new_followers:
            if dms_sent_this_run >= MAX_DMS_HOUR:
                print(f"[Browser] Límite de {MAX_DMS_HOUR} DMs por hora alcanzado. Parando.")
                break

            uid      = follower["id"]
            uname    = follower.get("username", uid)

            if is_already_messaged(uid):
                continue

            message = WELCOME_MSG.format(username=uname)
            success = send_dm_via_browser(page, uname, message)

            if success:
                mark_as_messaged(uid, uname)
                dms_sent_this_run += 1

                if dms_sent_this_run < len(new_followers):
                    delay = random.uniform(DM_DELAY_MIN, DM_DELAY_MAX)
                    print(f"  → Esperando {delay/60:.1f} minutos antes del próximo DM...")
                    time.sleep(delay)
            else:
                time.sleep(random.uniform(10, 20))

        # Persistir todos los seguidores conocidos
        save_known_followers(current_followers)

        browser.close()

    print(f"[Browser] Ciclo completado. DMs enviados: {dms_sent_this_run}\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--save-session", action="store_true",
                        help="Abre el navegador para hacer login y guardar cookies")
    args = parser.parse_args()

    init_db()

    if args.save_session:
        save_session()
    else:
        run_once()
