import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from html import escape as html_escape
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import bcrypt


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%SZ",
)
logger = logging.getLogger("djibshop")

ROOT_DIR = Path(__file__).resolve().parent.parent
PUBLIC_DIR = ROOT_DIR / "public"
PUBLIC_MEUBLES_DIR = ROOT_DIR / "public_meubles"
PUBLIC_ELECTRIQUE_DIR = ROOT_DIR / "public_electrique"
UPLOADS_DIR = PUBLIC_DIR / "uploads"
UPLOADS_MEUBLES_DIR = PUBLIC_MEUBLES_DIR / "uploads"
UPLOADS_ELECTRIQUE_DIR = PUBLIC_ELECTRIQUE_DIR / "uploads"
DATABASE_DIR = ROOT_DIR / "database"
DB_PATH = DATABASE_DIR / "djibshop.db"
SESSION_COOKIE = "djibshop_session"
SESSION_TTL_SECONDS = 60 * 60 * 12

# --- Credentials obligatoires (pas de valeurs par défaut en clair) ---
ADMIN_USERNAME = os.environ.get("DJIBSHOP_ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("DJIBSHOP_ADMIN_PASSWORD")
SECRET_KEY = os.environ.get("DJIBSHOP_SECRET_KEY")

if not ADMIN_PASSWORD:
    raise RuntimeError(
        "Variable d'environnement DJIBSHOP_ADMIN_PASSWORD non définie. "
        "Définissez-la avant de lancer le serveur."
    )
if not SECRET_KEY:
    raise RuntimeError(
        "Variable d'environnement DJIBSHOP_SECRET_KEY non définie. "
        "Générez une clé forte (ex: python -c \"import secrets; print(secrets.token_hex(32))\")."
    )
if len(SECRET_KEY) < 32:
    raise RuntimeError("DJIBSHOP_SECRET_KEY doit faire au moins 32 caractères.")

# --- CORS ---
_raw_origins = os.environ.get("DJIBSHOP_ALLOWED_ORIGINS", "")
ALLOWED_ORIGINS = set(o.strip() for o in _raw_origins.split(",") if o.strip())

# --- Production mode ---
IS_PRODUCTION = os.environ.get("ENV", "").lower() == "production"

# --- Rate limiting login (en mémoire) ---
_login_attempts: dict[str, tuple[int, float]] = {}
MAX_LOGIN_ATTEMPTS = 5
LOCKOUT_SECONDS = 300


def _check_login_rate_limit(ip: str) -> bool:
    now = time.monotonic()
    count, first = _login_attempts.get(ip, (0, now))
    if now - first > LOCKOUT_SECONDS:
        _login_attempts[ip] = (1, now)
        return True
    if count >= MAX_LOGIN_ATTEMPTS:
        return False
    _login_attempts[ip] = (count + 1, first)
    return True


def _reset_login_attempts(ip: str) -> None:
    _login_attempts.pop(ip, None)


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def json_response(handler, payload, status=HTTPStatus.OK):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode("utf-8"), hashed.encode("utf-8"))


def create_session_token(username: str) -> str:
    expires_at = int(time.time()) + SESSION_TTL_SECONDS
    nonce = secrets.token_hex(12)
    payload = f"{username}:{expires_at}:{nonce}"
    signature = hmac.new(SECRET_KEY.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}:{signature}"


def parse_session_token(token: str):
    try:
        username, expires_at, nonce, signature = token.split(":", 3)
        payload = f"{username}:{expires_at}:{nonce}"
    except ValueError:
        return None
    expected = hmac.new(SECRET_KEY.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return None
    if int(expires_at) < int(time.time()):
        return None
    return {"username": username, "expires_at": int(expires_at)}


def get_cookie_session(handler):
    raw_cookie = handler.headers.get("Cookie")
    if not raw_cookie:
        return None
    cookies = SimpleCookie()
    cookies.load(raw_cookie)
    morsel = cookies.get(SESSION_COOKIE)
    if not morsel:
        return None
    return parse_session_token(morsel.value)


def _session_cookie_flags() -> str:
    base = f"HttpOnly; Path=/; Max-Age={SESSION_TTL_SECONDS}; SameSite=Lax"
    if IS_PRODUCTION:
        base += "; Secure"
    return base


def set_session_cookie(handler, token: str) -> None:
    handler.send_header("Set-Cookie", f"{SESSION_COOKIE}={token}; {_session_cookie_flags()}")


def clear_session_cookie(handler) -> None:
    handler.send_header("Set-Cookie", f"{SESSION_COOKIE}=; HttpOnly; Path=/; Max-Age=0; SameSite=Lax")


def db_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def table_columns(conn: sqlite3.Connection, table_name: str) -> set:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {row["name"] for row in rows}


def ensure_column(conn: sqlite3.Connection, table_name: str, column_name: str, definition: str) -> None:
    if column_name in table_columns(conn, table_name):
        return
    conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {definition}")


def ensure_site_settings(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS site_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            home_background_url TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """
    )
    ensure_column(conn, "site_settings", "home_background_url_meubles", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "site_settings", "home_background_url_electrique", "TEXT NOT NULL DEFAULT ''")
    existing = conn.execute("SELECT id FROM site_settings WHERE id = 1").fetchone()
    if not existing:
        conn.execute(
            "INSERT INTO site_settings (id, home_background_url, home_background_url_meubles, home_background_url_electrique, updated_at) VALUES (1, '', '', '', ?)",
            (now_iso(),),
        )
        conn.commit()


# ---------------------------------------------------------------------------
# Références produit + factures
# ---------------------------------------------------------------------------
SHOP_PREFIXES = {"matelas": "MAT", "meubles": "MEU", "electrique": "ELE"}
SHOP_LABELS = {"matelas": "Matelas", "meubles": "Meubles", "electrique": "Électrique"}
INVOICE_STATUS_LABELS = {
    "attente": "En attente de confirmation",
    "confirmee": "Confirmée",
    "livraison": "En cours de livraison",
    "livree": "Livrée",
    "annulee": "Annulée",
}
INVOICE_PHONES = "+224 610 49 23 45 · +224 620 74 47 03"


def make_product_reference(shop: str, product_id: int) -> str:
    """Identifiant unique et permanent d'un produit, ex: MAT-0007, MEU-0012, ELE-0003."""
    return f"{SHOP_PREFIXES.get(shop, 'MAT')}-{int(product_id):04d}"


def invoice_number(order_id: int, created_at: str) -> str:
    year = (created_at or "")[:4] or "0000"
    return f"FAC-{year}-{int(order_id):06d}"


def invoice_signature(order_id: int) -> str:
    message = f"invoice:{int(order_id)}".encode("utf-8")
    return hmac.new(SECRET_KEY.encode("utf-8"), message, hashlib.sha256).hexdigest()[:24]


def invoice_url(order_id: int) -> str:
    """Lien privé (impossible à deviner) vers la facture d'une commande."""
    return f"/facture/{int(order_id)}-{invoice_signature(order_id)}"


def format_gnf(amount) -> str:
    return f"{int(amount):,}".replace(",", " ") + " GNF"


def format_invoice_date(iso_value: str) -> str:
    try:
        dt = datetime.fromisoformat(str(iso_value).replace("Z", "+00:00"))
        return dt.strftime("%d/%m/%Y") + " à " + dt.strftime("%H:%M")
    except (ValueError, TypeError):
        return str(iso_value or "")


INVOICE_CSS = """
  * { box-sizing: border-box; }
  body { margin: 0; padding: 24px 12px; background: #eef2f7; color: #14324a; font-family: "Segoe UI", Arial, sans-serif; }
  .sheet { max-width: 820px; margin: 0 auto; background: #fff; border-radius: 14px; padding: 36px; box-shadow: 0 10px 30px rgba(20,50,74,.10); }
  .top { display: flex; justify-content: space-between; align-items: flex-start; gap: 20px; flex-wrap: wrap; }
  .brand { font-size: 30px; font-weight: 800; letter-spacing: -0.5px; }
  .brand span { color: #d77b19; }
  .muted { color: #5e6f7e; font-size: 13px; line-height: 1.6; }
  .doc { text-align: right; }
  .doc h1 { margin: 0; font-size: 26px; letter-spacing: 2px; }
  .badge { display: inline-block; margin-top: 8px; padding: 4px 12px; border-radius: 999px; background: #fbebd8; color: #93500d; font-size: 12px; font-weight: 700; }
  .badge.cancel { background: #f6dcd8; color: #b44e43; }
  .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; margin: 28px 0; }
  .box { border: 1px solid #d8e2ea; border-radius: 12px; padding: 16px; font-size: 14px; line-height: 1.6; }
  .box h3 { margin: 0 0 8px; font-size: 12px; text-transform: uppercase; letter-spacing: 1px; color: #5e6f7e; }
  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; }
  th { text-align: left; font-size: 12px; text-transform: uppercase; letter-spacing: .8px; color: #5e6f7e; border-bottom: 2px solid #14324a; padding: 10px 8px; }
  td { padding: 12px 8px; border-bottom: 1px solid #e3eaf0; vertical-align: top; font-size: 14px; }
  .num { text-align: right; white-space: nowrap; }
  .ref { font-family: Consolas, monospace; font-size: 12px; color: #184f80; white-space: nowrap; }
  .total { display: flex; justify-content: flex-end; margin-top: 18px; }
  .total div { min-width: 260px; padding: 14px 18px; background: #14324a; color: #fff; border-radius: 12px; display: flex; justify-content: space-between; font-size: 18px; font-weight: 700; gap: 24px; }
  .note { margin-top: 22px; padding: 14px; background: #f8fbfe; border-radius: 12px; font-size: 13px; }
  .footer { margin-top: 30px; text-align: center; color: #5e6f7e; font-size: 12.5px; line-height: 1.7; border-top: 1px solid #e3eaf0; padding-top: 18px; }
  .actions { max-width: 820px; margin: 0 auto 14px; display: flex; gap: 10px; justify-content: flex-end; }
  .actions button { border: 0; border-radius: 999px; padding: 11px 20px; font-size: 14px; font-weight: 700; background: #1f6fb2; color: #fff; cursor: pointer; }
  @media (max-width: 640px) {
    .sheet { padding: 16px; } .grid { grid-template-columns: 1fr; } .doc { text-align: left; }
    th, td { padding: 8px 4px; font-size: 12px; }
    th { letter-spacing: 0; font-size: 10px; }
    .num { white-space: normal; }
    .ref { font-size: 10.5px; }
  }
  @media print { body { background: #fff; padding: 0; } .sheet { box-shadow: none; border-radius: 0; padding: 0; } .actions { display: none; } }
"""


def render_invoice_html(order, items) -> str:
    esc = html_escape  # tout texte venant du client est échappé (anti-injection)
    number = invoice_number(order["id"], order["created_at"])
    total = order["total_gnf"] or sum(i["subtotal_gnf"] for i in items)
    status = order["status"]
    badge_class = "badge cancel" if status == "annulee" else "badge"
    status_label = INVOICE_STATUS_LABELS.get(status, status)
    shop_label = SHOP_LABELS.get(order["shop"], "")

    rows = "".join(
        f'<tr><td class="ref">{esc(i["product_reference"] or "—")}</td>'
        f'<td>{esc(i["product_name"])}</td>'
        f'<td class="num">{int(i["quantity"])}</td>'
        f'<td class="num">{esc(format_gnf(i["unit_price_gnf"]))}</td>'
        f'<td class="num"><strong>{esc(format_gnf(i["subtotal_gnf"]))}</strong></td></tr>'
        for i in items
    ) or f'<tr><td colspan="5">{esc(order["product_name"])}</td></tr>'

    if order["delivery_mode"] == "Retrait sur place":
        places = []
        for i in items:
            loc = (i["pickup_location"] or "").strip()
            if loc and loc not in places:
                places.append(loc)
        delivery_html = "<strong>Retrait sur place</strong>"
        if places:
            delivery_html += "<br>" + "<br>".join("📍 " + esc(p) for p in places)
        else:
            delivery_html += "<br>Lieu à convenir par téléphone"
    else:
        delivery_html = (
            "<strong>Livraison à domicile</strong><br>"
            f'{esc(order["address"])}<br>{esc(order["city"])}'
        )

    note_html = ""
    if (order["notes"] or "").strip():
        note_html = f'<div class="note"><strong>Note du client :</strong> {esc(order["notes"])}</div>'

    return (
        '<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="robots" content="noindex, nofollow">'
        f"<title>Facture {esc(number)} — DjibShop</title><style>{INVOICE_CSS}</style></head><body>"
        '<div class="actions"><button onclick="window.print()">🖨️ Imprimer / Enregistrer en PDF</button></div>'
        '<div class="sheet">'
        '<div class="top"><div><div class="brand">Djib<span>Shop</span></div>'
        f'<div class="muted">Boutique {esc(shop_label)}<br>Conakry, Guinée<br>{esc(INVOICE_PHONES)}</div></div>'
        f'<div class="doc"><h1>FACTURE</h1><div class="muted">N° <strong>{esc(number)}</strong><br>'
        f'Date : {esc(format_invoice_date(order["created_at"]))}</div>'
        f'<span class="{badge_class}">{esc(status_label)}</span></div></div>'
        '<div class="grid">'
        f'<div class="box"><h3>Client</h3><strong>{esc(order["customer_name"])}</strong><br>{esc(order["phone"])}</div>'
        f'<div class="box"><h3>Livraison</h3>{delivery_html}</div></div>'
        '<div class="table-wrap"><table><thead><tr><th>Réf.</th><th>Désignation</th>'
        '<th class="num">Qté</th><th class="num">Prix unitaire</th><th class="num">Total</th></tr></thead>'
        f"<tbody>{rows}</tbody></table></div>"
        f'<div class="total"><div><span>TOTAL</span><span>{esc(format_gnf(total))}</span></div></div>'
        f'<div class="note"><strong>Mode de paiement :</strong> {esc(order["payment_method"])}</div>'
        f"{note_html}"
        '<div class="footer">Merci pour votre confiance 🙏<br>'
        f"Une question sur votre commande ? Contactez-nous : {esc(INVOICE_PHONES)}</div>"
        "</div></body></html>"
    )


def to_public_product(row) -> dict:
    return {
        "id": row["id"],
        "shop": row["shop"],
        "name": row["name"],
        "category": row["category"],
        "mattress_type": row["mattress_type"],
        "size_label": row["size_label"],
        "dimensions": row["dimensions"],
        "price_gnf": row["price_gnf"],
        "formatted_price": f"{row['price_gnf']:,}".replace(",", " ") + " GNF",
        "description": row["description"],
        "image_url": row["image_url"],
        "images": json.loads(row["images"] or "[]"),
        "rating": row["rating"],
        "review_count": row["review_count"],
        "stock_status": row["stock_status"],
        "featured": bool(row["featured"]),
        "pickup_location": row["pickup_location"],
        "reference": row["reference"],
    }


def to_admin_order(row, items=None) -> dict:
    return {
        "id": row["id"],
        "shop": row["shop"],
        "customer_name": row["customer_name"],
        "phone": row["phone"],
        "address": row["address"],
        "city": row["city"],
        "delivery_mode": row["delivery_mode"],
        "payment_method": row["payment_method"],
        "status": row["status"],
        "notes": row["notes"],
        "product_name": row["product_name"],
        "product_id": row["product_id"],
        "total_gnf": row["total_gnf"],
        "formatted_total": f"{row['total_gnf']:,}".replace(",", " ") + " GNF",
        "item_count": row["item_count"],
        "items": items or [],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "invoice_number": invoice_number(row["id"], row["created_at"]),
        "invoice_url": invoice_url(row["id"]),
    }


def to_admin_contact(row) -> dict:
    return {
        "id": row["id"],
        "shop": row["shop"],
        "full_name": row["full_name"],
        "phone": row["phone"],
        "message": row["message"],
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _detect_image_extension(file_bytes: bytes) -> str | None:
    """Vérifie les magic bytes réels du fichier image."""
    if file_bytes[:4] == b"\x89PNG":
        return ".png"
    if file_bytes[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if file_bytes[:4] == b"RIFF" and file_bytes[8:12] == b"WEBP":
        return ".webp"
    return None


def _public_dir_for_shop(shop: str) -> Path:
    if shop == "meubles":
        return PUBLIC_MEUBLES_DIR
    if shop == "electrique":
        return PUBLIC_ELECTRIQUE_DIR
    return PUBLIC_DIR


def _uploads_dir_for_shop(shop: str) -> Path:
    if shop == "meubles":
        return UPLOADS_MEUBLES_DIR
    if shop == "electrique":
        return UPLOADS_ELECTRIQUE_DIR
    return UPLOADS_DIR


def _delete_upload(url: str, shop: str = "matelas") -> None:
    """Supprime un fichier uploadé à partir de son URL relative (/uploads/... ou /electrique/uploads/...)."""
    if not url:
        return
    base_dir = _public_dir_for_shop(shop)
    relative = url.lstrip("/")
    shop_prefix_map = {"meubles": "meubles/", "electrique": "electrique/"}
    prefix = shop_prefix_map.get(shop)
    if prefix and relative.startswith(prefix):
        relative = relative[len(prefix):]
    path = base_dir / relative
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Impossible de supprimer le fichier %s : %s", path, exc)


def save_base64_image(image_data: str, filename_prefix: str, shop: str = "matelas") -> str:
    if not image_data:
        return ""
    if "," not in image_data:
        raise ValueError("Format image invalide.")

    _, encoded = image_data.split(",", 1)
    try:
        file_bytes = base64.b64decode(encoded, validate=True)
    except Exception:
        raise ValueError("Données image corrompues (base64 invalide).")

    if len(file_bytes) > 5 * 1024 * 1024:
        raise ValueError("L'image dépasse 5 MB.")

    extension = _detect_image_extension(file_bytes)
    if extension is None:
        raise ValueError("Type de fichier non autorisé. Formats acceptés : PNG, JPEG, WebP.")

    filename = f"{filename_prefix}-{int(time.time())}-{secrets.token_hex(4)}{extension}"
    target_dir = _uploads_dir_for_shop(shop)
    target_dir.mkdir(parents=True, exist_ok=True)
    output_path = target_dir / filename
    output_path.write_bytes(file_bytes)
    shop_prefix = {"meubles": "/meubles", "electrique": "/electrique"}.get(shop, "")
    return f"{shop_prefix}/uploads/{filename}"


def save_multiple_images(images_data: list, filename_prefix: str, shop: str = "matelas") -> list:
    """Sauvegarde plusieurs images base64 (max 6) et retourne la liste des URLs."""
    urls = []
    for img in (images_data or [])[:6]:
        url = save_base64_image(img, filename_prefix, shop)
        if url:
            urls.append(url)
    return urls


def init_database() -> None:
    DATABASE_DIR.mkdir(parents=True, exist_ok=True)
    PUBLIC_DIR.mkdir(parents=True, exist_ok=True)
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    PUBLIC_MEUBLES_DIR.mkdir(parents=True, exist_ok=True)
    UPLOADS_MEUBLES_DIR.mkdir(parents=True, exist_ok=True)
    PUBLIC_ELECTRIQUE_DIR.mkdir(parents=True, exist_ok=True)
    UPLOADS_ELECTRIQUE_DIR.mkdir(parents=True, exist_ok=True)

    conn = db_connection()
    cur = conn.cursor()

    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS admin_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop TEXT NOT NULL DEFAULT 'matelas',
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            mattress_type TEXT NOT NULL,
            size_label TEXT NOT NULL,
            dimensions TEXT NOT NULL,
            price_gnf INTEGER NOT NULL,
            description TEXT NOT NULL,
            image_url TEXT NOT NULL DEFAULT '',
            rating REAL NOT NULL DEFAULT 0,
            review_count INTEGER NOT NULL DEFAULT 0,
            stock_status TEXT NOT NULL DEFAULT 'En stock',
            featured INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop TEXT NOT NULL DEFAULT 'matelas',
            product_id INTEGER NOT NULL,
            product_name TEXT NOT NULL,
            customer_name TEXT NOT NULL,
            phone TEXT NOT NULL,
            address TEXT NOT NULL,
            city TEXT NOT NULL,
            payment_method TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'attente',
            notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (product_id) REFERENCES products (id)
        );

        CREATE TABLE IF NOT EXISTS order_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            product_name TEXT NOT NULL,
            unit_price_gnf INTEGER NOT NULL,
            quantity INTEGER NOT NULL DEFAULT 1,
            subtotal_gnf INTEGER NOT NULL,
            pickup_location TEXT NOT NULL DEFAULT '',
            FOREIGN KEY (order_id) REFERENCES orders (id),
            FOREIGN KEY (product_id) REFERENCES products (id)
        );

        CREATE TABLE IF NOT EXISTS contacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop TEXT NOT NULL DEFAULT 'matelas',
            full_name TEXT NOT NULL,
            phone TEXT NOT NULL,
            message TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'nouveau',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS site_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            home_background_url TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );
        """
    )

    ensure_column(conn, "orders", "updated_at", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "orders", "total_gnf", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(conn, "orders", "item_count", "INTEGER NOT NULL DEFAULT 1")
    ensure_column(conn, "orders", "delivery_mode", "TEXT NOT NULL DEFAULT 'Livraison'")
    ensure_column(conn, "order_items", "pickup_location", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "contacts", "status", "TEXT NOT NULL DEFAULT 'nouveau'")
    ensure_column(conn, "contacts", "updated_at", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "products", "shop", "TEXT NOT NULL DEFAULT 'matelas'")
    ensure_column(conn, "products", "pickup_location", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "products", "images", "TEXT NOT NULL DEFAULT '[]'")
    ensure_column(conn, "products", "reference", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "order_items", "product_reference", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "orders", "shop", "TEXT NOT NULL DEFAULT 'matelas'")
    ensure_column(conn, "contacts", "shop", "TEXT NOT NULL DEFAULT 'matelas'")
    conn.execute("UPDATE orders SET updated_at = created_at WHERE updated_at = '' OR updated_at IS NULL")
    conn.execute("UPDATE contacts SET status = 'nouveau' WHERE status = '' OR status IS NULL")
    conn.execute("UPDATE contacts SET updated_at = created_at WHERE updated_at = '' OR updated_at IS NULL")
    conn.execute("UPDATE products SET shop = 'matelas' WHERE shop = '' OR shop IS NULL")
    conn.execute("UPDATE orders SET shop = 'matelas' WHERE shop = '' OR shop IS NULL")
    conn.execute("UPDATE contacts SET shop = 'matelas' WHERE shop = '' OR shop IS NULL")

    ensure_site_settings(conn)

    # Migration : pour les commandes existantes (avant le panier), on reconstruit
    # une ligne order_items et le total à partir du produit unique déjà enregistré.
    legacy_orders = conn.execute(
        "SELECT id, product_id, product_name FROM orders WHERE total_gnf = 0"
    ).fetchall()
    for order in legacy_orders:
        product = conn.execute(
            "SELECT price_gnf FROM products WHERE id = ?", (order["product_id"],)
        ).fetchone()
        unit_price = product["price_gnf"] if product else 0
        existing_item = conn.execute(
            "SELECT id FROM order_items WHERE order_id = ?", (order["id"],)
        ).fetchone()
        if not existing_item:
            conn.execute(
                """
                INSERT INTO order_items (order_id, product_id, product_name, unit_price_gnf, quantity, subtotal_gnf)
                VALUES (?, ?, ?, ?, 1, ?)
                """,
                (order["id"], order["product_id"], order["product_name"], unit_price, unit_price),
            )
        conn.execute(
            "UPDATE orders SET total_gnf = ?, item_count = 1 WHERE id = ?",
            (unit_price, order["id"]),
        )
    if legacy_orders:
        conn.commit()

    # Migration : corrige les images de produits/fonds enregistrées avant le correctif
    # du préfixe de chemin (elles pointaient vers /uploads/... au lieu de
    # /meubles/uploads/... ou /electrique/uploads/...).
    for shop_name, prefix in (("meubles", "/meubles"), ("electrique", "/electrique")):
        conn.execute(
            """
            UPDATE products
            SET image_url = ? || image_url
            WHERE shop = ? AND image_url LIKE '/uploads/%'
            """,
            (prefix, shop_name),
        )
        bg_column = "home_background_url_meubles" if shop_name == "meubles" else "home_background_url_electrique"
        conn.execute(
            f"""
            UPDATE site_settings
            SET {bg_column} = ? || {bg_column}
            WHERE {bg_column} LIKE '/uploads/%'
            """,
            (prefix,),
        )
    conn.commit()

    existing_admin = cur.execute(
        "SELECT id, password_hash FROM admin_users WHERE username = ?", (ADMIN_USERNAME,)
    ).fetchone()
    if not existing_admin:
        cur.execute(
            "INSERT INTO admin_users (username, password_hash, created_at) VALUES (?, ?, ?)",
            (ADMIN_USERNAME, hash_password(ADMIN_PASSWORD), now_iso()),
        )
    elif not existing_admin["password_hash"].startswith("$2b$"):
        logger.info("[SÉCURITÉ] Migration du hash admin de SHA-256 vers bcrypt...")
        cur.execute(
            "UPDATE admin_users SET password_hash = ? WHERE username = ?",
            (hash_password(ADMIN_PASSWORD), ADMIN_USERNAME),
        )

    product_count = cur.execute("SELECT COUNT(*) AS count FROM products").fetchone()["count"]
    if product_count == 0:
        seed_products = [
            (
                "Matelas Confort 160", "neuf", "ressort", "2 places", "160 x 200 cm", 1800000,
                "Matelas neuf en rouleau avec ressorts ensachés, soutien équilibré et accueil moelleux.",
                "", 4.5, 12, "En stock", 1,
            ),
            (
                "Bruxelles Queen", "occasion", "peu de ressort", "2 places", "160 x 190 cm", 900000,
                "Matelas d'occasion importé, confortable et soigneusement sélectionné pour un bon rapport qualité-prix.",
                "", 4.0, 8, "Stock limité", 1,
            ),
            (
                "Matelas Simple 90", "neuf", "sans ressort", "1 place", "90 x 190 cm", 650000,
                "Matelas mousse haute densité, pratique pour chambre d'enfant, étudiant ou lit simple.",
                "", 4.2, 5, "En stock", 0,
            ),
            (
                "Grand Confort Family", "neuf", "ressort", "4 places", "200 x 200 cm", 3200000,
                "Grand format premium pour un couchage spacieux et une excellente tenue dans le temps.",
                "", 5.0, 3, "Sur commande", 1,
            ),
        ]
        for item in seed_products:
            cur.execute(
                """
                INSERT INTO products (
                    name, category, mattress_type, size_label, dimensions, price_gnf, description,
                    image_url, rating, review_count, stock_status, featured, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (*item, now_iso(), now_iso()),
            )

    # Références uniques pour les produits déjà existants (et pour les produits de démo)
    conn.execute(
        """
        UPDATE products
        SET reference = CASE shop WHEN 'meubles' THEN 'MEU-' WHEN 'electrique' THEN 'ELE-' ELSE 'MAT-' END
                        || printf('%04d', id)
        WHERE reference = '' OR reference IS NULL
        """
    )
    conn.execute(
        """
        UPDATE order_items
        SET product_reference = COALESCE((SELECT reference FROM products WHERE products.id = order_items.product_id), '')
        WHERE product_reference = '' OR product_reference IS NULL
        """
    )

    conn.commit()
    conn.close()


def resolve_shop_and_path(path: str) -> tuple[str, str]:
    """Détecte la boutique (matelas/meubles/electrique) à partir du chemin API et
    retourne (shop, chemin_normalise) où chemin_normalise n'a plus le préfixe de boutique."""
    if path.startswith("/api/meubles/"):
        return "meubles", "/api/" + path[len("/api/meubles/"):]
    if path.startswith("/api/electrique/"):
        return "electrique", "/api/" + path[len("/api/electrique/"):]
    return "matelas", path


class DjibShopHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(PUBLIC_DIR), **kwargs)

    def log_message(self, fmt, *args):
        logger.info("%s - %s", self.address_string(), fmt % args)

    def log_error(self, fmt, *args):
        logger.error("%s - %s", self.address_string(), fmt % args)

    def _cors_headers(self) -> None:
        origin = self.headers.get("Origin", "")
        if ALLOWED_ORIGINS and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Vary", "Origin")
        elif not ALLOWED_ORIGINS:
            # Mode développement : pas d'ALLOWED_ORIGINS configuré
            if origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Credentials", "true")
                self.send_header("Vary", "Origin")

    def _check_csrf(self) -> bool:
        """Vérifie que la requête provient bien du même site via l'en-tête Origin/Referer."""
        origin = self.headers.get("Origin", "")
        referer = self.headers.get("Referer", "")

        if not origin and not referer:
            return True

        if origin:
            if ALLOWED_ORIGINS:
                return origin in ALLOWED_ORIGINS
            host = self.headers.get("Host", "")
            return not origin or origin.endswith(host)

        if referer:
            host = self.headers.get("Host", "")
            ref_parsed = urlparse(referer)
            return ref_parsed.netloc == host

        return True

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/"):
            return self.handle_api_get(parsed)
        if parsed.path.startswith("/facture/"):
            return self.serve_invoice(parsed.path[len("/facture/"):])
        if parsed.path in ("/meubles", "/meubles/"):
            self.directory = str(PUBLIC_MEUBLES_DIR)
            self.path = "/index.html"
            return SimpleHTTPRequestHandler.do_GET(self)
        if parsed.path.startswith("/meubles/"):
            self.directory = str(PUBLIC_MEUBLES_DIR)
            self.path = parsed.path[len("/meubles"):]
            return SimpleHTTPRequestHandler.do_GET(self)
        if parsed.path in ("/electrique", "/electrique/"):
            self.directory = str(PUBLIC_ELECTRIQUE_DIR)
            self.path = "/index.html"
            return SimpleHTTPRequestHandler.do_GET(self)
        if parsed.path.startswith("/electrique/"):
            self.directory = str(PUBLIC_ELECTRIQUE_DIR)
            self.path = parsed.path[len("/electrique"):]
            return SimpleHTTPRequestHandler.do_GET(self)
        self.directory = str(PUBLIC_DIR)
        if parsed.path in ("/", "/matelas", "/matelas/"):
            self.path = "/index.html"
        return SimpleHTTPRequestHandler.do_GET(self)

    def _send_html(self, html_text: str, status=HTTPStatus.OK) -> None:
        body = html_text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.end_headers()
        self.wfile.write(body)

    def serve_invoice(self, token_path: str):
        """Affiche la facture d'une commande. Le lien contient une signature secrète : sans elle, 404."""
        order_id_str, _, signature = token_path.strip("/").partition("-")
        valid = (
            order_id_str.isdigit()
            and signature.isascii()
            and hmac.compare_digest(signature, invoice_signature(int(order_id_str)))
        )
        not_found = (
            "<!DOCTYPE html><meta charset='utf-8'><title>Facture introuvable</title>"
            "<body style='font-family:sans-serif;text-align:center;padding:60px'>"
            "<h2>Facture introuvable</h2><p>Ce lien n'est pas valide.</p></body>"
        )
        if not valid:
            return self._send_html(not_found, HTTPStatus.NOT_FOUND)
        conn = db_connection()
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (int(order_id_str),)).fetchone()
        if not order:
            conn.close()
            return self._send_html(not_found, HTTPStatus.NOT_FOUND)
        items = conn.execute("SELECT * FROM order_items WHERE order_id = ? ORDER BY id", (order["id"],)).fetchall()
        conn.close()
        return self._send_html(render_invoice_html(order, items))

    def do_OPTIONS(self):
        self.send_response(HTTPStatus.NO_CONTENT)
        self._cors_headers()
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.end_headers()

    def do_POST(self):
        parsed = urlparse(self.path)
        if not parsed.path.startswith("/api/"):
            return json_response(self, {"error": "Route introuvable."}, HTTPStatus.NOT_FOUND)
        return self.handle_api_post(parsed)

    def do_PUT(self):
        parsed = urlparse(self.path)
        if not parsed.path.startswith("/api/"):
            return json_response(self, {"error": "Route introuvable."}, HTTPStatus.NOT_FOUND)
        return self.handle_api_put(parsed)

    def do_DELETE(self):
        parsed = urlparse(self.path)
        if not parsed.path.startswith("/api/"):
            return json_response(self, {"error": "Route introuvable."}, HTTPStatus.NOT_FOUND)
        return self.handle_api_delete(parsed)

    def parse_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            raise ValueError("Corps JSON invalide.")

    def require_admin(self):
        session = get_cookie_session(self)
        if not session:
            json_response(self, {"error": "Authentification requise."}, HTTPStatus.UNAUTHORIZED)
            return None
        return session

    def handle_api_get(self, parsed):
        shop, path = resolve_shop_and_path(parsed.path)
        if path == "/api/public/products":
            return self.public_products(shop)
        if path == "/api/public/site":
            return self.public_site_info(shop)
        if path == "/api/admin/dashboard":
            if not self.require_admin():
                return
            return self.admin_dashboard(shop)
        if path == "/api/admin/products":
            if not self.require_admin():
                return
            return self.admin_products(shop)
        if path == "/api/admin/orders":
            if not self.require_admin():
                return
            return self.admin_orders(shop)
        if path == "/api/admin/contacts":
            if not self.require_admin():
                return
            return self.admin_contacts(shop)
        return json_response(self, {"error": "Route API introuvable."}, HTTPStatus.NOT_FOUND)

    def handle_api_post(self, parsed):
        shop, path = resolve_shop_and_path(parsed.path)
        if path == "/api/public/orders":
            return self.create_order(shop)
        if path == "/api/public/contact":
            return self.create_contact(shop)
        if path == "/api/admin/login":
            return self.admin_login()
        if path == "/api/admin/logout":
            self.send_response(HTTPStatus.OK)
            self._cors_headers()
            clear_session_cookie(self)
            body = json.dumps({"success": True}, ensure_ascii=False).encode("utf-8")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/admin/products":
            if not self.require_admin():
                return
            if not self._check_csrf():
                return json_response(self, {"error": "Requête non autorisée."}, HTTPStatus.FORBIDDEN)
            return self.create_product(shop)
        return json_response(self, {"error": "Route API introuvable."}, HTTPStatus.NOT_FOUND)

    def handle_api_put(self, parsed):
        shop, path = resolve_shop_and_path(parsed.path)
        if path.startswith("/api/admin/products/"):
            if not self.require_admin():
                return
            if not self._check_csrf():
                return json_response(self, {"error": "Requête non autorisée."}, HTTPStatus.FORBIDDEN)
            product_id = path.rsplit("/", 1)[-1]
            return self.update_product(product_id, shop)
        if path.startswith("/api/admin/orders/"):
            if not self.require_admin():
                return
            if not self._check_csrf():
                return json_response(self, {"error": "Requête non autorisée."}, HTTPStatus.FORBIDDEN)
            order_id = path.rsplit("/", 1)[-1]
            return self.update_order(order_id, shop)
        if path.startswith("/api/admin/contacts/"):
            if not self.require_admin():
                return
            if not self._check_csrf():
                return json_response(self, {"error": "Requête non autorisée."}, HTTPStatus.FORBIDDEN)
            contact_id = path.rsplit("/", 1)[-1]
            return self.update_contact(contact_id, shop)
        if path == "/api/admin/site":
            if not self.require_admin():
                return
            if not self._check_csrf():
                return json_response(self, {"error": "Requête non autorisée."}, HTTPStatus.FORBIDDEN)
            return self.update_site_settings(shop)
        return json_response(self, {"error": "Route API introuvable."}, HTTPStatus.NOT_FOUND)

    def handle_api_delete(self, parsed):
        shop, path = resolve_shop_and_path(parsed.path)
        if path.startswith("/api/admin/products/"):
            if not self.require_admin():
                return
            if not self._check_csrf():
                return json_response(self, {"error": "Requête non autorisée."}, HTTPStatus.FORBIDDEN)
            product_id = path.rsplit("/", 1)[-1]
            return self.delete_product(product_id, shop)
        if path.startswith("/api/admin/orders/"):
            if not self.require_admin():
                return
            if not self._check_csrf():
                return json_response(self, {"error": "Requête non autorisée."}, HTTPStatus.FORBIDDEN)
            order_id = path.rsplit("/", 1)[-1]
            return self.delete_order(order_id, shop)
        if path.startswith("/api/admin/contacts/"):
            if not self.require_admin():
                return
            if not self._check_csrf():
                return json_response(self, {"error": "Requête non autorisée."}, HTTPStatus.FORBIDDEN)
            contact_id = path.rsplit("/", 1)[-1]
            return self.delete_contact(contact_id, shop)
        return json_response(self, {"error": "Route API introuvable."}, HTTPStatus.NOT_FOUND)

    def public_site_info(self, shop="matelas"):
        conn = db_connection()
        ensure_site_settings(conn)
        column_map = {
            "matelas": "home_background_url",
            "meubles": "home_background_url_meubles",
            "electrique": "home_background_url_electrique",
        }
        column = column_map.get(shop, "home_background_url")
        settings = conn.execute(f"SELECT {column} AS bg FROM site_settings WHERE id = 1").fetchone()
        conn.close()
        if shop == "meubles":
            payload = {
                "brand": "DjibShop",
                "headline": "Meubles de qualité livrés partout en Guinée",
                "subheadline": "Des meubles neufs sélectionnés pour le confort et le style, livrés avec accompagnement avant et après commande.",
                "phone_primary": "+224 610 49 23 45",
                "phone_secondary": "+224 620 74 47 03",
                "whatsapp_number": "224610492345",
                "city": "Conakry",
                "delivery_area": "Partout en Guinée",
                "home_background_url": settings["bg"] if settings else "",
                "about": {
                    "title": "À propos de DjibShop Meubles",
                    "body": "DjibShop Meubles vous propose des lits, armoires, coiffeuses et étagères neufs pour équiper votre maison en Guinée.",
                },
            }
        elif shop == "electrique":
            payload = {
                "brand": "DjibShop",
                "headline": "Électroménager de qualité livré partout en Guinée",
                "subheadline": "Cuiseurs à riz, cafetières, réfrigérateurs, ventilateurs et plus, livrés avec accompagnement avant et après commande.",
                "phone_primary": "+224 610 49 23 45",
                "phone_secondary": "+224 620 74 47 03",
                "whatsapp_number": "224610492345",
                "city": "Conakry",
                "delivery_area": "Partout en Guinée",
                "home_background_url": settings["bg"] if settings else "",
                "about": {
                    "title": "À propos de DjibShop Électrique",
                    "body": "DjibShop Électrique vous propose des appareils neufs (cuisine, froid, climat, linge) pour équiper votre maison en Guinée.",
                },
            }
        else:
            payload = {
                "brand": "DjibShop",
                "headline": "Matelas de qualité livrés partout en Guinée",
                "subheadline": "Des matelas neufs et d'occasion, sélectionnés pour le confort, la durabilité et le bon prix.",
                "phone_primary": "+224 610 49 23 45",
                "phone_secondary": "+224 620 74 47 03",
                "whatsapp_number": "224610492345",
                "city": "Conakry",
                "delivery_area": "Partout en Guinée",
                "home_background_url": settings["bg"] if settings else "",
                "about": {
                    "title": "À propos de DjibShop",
                    "body": "DjibShop accompagne les familles, hôtels et particuliers dans le choix de matelas adaptés à leur budget et à leur confort. Nous privilégions la transparence, le conseil et la livraison rapide.",
                },
            }
        return json_response(self, payload)

    def public_products(self, shop="matelas"):
        conn = db_connection()
        filters = parse_qs(urlparse(self.path).query)
        query = "SELECT * FROM products WHERE shop = ?"
        params = [shop]
        for field in ("category", "mattress_type", "size_label"):
            if filters.get(field):
                query += f" AND {field} = ?"
                params.append(filters[field][0])
        query += " ORDER BY featured DESC, id DESC"
        rows = conn.execute(query, params).fetchall()
        conn.close()
        return json_response(self, {"products": [to_public_product(row) for row in rows]})

    def admin_products(self, shop="matelas"):
        conn = db_connection()
        rows = conn.execute("SELECT * FROM products WHERE shop = ? ORDER BY id DESC", (shop,)).fetchall()
        conn.close()
        return json_response(self, {"products": [to_public_product(row) for row in rows]})

    def admin_orders(self, shop="matelas"):
        conn = db_connection()
        rows = conn.execute("SELECT * FROM orders WHERE shop = ? ORDER BY id DESC", (shop,)).fetchall()
        order_ids = [row["id"] for row in rows]
        items_by_order = {}
        if order_ids:
            placeholders = ",".join("?" for _ in order_ids)
            item_rows = conn.execute(
                f"SELECT * FROM order_items WHERE order_id IN ({placeholders})", order_ids
            ).fetchall()
            for item in item_rows:
                items_by_order.setdefault(item["order_id"], []).append(
                    {
                        "product_id": item["product_id"],
                        "product_name": item["product_name"],
                        "product_reference": item["product_reference"],
                        "unit_price_gnf": item["unit_price_gnf"],
                        "quantity": item["quantity"],
                        "subtotal_gnf": item["subtotal_gnf"],
                        "pickup_location": item["pickup_location"],
                    }
                )
        conn.close()
        return json_response(
            self,
            {"orders": [to_admin_order(row, items_by_order.get(row["id"], [])) for row in rows]},
        )

    def admin_contacts(self, shop="matelas"):
        conn = db_connection()
        rows = conn.execute("SELECT * FROM contacts WHERE shop = ? ORDER BY id DESC", (shop,)).fetchall()
        conn.close()
        return json_response(self, {"contacts": [to_admin_contact(row) for row in rows]})

    def admin_dashboard(self, shop="matelas"):
        conn = db_connection()
        metrics = {
            "products": conn.execute("SELECT COUNT(*) AS c FROM products WHERE shop = ?", (shop,)).fetchone()["c"],
            "orders": conn.execute("SELECT COUNT(*) AS c FROM orders WHERE shop = ?", (shop,)).fetchone()["c"],
            "pending_orders": conn.execute("SELECT COUNT(*) AS c FROM orders WHERE shop = ? AND status = 'attente'", (shop,)).fetchone()["c"],
            "delivered_orders": conn.execute("SELECT COUNT(*) AS c FROM orders WHERE shop = ? AND status = 'livree'", (shop,)).fetchone()["c"],
            "contacts": conn.execute("SELECT COUNT(*) AS c FROM contacts WHERE shop = ?", (shop,)).fetchone()["c"],
        }
        conn.close()
        return json_response(self, {"metrics": metrics, "admin_username": ADMIN_USERNAME})

    def admin_login(self):
        client_ip = self.address_string()
        if not _check_login_rate_limit(client_ip):
            logger.warning("Login bloqué (rate limit) pour IP %s", client_ip)
            return json_response(
                self,
                {"error": "Trop de tentatives. Réessayez dans 5 minutes."},
                HTTPStatus.TOO_MANY_REQUESTS,
            )

        try:
            body = self.parse_json_body()
        except ValueError as exc:
            return json_response(self, {"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        username = body.get("username", "").strip()
        password = body.get("password", "")
        conn = db_connection()
        user = conn.execute(
            "SELECT * FROM admin_users WHERE username = ?", (username,)
        ).fetchone()
        conn.close()

        if not user or not verify_password(password, user["password_hash"]):
            logger.warning("Échec de connexion admin pour utilisateur '%s' depuis %s", username, client_ip)
            return json_response(self, {"error": "Identifiants invalides."}, HTTPStatus.UNAUTHORIZED)

        _reset_login_attempts(client_ip)
        logger.info("Connexion admin réussie pour '%s' depuis %s", username, client_ip)
        token = create_session_token(username)
        body_bytes = json.dumps({"success": True, "username": username}, ensure_ascii=False).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self._cors_headers()
        set_session_cookie(self, token)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body_bytes)))
        self.end_headers()
        self.wfile.write(body_bytes)

    def create_order(self, shop="matelas"):
        try:
            body = self.parse_json_body()
        except ValueError as exc:
            return json_response(self, {"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        required = ["customer_name", "phone", "city", "payment_method"]
        delivery_mode = str(body.get("delivery_mode", "")).strip() or "Livraison"
        if delivery_mode not in ("Livraison", "Retrait sur place"):
            delivery_mode = "Livraison"
        if delivery_mode != "Retrait sur place":
            required.append("address")
        missing = [field for field in required if not str(body.get(field, "")).strip()]
        if missing:
            return json_response(
                self, {"error": "Champs obligatoires manquants.", "fields": missing}, HTTPStatus.BAD_REQUEST
            )
        address_value = str(body.get("address", "")).strip()
        if delivery_mode == "Retrait sur place" and not address_value:
            address_value = "Retrait sur place (lieu à convenir par téléphone)"

        # Compatibilité : accepte soit un panier ("items": [...]) soit l'ancien format
        # à un seul produit ("product_id").
        raw_items = body.get("items")
        if not raw_items:
            if not str(body.get("product_id", "")).strip():
                return json_response(
                    self, {"error": "Aucun article dans la commande."}, HTTPStatus.BAD_REQUEST
                )
            raw_items = [{"product_id": body["product_id"], "quantity": 1}]

        if not isinstance(raw_items, list) or len(raw_items) == 0:
            return json_response(self, {"error": "Le panier est vide."}, HTTPStatus.BAD_REQUEST)

        conn = db_connection()
        resolved_items = []
        for raw_item in raw_items:
            try:
                product_id = int(raw_item.get("product_id"))
                quantity = int(raw_item.get("quantity", 1))
            except (TypeError, ValueError):
                conn.close()
                return json_response(self, {"error": "Article de panier invalide."}, HTTPStatus.BAD_REQUEST)
            if quantity <= 0:
                conn.close()
                return json_response(self, {"error": "La quantité doit être supérieure à zéro."}, HTTPStatus.BAD_REQUEST)

            product = conn.execute(
                "SELECT id, name, price_gnf, pickup_location, reference FROM products WHERE id = ? AND shop = ?", (product_id, shop)
            ).fetchone()
            if not product:
                conn.close()
                return json_response(
                    self, {"error": f"Produit introuvable (id {product_id})."}, HTTPStatus.NOT_FOUND
                )
            subtotal = product["price_gnf"] * quantity
            resolved_items.append(
                {
                    "product_id": product["id"],
                    "product_name": product["name"],
                    "unit_price_gnf": product["price_gnf"],
                    "quantity": quantity,
                    "subtotal_gnf": subtotal,
                    "pickup_location": product["pickup_location"] or "",
                    "product_reference": product["reference"] or "",
                }
            )

        total_gnf = sum(item["subtotal_gnf"] for item in resolved_items)
        item_count = sum(item["quantity"] for item in resolved_items)
        first_item = resolved_items[0]
        if len(resolved_items) == 1:
            summary_name = first_item["product_name"]
        else:
            summary_name = f"{len(resolved_items)} articles ({first_item['product_name']} et autres)"

        cur = conn.execute(
            """
            INSERT INTO orders (
                shop, product_id, product_name, customer_name, phone, address, city,
                payment_method, status, notes, total_gnf, item_count, delivery_mode, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'attente', ?, ?, ?, ?, ?, ?)
            """,
            (
                shop,
                first_item["product_id"],
                summary_name,
                body["customer_name"].strip(),
                body["phone"].strip(),
                address_value,
                body["city"].strip(),
                body["payment_method"].strip(),
                body.get("notes", "").strip(),
                total_gnf,
                item_count,
                delivery_mode,
                now_iso(),
                now_iso(),
            ),
        )
        order_id = cur.lastrowid
        for item in resolved_items:
            conn.execute(
                """
                INSERT INTO order_items (order_id, product_id, product_name, unit_price_gnf, quantity, subtotal_gnf, pickup_location, product_reference)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id,
                    item["product_id"],
                    item["product_name"],
                    item["unit_price_gnf"],
                    item["quantity"],
                    item["subtotal_gnf"],
                    item["pickup_location"],
                    item["product_reference"],
                ),
            )
        conn.commit()
        created_row = conn.execute("SELECT created_at FROM orders WHERE id = ?", (order_id,)).fetchone()
        conn.close()
        logger.info(
            "Nouvelle commande #%s (%s) : %s article(s), total %s GNF",
            order_id, shop, item_count, total_gnf,
        )
        return json_response(
            self,
            {
                "success": True,
                "order_id": order_id,
                "total_gnf": total_gnf,
                "formatted_total": f"{total_gnf:,}".replace(",", " ") + " GNF",
                "message": "Commande bien enregistrée. Nous vous répondrons dans un bref délai.",
                "invoice_number": invoice_number(order_id, created_row["created_at"]),
                "invoice_url": invoice_url(order_id),
            },
            HTTPStatus.CREATED,
        )

    def create_contact(self, shop="matelas"):
        try:
            body = self.parse_json_body()
        except ValueError as exc:
            return json_response(self, {"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        required = ["full_name", "phone", "message"]
        missing = [field for field in required if not str(body.get(field, "")).strip()]
        if missing:
            return json_response(
                self, {"error": "Champs obligatoires manquants.", "fields": missing}, HTTPStatus.BAD_REQUEST
            )

        conn = db_connection()
        cur = conn.execute(
            "INSERT INTO contacts (shop, full_name, phone, message, status, created_at, updated_at) VALUES (?, ?, ?, ?, 'nouveau', ?, ?)",
            (shop, body["full_name"].strip(), body["phone"].strip(), body["message"].strip(), now_iso(), now_iso()),
        )
        conn.commit()
        conn.close()
        return json_response(
            self,
            {
                "success": True,
                "contact_id": cur.lastrowid,
                "message": "Message bien enregistré. Nous vous répondrons dans un bref délai.",
            },
            HTTPStatus.CREATED,
        )

    def validate_product_payload(self, body: dict) -> int:
        required = ["name", "category", "mattress_type", "size_label", "dimensions", "price_gnf", "description", "stock_status"]
        missing = [field for field in required if not str(body.get(field, "")).strip()]
        if missing:
            raise ValueError("Certains champs produit sont manquants.")
        try:
            price = int(str(body["price_gnf"]).replace(" ", ""))
        except ValueError as exc:
            raise ValueError("Le prix doit être numérique.") from exc
        if price <= 0:
            raise ValueError("Le prix doit être supérieur à zéro.")
        # Le champ "rating" est détourné en "Couleur" (texte) pour Meubles/Électrique.
        # On ne doit jamais planter le serveur si ce n'est pas un nombre : on met 0 à la place.
        try:
            float(body.get("rating") or 0)
        except (TypeError, ValueError):
            body["rating"] = 0
        return price

    def create_product(self, shop="matelas"):
        try:
            body = self.parse_json_body()
            price = self.validate_product_payload(body)
            images_data = body.get("images_data") or ([body["image_data"]] if body.get("image_data") else [])
            image_urls = save_multiple_images(images_data, "product", shop) if images_data else []
            image_url = image_urls[0] if image_urls else ""
        except ValueError as exc:
            return json_response(self, {"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        conn = db_connection()
        cur = conn.execute(
            """
            INSERT INTO products (
                shop, name, category, mattress_type, size_label, dimensions, price_gnf,
                description, image_url, images, rating, review_count, stock_status, featured, pickup_location,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                shop,
                body["name"].strip(),
                body["category"].strip(),
                body["mattress_type"].strip(),
                body["size_label"].strip(),
                body["dimensions"].strip(),
                price,
                body["description"].strip(),
                image_url,
                json.dumps(image_urls),
                float(body.get("rating") or 0),
                int(body.get("review_count") or 0),
                body["stock_status"].strip(),
                1 if body.get("featured") else 0,
                body.get("pickup_location", "").strip(),
                now_iso(),
                now_iso(),
            ),
        )
        product_id = cur.lastrowid
        conn.execute(
            "UPDATE products SET reference = ? WHERE id = ?",
            (make_product_reference(shop, product_id), product_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
        conn.close()
        return json_response(self, {"success": True, "product": to_public_product(row)}, HTTPStatus.CREATED)

    def update_product(self, product_id, shop="matelas"):
        try:
            body = self.parse_json_body()
            price = self.validate_product_payload(body)
        except ValueError as exc:
            return json_response(self, {"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        conn = db_connection()
        existing = conn.execute("SELECT * FROM products WHERE id = ? AND shop = ?", (product_id, shop)).fetchone()
        if not existing:
            conn.close()
            return json_response(self, {"error": "Produit introuvable."}, HTTPStatus.NOT_FOUND)

        image_url = existing["image_url"]
        images_json = existing["images"] or "[]"
        images_data = body.get("images_data") or ([body["image_data"]] if body.get("image_data") else [])
        if images_data:
            try:
                new_image_urls = save_multiple_images(images_data, "product", shop)
            except ValueError as exc:
                conn.close()
                return json_response(self, {"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            if not new_image_urls:
                conn.close()
                return json_response(self, {"error": "Aucune image valide fournie."}, HTTPStatus.BAD_REQUEST)
            # Supprimer toutes les anciennes images de la galerie
            for old_url in json.loads(images_json):
                _delete_upload(old_url, shop)
            if existing["image_url"] and existing["image_url"] not in json.loads(images_json):
                _delete_upload(existing["image_url"], shop)
            image_url = new_image_urls[0]
            images_json = json.dumps(new_image_urls)

        conn.execute(
            """
            UPDATE products
            SET name = ?, category = ?, mattress_type = ?, size_label = ?, dimensions = ?, price_gnf = ?,
                description = ?, image_url = ?, images = ?, rating = ?, review_count = ?, stock_status = ?, featured = ?,
                pickup_location = ?, updated_at = ?
            WHERE id = ? AND shop = ?
            """,
            (
                body["name"].strip(),
                body["category"].strip(),
                body["mattress_type"].strip(),
                body["size_label"].strip(),
                body["dimensions"].strip(),
                price,
                body["description"].strip(),
                image_url,
                images_json,
                float(body.get("rating") or 0),
                int(body.get("review_count") or 0),
                body["stock_status"].strip(),
                1 if body.get("featured") else 0,
                body.get("pickup_location", "").strip(),
                now_iso(),
                product_id,
                shop,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
        conn.close()
        return json_response(self, {"success": True, "product": to_public_product(row)})

    def update_order(self, order_id, shop="matelas"):
        try:
            body = self.parse_json_body()
        except ValueError as exc:
            return json_response(self, {"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        status = body.get("status", "").strip()
        allowed = {"attente", "confirmee", "livraison", "livree", "annulee"}
        if status not in allowed:
            return json_response(self, {"error": "Statut invalide."}, HTTPStatus.BAD_REQUEST)

        conn = db_connection()
        existing = conn.execute("SELECT id FROM orders WHERE id = ? AND shop = ?", (order_id, shop)).fetchone()
        if not existing:
            conn.close()
            return json_response(self, {"error": "Commande introuvable."}, HTTPStatus.NOT_FOUND)
        conn.execute("UPDATE orders SET status = ?, updated_at = ? WHERE id = ?", (status, now_iso(), order_id))
        conn.commit()
        row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        item_rows = conn.execute("SELECT * FROM order_items WHERE order_id = ?", (order_id,)).fetchall()
        items = [
            {
                "product_id": item["product_id"],
                "product_name": item["product_name"],
                "product_reference": item["product_reference"],
                "unit_price_gnf": item["unit_price_gnf"],
                "quantity": item["quantity"],
                "subtotal_gnf": item["subtotal_gnf"],
                "pickup_location": item["pickup_location"],
            }
            for item in item_rows
        ]
        conn.close()
        return json_response(self, {"success": True, "order": to_admin_order(row, items)})

    def update_contact(self, contact_id, shop="matelas"):
        try:
            body = self.parse_json_body()
        except ValueError as exc:
            return json_response(self, {"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        status = body.get("status", "").strip()
        allowed = {"nouveau", "traite"}
        if status not in allowed:
            return json_response(self, {"error": "Statut invalide."}, HTTPStatus.BAD_REQUEST)

        conn = db_connection()
        existing = conn.execute("SELECT id FROM contacts WHERE id = ? AND shop = ?", (contact_id, shop)).fetchone()
        if not existing:
            conn.close()
            return json_response(self, {"error": "Message introuvable."}, HTTPStatus.NOT_FOUND)
        conn.execute("UPDATE contacts SET status = ?, updated_at = ? WHERE id = ?", (status, now_iso(), contact_id))
        conn.commit()
        row = conn.execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
        conn.close()
        return json_response(self, {"success": True, "contact": to_admin_contact(row)})

    def update_site_settings(self, shop="matelas"):
        try:
            body = self.parse_json_body()
        except ValueError as exc:
            return json_response(self, {"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        clear_background = bool(body.get("clear_background"))
        image_data = body.get("image_data", "")
        if not clear_background and not image_data:
            return json_response(self, {"error": "Aucune image fournie."}, HTTPStatus.BAD_REQUEST)

        column_map = {
            "matelas": "home_background_url",
            "meubles": "home_background_url_meubles",
            "electrique": "home_background_url_electrique",
        }
        column = column_map.get(shop, "home_background_url")

        conn = db_connection()
        ensure_site_settings(conn)
        background_url = ""
        if not clear_background:
            try:
                background_url = save_base64_image(image_data, "home-background", shop)
            except ValueError as exc:
                conn.close()
                return json_response(self, {"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            # Supprimer l'ancienne image de fond
            old = conn.execute(f"SELECT {column} AS bg FROM site_settings WHERE id = 1").fetchone()
            if old:
                _delete_upload(old["bg"], shop)

        conn.execute(
            f"UPDATE site_settings SET {column} = ?, updated_at = ? WHERE id = 1",
            (background_url, now_iso()),
        )
        conn.commit()
        conn.close()
        return json_response(
            self,
            {
                "success": True,
                "home_background_url": background_url,
                "message": "Fond de la page d'accueil mis à jour.",
            },
        )

    def delete_product(self, product_id, shop="matelas"):
        conn = db_connection()
        existing = conn.execute("SELECT * FROM products WHERE id = ? AND shop = ?", (product_id, shop)).fetchone()
        if not existing:
            conn.close()
            return json_response(self, {"error": "Produit introuvable."}, HTTPStatus.NOT_FOUND)
        conn.execute("DELETE FROM products WHERE id = ? AND shop = ?", (product_id, shop))
        conn.commit()
        conn.close()
        # Supprimer toutes les images de la galerie (+ couverture si distincte)
        gallery_urls = json.loads(existing["images"] or "[]")
        for url in gallery_urls:
            _delete_upload(url, shop)
        if existing["image_url"] and existing["image_url"] not in gallery_urls:
            _delete_upload(existing["image_url"], shop)
        return json_response(self, {"success": True})

    def delete_order(self, order_id, shop="matelas"):
        conn = db_connection()
        existing = conn.execute("SELECT id FROM orders WHERE id = ? AND shop = ?", (order_id, shop)).fetchone()
        if not existing:
            conn.close()
            return json_response(self, {"error": "Commande introuvable."}, HTTPStatus.NOT_FOUND)
        conn.execute("DELETE FROM order_items WHERE order_id = ?", (order_id,))
        conn.execute("DELETE FROM orders WHERE id = ? AND shop = ?", (order_id, shop))
        conn.commit()
        conn.close()
        return json_response(self, {"success": True})

    def delete_contact(self, contact_id, shop="matelas"):
        conn = db_connection()
        existing = conn.execute("SELECT id FROM contacts WHERE id = ? AND shop = ?", (contact_id, shop)).fetchone()
        if not existing:
            conn.close()
            return json_response(self, {"error": "Message introuvable."}, HTTPStatus.NOT_FOUND)
        conn.execute("DELETE FROM contacts WHERE id = ? AND shop = ?", (contact_id, shop))
        conn.commit()
        conn.close()
        return json_response(self, {"success": True})


def run():
    init_database()
    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "0.0.0.0")
    server = ThreadingHTTPServer((host, port), DjibShopHandler)
    logger.info("DjibShop démarré sur http://%s:%d", host, port)
    logger.info("Mode production : %s", IS_PRODUCTION)
    server.serve_forever()


if __name__ == "__main__":
    run()
