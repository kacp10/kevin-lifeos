"""
KEVIN LIFE OS — Backend
Flask + SQLite. Los datos viven en lifeos.db (ese archivo ES tu base de datos:
cópialo para hacer backup, bórralo para empezar de cero).
Correr:  python app.py   →  http://localhost:5000
"""
import hashlib
import base64
import binascii
import io
from PIL import Image, ImageOps
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
import unicodedata
from datetime import date
from datetime import datetime, timedelta, timezone
from contextlib import contextmanager
from flask import Flask, jsonify, render_template, request, g, Response
import db_layer

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, 'lifeos.db')
VERSION = 227  # V227 Gym Measurement Guide
CHECKPOINT_RETENTION_DAYS = 1
_last_checkpoint_cleanup_day = None
app = Flask(__name__)

# Logging útil tanto en local como en Render. No imprime contraseñas ni cuerpos JSON.
logging.basicConfig(
    level=os.environ.get('LOG_LEVEL', 'INFO').upper(),
    format='%(asctime)s %(levelname)s %(name)s: %(message)s',
)
logger = logging.getLogger('kevin-lifeos')


# V136 cover-search resilience: short-lived cache and provider circuit breakers.
# These values live only in process memory; anime progress remains in SQLite/PostgreSQL.
_ANIME_SEARCH_CACHE = {}
_ANIME_PROVIDER_DOWN_UNTIL = {}
_ANIME_SEARCH_CACHE_SECONDS = 6 * 60 * 60
_ANIME_PROVIDER_COOLDOWN_SECONDS = 90


def _anime_title_hint(value):
    raw = re.sub(r'\s+', ' ', str(value or '').replace('/', ' ')).strip()
    key = re.sub(r'[^a-z0-9]+', ' ', raw.lower()).strip()
    aliases = {
        'naruto shippuden': 'Naruto: Shippuden',
        'full metal alchemist brotherhood': 'Fullmetal Alchemist: Brotherhood',
        'ano hanna': 'Anohana',
        'boku no hero academy': 'My Hero Academia',
        'hunter x hunter': 'Hunter x Hunter',
        'classroom of the elite': 'Classroom of the Elite',
        'one punch man': 'One-Punch Man',
        'blood c': 'Blood-C',
    }
    return aliases.get(key, raw)


def _provider_available(name):
    return datetime.utcnow().timestamp() >= float(_ANIME_PROVIDER_DOWN_UNTIL.get(name, 0))


def _mark_provider_down(name):
    _ANIME_PROVIDER_DOWN_UNTIL[name] = datetime.utcnow().timestamp() + _ANIME_PROVIDER_COOLDOWN_SECONDS


def _anime_cache_get(query):
    entry = _ANIME_SEARCH_CACHE.get(query.lower())
    if not entry:
        return None
    if datetime.utcnow().timestamp() - entry['at'] > _ANIME_SEARCH_CACHE_SECONDS:
        _ANIME_SEARCH_CACHE.pop(query.lower(), None)
        return None
    return entry['results']


def _anime_cache_set(query, results):
    _ANIME_SEARCH_CACHE[query.lower()] = {
        'at': datetime.utcnow().timestamp(),
        'results': results,
    }


def _fetch_json(req, timeout=9):
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode('utf-8'))


def _search_jikan(query):
    url = 'https://api.jikan.moe/v4/anime?' + urllib.parse.urlencode({
        'q': query,
        'limit': 8,
        'sfw': 'true',
        'order_by': 'popularity',
    })
    req = urllib.request.Request(url, headers={
        'User-Agent': f'KevinLifeOS/{VERSION} anime-cover-search',
        'Accept': 'application/json',
    })
    payload = _fetch_json(req)
    results = []
    for item in (payload.get('data') or [])[:8]:
        images = item.get('images') or {}
        jpg = images.get('jpg') or {}
        cover = jpg.get('large_image_url') or jpg.get('image_url') or ''
        if not cover:
            continue
        results.append({
            'external_id': str(item.get('mal_id') or ''),
            'title': item.get('title_english') or item.get('title') or query,
            'title_original': item.get('title') or '',
            'year': item.get('year') or str(((item.get('aired') or {}).get('from') or ''))[:4],
            'episodes': item.get('episodes') or 0,
            'type': item.get('type') or '',
            'cover_url': cover,
            'source': 'Jikan / MyAnimeList',
        })
    return results


def _search_anilist(query):
    graphql = '''
    query ($search: String) {
      Page(page: 1, perPage: 8) {
        media(search: $search, type: ANIME, sort: POPULARITY_DESC) {
          id
          idMal
          title { romaji english native }
          episodes
          format
          startDate { year }
          coverImage { extraLarge large medium }
        }
      }
    }
    '''
    body = json.dumps({'query': graphql, 'variables': {'search': query}}).encode('utf-8')
    req = urllib.request.Request(
        'https://graphql.anilist.co', data=body, method='POST', headers={
            'User-Agent': f'KevinLifeOS/{VERSION} anime-cover-search',
            'Accept': 'application/json',
            'Content-Type': 'application/json',
        })
    payload = _fetch_json(req, timeout=10)
    results = []
    media = (((payload.get('data') or {}).get('Page') or {}).get('media') or [])
    for item in media[:8]:
        titles = item.get('title') or {}
        images = item.get('coverImage') or {}
        cover = images.get('extraLarge') or images.get('large') or images.get('medium') or ''
        if not cover:
            continue
        results.append({
            'external_id': 'anilist:' + str(item.get('id') or ''),
            'title': titles.get('english') or titles.get('romaji') or titles.get('native') or query,
            'title_original': titles.get('romaji') or titles.get('native') or '',
            'year': ((item.get('startDate') or {}).get('year') or ''),
            'episodes': item.get('episodes') or 0,
            'type': str(item.get('format') or '').replace('_', ' ').title(),
            'cover_url': cover,
            'source': 'AniList',
        })
    return results


def _auth_enabled():
    return bool(os.environ.get('LIFEOS_PASSWORD'))


def _valid_credentials(username, password):
    expected_user = os.environ.get('LIFEOS_USERNAME', 'kevin')
    expected_password = os.environ.get('LIFEOS_PASSWORD', '')
    return (
        bool(expected_password)
        and secrets.compare_digest(username or '', expected_user)
        and secrets.compare_digest(password or '', expected_password)
    )


@app.before_request
def protect_private_app():
    """Protección opcional para el despliegue público.

    Se activa únicamente al definir LIFEOS_PASSWORD en Render o en el entorno local.
    /api/ping y los archivos estáticos quedan libres para health checks y carga inicial.
    """
    if not _auth_enabled() or request.path == '/api/ping' or request.path.startswith('/static/'):
        return None
    auth = request.authorization
    if auth and _valid_credentials(auth.username, auth.password):
        return None
    return (
        'Authentication required',
        401,
        {'WWW-Authenticate': 'Basic realm="Kevin LifeOS", charset="UTF-8"'},
    )


@app.after_request
def add_security_headers(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'DENY')
    response.headers.setdefault('Referrer-Policy', 'same-origin')
    response.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
    return response


@app.errorhandler(500)
def internal_error(error):
    logger.exception('Unhandled server error: %s', error)
    return jsonify(error='Internal server error. Please try again.'), 500



def to_int(v):
    """Convierte a entero de forma TOLERANTE, sin lanzar nunca un error 500.
    Acepta None, números y textos con separadores colombianos/europeos:
      '320.198'      -> 320198   (punto = separador de miles)
      '1.539.668'    -> 1539668
      '320,50'       -> 320      (coma = decimal, se redondea: la BD guarda enteros)
      '1.234,56'     -> 1235
      '$ 36.000'     -> 36000
    Si no logra interpretar nada, devuelve 0 (jamás rompe la app)."""
    if v is None or isinstance(v, bool):
        return int(v or 0)
    if isinstance(v, (int, float)):
        return int(round(v))
    s = re.sub(r'[^\d,.\-]', '', str(v).strip())   # quita $, espacios, letras
    if s in ('', '-', '.', ','):
        return 0
    has_dot, has_comma = '.' in s, ',' in s
    if has_dot and has_comma:
        # el separador que aparece de ÚLTIMO es el decimal
        if s.rfind(',') > s.rfind('.'):            # 1.234.567,89  (formato es-CO)
            s = s.replace('.', '').replace(',', '.')
        else:                                       # 1,234,567.89 (formato en-US)
            s = s.replace(',', '')
    elif has_comma:                                 # solo coma -> decimal
        s = s.replace(',', '.')
    elif has_dot:
        # solo punto(s): si son separadores de miles (varios puntos, o un grupo
        # final de exactamente 3 dígitos) los quitamos; si parece decimal, se deja.
        if s.count('.') > 1 or len(s.rsplit('.', 1)[-1]) == 3:
            s = s.replace('.', '')
    try:
        return int(round(float(s)))
    except ValueError:
        return 0


def wishlist_calendar_year():
    # The personal LifeOS calendar follows Colombia time (UTC-5, no DST),
    # avoiding a UTC date rollover from assigning targets to the wrong year.
    return datetime.now(timezone(timedelta(hours=-5))).year


def ensure_wishlist_target_year_schema(con=None):
    # V199: repair Wishlist planning columns without forcing an annual assignment.
    # NULL target_year is intentional: an acquisition may remain unplanned for a year.
    # The helper is idempotent and also runs from read/write routes.
    con = con or db()
    if db_layer.IS_PG:
        rows = con.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name='dreams' AND table_schema=current_schema()"
        ).fetchall()
        columns = {str(dict(row)['column_name']) for row in rows}
    else:
        rows = con.execute('PRAGMA table_info(dreams)').fetchall()
        columns = {
            str((dict(row) if hasattr(row, 'keys') else {'name': row[1]})['name'])
            for row in rows
        }
    if 'target_year' not in columns:
        con.execute('ALTER TABLE dreams ADD COLUMN target_year INTEGER')
    if 'priority' not in columns:
        con.execute('ALTER TABLE dreams ADD COLUMN priority INTEGER')
    if 'emoji' not in columns:
        con.execute('ALTER TABLE dreams ADD COLUMN emoji TEXT DEFAULT NULL')
    # Repair only malformed non-NULL years. Never convert an intentionally blank year.
    con.execute(
        'UPDATE dreams SET target_year=NULL WHERE target_year IS NOT NULL AND '
        '(target_year<1900 OR target_year>2200)'
    )
    con.execute(
        'UPDATE dreams SET priority=NULL WHERE priority IS NOT NULL AND '
        '(priority<1 OR priority>9999)'
    )
    con.commit()


def safe_field_update(table, allowed_fields, int_fields, j, coerce=None, default_field=None):
    """UPDATE de un solo campo con whitelist centralizada (una sola línea de defensa
    en vez de repetir la validación en cada endpoint). Nunca deja pasar un campo
    fuera de `allowed_fields`, y usa `coerce` (por defecto: entero tolerante) solo
    para los campos listados en `int_fields`. Devuelve la respuesta jsonify lista."""
    field = j.get('field', default_field)
    if field not in allowed_fields:
        return jsonify(error='Field not allowed'), 400
    try:
        rid = int(j.get('id'))
    except (TypeError, ValueError):
        return jsonify(error='Invalid id'), 400
    fn = coerce or (lambda v: int(v or 0))
    val = fn(j.get('value')) if field in int_fields else j.get('value')
    db().execute(f'UPDATE {table} SET {field}=? WHERE id=?', (val, rid))
    db().commit()
    return jsonify(ok=True)


def db():
    if 'db' not in g:
        g.db = db_layer.connect(DB)
    return g.db


@contextmanager
def transaction():
    """Transacción atómica para operaciones que modifican varias tablas."""
    con = db()
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise


def apply_migration(con, version, description, statements=()):
    """Ejecuta una migración nueva una sola vez y deja registro verificable."""
    done = con.execute('SELECT 1 FROM schema_migrations WHERE version=?', (version,)).fetchone()
    if done:
        return False
    try:
        for sql, params in statements:
            con.execute(sql, params)
        con.execute(
            'INSERT INTO schema_migrations (version, applied_at, description) VALUES (?,?,?)',
            (version, datetime.now().isoformat(timespec='seconds'), description),
        )
        con.commit()
        logger.info('Migration %s applied: %s', version, description)
        return True
    except Exception:
        con.rollback()
        logger.exception('Migration %s failed: %s', version, description)
        raise


@app.teardown_appcontext
def close_db(_=None):
    d = g.pop('db', None)
    if d is not None:
        d.close()


CARD_FINANCE_MAP = {
    'Tarjeta DV': 'Tarjeta DV — Jefe Final',
    'ADDI': 'ADDI',
    'Codensa': 'Codensa',
    'Banco de Bogotá': 'Banco de Bogotá',
    'Tarjeta Nicole': 'Tarjeta Nicole',
}


def _raw_detail_principal(item):
    """Outstanding principal explicitly represented by one legacy detail line.

    Monthly checks are deliberately NOT inferred here. A calendar/check can define
    what is due, but only persisted money (`pagadas`/`abonado_fijo`, which are also
    mirrored to the boss through `abonos` when paid individually) can reduce this
    raw item balance. Group-level historical differences are surfaced separately by
    the canonical snapshot instead of silently inventing allocations.
    """
    total = int(item.get('total') or 0)
    cuota = int(item.get('cuota') or 0)
    if total <= 0 or cuota <= 0:
        return 0
    pagadas = max(0, min(int(item.get('pagadas') or 0), total))
    abonado = max(0, int(item.get('abonado_fijo') or 0))
    return max(cuota * (total - pagadas) - abonado, 0)


def _effective_card_detail_principal(con, item):
    """Outstanding detail principal using the same paid-check semantics as the UI."""
    total = max(0, int(item.get('total') or 0))
    cuota = max(0, int(item.get('cuota') or 0))
    if total <= 0 or cuota <= 0:
        return 0
    pagadas = max(0, min(int(item.get('pagadas') or 0), total))
    checks = [dict(r) for r in con.execute(
        'SELECT month FROM payment_checks WHERE item=?', (item.get('grupo') or '',)).fetchall()]
    check_count = len(checks)
    # Rescheduled rows remember how many group checks existed before the new plan.
    # This mirrors detallePagosDesdeRefinanciacion() in app.js.
    if int(item.get('check_offset') or 0) > 0:
        start = int(item.get('start_month') if item.get('start_month') is not None else -1)
        prestart = sum(1 for r in checks if start >= 0 and 0 <= _plan_month_index(con, r.get('month')) < start)
        check_count = max(check_count - max(int(item.get('check_offset') or 0), prestart), 0)
    elapsed = min(pagadas + check_count, total)
    abonado = max(0, int(item.get('abonado_fijo') or 0))
    return max(cuota * (total - elapsed) - abonado, 0)


def _finance_card_snapshots(con):
    """Canonical balances for the five credit cards.

    Invariant for non-Davivienda cards:
        card balance = remaining legacy/base principal + remaining purchases.

    V179 keeps the monetary base model for cards that are already aligned. V181 makes
    Codensa use the visible Full debt breakdown as its base-principal source because
    its historical unassigned-payment adjustment was lowering the header below the
    obligations the user actually has. New purchases always use valor - abonado.
    """
    out = {}
    for creditor, boss in CARD_FINANCE_MAP.items():
        d = con.execute('SELECT id, initial FROM debts WHERE name=?', (boss,)).fetchone()
        if not d:
            continue
        d = dict(d)
        paid_row = con.execute(
            'SELECT COALESCE(SUM(valor),0) AS s FROM abonos WHERE debt_id=?',
            (d['id'],)
        ).fetchone()
        base_paid = max(0, int(dict(paid_row).get('s') or 0))
        initial = max(0, int(d.get('initial') or 0))
        base_balance = max(initial - base_paid, 0)
        purchases = [dict(r) for r in con.execute(
            'SELECT valor, abonado FROM compras WHERE creditor=?', (creditor,)
        ).fetchall()]
        purchase_total = sum(max(0, int(c.get('valor') or 0)) for c in purchases)
        purchase_paid = sum(min(max(0, int(c.get('abonado') or 0)), max(0, int(c.get('valor') or 0))) for c in purchases)
        purchase_balance = sum(max(int(c.get('valor') or 0) - int(c.get('abonado') or 0), 0) for c in purchases)
        detail_rows = [dict(r) for r in con.execute(
            'SELECT * FROM detalle_items WHERE grupo=? ORDER BY orden,id', (creditor,)
        ).fetchall()]
        detail_principal = sum(_effective_card_detail_principal(con, x) for x in detail_rows)
        # V181: Codensa is aligned directly to the obligations visible in Full debt
        # breakdown. The other cards keep their already-working V179 monetary model.
        # This avoids changing cards the user already verified while removing Codensa's
        # synthetic negative reconciliation.
        if creditor == 'Codensa':
            base_balance = detail_principal
            base_paid = max(initial - base_balance, 0)
            reconciliation = 0
        else:
            reconciliation = base_balance - detail_principal
        out[creditor] = {
            'creditor': creditor, 'boss': boss, 'initial': initial,
            'base_paid': base_paid, 'base_balance': base_balance,
            'purchase_total': purchase_total, 'purchase_paid': purchase_paid,
            'purchase_balance': purchase_balance,
            'balance': base_balance + purchase_balance,
            'detail_principal': detail_principal,
            'detail_reconciliation': reconciliation,
        }
    return out


def _dav_current_principal(con):
    """Current refinanced Davivienda principal using the same rules as the browser.

    Monthly checks advance amortization; explicit capital prepayments live in
    amort_dav.abonosExtra. Insurance/handling never reduce principal.
    """
    row = con.execute("SELECT value FROM study_profile WHERE key='amort_dav'").fetchone()
    if not row:
        return 0, None
    try:
        A = json.loads(dict(row)['value'])
        capital = max(0.0, float(A.get('capital') or 0))
        ea = max(0.0, float(A.get('ea') or 0))
        cuotas = max(1, int(A.get('cuotas') or 1))
        cuota = float(A.get('cuota') or 0)
        if cuota <= 0:
            r = (1 + ea / 100.0) ** (1 / 12.0) - 1
            cuota = capital * r / (1 - (1 + r) ** (-cuotas)) if r > 0 else capital / cuotas
        r = (1 + ea / 100.0) ** (1 / 12.0) - 1
        checks = con.execute("SELECT COUNT(*) AS n FROM payment_checks WHERE item='Tarjeta DV'").fetchone()
        pagadas = max(int(dict(checks).get('n') or 0) - int(A.get('paid_offset') or 0), 0)
        bal = capital
        for _ in range(pagadas):
            if bal <= 0:
                break
            interest = bal * r
            principal = max(min(cuota - interest, bal), 0)
            bal -= principal
        bal = max(bal - float(A.get('abonosExtra') or 0), 0)
        return int(round(bal)), A
    except Exception:
        logger.exception('Invalid amort_dav while calculating current principal')
        return 0, None


def _consolidar_v2(con):
    """Traduce las 5 fuentes viejas de deuda al modelo único (debts_v2 + payments),
    preservando exactamente los valores actuales. Idempotente: borra y reconstruye
    debts_v2/payments en cada arranque desde las tablas viejas (fuente durante Fase 1-2).

    PRINCIPIO ANTI-DOBLE-CONTEO (clave):
      El 'detalle_items' es la VISTA CANÓNICA de la deuda. Cada línea del detalle = 1 deuda v2.
      Un jefe (tabla debts) cuyo initial YA está descompuesto en su detalle NO entra como deuda
      propia (se contaría doble). El jefe solo aporta sus ABONOS directos (pagos).
      - Jefe con grupo de detalle homónimo (o vía CRED_TO_DEBT)  -> NO crea deuda base
      - Préstamo individual que también es línea de 'Préstamos personales' -> NO crea deuda base
      - Jefe SIN representación en el detalle -> sí entra con su initial
    """
    CRED_TO_DEBT = {'Tarjeta DV': 'Tarjeta DV — Jefe Final', 'Joseph (cuota)': 'Joseph'}
    # inverso: nombre de jefe -> grupo de detalle que lo representa
    DEBT_TO_GRUPO = {v: k for k, v in CRED_TO_DEBT.items()}

    con.execute('DELETE FROM payments')
    con.execute('DELETE FROM debts_v2')

    def nueva_deuda(nombre, grupo, tipo, valor_total, num_cuotas, cuota,
                    mes_inicio=-1, nomina=0, origen='', origen_id=0):
        con.execute(
            '''INSERT INTO debts_v2 (nombre, grupo, tipo, valor_total, num_cuotas, cuota,
               mes_inicio, nomina, activa, origen, origen_id)
               VALUES (?,?,?,?,?,?,?,?,1,?,?)''',
            (nombre, grupo, tipo, valor_total, num_cuotas, cuota, mes_inicio, nomina, origen, origen_id))
        row = con.execute('SELECT id FROM debts_v2 WHERE origen=? AND origen_id=? ORDER BY id DESC',
                          (origen, origen_id)).fetchone()
        return dict(row)['id']

    def pago(debt_id, monto, mes='', tipo='cuota', fecha='', nota=''):
        if monto and monto > 0:
            con.execute('INSERT INTO payments (debt_id, mes, monto, tipo, fecha, nota) VALUES (?,?,?,?,?,?)',
                        (debt_id, mes, int(monto), tipo, fecha or date.today().isoformat(), nota))

    # ── Conjuntos para decidir qué jefes NO deben entrar como deuda propia ──
    grupos_detalle = set(
        dict(r)['grupo'] for r in con.execute('SELECT DISTINCT grupo FROM detalle_items').fetchall())
    # nombres de líneas dentro de "Préstamos personales" (para no duplicar los jefes-préstamo sueltos)
    lineas_prestamos = set()
    for it in con.execute("SELECT nombre FROM detalle_items WHERE grupo='Préstamos personales'").fetchall():
        nom = dict(it)['nombre']
        # normalizar: "Estiven 1 (con interés...)" -> "Estiven", "Angie (interés..)" -> "Angie"
        base = nom.split('(')[0].strip()
        base = ''.join(ch for ch in base if not ch.isdigit()).strip()
        lineas_prestamos.add(base)

    def jefe_esta_en_detalle(nombre):
        # ¿este jefe ya está representado en el detalle (directo, por mapeo, o como préstamo)?
        if nombre in grupos_detalle:
            return True
        if DEBT_TO_GRUPO.get(nombre) in grupos_detalle:   # ej. 'Tarjeta DV — Jefe Final' -> 'Tarjeta DV'
            return True
        base = ''.join(ch for ch in nombre if not ch.isdigit()).strip()
        if base in lineas_prestamos or nombre in lineas_prestamos:
            return True
        return False

    # 1) DEBTS (jefes): entran con su initial SOLO si NO están representados en el detalle.
    #    Si el jefe YA vive en el detalle, TODOS sus pagos (abonos directos, abonos de check,
    #    abonos con nota detalle:ID) ya están reflejados en 'pagadas'/'abonado_fijo' de sus líneas.
    #    Por eso NO creamos ninguna deuda "(abonos)" para él: contarla otra vez inflaba el pago
    #    y producía saldos negativos. Solo los jefes SIN detalle entran con su initial + abonos.
    for d in con.execute('SELECT * FROM debts').fetchall():
        d = dict(d)
        en_detalle = jefe_esta_en_detalle(d['name'])
        if en_detalle:
            continue   # su deuda y sus pagos ya viven completos en el detalle
        did = nueva_deuda(d['name'], d['name'], 'libre', d['initial'] or 0, 0, 0,
                          origen='debts', origen_id=d['id'])
        for ab in con.execute('SELECT * FROM abonos WHERE debt_id=?', (d['id'],)).fetchall():
            ab = dict(ab)
            pago(did, ab['valor'], mes=(ab.get('fecha') or '')[:7], tipo='capital',
                 fecha=ab.get('fecha') or '', nota=ab.get('nota') or 'abono')

    # 2) DETALLE_ITEMS (VISTA CANÓNICA): una deuda v2 por línea
    for it in con.execute('SELECT * FROM detalle_items ORDER BY orden, id').fetchall():
        it = dict(it)
        grupo = it['grupo']
        es_nomina = 1 if (grupo or '').lower().startswith('nómina') or (grupo or '').lower().startswith('nomina') else 0
        total = it['total'] or 0
        cuota = it['cuota'] or 0
        fijo = it['fijo'] or 0
        if total > 0 and cuota > 0:
            valor_total = cuota * total
            did = nueva_deuda(it['nombre'], grupo, 'cuotas', valor_total, total, cuota,
                              mes_inicio=(it.get('start_month') if it.get('start_month') is not None else -1),
                              nomina=es_nomina, origen='detalle', origen_id=it['id'])
            for _k in range(it['pagadas'] or 0):
                pago(did, cuota, tipo='cuota', nota='seed:pagada')
            if it.get('abonado_fijo'):
                pago(did, it['abonado_fijo'], tipo='capital', nota='abono')
        else:
            valor_total = fijo or 0
            did = nueva_deuda(it['nombre'], grupo, 'fijo', valor_total, 0, 0,
                              nomina=es_nomina, origen='detalle', origen_id=it['id'])
            if it.get('abonado_fijo'):
                pago(did, it['abonado_fijo'], tipo='capital', nota='abono')

    # 3) EXTRA_DEBTS (deudas registradas por Kevin) — nunca están en el detalle, entran siempre
    for d in con.execute('SELECT * FROM extra_debts').fetchall():
        d = dict(d)
        tipo = 'cuotas' if (d['cuotas'] or 0) >= 1 else 'libre'
        did = nueva_deuda(d['name'], '☠ ' + d['name'], tipo, d['total'] or 0,
                          d['cuotas'] or 0, d['cuota'] or 0,
                          mes_inicio=(d.get('start') if d.get('start') is not None else -1),
                          origen='extra', origen_id=d['id'])
        if d.get('abonado'):
            pago(did, d['abonado'], tipo='capital', nota='abono')
        for ab in con.execute(
                "SELECT * FROM abonos WHERE nota=? OR nota LIKE ?",
                (f"extra:{d['id']}", f"extracheck:{d['id']}:%")).fetchall():
            ab = dict(ab)
            pago(did, ab['valor'], mes=(ab.get('fecha') or '')[:7], tipo='cuota',
                 fecha=ab.get('fecha') or '', nota='check')

    # 4) COMPRAS (compras a cuotas nuevas): son deuda ADICIONAL a la tarjeta (no están en el detalle)
    for cmp in con.execute('SELECT * FROM compras ORDER BY id').fetchall():
        cmp = dict(cmp)
        grupo = CRED_TO_DEBT.get(cmp['creditor'], cmp['creditor'])
        cuotas = cmp['cuotas'] or 0
        valor = cmp['valor'] or 0
        cuota = round(valor / cuotas) if cuotas else 0
        did = nueva_deuda(cmp['concepto'], grupo, 'cuotas', valor, cuotas, cuota,
                          mes_inicio=(cmp.get('start') if cmp.get('start') is not None else -1),
                          origen='compra', origen_id=cmp['id'])
        if cmp.get('abonado'):
            pago(did, cmp['abonado'], tipo='capital', nota='abono')


def ensure_gym_rir_schema(con):
    """V225: optional RIR; legacy sets remain NULL. Idempotent on both engines."""
    if db_layer.IS_PG:
        con.execute('ALTER TABLE gym_sets ADD COLUMN IF NOT EXISTS rir INTEGER DEFAULT NULL')
    elif not any(r['name'] == 'rir' for r in con.execute('PRAGMA table_info(gym_sets)')):
        con.execute('ALTER TABLE gym_sets ADD COLUMN rir INTEGER DEFAULT NULL')
    if db_layer.IS_PG:
        con.execute('ALTER TABLE gym_sets ADD COLUMN IF NOT EXISTS set_type TEXT DEFAULT NULL')
    elif not any(r['name'] == 'set_type' for r in con.execute('PRAGMA table_info(gym_sets)')):
        con.execute('ALTER TABLE gym_sets ADD COLUMN set_type TEXT DEFAULT NULL')
    con.commit()


def parse_gym_rir(value):
    if value is None or value == '':
        return None
    if isinstance(value, bool) or not re.fullmatch(r'[0-5]', str(value)):
        raise ValueError('RIR must be a whole number from 0 to 5, or blank')
    return int(value)


def _add_corpecol_viajes(con):
    """One-time recovery of a missing payroll loan; never overwrite an existing line."""
    marker = 'v225_corpecol_viajes_payroll_repair'
    try:
        if con.execute("SELECT 1 FROM config WHERE key=?", (marker,)).fetchone():
            return False
        claim = con.execute(
            "INSERT INTO config (key,value) VALUES (?,?) ON CONFLICT (key) DO NOTHING RETURNING key",
            (marker, '1')).fetchone()
        if not claim:
            con.commit()
            return False
        group = 'Nómina (se descuentan solos)'
        existing = con.execute('SELECT id FROM detalle_items WHERE grupo=? AND nombre=?',
                               (group, 'Corpecol Viajes')).fetchone()
        added = existing is None
        if added:
            start_month = _plan_month_index(con, '2027-01')
            if start_month < 0:
                raise ValueError('Corpecol Viajes requires January 2027 in the financial plan')
            order = con.execute('SELECT COALESCE(MAX(orden),0) AS last_order FROM detalle_items WHERE grupo=?',
                                (group,)).fetchone()['last_order']
            row = con.execute('''INSERT INTO detalle_items
                (grupo,nombre,cuota,pagadas,total,fijo,orden,abonado_fijo,start_month,check_offset)
                VALUES (?,?,?,0,60,0,?,0,?,0) RETURNING id''',
                (group, 'Corpecol Viajes', 176323, order + 1, start_month)).fetchone()
            # Keep the derived V2 diagnostic model consistent without rebuilding other debts/payments.
            con.execute('''INSERT INTO debts_v2
                (nombre,grupo,tipo,valor_total,num_cuotas,cuota,mes_inicio,nomina,activa,origen,origen_id)
                VALUES (?,?,?, ?,60,?,?,1,1,?,?)''',
                ('Corpecol Viajes', group, 'cuotas', 10579380, 176323, start_month, 'detalle', row['id']))
        con.execute("INSERT INTO config (key,value) VALUES (?,?) ON CONFLICT (key) DO NOTHING",
                    ('v225_corpecol_viajes_payroll', '1'))
        con.commit()
        if added:
            logger.info('V225: Corpecol Viajes payroll line inserted successfully')
        return added
    except Exception:
        con.rollback()
        raise


def ensure_todo_life_schema(con):
    """Add a nullable, unique one-to-one link. Existing activities stay unchanged."""
    if db_layer.IS_PG:
        con.execute("ALTER TABLE routine_extra ADD COLUMN IF NOT EXISTS todo_id INTEGER DEFAULT NULL")
    else:
        columns = {r[1] for r in con.execute("PRAGMA table_info(routine_extra)").fetchall()}
        if 'todo_id' not in columns:
            con.execute("ALTER TABLE routine_extra ADD COLUMN todo_id INTEGER DEFAULT NULL")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS routine_extra_todo_unique ON routine_extra(todo_id)")
    con.commit()


def todo_life_today():
    return datetime.now(timezone(timedelta(hours=-5))).date().isoformat()


def todo_life_date(value):
    value = str(value or '')
    try:
        return value if date.fromisoformat(value).isoformat() == value else ''
    except ValueError:
        return ''


# Vacation is an independent, dated protection. Never rewrite work shifts,
# existing activity completions, or Habit marks to represent time away.
def life_vacation_state(con):
    row = con.execute("SELECT value FROM study_profile WHERE key='life_vacation_v227'").fetchone()
    if not row:
        return {'active': False, 'since': None, 'periods': []}
    value = json.loads(row['value'])
    if not isinstance(value, dict) or type(value.get('active')) is not bool or not isinstance(value.get('periods'), list):
        raise ValueError('Invalid saved Vacation state')
    if value['active'] and not todo_life_date(value.get('since')):
        raise ValueError('Invalid Vacation start date')
    for period in value['periods']:
        if not isinstance(period, dict) or not todo_life_date(period.get('start')) or not todo_life_date(period.get('end')) or period['start'] > period['end']:
            raise ValueError('Invalid saved Vacation period')
    return value


def life_vacation_contains(state, day):
    if not todo_life_date(day):
        return False
    return ((state['active'] and day >= state['since']) or
            any(p['start'] <= day <= p['end'] for p in state['periods']))


def life_vacation_archive(periods, start, end):
    # Inclusive bounds. An OFF/ON on one day must not create a gap or duplicate.
    merged = []
    for p in sorted([*periods, {'start': start, 'end': end}], key=lambda x: x['start']):
        if merged and date.fromisoformat(p['start']) - date.fromisoformat(merged[-1]['end']) <= timedelta(days=1):
            merged[-1]['end'] = max(merged[-1]['end'], p['end'])
        else:
            merged.append(dict(p))
    return merged


def life_vacation_exempt_recoveries(con, state, today):
    # Only open missions whose ORIGINAL day is protected. A prior mission
    # scheduled during a vacation stays recoverable.
    rows = con.execute("SELECT id,original_day FROM habit_recoveries WHERE status IN ('pending','scheduled','rest_exempt')").fetchall()
    for row in rows:
        if row['original_day'] <= today and life_vacation_contains(state, row['original_day']):
            con.execute("UPDATE habit_recoveries SET status='vacation_exempt',added_to_day='',updated_at=? WHERE id=? AND status IN ('pending','scheduled','rest_exempt')",
                        (datetime.now().isoformat(timespec='seconds'), row['id']))


@app.post('/api/life/vacation')
def life_vacation_set():
    j = request.get_json(silent=True) or {}
    if type(j.get('active')) is not bool:
        return jsonify(error='Vacation active must be true or false'), 400
    today = todo_life_today()
    con = db()
    try:
        # Acquire the same profile row for concurrent toggles on SQLite/Postgres.
        con.execute("INSERT INTO study_profile (key,value) VALUES (?,?) ON CONFLICT(key) DO NOTHING",
                    ('life_vacation_v227', json.dumps({'active': False, 'since': None, 'periods': []})))
        con.execute("UPDATE study_profile SET value=value WHERE key='life_vacation_v227'")
        state = life_vacation_state(con)
        if j['active'] and not state['active']:
            state['active'], state['since'] = True, today
        elif not j['active'] and state['active']:
            if state['since'] > today:
                con.rollback()
                return jsonify(error='Vacation start is after the current date'), 409
            state['periods'] = life_vacation_archive(state['periods'], state['since'], today)
            state['active'], state['since'] = False, None
        con.execute("UPDATE study_profile SET value=? WHERE key='life_vacation_v227'", (json.dumps(state),))
        life_vacation_exempt_recoveries(con, state, today)
        con.commit()
    except Exception:
        con.rollback()
        raise
    return jsonify(ok=True, vacation=state, today=today)


def todo_life_checks(con, extra_id):
    return [dict(r)['day'] for r in con.execute(
        'SELECT day FROM routine_done WHERE activity=? ORDER BY day', (f'extra_{extra_id}',)).fetchall()]


def todo_life_lock(con, todo_id):
    # A write lock on the note serializes scheduling, deleting and completing it.
    con.execute('UPDATE todos SET done=done WHERE id=?', (todo_id,))


def init_db():
    """Crea las tablas y siembra los datos de Kevin la primera vez."""
    # Evaluar si es primera vez ANTES de conectar (sqlite crea el archivo al conectar)
    sqlite_existe = os.path.exists(DB)
    con = db_layer.connect(DB)
    if db_layer.IS_PG:
        try:
            row = con.execute("SELECT value FROM config WHERE key='plan'").fetchone()
            first_time = row is None
        except Exception:
            con = db_layer.connect(DB)
            first_time = True
    else:
        # en SQLite: primera vez si el archivo no existía O si no tiene el plan
        first_time = True
        if sqlite_existe:
            try:
                tmp = db_layer.connect(DB)
                r = tmp.execute("SELECT value FROM config WHERE key='plan'").fetchone()
                first_time = r is None
                tmp.close()
            except Exception:
                first_time = True
    con.executescript('''
    CREATE TABLE IF NOT EXISTS config (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version TEXT PRIMARY KEY, applied_at TEXT NOT NULL, description TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS work_roles (
        id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT UNIQUE NOT NULL,
        name TEXT NOT NULL, icon TEXT DEFAULT '◆', active INTEGER DEFAULT 0,
        level TEXT DEFAULT 'Foundation', created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS work_tickets (
        id INTEGER PRIMARY KEY AUTOINCREMENT, role_code TEXT NOT NULL, code TEXT UNIQUE NOT NULL,
        title TEXT NOT NULL, status TEXT DEFAULT 'backlog', priority TEXT DEFAULT 'medium',
        mission_type TEXT DEFAULT 'standby', description TEXT DEFAULT '',
        acceptance TEXT DEFAULT '', created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS work_sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, role_code TEXT NOT NULL, ticket_id INTEGER DEFAULT NULL,
        day TEXT NOT NULL, minutes INTEGER DEFAULT 0, session_type TEXT DEFAULT 'standby',
        result TEXT DEFAULT 'progress', note TEXT DEFAULT '', created_at TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS work_ticket_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id INTEGER NOT NULL, role_code TEXT NOT NULL,
        event_type TEXT NOT NULL, from_status TEXT DEFAULT '', to_status TEXT DEFAULT '',
        note TEXT DEFAULT '', score INTEGER DEFAULT NULL, created_at TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS work_skill_evidence (
        id INTEGER PRIMARY KEY AUTOINCREMENT, role_code TEXT NOT NULL, skill_key TEXT NOT NULL,
        skill_name TEXT NOT NULL, evidence_count INTEGER DEFAULT 0, approved_tickets INTEGER DEFAULT 0,
        score_total INTEGER DEFAULT 0, last_ticket_id INTEGER DEFAULT NULL,
        last_evidence_at TEXT DEFAULT '', UNIQUE(role_code, skill_key));
    CREATE TABLE IF NOT EXISTS work_level_assessments (
        id INTEGER PRIMARY KEY AUTOINCREMENT, role_code TEXT NOT NULL, from_level TEXT NOT NULL,
        target_level TEXT NOT NULL, status TEXT DEFAULT 'pending', readiness INTEGER DEFAULT 0,
        prompt_snapshot TEXT DEFAULT '', result_payload TEXT DEFAULT '', summary TEXT DEFAULT '',
        score INTEGER DEFAULT NULL, created_at TEXT DEFAULT '', reviewed_at TEXT DEFAULT '',
        promoted_at TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS work_market_jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, role_code TEXT NOT NULL, title TEXT NOT NULL,
        company TEXT NOT NULL, location TEXT DEFAULT '', source_name TEXT DEFAULT 'LinkedIn',
        source_url TEXT UNIQUE NOT NULL, posted_date TEXT DEFAULT '', captured_at TEXT DEFAULT '',
        skills_json TEXT DEFAULT '[]', notes TEXT DEFAULT '', active INTEGER DEFAULT 1);
    CREATE TABLE IF NOT EXISTS work_portfolio_projects (
        id INTEGER PRIMARY KEY AUTOINCREMENT, role_code TEXT NOT NULL, title TEXT NOT NULL,
        slug TEXT NOT NULL, summary TEXT DEFAULT '', status TEXT DEFAULT 'internal',
        ticket_ids_json TEXT DEFAULT '[]', checklist_json TEXT DEFAULT '{}', repo_url TEXT DEFAULT '',
        linkedin_url TEXT DEFAULT '', readme_text TEXT DEFAULT '', interview_notes TEXT DEFAULT '',
        created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '', published_at TEXT DEFAULT '',
        UNIQUE(role_code, slug));
    CREATE TABLE IF NOT EXISTS debts (
        id INTEGER PRIMARY KEY, name TEXT, initial INTEGER);
    CREATE TABLE IF NOT EXISTS abonos (
        id INTEGER PRIMARY KEY AUTOINCREMENT, fecha TEXT, debt_id INTEGER,
        valor INTEGER, nota TEXT DEFAULT '', FOREIGN KEY(debt_id) REFERENCES debts(id));
    CREATE TABLE IF NOT EXISTS habits (id INTEGER PRIMARY KEY, name TEXT);
    CREATE TABLE IF NOT EXISTS gym_sets (
        id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT, exercise TEXT,
        weight REAL DEFAULT 0, reps INTEGER DEFAULT 0, created TEXT, rir INTEGER DEFAULT NULL);
    CREATE TABLE IF NOT EXISTS habit_marks (
        habit_id INTEGER, day TEXT, PRIMARY KEY (habit_id, day));
    CREATE TABLE IF NOT EXISTS habit_recoveries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        habit_id INTEGER NOT NULL, original_day TEXT NOT NULL,
        activity TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending',
        added_to_day TEXT DEFAULT '', recovered_day TEXT DEFAULT '',
        created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '',
        UNIQUE(habit_id, original_day, activity));
    CREATE TABLE IF NOT EXISTS months_history (
        label TEXT PRIMARY KEY, pct REAL);
    CREATE TABLE IF NOT EXISTS dreams (
        id INTEGER PRIMARY KEY, category TEXT, name TEXT,
        value INTEGER, saved INTEGER DEFAULT 0, bought INTEGER DEFAULT 0,
        emoji TEXT DEFAULT NULL);
    CREATE TABLE IF NOT EXISTS animes (
        id INTEGER PRIMARY KEY, name TEXT, score REAL,
        t1 TEXT DEFAULT '', t2 TEXT DEFAULT '', t3 TEXT DEFAULT '',
        t4 TEXT DEFAULT '', t5 TEXT DEFAULT '', t6 TEXT DEFAULT '', t7 TEXT DEFAULT '',
        peliculas TEXT DEFAULT '', ovas TEXT DEFAULT '', especiales TEXT DEFAULT '',
        estado TEXT DEFAULT '',
        v_t1 INTEGER DEFAULT 0, v_t2 INTEGER DEFAULT 0, v_t3 INTEGER DEFAULT 0,
        v_t4 INTEGER DEFAULT 0, v_t5 INTEGER DEFAULT 0, v_t6 INTEGER DEFAULT 0,
        v_t7 INTEGER DEFAULT 0, v_peliculas INTEGER DEFAULT 0,
        v_ovas INTEGER DEFAULT 0, v_especiales INTEGER DEFAULT 0,
        cover_url TEXT DEFAULT '', external_id TEXT DEFAULT '', cover_source TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS books (
        id INTEGER PRIMARY KEY, title TEXT, status TEXT DEFAULT 'Por comprar',
        pages INTEGER DEFAULT 0, current INTEGER DEFAULT 0,
        read_year INTEGER DEFAULT 0,
        author TEXT DEFAULT '', category TEXT DEFAULT 'General Knowledge',
        subcategory TEXT DEFAULT '', cover_url TEXT DEFAULT '',
        external_id TEXT DEFAULT '', cover_source TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS payment_checks (
        item TEXT, month TEXT, PRIMARY KEY (item, month));
    CREATE TABLE IF NOT EXISTS week_shifts (
        weekday INTEGER PRIMARY KEY, shift TEXT);
    CREATE TABLE IF NOT EXISTS routine_done (
        day TEXT, activity TEXT, note TEXT DEFAULT '', PRIMARY KEY (day, activity));
    CREATE TABLE IF NOT EXISTS study_profile (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS careers (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, icon TEXT DEFAULT '🎯',
        step INTEGER DEFAULT 0, course TEXT DEFAULT '', pct INTEGER DEFAULT 0,
        active INTEGER DEFAULT 0, bank INTEGER DEFAULT 0, goal_id INTEGER DEFAULT NULL);
    CREATE TABLE IF NOT EXISTS courses_done (
        id INTEGER PRIMARY KEY AUTOINCREMENT, career TEXT, title TEXT,
        finished_on TEXT);
    CREATE TABLE IF NOT EXISTS career_courses (
        id INTEGER PRIMARY KEY AUTOINCREMENT, career_id INTEGER NOT NULL,
        step INTEGER DEFAULT 0, title TEXT NOT NULL, platform TEXT DEFAULT 'Other',
        pct INTEGER DEFAULT 0, created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS routine_extra (
        id INTEGER PRIMARY KEY AUTOINCREMENT, time TEXT, title TEXT, descr TEXT,
        weekday INTEGER DEFAULT -1, day TEXT DEFAULT '', habit TEXT DEFAULT '',
        scheduled INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS routine_hidden (
        weekday INTEGER, akey TEXT, PRIMARY KEY (weekday, akey));
    CREATE TABLE IF NOT EXISTS routine_hidden_day (
        day TEXT, akey TEXT, PRIMARY KEY (day, akey));
    CREATE TABLE IF NOT EXISTS journal (
        id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT, mood TEXT DEFAULT '',
        note TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS assets (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, value INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS expenses (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, amount INTEGER,
        method TEXT DEFAULT 'Efectivo', kind TEXT DEFAULT 'once',
        month TEXT DEFAULT '', created TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS month_income (
        month TEXT PRIMARY KEY, income INTEGER);
    CREATE TABLE IF NOT EXISTS services (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, amount INTEGER,
        method TEXT DEFAULT 'Efectivo', payday TEXT DEFAULT '',
        card_charge_from TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS fund (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, quota INTEGER DEFAULT 0,
        frequency TEXT DEFAULT 'Monthly', last_deposit TEXT DEFAULT '',
        saved INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS piggy (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, kind TEXT DEFAULT 'free',
        monthly INTEGER DEFAULT 0, started TEXT DEFAULT '', icon TEXT DEFAULT '🐷',
        goal INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS piggy_moves (
        id INTEGER PRIMARY KEY AUTOINCREMENT, piggy_id INTEGER, amount INTEGER,
        day TEXT, note TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS shopping (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, slots INTEGER DEFAULT 1,
         done INTEGER DEFAULT 0, created TEXT DEFAULT '', sort_order INTEGER DEFAULT 0,
         bought_at TEXT DEFAULT '', cost INTEGER DEFAULT 0, method TEXT DEFAULT '',
         expense_id INTEGER DEFAULT NULL, compra_id INTEGER DEFAULT NULL,
         wishlist_dream_id INTEGER DEFAULT NULL);
    CREATE TABLE IF NOT EXISTS todos (
        id INTEGER PRIMARY KEY AUTOINCREMENT, texto TEXT,
        done INTEGER DEFAULT 0, created TEXT DEFAULT '',
        completed_at TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS detalle_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT, grupo TEXT, nombre TEXT,
        cuota INTEGER DEFAULT 0, pagadas INTEGER DEFAULT 0, total INTEGER DEFAULT 0,
        fijo INTEGER DEFAULT 0, orden INTEGER DEFAULT 0, abonado_fijo INTEGER DEFAULT 0,
        start_month INTEGER DEFAULT -1, check_offset INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS extra_debts (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, total INTEGER,
        cuota INTEGER DEFAULT 0, cuotas INTEGER DEFAULT 0, start INTEGER DEFAULT 0,
        due_date TEXT DEFAULT '', abonado INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS goals (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, why TEXT DEFAULT '',
        target TEXT DEFAULT '', status TEXT DEFAULT 'Pendiente',
        pct INTEGER DEFAULT 0, next_step TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS goal_checkpoints (
        id INTEGER PRIMARY KEY AUTOINCREMENT, goal_id INTEGER NOT NULL,
        title TEXT NOT NULL, done INTEGER DEFAULT 0, position INTEGER DEFAULT 0,
        created TEXT DEFAULT '', completed_at TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS goal_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, goal_id INTEGER NOT NULL,
        note TEXT NOT NULL, created TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS goal_strategy (
        goal_id INTEGER PRIMARY KEY, obstacle TEXT DEFAULT '',
        threat TEXT DEFAULT 'Stable', strategy TEXT DEFAULT '',
        next_action TEXT DEFAULT '', updated TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS achievement_unlocks (
        akey TEXT PRIMARY KEY, unlocked_at TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS skills (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
        normalized_name TEXT NOT NULL UNIQUE, category TEXT DEFAULT 'General',
        created_at TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS course_skills (
        course_id INTEGER NOT NULL, skill_id INTEGER NOT NULL,
        source TEXT DEFAULT 'suggested', created_at TEXT DEFAULT '',
        PRIMARY KEY (course_id, skill_id));
    CREATE TABLE IF NOT EXISTS compras (
        id INTEGER PRIMARY KEY AUTOINCREMENT, creditor TEXT, concepto TEXT,
        valor INTEGER, cuotas INTEGER, start INTEGER, abonado INTEGER DEFAULT 0,
        source_type TEXT DEFAULT '', source_id INTEGER DEFAULT NULL, source_month TEXT DEFAULT '',
        refinance_baseline INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS service_card_charges (
        service_id INTEGER NOT NULL, month_key TEXT NOT NULL, compra_id INTEGER NOT NULL,
        amount INTEGER DEFAULT 0, method TEXT DEFAULT '', created TEXT DEFAULT '',
        PRIMARY KEY (service_id, month_key));
    CREATE TABLE IF NOT EXISTS card_payment_allocations (
        item TEXT NOT NULL, due_month TEXT NOT NULL, compra_id INTEGER NOT NULL,
        amount INTEGER DEFAULT 0, PRIMARY KEY (item, due_month, compra_id));
    ''')
    ensure_gym_rir_schema(con)
    ensure_todo_life_schema(con)
    apply_migration(con, 'v227_todo_life', 'One-shot Life activity linked to a field note')
    apply_migration(con, 'v225_gym_rir', 'Optional RIR for gym sets; historical values remain unknown')
    apply_migration(con, 'v226_gym_set_type', 'Optional work/warmup classification; historical values remain unknown')
    # V117: fecha de finalización para retirar hitos completados después de 24 horas.
    try:
        con.execute("SELECT completed_at FROM goal_checkpoints LIMIT 1")
    except Exception:
        try:
            con.execute("ALTER TABLE goal_checkpoints ADD COLUMN completed_at TEXT DEFAULT ''")
        except Exception as e:
            print('  (aviso) no se pudo añadir goal_checkpoints.completed_at:', e)


    # V118: link finished courses to their career/stage while preserving old rows.
    for column_sql in (
        "ALTER TABLE courses_done ADD COLUMN career_id INTEGER DEFAULT NULL",
        "ALTER TABLE courses_done ADD COLUMN step INTEGER DEFAULT 0",
        "ALTER TABLE courses_done ADD COLUMN platform TEXT DEFAULT 'Other'",
    ):
        try:
            con.execute(column_sql)
        except Exception:
            pass
    try:
        con.execute("UPDATE courses_done SET career_id=(SELECT c.id FROM careers c WHERE c.name=courses_done.career LIMIT 1) WHERE career_id IS NULL")
    except Exception as e:
        print('  (notice) finished-course career links could not be backfilled:', e)

    # Índices: gym_sets/abonos/payment_checks crecen indefinidamente con el uso;
    # estos evitan que las consultas se vuelvan lentas cuando haya mucho historial.
    # IF NOT EXISTS los hace seguros de correr en cada arranque, en SQLite y Postgres.
    for idx_sql in (
        'CREATE INDEX IF NOT EXISTS idx_gym_sets_date_ex ON gym_sets(date, exercise)',
        'CREATE INDEX IF NOT EXISTS idx_payment_checks_month ON payment_checks(month)',
        'CREATE INDEX IF NOT EXISTS idx_abonos_fecha ON abonos(fecha)',
        'CREATE INDEX IF NOT EXISTS idx_abonos_debt_id ON abonos(debt_id)',
        'CREATE INDEX IF NOT EXISTS idx_goal_checkpoints_goal ON goal_checkpoints(goal_id, position, id)',
        'CREATE INDEX IF NOT EXISTS idx_goal_checkpoints_completed ON goal_checkpoints(done, completed_at)',
        'CREATE INDEX IF NOT EXISTS idx_goal_logs_goal_created ON goal_logs(goal_id, created, id)',
        'CREATE INDEX IF NOT EXISTS idx_course_skills_course ON course_skills(course_id, skill_id)',
        'CREATE INDEX IF NOT EXISTS idx_courses_done_career_id ON courses_done(career_id, id)',
    ):
        try:
            con.execute(idx_sql)
        except Exception as e:
            print('  (aviso) no se pudo crear índice:', e)
    apply_migration(
        con, 'v102_foundation',
        'Backups, transactional guards and formal migration registry'
    )
    apply_migration(
        con, 'v103_performance_indexes',
        'Indexes for books, expenses, purchases and payment history',
        (
            ('CREATE INDEX IF NOT EXISTS idx_books_status_year ON books(status, read_year)', ()),
            ('CREATE INDEX IF NOT EXISTS idx_expenses_month ON expenses(month)', ()),
            ('CREATE INDEX IF NOT EXISTS idx_compras_creditor ON compras(creditor)', ()),
            ('CREATE INDEX IF NOT EXISTS idx_extra_debts_start ON extra_debts(start)', ()),
        ),
    )
    # V145: old Render databases may already have habit_recoveries with an incomplete
    # V141/V142 shape. CREATE TABLE IF NOT EXISTS does not add missing columns, so
    # harden the schema one column at a time. Duplicate-column errors are harmless.
    for column_sql in (
        "ALTER TABLE habit_recoveries ADD COLUMN habit_id INTEGER DEFAULT 0",
        "ALTER TABLE habit_recoveries ADD COLUMN original_day TEXT DEFAULT ''",
        "ALTER TABLE habit_recoveries ADD COLUMN activity TEXT DEFAULT ''",
        "ALTER TABLE habit_recoveries ADD COLUMN title TEXT DEFAULT ''",
        "ALTER TABLE habit_recoveries ADD COLUMN status TEXT DEFAULT 'pending'",
        "ALTER TABLE habit_recoveries ADD COLUMN added_to_day TEXT DEFAULT ''",
        "ALTER TABLE habit_recoveries ADD COLUMN recovered_day TEXT DEFAULT ''",
        "ALTER TABLE habit_recoveries ADD COLUMN created_at TEXT DEFAULT ''",
        "ALTER TABLE habit_recoveries ADD COLUMN updated_at TEXT DEFAULT ''",
    ):
        try:
            con.execute(column_sql)
            con.commit()
        except Exception:
            try:
                con.rollback()
            except Exception:
                pass

    # V209: custom recurring weekday selection. Empty JSON keeps legacy schedules unchanged.
    try:
        con.execute("ALTER TABLE routine_extra ADD COLUMN weekdays_json TEXT DEFAULT ''")
        con.commit()
    except Exception:
        try: con.rollback()
        except Exception: pass

    # V183: recurring custom Life activities need a real activation boundary.
    # Older rows never stored creation/effective date, which allowed a newly added
    # activity to be projected backward and create Recovery debt for days before it existed.
    try:
        con.execute("ALTER TABLE routine_extra ADD COLUMN effective_from TEXT DEFAULT ''")
        con.commit()
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
    try:
        rows = con.execute("SELECT id,weekday,day,effective_from FROM routine_extra").fetchall()
        today_key = date.today().isoformat()
        for raw in rows:
            row = dict(raw)
            if str(row.get('effective_from') or '').strip():
                continue
            rid = int(row['id'])
            explicit_day = str(row.get('day') or '').strip()[:10]
            if explicit_day:
                effective = explicit_day
            else:
                evidence = con.execute(
                    "SELECT MIN(day) AS first_day FROM routine_done WHERE activity=?",
                    (f'extra_{rid}',)
                ).fetchone()
                first_day = str((dict(evidence).get('first_day') if evidence else '') or '').strip()[:10]
                effective = first_day or today_key
            con.execute("UPDATE routine_extra SET effective_from=? WHERE id=?", (effective, rid))
        con.commit()
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass

    apply_migration(
        con, 'v145_recovery_state_repair',
        'Harden recovery schema, repair ghost marks and preserve pending/scheduled/recovered states',
        (
            ('CREATE INDEX IF NOT EXISTS idx_recovery_habit_original ON habit_recoveries(habit_id, original_day)', ()),
            ('CREATE INDEX IF NOT EXISTS idx_recovery_status_added ON habit_recoveries(status, added_to_day)', ()),
        ),
    )

    apply_migration(
        con, 'v141_pending_missions',
        'Pending Habit missions, sacred REST and recovery history',
        (
            ('CREATE INDEX IF NOT EXISTS idx_recovery_status_day ON habit_recoveries(status, original_day)', ()),
            ('CREATE INDEX IF NOT EXISTS idx_recovery_added_day ON habit_recoveries(added_to_day, status)', ()),
        ),
    )

    apply_migration(
        con, 'v161_work_foundation',
        'Isolated Work Mode foundation with roles, tickets and professional sessions',
        (
            ('CREATE INDEX IF NOT EXISTS idx_work_roles_active ON work_roles(active, code)', ()),
            ('CREATE INDEX IF NOT EXISTS idx_work_tickets_role_status ON work_tickets(role_code, status, priority)', ()),
            ('CREATE INDEX IF NOT EXISTS idx_work_sessions_day_role ON work_sessions(day, role_code)', ()),
        ),
    )
    apply_migration(
        con, 'v162_work_command_center',
        'Per-role company and sprint context for Work Command Center',
        (
            ("ALTER TABLE work_roles ADD COLUMN company TEXT DEFAULT ''", ()),
            ("ALTER TABLE work_roles ADD COLUMN sprint_name TEXT DEFAULT ''", ()),
            ("ALTER TABLE work_roles ADD COLUMN sprint_goal TEXT DEFAULT ''", ()),
            ("ALTER TABLE work_roles ADD COLUMN sprint_start TEXT DEFAULT ''", ()),
            ("ALTER TABLE work_roles ADD COLUMN sprint_end TEXT DEFAULT ''", ()),
            ("ALTER TABLE work_roles ADD COLUMN weekly_minutes INTEGER DEFAULT 180", ()),
        ),
    )
    apply_migration(
        con, 'v163_work_mission_system',
        'Complete Work missions with stakeholders, deadlines, deliverables, blockers, reviews and history',
        (
            ("ALTER TABLE work_tickets ADD COLUMN stakeholder TEXT DEFAULT ''", ()),
            ("ALTER TABLE work_tickets ADD COLUMN due_date TEXT DEFAULT ''", ()),
            ("ALTER TABLE work_tickets ADD COLUMN deliverables TEXT DEFAULT ''", ()),
            ("ALTER TABLE work_tickets ADD COLUMN blocked_reason TEXT DEFAULT ''", ()),
            ("ALTER TABLE work_tickets ADD COLUMN review_note TEXT DEFAULT ''", ()),
            ("ALTER TABLE work_tickets ADD COLUMN review_score INTEGER DEFAULT NULL", ()),
            ("CREATE INDEX IF NOT EXISTS idx_work_history_ticket ON work_ticket_history(ticket_id, created_at)", ()),
        ),
    )
    apply_migration(
        con, 'v164_work_ai_review_bridge',
        'Structured AI review imports, review rounds and correction plans for Work missions',
        (
            ("ALTER TABLE work_tickets ADD COLUMN review_round INTEGER DEFAULT 0", ()),
            ("ALTER TABLE work_tickets ADD COLUMN review_status TEXT DEFAULT ''", ()),
            ("ALTER TABLE work_tickets ADD COLUMN review_payload TEXT DEFAULT ''", ()),
            ("ALTER TABLE work_tickets ADD COLUMN correction_plan TEXT DEFAULT ''", ()),
            ("ALTER TABLE work_tickets ADD COLUMN reviewed_at TEXT DEFAULT ''", ()),
        ),
    )
    apply_migration(
        con, 'v165_work_skills_level_coach',
        'Evidence-based professional skills, readiness assessments and manual level promotion',
        (
            ("ALTER TABLE work_roles ADD COLUMN level_index INTEGER DEFAULT 0", ()),
            ("ALTER TABLE work_roles ADD COLUMN promotion_ready INTEGER DEFAULT 0", ()),
            ("CREATE TABLE IF NOT EXISTS work_skill_evidence (id INTEGER PRIMARY KEY AUTOINCREMENT, role_code TEXT NOT NULL, skill_key TEXT NOT NULL, skill_name TEXT NOT NULL, evidence_count INTEGER DEFAULT 0, approved_tickets INTEGER DEFAULT 0, score_total INTEGER DEFAULT 0, last_ticket_id INTEGER DEFAULT NULL, last_evidence_at TEXT DEFAULT '', UNIQUE(role_code, skill_key))", ()),
            ("CREATE TABLE IF NOT EXISTS work_level_assessments (id INTEGER PRIMARY KEY AUTOINCREMENT, role_code TEXT NOT NULL, from_level TEXT NOT NULL, target_level TEXT NOT NULL, status TEXT DEFAULT 'pending', readiness INTEGER DEFAULT 0, prompt_snapshot TEXT DEFAULT '', result_payload TEXT DEFAULT '', summary TEXT DEFAULT '', score INTEGER DEFAULT NULL, created_at TEXT DEFAULT '', reviewed_at TEXT DEFAULT '', promoted_at TEXT DEFAULT '')", ()),
            ("CREATE INDEX IF NOT EXISTS idx_work_skill_role ON work_skill_evidence(role_code, evidence_count)", ()),
            ("CREATE INDEX IF NOT EXISTS idx_work_assessment_role ON work_level_assessments(role_code, id)", ()),
        ),
    )
    apply_migration(
        con, 'v166_work_market_intelligence',
        'Sourced vacancy intelligence, demand signals and market-to-evidence gaps',
        (
            ("CREATE TABLE IF NOT EXISTS work_market_jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, role_code TEXT NOT NULL, title TEXT NOT NULL, company TEXT NOT NULL, location TEXT DEFAULT '', source_name TEXT DEFAULT 'LinkedIn', source_url TEXT UNIQUE NOT NULL, posted_date TEXT DEFAULT '', captured_at TEXT DEFAULT '', skills_json TEXT DEFAULT '[]', notes TEXT DEFAULT '', active INTEGER DEFAULT 1)", ()),
            ("CREATE INDEX IF NOT EXISTS idx_work_market_role_active ON work_market_jobs(role_code, active, captured_at)", ()),
        ),
    )
    apply_migration(
        con, 'v167_work_portfolio_operations',
        'Publishable portfolio projects, GitHub readiness, LinkedIn evidence and interview defense notes',
        (
            ("CREATE TABLE IF NOT EXISTS work_portfolio_projects (id INTEGER PRIMARY KEY AUTOINCREMENT, role_code TEXT NOT NULL, title TEXT NOT NULL, slug TEXT NOT NULL, summary TEXT DEFAULT '', status TEXT DEFAULT 'internal', ticket_ids_json TEXT DEFAULT '[]', checklist_json TEXT DEFAULT '{}', repo_url TEXT DEFAULT '', linkedin_url TEXT DEFAULT '', readme_text TEXT DEFAULT '', interview_notes TEXT DEFAULT '', created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '', published_at TEXT DEFAULT '', UNIQUE(role_code, slug))", ()),
            ("CREATE INDEX IF NOT EXISTS idx_work_portfolio_role_status ON work_portfolio_projects(role_code, status, updated_at)", ()),
        ),
    )
    apply_migration(
        con, 'v168_work_guided_operations',
        'Automatic sprint dates, complete starter missions and guided Work Mode actions',
        (),
    )
    now_iso = datetime.now().isoformat(timespec='seconds')
    for code, name, icon in (
        ('data', 'Data Analyst', '◫'),
        ('dev', 'Software Developer', '⌘'),
        ('cyber', 'Cyber Defense', '⌁'),
        ('ml', 'Machine Learning', '◇'),
    ):
        if not con.execute('SELECT 1 FROM work_roles WHERE code=?', (code,)).fetchone():
            con.execute(
                'INSERT INTO work_roles (code,name,icon,active,created_at,updated_at) VALUES (?,?,?,?,?,?)',
                (code, name, icon, 1 if code == 'data' else 0, now_iso, now_iso),
            )
    if not con.execute('SELECT 1 FROM work_roles WHERE active=1').fetchone():
        con.execute("UPDATE work_roles SET active=CASE WHEN code='data' THEN 1 ELSE 0 END")
    work_context_defaults = {
        'data': ('Northstar Commerce', 'DATA FOUNDATION SPRINT', 'Inspect, validate and explain business data before building dashboards.'),
        'dev': ('Arc Systems Lab', 'SAFE DELIVERY SPRINT', 'Understand the codebase, ship small changes and protect existing behavior.'),
        'cyber': ('Aegis Defense Unit', 'DEFENSIVE BASELINE SPRINT', 'Map assets, risks and evidence before proposing controls.'),
        'ml': ('Vector Research Lab', 'PROBLEM FRAMING SPRINT', 'Define measurable ML problems before training or deploying models.'),
    }
    for role_code, (company, sprint_name, sprint_goal) in work_context_defaults.items():
        con.execute(
            """UPDATE work_roles SET
               company=CASE WHEN COALESCE(company,'')='' THEN ? ELSE company END,
               sprint_name=CASE WHEN COALESCE(sprint_name,'')='' THEN ? ELSE sprint_name END,
               sprint_goal=CASE WHEN COALESCE(sprint_goal,'')='' THEN ? ELSE sprint_goal END,
               weekly_minutes=CASE WHEN COALESCE(weekly_minutes,0)<=0 THEN 180 ELSE weekly_minutes END
               WHERE code=?""",
            (company, sprint_name, sprint_goal, role_code),
        )
    sprint_start = date.today() - timedelta(days=date.today().weekday())
    sprint_end = sprint_start + timedelta(days=6)
    default_due = (date.today() + timedelta(days=7)).isoformat()
    con.execute("UPDATE work_roles SET sprint_start=? WHERE COALESCE(sprint_start,'')=''", (sprint_start.isoformat(),))
    con.execute("UPDATE work_roles SET sprint_end=? WHERE COALESCE(sprint_end,'')=''", (sprint_end.isoformat(),))
    starter_tickets = (
        ('data', 'DATA-001', 'Inspect a real business dataset', 'standby',
         'Northstar Commerce received a sales dataset before a dashboard project. Inspect its structure, fields and data-quality risks before any analysis is trusted.',
         'Laura Gómez · Commercial Analytics Manager',
         'Document dataset size and fields; identify nulls, duplicates, invalid types and suspicious values; list at least five risks; propose three stakeholder questions; preserve reproducible evidence for AI review.',
         'data_quality_report.md; SQL, Python or spreadsheet validation evidence; concise executive summary.'),
        ('dev', 'DEV-001', 'Read an unfamiliar codebase safely', 'standby',
         'Arc Systems Lab needs a safe technical map before approving changes to an unfamiliar application. Inspect architecture, dependencies and risk areas without modifying existing logic.',
         'Mateo Ruiz · Engineering Lead',
         'Map entry points, modules, data flow and dependencies; identify at least five risk areas; document safe verification steps; preserve findings for AI review.',
         'architecture_map.md; dependency inventory; risk register; verification checklist.'),
        ('cyber', 'CYBER-001', 'Build a defensive asset inventory', 'standby',
         'Aegis Defense Unit must understand a fictional company environment before proposing controls. Identify systems, accounts, data and likely attack surfaces.',
         'Sofía Torres · Security Operations Manager',
         'Inventory critical assets, owners, data sensitivity and exposure; identify likely attack surfaces; prioritize at least five risks; document assumptions.',
         'asset_inventory.csv or .md; prioritized risk list; assumptions and recommended next questions.'),
        ('ml', 'ML-001', 'Define an ML problem before modeling', 'standby',
         'Vector Research Lab received a business request that may or may not require machine learning. Frame the problem before selecting data or training a model.',
         'Daniel Vega · Applied ML Lead',
         'Define target, unit of prediction, features, baseline, success metric, constraints, leakage risks and failure costs; explain whether ML is justified.',
         'problem_framing.md; metric proposal; risk and leakage checklist; go/no-go recommendation.'),
    )
    for role_code, code, title, mission_type, description, stakeholder, acceptance, deliverables in starter_tickets:
        row = con.execute('SELECT id,stakeholder,due_date,acceptance,deliverables,description FROM work_tickets WHERE code=?', (code,)).fetchone()
        if not row:
            con.execute(
                '''INSERT INTO work_tickets
                   (role_code,code,title,status,priority,mission_type,description,acceptance,stakeholder,due_date,deliverables,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (role_code, code, title, 'ready', 'medium', mission_type, description,
                 acceptance, stakeholder, default_due, deliverables, now_iso, now_iso),
            )
        else:
            current=dict(row)
            generic_acceptance=str(current.get('acceptance') or '').strip() in ('', 'Produce a concise written result and preserve it for AI review.')
            con.execute('''UPDATE work_tickets SET
                description=CASE WHEN COALESCE(description,'')='' OR description=? THEN ? ELSE description END,
                stakeholder=CASE WHEN LOWER(TRIM(COALESCE(stakeholder,''))) IN ('', 'not assigned') THEN ? ELSE stakeholder END,
                due_date=CASE WHEN LOWER(TRIM(COALESCE(due_date,''))) IN ('', 'open') THEN ? ELSE due_date END,
                acceptance=CASE WHEN ? THEN ? ELSE acceptance END,
                deliverables=CASE WHEN COALESCE(deliverables,'')='' THEN ? ELSE deliverables END,
                updated_at=? WHERE code=?''',
                ({'data':'Review its structure, fields and data-quality risks before writing analysis.', 'dev':'Map architecture, dependencies and risk areas without modifying existing logic.', 'cyber':'Identify systems, accounts, data and likely attack surfaces in a fictional company.', 'ml':'Translate a business need into target, features, metric, constraints and failure risks.'}[role_code], description, stakeholder, default_due, 1 if generic_acceptance else 0, acceptance, deliverables, now_iso, code))

    market_seed = (
        ('data','Data Analytics','Accenture Colombia','Bogotá, Colombia','LinkedIn','https://co.linkedin.com/jobs/view/data-analytics-at-accenture-colombia-4405948925','2026-08-06',['SQL','Python','Excel','Dashboards','Data Cleaning','Data Visualization']),
        ('data','Power BI & Data Analytics Engineer','Pavago','Colombia / Remote','LinkedIn','https://co.linkedin.com/jobs/view/power-bi-data-analytics-engineer-at-pavago-4444623185','2026-08-06',['Power BI','SQL','Python','Data Modeling','APIs','Azure']),
        ('dev','Python Developer','Market baseline','Colombia','Market sample','https://www.linkedin.com/jobs/search/?keywords=python%20developer&location=Colombia','2026-08-06',['Python','APIs','PostgreSQL','Git','Testing','CI/CD']),
        ('dev','Full Stack Agentic AI Developer','Bounteous','Remote / Hybrid','LinkedIn','https://www.linkedin.com/jobs/view/full-stack-agentic-ai-developer-local-to-bethesda-maryland-at-bounteous-4418576593','2026-07-23',['Python','REST APIs','OpenAPI','JSON Schema','Testing','Security']),
        ('cyber','Cyber Security Analyst','Market baseline','Colombia','Market sample','https://www.linkedin.com/jobs/search/?keywords=cyber%20security%20analyst&location=Colombia','2026-08-06',['SIEM','EDR','Incident Response','MITRE ATT&CK','Networking','Threat Hunting']),
        ('cyber','AI & HPC Infrastructure Engineer','Accenture','Remote / Americas','LinkedIn','https://www.linkedin.com/jobs/view/ai-hpc-infrastructure-engineer-at-accenture-4436895649','2026-07-29',['DevSecOps','Python','APIs','Automation','Governance','Cloud Security']),
        ('ml','Machine Learning Engineer / MLOps','Market baseline','Colombia','Market sample','https://www.linkedin.com/jobs/search/?keywords=machine%20learning%20engineer&location=Colombia','2026-08-06',['Python','SQL','MLOps','Model Deployment','Monitoring','CI/CD']),
        ('ml','Data Engineer - AI & RAG','Scale Up Recruiting Partners','Colombia','LinkedIn','https://co.linkedin.com/jobs/view/data-engineer-%E2%80%93-ai-rag-at-scale-up-recruiting-partners-4443116032','2026-08-05',['Python','SQL','Cloud','Data Pipelines','Vector Databases','RAG']),
    )
    import json as _market_json
    for role_code,title,company,location,source_name,source_url,posted_date,skills in market_seed:
        if not con.execute('SELECT 1 FROM work_market_jobs WHERE source_url=?', (source_url,)).fetchone():
            con.execute('''INSERT INTO work_market_jobs(role_code,title,company,location,source_name,source_url,posted_date,captured_at,skills_json,notes,active)
                           VALUES(?,?,?,?,?,?,?,?,?,'Seeded from a current public vacancy or market search; verify source before relying on availability.',1)''',
                        (role_code,title,company,location,source_name,source_url,posted_date,now_iso,_market_json.dumps(skills,ensure_ascii=False)))
    con.commit()
    if first_time:
        with open(os.path.join(BASE, 'seed_data.json'), encoding='utf-8') as f:
            seed = json.load(f)
        plan = {k: seed[k] for k in
                ('months', 'salario', 'extra', 'vida', 'ahorro', 'creditors')}
        con.execute('INSERT INTO config VALUES (?,?)',
                    ('plan', json.dumps(plan, ensure_ascii=False)))
        for i, (name, initial) in enumerate(seed['debts'], 1):
            con.execute('INSERT INTO debts VALUES (?,?,?)', (i, name, initial))
        for i, h in enumerate(seed['habits'], 1):
            con.execute('INSERT INTO habits VALUES (?,?)', (i, h))
        for i, d in enumerate(seed['dreams'], 1):
            con.execute('INSERT INTO dreams (id,category,name,value) VALUES (?,?,?,?)',
                        (i, d[0], d[1], d[2]))
        for i, a in enumerate(seed['animes'], 1):
            con.execute('''INSERT INTO animes
                (id, name, score, t1, t2, t3, t4, t5, peliculas, ovas, especiales, estado)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                (i, a['name'], a['score'], a['t1'], a['t2'], a['t3'], a['t4'],
                 a['t5'], a['peliculas'], a['ovas'], a['especiales'], a['estado']))
        for i, b in enumerate(seed['books'], 1):
            con.execute('INSERT INTO books (id,title) VALUES (?,?)', (i, b))
        con.commit()
        print('✦ Base de datos creada y sembrada: lifeos.db')
    # Migración: si tu DB es vieja, agrega las deudas que falten (una sola vez)
    flag = con.execute("SELECT 1 FROM config WHERE key='debts_v2'").fetchone()
    if not flag:
        with open(os.path.join(BASE, 'seed_data.json'), encoding='utf-8') as f:
            seed = json.load(f)
        existentes = {r[0] for r in con.execute('SELECT name FROM debts')}
        for name, initial in seed['debts']:
            if name not in existentes:
                con.execute('INSERT INTO debts (name, initial) VALUES (?,?)',
                            (name, initial))
                print(f'  + deuda agregada a tu alcancía: {name}')
        con.execute("INSERT INTO config VALUES ('debts_v2','1')")
        con.commit()
    # Migración: sembrar metas una sola vez
    if not con.execute("SELECT 1 FROM config WHERE key='goals_v1'").fetchone():
        metas = [('Get developer work', 'Dec 2026', 'Pendiente', 0),
                 ('Learn Data analysis', 'Dec 2026', 'Pendiente', 0),
                 ('Learn to drive', '2027', 'Pendiente', 0),
                 ('Learn to dance', '2027', 'Pendiente', 0),
                 ('Salir de todas las deudas', 'Ene 2027', 'En proceso 🔥', 5)]
        for n, t, st, p in metas:
            con.execute('INSERT INTO goals (name, target, status, pct) VALUES (?,?,?,?)',
                        (n, t, st, p))
        con.execute("INSERT INTO config VALUES ('goals_v1','1')")
        con.commit()
    # Migración v8: episodios y estado en animes
    if not con.execute("SELECT 1 FROM config WHERE key='animes_v2'").fetchone():
        for col, tipo in [('t1', 'TEXT'), ('t2', 'TEXT'), ('t3', 'TEXT'), ('t4', 'TEXT'),
                          ('t5', 'TEXT'), ('peliculas', 'TEXT'), ('ovas', 'TEXT'),
                          ('especiales', 'TEXT'), ('estado', 'TEXT')]:
            try:
                con.execute(f"ALTER TABLE animes ADD COLUMN {col} {tipo} DEFAULT ''")
            except sqlite3.OperationalError:
                pass
        with open(os.path.join(BASE, 'seed_data.json'), encoding='utf-8') as f:
            seed = json.load(f)
        for a in seed['animes']:
            con.execute('''UPDATE animes SET t1=?, t2=?, t3=?, t4=?, t5=?,
                           peliculas=?, ovas=?, especiales=? WHERE name=?''',
                        (a['t1'], a['t2'], a['t3'], a['t4'], a['t5'],
                         a['peliculas'], a['ovas'], a['especiales'], a['name']))
        con.execute("INSERT INTO config VALUES ('animes_v2','1')")
        con.commit()
        print('  + episodios cargados en tu lista de anime')
    if not con.execute("SELECT 1 FROM config WHERE key='animes_v3'").fetchone():
        for col in ('v_t1','v_t2','v_t3','v_t4','v_t5','v_peliculas','v_ovas','v_especiales'):
            try:
                con.execute(f"ALTER TABLE animes ADD COLUMN {col} INTEGER DEFAULT 0")
            except sqlite3.OperationalError:
                pass
        con.execute("INSERT INTO config VALUES ('animes_v3','1')")
        con.commit()
        print('  + seguimiento de progreso por temporada activado')
    if not con.execute("SELECT 1 FROM config WHERE key='animes_v4'").fetchone():
        for col, tipo in [('t6','TEXT'),('t7','TEXT'),('v_t6','INTEGER'),('v_t7','INTEGER')]:
            try:
                con.execute(f"ALTER TABLE animes ADD COLUMN {col} {tipo} DEFAULT {'0' if tipo=='INTEGER' else chr(39)+chr(39)}")
            except sqlite3.OperationalError:
                pass
        con.execute("INSERT INTO config VALUES ('animes_v4','1')")
        con.commit()
        print('  + temporadas 6 y 7 disponibles')
    if not con.execute("SELECT 1 FROM config WHERE key='animes_v5'").fetchone():
        if db_layer.IS_PG:
            rows = con.execute("SELECT column_name FROM information_schema.columns WHERE table_name='animes'").fetchall()
            existing = {str((dict(r) if hasattr(r, 'keys') else {'column_name': r[0]})['column_name']) for r in rows}
        else:
            rows = con.execute("PRAGMA table_info(animes)").fetchall()
            existing = {str((dict(r) if hasattr(r, 'keys') else {'name': r[1]})['name']) for r in rows}
        for col in ('cover_url', 'external_id', 'cover_source'):
            if col not in existing:
                con.execute(f"ALTER TABLE animes ADD COLUMN {col} TEXT DEFAULT ''")
        con.execute("INSERT INTO config VALUES ('animes_v5','1')")
        con.commit()
        print('  + anime cover metadata enabled')
    # Migración v8: skincare desglosado, laptop en piezas, marca de comprado
    if not con.execute("SELECT 1 FROM config WHERE key='dreams_v2'").fetchone():
        try:
            con.execute("ALTER TABLE dreams ADD COLUMN bought INTEGER DEFAULT 0")
        except sqlite3.OperationalError:
            pass
        with open(os.path.join(BASE, 'seed_data.json'), encoding='utf-8') as f:
            seed = json.load(f)
        for nombre in seed.get('dreams_quitar', []):
            con.execute('DELETE FROM dreams WHERE name=?', (nombre,))
        for cat, nom, val in seed.get('dreams_nuevos', []):
            if not con.execute('SELECT 1 FROM dreams WHERE name=?', (nom,)).fetchone():
                con.execute('INSERT INTO dreams (category, name, value) VALUES (?,?,?)',
                            (cat, nom, val))
        con.execute("INSERT INTO config VALUES ('dreams_v2','1')")
        con.commit()
        print('  + skincare desglosado y laptop en piezas en tus sueños')
    # V197: annual acquisition targets. Legacy Wishlist items receive the next
    # calendar year once; subsequent year changes never move existing targets.
    wishlist_default_year = wishlist_calendar_year() + 1
    wishlist_year_migration = 'v197_wishlist_target_year'
    if not con.execute('SELECT 1 FROM schema_migrations WHERE version=?', (wishlist_year_migration,)).fetchone():
        if db_layer.IS_PG:
            rows = con.execute("SELECT column_name FROM information_schema.columns WHERE table_name='dreams' AND table_schema=current_schema()").fetchall()
            dream_columns = {str((dict(r) if hasattr(r, 'keys') else {'column_name': r[0]})['column_name']) for r in rows}
        else:
            rows = con.execute('PRAGMA table_info(dreams)').fetchall()
            dream_columns = {str((dict(r) if hasattr(r, 'keys') else {'name': r[1]})['name']) for r in rows}
        wishlist_statements = []
        if 'target_year' not in dream_columns:
            wishlist_statements.append((f'ALTER TABLE dreams ADD COLUMN target_year INTEGER DEFAULT {int(wishlist_default_year)}', ()))
        wishlist_statements.append((
            'UPDATE dreams SET target_year=? WHERE target_year IS NULL OR target_year<1900 OR target_year>2200',
            (wishlist_default_year,),
        ))
        apply_migration(
            con, wishlist_year_migration,
            'Add editable target year to Hunter Wishlist and assign legacy items to next calendar year',
            wishlist_statements,
        )
    if not con.execute("SELECT 1 FROM config WHERE key='life_v1'").fetchone():
        # perfil inicial de Kevin (editable luego en la pestaña Life)
        perfil = {'ingles_nivel': 'A1-A2', 'horas_dia': '3-4',
                  'data_curso': 'Google Data Analytics (Coursera)', 'data_pct': '14',
                  'foco2': 'Data',
                  'data_step': '0', 'ciber_curso': '', 'ciber_pct': '0', 'ciber_step': '0'}
        for k, v in perfil.items():
            con.execute('INSERT OR IGNORE INTO study_profile VALUES (?,?)', (k, v))
        # turnos por defecto (0=lunes..6=domingo)
        defaults = {0: '9-18', 1: '9-18', 2: '9-18', 3: '9-18', 4: '9-18',
                    5: 'libre', 6: 'descanso'}
        for wd, sh in defaults.items():
            con.execute('INSERT OR IGNORE INTO week_shifts VALUES (?,?)', (wd, sh))
        con.execute("INSERT INTO config VALUES ('life_v1','1')")
        con.commit()
        print('  + pestaña Life (rutina inteligente) activada')
    if not con.execute("SELECT 1 FROM config WHERE key='routine_habit_v1'").fetchone():
        try:
            con.execute("ALTER TABLE routine_extra ADD COLUMN habit TEXT DEFAULT ''")
        except Exception:
            pass
        con.execute("INSERT OR IGNORE INTO config VALUES ('routine_habit_v1','1')")
        con.commit()
    if not con.execute("SELECT 1 FROM config WHERE key='routine_day_v1'").fetchone():
        try:
            con.execute("ALTER TABLE routine_extra ADD COLUMN day TEXT DEFAULT ''")
        except Exception:
            pass
        con.execute("INSERT OR IGNORE INTO config VALUES ('routine_day_v1','1')")
        con.commit()
    if not con.execute("SELECT 1 FROM config WHERE key='careers_v1'").fetchone():
        con.execute("INSERT INTO careers (name, icon, step, course, pct, active) VALUES (?,?,?,?,?,?)",
                    ('Data Analytics', '📊', 0, 'Google Data Analytics (Coursera)', 14, 1))
        con.execute("INSERT INTO careers (name, icon, step, course, pct, active) VALUES (?,?,?,?,?,?)",
                    ('Cybersecurity', '🛡', 0, '', 0, 0))
        con.execute("INSERT INTO config VALUES ('careers_v1','1')")
        con.commit()
        print('  + carreras personalizables activadas')
    if not con.execute("SELECT 1 FROM config WHERE key='networth_v1'").fetchone():
        con.execute("INSERT INTO assets (name, value) VALUES (?,?)", ('Company fund savings', 0))
        con.execute("INSERT OR IGNORE INTO config VALUES ('networth_v1','1')")
        con.commit()
        print('  + net worth y diario activados')
    if not con.execute("SELECT 1 FROM config WHERE key='abono_nota_v1'").fetchone():
        try:
            con.execute("ALTER TABLE abonos ADD COLUMN nota TEXT DEFAULT ''")
        except Exception:
            pass
        con.execute("INSERT OR IGNORE INTO config VALUES ('abono_nota_v1','1')")
        con.commit()
    if not con.execute("SELECT 1 FROM config WHERE key='consolidar_estiven_v1'").fetchone():
        try:
            # buscar el Estiven del plan (tabla debts)
            estiven_plan = con.execute(
                "SELECT id FROM debts WHERE LOWER(name) LIKE 'estiven%' OR LOWER(name) LIKE 'stiven%' ORDER BY id LIMIT 1").fetchone()
            if estiven_plan:
                pid = dict(estiven_plan)['id']
                # sumar las extra_debts llamadas estiven/stiven
                extras = con.execute(
                    "SELECT id, total FROM extra_debts WHERE LOWER(name) LIKE 'estiven%' OR LOWER(name) LIKE 'stiven%'").fetchall()
                suma = sum(dict(x)['total'] for x in extras)
                if suma > 0:
                    con.execute("UPDATE debts SET initial = initial + ? WHERE id=?", (suma, pid))
                    for x in extras:
                        xid = dict(x)['id']
                        con.execute("DELETE FROM abonos WHERE nota=? OR nota LIKE ?",
                                    (f'extra:{xid}', f'extracheck:{xid}:%'))
                        con.execute("DELETE FROM extra_debts WHERE id=?", (xid,))
                    print(f'  + Estiven consolidado: +{suma} sumado al del plan')
        except Exception as e:
            print('  (aviso) no se pudo consolidar Estiven:', e)
        con.execute("INSERT OR IGNORE INTO config VALUES ('consolidar_estiven_v1','1')")
        con.commit()
    if not con.execute("SELECT 1 FROM config WHERE key='payment_checks_v2'").fetchone():
        # V155: distinguish the installment due month from the month actually paid.
        for sql in (
            "ALTER TABLE payment_checks ADD COLUMN paid_month TEXT DEFAULT ''",
            "ALTER TABLE payment_checks ADD COLUMN paid_date TEXT DEFAULT ''",
            "ALTER TABLE payment_checks ADD COLUMN valor INTEGER DEFAULT 0",
            "ALTER TABLE payment_checks ADD COLUMN debt_id INTEGER DEFAULT NULL",
            "ALTER TABLE payment_checks ADD COLUMN extra_id INTEGER DEFAULT NULL",
        ):
            try:
                con.execute(sql)
            except Exception:
                pass
        con.execute("UPDATE payment_checks SET paid_month=month WHERE paid_month IS NULL OR paid_month=''")
        con.execute("UPDATE payment_checks SET paid_date=? WHERE paid_date IS NULL OR paid_date=''", (date.today().isoformat(),))
        con.execute("INSERT OR IGNORE INTO config VALUES ('payment_checks_v2','1')")
        con.commit()

    # V193: every checked Life & services payment is a real financial transaction.
    # Store its full amount + method so human-facing history never degrades to $0,
    # and make explicit credit-card service charges use the same canonical ledger.
    if not con.execute("SELECT 1 FROM config WHERE key='payment_checks_service_trace_v193'").fetchone():
        for sql in (
            "ALTER TABLE payment_checks ADD COLUMN source_type TEXT DEFAULT ''",
            "ALTER TABLE payment_checks ADD COLUMN payment_method TEXT DEFAULT ''",
        ):
            try:
                con.execute(sql)
                con.commit()
            except Exception:
                try:
                    con.rollback()
                except Exception:
                    pass
        # Repair old service checks that were stored with valor=0.  We can safely
        # identify them by exact service name; no debt principal is changed here.
        try:
            current_key = date.today().strftime('%Y-%m')
            rows = con.execute(
                '''SELECT pc.item, pc.month, s.amount, s.method
                   FROM payment_checks pc JOIN services s ON s.name=pc.item
                   WHERE COALESCE(pc.valor,0)=0 AND pc.month=?''',
                (current_key,)
            ).fetchall()
            for row in rows:
                r = dict(row)
                con.execute(
                    '''UPDATE payment_checks SET valor=?, source_type='service', payment_method=?
                       WHERE item=? AND month=? AND COALESCE(valor,0)=0''',
                    (max(0, int(r.get('amount') or 0)), str(r.get('method') or ''),
                     r.get('item'), r.get('month'))
                )
        except Exception:
            pass
        # Existing explicit service-card charges are also payments/events the user
        # expects in history. Backfill only when the canonical check does not exist.
        try:
            links = con.execute(
                '''SELECT s.name, sc.month_key, sc.amount, sc.method, sc.created
                   FROM service_card_charges sc JOIN services s ON s.id=sc.service_id'''
            ).fetchall()
            for row in links:
                r = dict(row)
                con.execute(
                    '''INSERT OR IGNORE INTO payment_checks
                       (item, month, paid_month, paid_date, valor, debt_id, extra_id, source_type, payment_method)
                       VALUES (?,?,?,?,?,NULL,NULL,'service',?)''',
                    (r.get('name') or 'Service', r.get('month_key') or '', r.get('month_key') or '',
                     r.get('created') or date.today().isoformat(), max(0, int(r.get('amount') or 0)),
                     r.get('method') or '')
                )
        except Exception:
            pass
        con.execute("INSERT OR IGNORE INTO config VALUES ('payment_checks_service_trace_v193','1')")
        con.commit()

    if not con.execute("SELECT 1 FROM config WHERE key='extra_due_v1'").fetchone():
        try:
            con.execute("ALTER TABLE extra_debts ADD COLUMN due_date TEXT DEFAULT ''")
        except Exception:
            pass
        con.execute("INSERT OR IGNORE INTO config VALUES ('extra_due_v1','1')")
        con.commit()
    if not con.execute("SELECT 1 FROM config WHERE key='piggy_goal_v1'").fetchone():
        try:
            con.execute("ALTER TABLE piggy ADD COLUMN goal INTEGER DEFAULT 0")
        except Exception:
            pass
        con.execute("INSERT OR IGNORE INTO config VALUES ('piggy_goal_v1','1')")
        con.commit()
    if not con.execute("SELECT 1 FROM config WHERE key='tech_typo_v1'").fetchone():
        try:
            con.execute("UPDATE dreams SET category='Technology' WHERE category='Tecnology'")
            print('  + categoría "Tecnology" corregida a "Technology"')
        except Exception:
            pass
        con.execute("INSERT OR IGNORE INTO config VALUES ('tech_typo_v1','1')")
        con.commit()
    if not con.execute("SELECT 1 FROM config WHERE key='eat_clean_v1'").fetchone():
        try:
            con.execute("UPDATE habits SET name='Eat clean (no junk food)' WHERE name='Healthy eating'")
            print('  + hábito "Healthy eating" -> "Eat clean (no junk food)"')
        except Exception:
            pass
        con.execute("INSERT OR IGNORE INTO config VALUES ('eat_clean_v1','1')")
        con.commit()
    if not con.execute("SELECT 1 FROM config WHERE key='career_bank_v1'").fetchone():
        try:
            con.execute("ALTER TABLE careers ADD COLUMN bank INTEGER DEFAULT 0")
        except Exception:
            pass
        con.execute("INSERT OR IGNORE INTO config VALUES ('career_bank_v1','1')")
        con.commit()

    # V120: migrate the single legacy course slot into the multi-course system once.
    try:
        if not con.execute("SELECT 1 FROM config WHERE key='career_courses_v120'").fetchone():
            for row in con.execute("SELECT id, step, course, pct FROM careers WHERE TRIM(COALESCE(course,''))<>''").fetchall():
                item = dict(row)
                exists = con.execute(
                    'SELECT 1 FROM career_courses WHERE career_id=? AND step=? AND LOWER(title)=LOWER(?)',
                    (item['id'], item.get('step') or 0, item.get('course') or '')
                ).fetchone()
                if not exists:
                    con.execute(
                        '''INSERT INTO career_courses
                           (career_id,step,title,platform,pct,created_at,updated_at)
                           VALUES (?,?,?,?,?,?,?)''',
                        (item['id'], max(0, min(3, int(item.get('step') or 0))),
                         item.get('course') or '', 'Other', max(0, min(100, int(item.get('pct') or 0))),
                         datetime.now().isoformat(timespec='seconds'), datetime.now().isoformat(timespec='seconds'))
                    )
            con.execute("INSERT OR REPLACE INTO config (key,value) VALUES ('career_courses_v120','1')")
            con.commit()
    except Exception as e:
        print('  (warning) career course migration deferred:', e)
        try:
            con.rollback()
        except Exception:
            pass

    if not con.execute("SELECT 1 FROM config WHERE key='career_goal_link_v1'").fetchone():
        try:
            con.execute("ALTER TABLE careers ADD COLUMN goal_id INTEGER DEFAULT NULL")
        except Exception:
            pass
        try:
            # enlazar retroactivamente carreras existentes con su meta correspondiente
            # (por nombre "Learn X" o palabras clave), solo si hay una coincidencia única y clara
            careers_rows = [dict(r) for r in con.execute('SELECT * FROM careers').fetchall()]
            goals_rows = [dict(r) for r in con.execute('SELECT * FROM goals').fetchall()]
            for car in careers_rows:
                if car.get('goal_id'):
                    continue
                name_l = (car['name'] or '').lower()
                candidates = [g for g in goals_rows if
                              ('learn ' + name_l) in (g['name'] or '').lower()
                              or name_l in (g['name'] or '').lower()
                              or (re.search(r'ingl|english', name_l) and re.search(r'ingl|english', (g['name'] or '').lower()))
                              or (re.search(r'data|anal[íi]tic|datos', name_l) and re.search(r'data|anal[íi]tic|datos', (g['name'] or '').lower()))
                              or (re.search(r'ciber|cyber|security', name_l) and re.search(r'ciber|cyber|security', (g['name'] or '').lower()))]
                if len(candidates) == 1:
                    con.execute('UPDATE careers SET goal_id=? WHERE id=?', (candidates[0]['id'], car['id']))
                    print(f"  + carrera \"{car['name']}\" enlazada a meta \"{candidates[0]['name']}\"")
        except Exception:
            pass
        con.execute("INSERT OR IGNORE INTO config VALUES ('career_goal_link_v1','1')")
        con.commit()
    if not con.execute("SELECT 1 FROM config WHERE key='gym_baseline_v1'").fetchone():
        try:
            row = con.execute("SELECT value FROM study_profile WHERE key='gym_data'").fetchone()
            g = json.loads(dict(row)['value']) if row else {}
            if not g.get('baseline'):
                g['baseline'] = {'date': g.get('start') or date.today().isoformat(),
                                  'weight': 77, 'waist': 92, 'chest': 100, 'arm': 32, 'hip': 96, 'thigh': 49}
                if not g.get('start'):
                    g['start'] = g['baseline']['date']
                con.execute("INSERT OR REPLACE INTO study_profile VALUES ('gym_data', ?)", (json.dumps(g),))
                print('  + medidas iniciales de gym registradas como punto de partida')
        except Exception:
            pass
        con.execute("INSERT OR IGNORE INTO config VALUES ('gym_baseline_v1','1')")
        con.commit()
    if not con.execute("SELECT 1 FROM config WHERE key='detalle_abonado_fijo_v1'").fetchone():
        try:
            con.execute("ALTER TABLE detalle_items ADD COLUMN abonado_fijo INTEGER DEFAULT 0")
        except Exception:
            pass   # ya existe (BD nueva creada con la columna): sin problema
        con.execute("INSERT OR IGNORE INTO config VALUES ('detalle_abonado_fijo_v1','1')")
        con.commit()
    if not con.execute("SELECT 1 FROM config WHERE key='shopping_history_v1'").fetchone():
        for col, decl in (('bought_at', "TEXT DEFAULT ''"), ('cost', 'INTEGER DEFAULT 0'), ('method', "TEXT DEFAULT ''")):
            try:
                con.execute(f"ALTER TABLE shopping ADD COLUMN {col} {decl}")
            except Exception:
                pass
        con.execute("INSERT OR IGNORE INTO config VALUES ('shopping_history_v1','1')")
        con.commit()
    # V169: links Shopping purchases with their expense and optional installment purchase.
    if not con.execute("SELECT 1 FROM config WHERE key='shopping_finance_links_v1'").fetchone():
        for col, decl in (('expense_id', 'INTEGER DEFAULT NULL'), ('compra_id', 'INTEGER DEFAULT NULL')):
            try:
                con.execute(f"ALTER TABLE shopping ADD COLUMN {col} {decl}")
            except Exception:
                pass
        con.execute("INSERT OR IGNORE INTO config VALUES ('shopping_finance_links_v1','1')")
        con.commit()
    # V170 hotfix: repair partially-applied legacy Shopping finance schemas.
    if not con.execute("SELECT 1 FROM config WHERE key='shopping_finance_schema_repair_v170'").fetchone():
        for col, decl in (
            ('bought_at', "TEXT DEFAULT ''"), ('cost', 'INTEGER DEFAULT 0'),
            ('method', "TEXT DEFAULT ''"), ('expense_id', 'INTEGER DEFAULT NULL'),
            ('compra_id', 'INTEGER DEFAULT NULL')):
            try:
                con.execute(f"ALTER TABLE shopping ADD COLUMN {col} {decl}")
                con.commit()
            except Exception:
                try:
                    con.rollback()
                except Exception:
                    pass
        con.execute("INSERT OR IGNORE INTO config VALUES ('shopping_finance_schema_repair_v170','1')")
        con.commit()
    # V171: unify recurring card charges and monthly card payment allocations.
    if not con.execute("SELECT 1 FROM config WHERE key='card_balance_sync_v171'").fetchone():
        for table, col, decl in (
            ('services', 'card_charge_from', "TEXT DEFAULT ''"),
            ('compras', 'source_type', "TEXT DEFAULT ''"),
            ('compras', 'source_id', 'INTEGER DEFAULT NULL'),
            ('compras', 'source_month', "TEXT DEFAULT ''"),
        ('compras', 'refinance_baseline', 'INTEGER DEFAULT 0'),
        ('detalle_items', 'check_offset', 'INTEGER DEFAULT 0')):
            try:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                con.commit()
            except Exception:
                try: con.rollback()
                except Exception: pass
        con.execute('''CREATE TABLE IF NOT EXISTS service_card_charges (
            service_id INTEGER NOT NULL, month_key TEXT NOT NULL, compra_id INTEGER NOT NULL,
            amount INTEGER DEFAULT 0, method TEXT DEFAULT '', created TEXT DEFAULT '',
            PRIMARY KEY (service_id, month_key))''')
        con.execute('''CREATE TABLE IF NOT EXISTS card_payment_allocations (
            item TEXT NOT NULL, due_month TEXT NOT NULL, compra_id INTEGER NOT NULL,
            amount INTEGER DEFAULT 0, PRIMARY KEY (item, due_month, compra_id))''')
        # Existing recurring card services begin tracking from the upgrade month, never retroactively.
        current_key = date.today().strftime('%Y-%m')
        con.execute("UPDATE services SET card_charge_from=? WHERE COALESCE(card_charge_from,'')=''", (current_key,))
        con.execute("INSERT OR IGNORE INTO config VALUES ('card_balance_sync_v171','1')")
        con.commit()
    if not con.execute("SELECT 1 FROM config WHERE key='routine_scheduled_v1'").fetchone():
        try:
            con.execute("ALTER TABLE routine_extra ADD COLUMN scheduled INTEGER DEFAULT 0")
        except Exception:
            pass
        con.execute("INSERT OR IGNORE INTO config VALUES ('routine_scheduled_v1','1')")
        con.commit()
    if not con.execute("SELECT 1 FROM config WHERE key='abono_parcial_v1'").fetchone():
        for tabla in ('compras', 'extra_debts'):
            try:
                con.execute(f"ALTER TABLE {tabla} ADD COLUMN abonado INTEGER DEFAULT 0")
            except Exception:
                pass
        con.execute("INSERT OR IGNORE INTO config VALUES ('abono_parcial_v1','1')")
        con.commit()
    if not con.execute("SELECT 1 FROM config WHERE key='detalle_start_v1'").fetchone():
        try:
            con.execute("ALTER TABLE detalle_items ADD COLUMN start_month INTEGER DEFAULT -1")
        except Exception:
            pass
        con.execute("INSERT OR IGNORE INTO config VALUES ('detalle_start_v1','1')")
        con.commit()
    if not con.execute("SELECT 1 FROM config WHERE key='books_read_year_v1'").fetchone():
        try:
            con.execute("ALTER TABLE books ADD COLUMN read_year INTEGER DEFAULT 0")
        except Exception:
            pass
        con.execute("INSERT OR IGNORE INTO config VALUES ('books_read_year_v1','1')")
    if not con.execute("SELECT 1 FROM config WHERE key='books_library_v137'").fetchone():
        for column, definition in (
            ('author', "TEXT DEFAULT ''"), ('category', "TEXT DEFAULT 'General Knowledge'"),
            ('subcategory', "TEXT DEFAULT ''"), ('cover_url', "TEXT DEFAULT ''"),
            ('external_id', "TEXT DEFAULT ''"), ('cover_source', "TEXT DEFAULT ''")):
            try:
                con.execute(f'ALTER TABLE books ADD COLUMN {column} {definition}')
            except Exception:
                pass
        con.execute("INSERT OR IGNORE INTO config VALUES ('books_library_v137','1')")
        con.commit()
        print('  + Hunter Library activada')

    # ── FIX abonos viejos "atrapados": cuando abonado_fijo cubre cuotas completas pero
    #    'pagadas' no avanzó (bug anterior). Convierte esos abonos en cuotas pagadas y crea
    #    el abono al jefe, para que salgan pagados y le peguen al boss. Idempotente por clave. ──
    if not con.execute("SELECT 1 FROM config WHERE key='detalle_abono_migra_v1'").fetchone():
        GRUPO_TO_DEBT = {'Tarjeta DV': 'Tarjeta DV — Jefe Final'}
        for it in con.execute("SELECT * FROM detalle_items WHERE abonado_fijo>0 AND total>0 AND cuota>0").fetchall():
            it = dict(it)
            cuota = it['cuota']; total = it['total']; pagadas = it['pagadas'] or 0
            abon = it['abonado_fijo'] or 0
            if cuota <= 0:
                continue
            cuotasCubiertas = min(abon // cuota, total - pagadas)
            if cuotasCubiertas >= 1:
                sobrante = abon - cuotasCubiertas * cuota
                nuevasPagadas = pagadas + cuotasCubiertas
                if nuevasPagadas >= total:
                    con.execute("UPDATE detalle_items SET pagadas=?, abonado_fijo=0 WHERE id=?", (total, it['id']))
                else:
                    con.execute("UPDATE detalle_items SET pagadas=?, abonado_fijo=? WHERE id=?",
                                (nuevasPagadas, sobrante, it['id']))
                # abono al jefe por lo que cubrió cuotas (para el boss/historial), si no existía ya
                jefe_name = GRUPO_TO_DEBT.get(it['grupo'], it['grupo'])
                jefe = con.execute("SELECT id FROM debts WHERE name=?", (jefe_name,)).fetchone()
                if jefe:
                    jid = dict(jefe)['id']
                    ya = con.execute("SELECT 1 FROM abonos WHERE nota=?", (f"detalle:{it['id']}",)).fetchone()
                    if not ya:
                        con.execute("INSERT INTO abonos (debt_id, fecha, valor, nota) VALUES (?,?,?,?)",
                                    (jid, date.today().isoformat(), cuotasCubiertas * cuota, f"detalle:{it['id']}"))
        con.execute("INSERT OR IGNORE INTO config VALUES ('detalle_abono_migra_v1','1')")
        con.commit()
        print('  + abonos parciales viejos convertidos a cuotas pagadas')
    # ════════════════════════════════════════════════════════════════
    # ARQUITECTURA v2: Single Source of Truth (debts_v2 + payments)
    # Estas tablas conviven con las viejas durante la transición (Fase 1).
    # NO se borra nada viejo aquí: solo se CONSTRUYE el modelo nuevo en paralelo.
    # ════════════════════════════════════════════════════════════════
    con.execute('''CREATE TABLE IF NOT EXISTS debts_v2 (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        nombre TEXT, grupo TEXT, tipo TEXT DEFAULT 'cuotas',
        valor_total INTEGER DEFAULT 0, num_cuotas INTEGER DEFAULT 0,
        cuota INTEGER DEFAULT 0, mes_inicio INTEGER DEFAULT -1,
        nomina INTEGER DEFAULT 0, activa INTEGER DEFAULT 1,
        origen TEXT DEFAULT '', origen_id INTEGER DEFAULT 0)''')
    con.execute('''CREATE TABLE IF NOT EXISTS payments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        debt_id INTEGER, mes TEXT DEFAULT '', monto INTEGER DEFAULT 0,
        tipo TEXT DEFAULT 'cuota', fecha TEXT DEFAULT '', nota TEXT DEFAULT '',
        FOREIGN KEY(debt_id) REFERENCES debts_v2(id))''')
    con.commit()
    if not con.execute("SELECT 1 FROM config WHERE key='detalle_v1'").fetchone():
        with open(os.path.join(BASE, 'seed_data.json'), encoding='utf-8') as f:
            _sd = json.load(f)
        orden = 0
        for grupo, items in _sd.get('detalle', {}).items():
            for it in items:
                nombre = it[0]
                cuota = it[1] if len(it) > 1 and it[1] is not None else 0
                pagadas = it[2] if len(it) > 2 and it[2] is not None else 0
                total = it[3] if len(it) > 3 and it[3] is not None else 0
                fijo = it[4] if len(it) > 4 and it[4] is not None else 0
                con.execute('''INSERT INTO detalle_items (grupo, nombre, cuota, pagadas, total, fijo, orden)
                               VALUES (?,?,?,?,?,?,?)''',
                            (grupo, nombre, cuota, pagadas, total, fijo, orden))
                orden += 1
        con.execute("INSERT OR IGNORE INTO config VALUES ('detalle_v1','1')")
        con.commit()
        print('  + desglose de deudas migrado a tabla editable')
    if not con.execute("SELECT 1 FROM config WHERE key='shopping_v1'").fetchone():
        items = [
            ('Eye drops', 1), ('Cloe (my cat) 🐱', 3), ('Black pants', 1),
            ('Gym clothes', 1), ('Deodorant', 1), ('Clean the mirror', 1),
        ]
        for nm, sl in items:
            con.execute('INSERT INTO shopping (name, slots, done, created) VALUES (?,?,?,?)',
                        (nm, sl, 0, date.today().isoformat()))
        con.execute("INSERT OR IGNORE INTO config VALUES ('shopping_v1','1')")
        con.commit()
        print('  + lista de compras activada')
    if not con.execute("SELECT 1 FROM config WHERE key='fund_v1'").fetchone():
        fondo = [
            ('Ahorros permanentes', 36000, 'Monthly', '2026-05-30', 320198),
            ('Aportes sociales', 144000, 'Monthly', '2026-05-30', 1218960),
            ('Revalorización aportes', 0, '', '2026-04-30', 510),
        ]
        for f in fondo:
            con.execute('INSERT INTO fund (name, quota, frequency, last_deposit, saved) VALUES (?,?,?,?,?)', f)
        con.execute("INSERT OR IGNORE INTO config VALUES ('fund_v1','1')")
        con.commit()
        print('  + fondo de empresa activado')
    if not con.execute("SELECT 1 FROM config WHERE key='services_v1'").fetchone():
        with open(os.path.join(BASE, 'seed_data.json'), encoding='utf-8') as f:
            seed = json.load(f)
        for s in seed.get('servicios', []):
            nombre = s[0]
            monto = s[1] if len(s) > 1 else 0
            metodo = s[2] if len(s) > 2 and s[2] not in ('—', '', None) else 'Efectivo'
            payday = s[3] if len(s) > 3 else ''
            con.execute('INSERT INTO services (name, amount, method, payday) VALUES (?,?,?,?)',
                        (nombre, monto, metodo, payday))
        con.execute("INSERT OR IGNORE INTO config VALUES ('services_v1','1')")
        con.commit()
        print('  + servicios editables activados')
    # Migración V119: fecha de finalización para retirar To-do completados al día siguiente.
    if not con.execute("SELECT 1 FROM config WHERE key='todos_completed_at_v1'").fetchone():
        try:
            con.execute("ALTER TABLE todos ADD COLUMN completed_at TEXT DEFAULT ''")
        except Exception:
            pass
        # Los completados previos reciben la fecha de hoy para no desaparecer al actualizar.
        con.execute("UPDATE todos SET completed_at=? WHERE done=1 AND (completed_at IS NULL OR completed_at='')",
                    (date.today().isoformat(),))
        con.execute("INSERT OR IGNORE INTO config VALUES ('todos_completed_at_v1','1')")
        con.commit()
        print('  + ciclo diario de To-do activado')

    # ── CONSOLIDACIÓN v2 (al final: todas las tablas viejas ya están pobladas) ──
    # Reconstruye debts_v2 + payments desde las 5 fuentes viejas, preservando exacto.
    # Idempotente: se re-ejecuta cada arranque durante la transición (Fase 1-2).
    _add_corpecol_viajes(con)
    _consolidar_v2(con)
    con.commit()
    print('  + modelo financiero v2 consolidado (Single Source of Truth)')
    # Postgres: resincronizar contadores SERIAL para que los INSERT nuevos no choquen
    if db_layer.IS_PG and hasattr(con, 'fix_sequences'):
        con.fix_sequences()
    con.close()


# Datos de referencia (servicios con fechas y desglose de deudas)
with open(os.path.join(BASE, 'seed_data.json'), encoding='utf-8') as _f:
    _SEED = json.load(_f)
SERVICIOS = _SEED.get('servicios', [])
DETALLE = _SEED.get('detalle', {})


def _detalle_actual(d):
    """Reconstruye el desglose desde la tabla editable, con el formato
    [nombre,cuota,pagadas,total,fijo,id,abonado_fijo,start_month]."""
    out = {}
    rows = d.execute('SELECT * FROM detalle_items ORDER BY orden, id').fetchall()
    for r in rows:
        r = dict(r)
        out.setdefault(r['grupo'], []).append(
            [r['nombre'], r['cuota'],
             r['pagadas'] if r['total'] else None,
             r['total'] if r['total'] else None,
             r['fijo'], r['id'], r.get('abonado_fijo', 0) or 0,
             r.get('start_month', -1) if r.get('start_month') is not None else -1,
             r.get('check_offset', 0) or 0])
    return out


# ---------------------- API ----------------------

@app.get('/')
def index():
    return render_template('index.html', version=VERSION)


ENGLISH_LEVELS = ('A1', 'A2', 'B1', 'B2', 'C1', 'C2')
ENGLISH_SKILLS = ('Listening', 'Reading', 'Speaking', 'Writing')


def _english_mastery(d):
    pf = {r['key']: r['value'] for r in d.execute("SELECT key,value FROM study_profile WHERE key IN ('english_assessments_v211','english_legacy_level_v211','eng_real_level')")}
    try:
        rows = json.loads(pf.get('english_assessments_v211', '[]'))
    except (ValueError, TypeError):
        rows = []
    if not isinstance(rows, list):
        rows = []
    legacy = pf.get('english_legacy_level_v211', pf.get('eng_real_level', ''))
    baseline = min(3, ENGLISH_LEVELS.index(legacy)) if legacy in ENGLISH_LEVELS else 0
    full = []
    for row in rows:
        if not isinstance(row, dict) or row.get('kind') != 'external':
            continue
        skills = row.get('skills', {})
        if isinstance(skills, dict) and all(skills.get(k) in ENGLISH_LEVELS for k in ENGLISH_SKILLS):
            full.append(min(ENGLISH_LEVELS.index(skills[k]) for k in ENGLISH_SKILLS))
    demonstrated = max(full) if full else None
    # Legacy placement is provisional; only a full external result can conquer C1.
    rank = min(4, demonstrated if demonstrated is not None else baseline)
    return rank, demonstrated, rows


def _english_profile_put(d, key, value):
    d.execute('INSERT INTO study_profile (key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, value))


def _sync_metas_carreras(d):
    """Sincroniza el % de cada meta de Goals con el progreso de su carrera.
    Prioriza el enlace explícito (careers.goal_id); si no existe, lo busca por
    palabras clave y lo deja enlazado para la próxima vez (sin ambigüedad futura).
    Blindada: si algo falla, no tumba la app."""
    try:
        import re as _re
        stop = {'learn', 'get', 'to', 'the', 'a', 'my', 'of', 'and', 'analytics', 'analysis'}
        def keys(name):
            name = (name or '').lower()
            ws = set(w for w in _re.sub(r'[^a-záéíóúñ ]', ' ', name).split() if w and w not in stop)
            if _re.search(r'data|anal[íi]t|analy', name): ws.add('data')
            if _re.search(r'cyber|ciber|secur', name): ws.add('cyber')
            if _re.search(r'ingl|english', name): ws.add('english')
            return ws
        careers = [dict(r) for r in d.execute('SELECT * FROM careers').fetchall()]
        goals = [dict(r) for r in d.execute('SELECT * FROM goals').fetchall()]
        for c in careers:
            career_name = str(c.get('name') or '')
            step = min(max(int(c.get('step') or 0), 0), 4)

            is_english = bool(_re.search(r'ingl|english', career_name, _re.IGNORECASE))
            if is_english:
                prog = _english_mastery(d)[0] * 25
            else:
                # Regular V120 careers advance only through explicitly conquered stages.
                # Course percentages remain independent evidence and never add extra progress.
                prog = min(max(int(c.get('bank') or 0), step * 25), 100)

            best = None
            if c.get('goal_id'):
                best = next((g for g in goals if g['id'] == c['goal_id']), None)
            if not best:
                ck = keys(c.get('name'))
                bestscore = 0
                for g in goals:
                    score = len(ck & keys(g.get('name')))
                    if score > bestscore:
                        bestscore = score; best = g
                if best and bestscore > 0:
                    d.execute('UPDATE careers SET goal_id=? WHERE id=?', (best['id'], c['id']))
            if not best:
                continue
            if is_english:
                status = 'Lograda 🏆' if prog == 100 else 'En proceso 🔥'
                if (best.get('pct') or 0) != prog or best.get('status') != status:
                    d.execute('UPDATE goals SET pct=?, status=? WHERE id=?', (prog, status, best['id']))
            elif (best.get('pct') or 0) != prog:
                d.execute('UPDATE goals SET pct=? WHERE id=?', (prog, best['id']))
                estado = best.get('status')
                if prog >= 100 and estado != 'Lograda 🏆':
                    d.execute("UPDATE goals SET status=? WHERE id=?", ('Lograda 🏆', best['id']))
                elif prog > 0 and estado == 'Pendiente':
                    d.execute("UPDATE goals SET status=? WHERE id=?", ('En proceso 🔥', best['id']))
        d.commit()
    except Exception as e:
        print('  (aviso) no se pudo sincronizar metas-carreras:', e)
        try:
            d.rollback()
        except Exception:
            pass


def _sync_carrera_ingles(d):
    """V211: only evidence drives mastery; never write practice or habit history."""
    try:
        eng = d.execute("SELECT * FROM careers WHERE LOWER(name) LIKE '%ingl%' OR LOWER(name) LIKE '%english%'").fetchone()
        if not eng:
            return
        eng = dict(eng)
        rank, demonstrated, rows = _english_mastery(d)
        if not d.execute("SELECT 1 FROM study_profile WHERE key='english_legacy_level_v211'").fetchone():
            d.execute("INSERT INTO study_profile (key,value) SELECT 'english_legacy_level_v211', COALESCE((SELECT value FROM study_profile WHERE key='eng_real_level'),'') ON CONFLICT(key) DO NOTHING")
        if eng.get('step') != rank or (eng.get('pct') or 0) != 0 or (eng.get('bank') or 0) != rank * 25:
            d.execute('UPDATE careers SET step=?, pct=0, bank=? WHERE id=?', (rank, rank * 25, eng['id']))
        d.commit()

    except Exception as e:
        print('  (aviso) no se pudo sincronizar carrera inglés:', e)
        try:
            d.rollback()
        except Exception:
            pass


def _aplicar_aportes_fondo(d):
    """Suma automáticamente el aporte mensual de cada concepto del fondo de empresa.
    El aporte cae el día 30. Si han pasado uno o más días 30 desde el último depósito
    registrado, suma la cuota por cada mes pendiente y actualiza la fecha."""
    try:
        from datetime import date as _date
        hoy = _date.today()
        for f in d.execute('SELECT * FROM fund').fetchall():
            f = dict(f)
            quota = f.get('quota') or 0
            if quota <= 0 or (f.get('frequency') or '').lower() not in ('monthly', 'mensual'):
                continue
            last = f.get('last_deposit') or ''
            try:
                y, m, dd = [int(x) for x in last.split('-')]
                last_d = _date(y, m, dd)
            except Exception:
                continue
            # contar cuántos "día 30" han pasado entre last_d y hoy
            meses = 0
            cur_y, cur_m = last_d.year, last_d.month
            while True:
                # siguiente fecha de aporte: el día 28-30 del mes siguiente al último
                cur_m += 1
                if cur_m > 12:
                    cur_m = 1; cur_y += 1
                import calendar
                diap = min(30, calendar.monthrange(cur_y, cur_m)[1])
                prox = _date(cur_y, cur_m, diap)
                if prox <= hoy:
                    meses += 1
                else:
                    break
                if meses > 60:
                    break
            if meses > 0:
                nuevo_saved = (f.get('saved') or 0) + quota * meses
                import calendar
                diap = min(30, calendar.monthrange(cur_y if cur_m != 1 else cur_y, cur_m)[1])
                # fecha del último aporte aplicado
                ly, lm = last_d.year, last_d.month
                for _ in range(meses):
                    lm += 1
                    if lm > 12:
                        lm = 1; ly += 1
                ld = min(30, calendar.monthrange(ly, lm)[1])
                nueva_fecha = f"{ly:04d}-{lm:02d}-{ld:02d}"
                d.execute('UPDATE fund SET saved=?, last_deposit=? WHERE id=?',
                          (nuevo_saved, nueva_fecha, f['id']))
        d.commit()



    except Exception as e:
        print('  (aviso) no se pudo aplicar aportes del fondo:', e)
        try:
            d.rollback()
        except Exception:
            pass

@app.get('/api/v2check')
def v2check():
    """DIAGNÓSTICO (no cambia nada visible): compara el motor VIEJO vs el motor v2
    sobre la base de datos REAL, para validar equivalencia antes de conmutar.
    Devuelve HTML legible en el navegador: /api/v2check"""
    d = db()
    CRED_TO_DEBT = {'Tarjeta DV': 'Tarjeta DV — Jefe Final', 'Joseph (cuota)': 'Joseph'}

    # ── SALDO VIEJO por grupo (como lo calcula renderDesglose en app.js) ──
    def saldo_viejo_grupo(grupo):
        s = 0
        for it in d.execute("SELECT * FROM detalle_items WHERE grupo=?", (grupo,)).fetchall():
            it = dict(it)
            if (it['total'] or 0) > 0 and (it['cuota'] or 0) > 0:
                trans = it['pagadas'] or 0
                s += max(it['cuota'] * (it['total'] - trans) - (it['abonado_fijo'] or 0), 0)
            else:
                s += max((it['fijo'] or 0) - (it['abonado_fijo'] or 0), 0)
        return s

    # ── SALDO V2 por grupo (Σ por deuda de max(valor_total - pagos, 0)) ──
    def saldo_v2_grupo(grupo):
        s = 0
        for db2 in d.execute("SELECT * FROM debts_v2 WHERE grupo=?", (grupo,)).fetchall():
            db2 = dict(db2)
            r = d.execute("SELECT COALESCE(SUM(monto),0) s FROM payments WHERE debt_id=?", (db2['id'],)).fetchone()
            s += max(db2['valor_total'] - dict(r)['s'], 0)   # una deuda nunca resta por debajo de 0
        return s

    grupos = sorted(set(dict(r)['grupo'] for r in d.execute("SELECT DISTINCT grupo FROM detalle_items").fetchall()))
    filas = []
    tot_v = tot_2 = 0
    for g in grupos:
        sv = saldo_viejo_grupo(g); s2 = saldo_v2_grupo(g)
        tot_v += sv; tot_2 += s2
        ok = '✅' if sv == s2 else f'❌ dif {s2 - sv:,}'
        filas.append(f"<tr><td>{g}</td><td style='text-align:right'>${sv:,}</td>"
                     f"<td style='text-align:right'>${s2:,}</td><td>{ok}</td></tr>")

    # extra_debts (deudas registradas) — no están en detalle, se listan aparte
    extra_rows = []
    for ed in d.execute("SELECT * FROM extra_debts").fetchall():
        ed = dict(ed)
        pgv = d.execute("SELECT COALESCE(SUM(valor),0) s FROM abonos WHERE nota=? OR nota LIKE ?",
                        (f"extra:{ed['id']}", f"extracheck:{ed['id']}:%")).fetchone()
        pagado = dict(pgv)['s'] + (ed.get('abonado') or 0)
        saldo_v = max((ed['total'] or 0) - pagado, 0)
        db2 = d.execute("SELECT id FROM debts_v2 WHERE origen='extra' AND origen_id=?", (ed['id'],)).fetchone()
        s2 = 0
        if db2:
            db2 = dict(db2)
            r = d.execute("SELECT COALESCE(SUM(monto),0) s FROM payments WHERE debt_id=?", (db2['id'],)).fetchone()
            vt = d.execute("SELECT valor_total FROM debts_v2 WHERE id=?", (db2['id'],)).fetchone()
            s2 = max(dict(vt)['valor_total'] - dict(r)['s'], 0)
        tot_v += saldo_v; tot_2 += s2
        ok = '✅' if saldo_v == s2 else f'❌ dif {s2 - saldo_v:,}'
        extra_rows.append(f"<tr><td>☠ {ed['name']}</td><td style='text-align:right'>${saldo_v:,}</td>"
                          f"<td style='text-align:right'>${s2:,}</td><td>{ok}</td></tr>")

    total_ok = '✅ CUADRAN' if tot_v == tot_2 else f'❌ diferencia ${tot_2 - tot_v:,}'
    n_deudas_v2 = dict(d.execute("SELECT COUNT(*) c FROM debts_v2").fetchone())['c']
    n_pagos_v2 = dict(d.execute("SELECT COUNT(*) c FROM payments").fetchone())['c']

    # ── DRILL-DOWN: para cada grupo con ❌, mostrar sus líneas viejas y sus deudas v2 con pagos ──
    grupos_mal = [g for g in grupos if saldo_viejo_grupo(g) != saldo_v2_grupo(g)]
    drill = ''
    for g in grupos_mal:
        drill += f"<h2>🔎 {g}</h2>"
        # lado viejo: líneas del detalle
        drill += "<b style='color:#9aa;font-size:.85rem'>Detalle viejo (línea: cuota×restantes − abonado_fijo)</b><table>"
        for it in d.execute("SELECT * FROM detalle_items WHERE grupo=? ORDER BY orden,id", (g,)).fetchall():
            it = dict(it)
            if (it['total'] or 0) > 0 and (it['cuota'] or 0) > 0:
                trans = it['pagadas'] or 0
                sv_l = max(it['cuota'] * (it['total'] - trans) - (it['abonado_fijo'] or 0), 0)
                desc = f"cuota ${it['cuota']:,} × ({it['total']}−{trans} pagadas) − abonado ${it['abonado_fijo'] or 0:,}"
            else:
                sv_l = max((it['fijo'] or 0) - (it['abonado_fijo'] or 0), 0)
                desc = f"fijo ${it['fijo'] or 0:,} − abonado ${it['abonado_fijo'] or 0:,}"
            drill += f"<tr><td>{it['nombre']}</td><td style='color:#9aa;font-size:.8rem'>{desc}</td><td style='text-align:right'>${sv_l:,}</td></tr>"
        drill += "</table>"
        # lado v2: deudas y sus pagos
        drill += "<b style='color:#9aa;font-size:.85rem'>Deudas v2 (valor_total − Σpagos)</b><table>"
        for db2 in d.execute("SELECT * FROM debts_v2 WHERE grupo=? ORDER BY id", (g,)).fetchall():
            db2 = dict(db2)
            pagos = [dict(p) for p in d.execute("SELECT monto,tipo,nota FROM payments WHERE debt_id=?", (db2['id'],)).fetchall()]
            sp = sum(p['monto'] for p in pagos)
            sv_l = db2['valor_total'] - sp
            pgtxt = ' + '.join(f"${p['monto']:,}({p['tipo']}/{p['nota']})" for p in pagos) or '—'
            drill += (f"<tr><td>{db2['nombre']}<br><span style='color:#9aa;font-size:.75rem'>{db2['origen']} · pagos: {pgtxt}</span></td>"
                      f"<td style='text-align:right'>${sv_l:,}</td></tr>")
        drill += "</table>"

    html = f"""<!doctype html><html><head><meta charset=utf-8>
    <title>v2 check</title><style>
    body{{font-family:system-ui;background:#0f1115;color:#e6e6e6;padding:24px;max-width:820px;margin:auto}}
    table{{width:100%;border-collapse:collapse;margin:10px 0}}
    td,th{{padding:7px 9px;border-bottom:1px solid #262a33;vertical-align:top}}
    th{{text-align:left;color:#9aa}}
    h1{{font-size:1.3rem}} h2{{font-size:1rem;color:#cbd;margin-top:22px}}
    .big{{font-size:1.15rem;font-weight:800}} .ok{{color:#34d399}} .bad{{color:#f87171}}
    code{{background:#1a1d24;padding:2px 6px;border-radius:5px}}
    </style></head><body>
    <h1>🔍 Diagnóstico motor v2 vs viejo</h1>
    <p>Comparación sobre <b>tu base de datos real</b>. Si todo sale ✅, el motor nuevo
    deriva exactamente los mismos saldos que ves hoy.</p>
    <p>Modelo v2: <code>{n_deudas_v2}</code> deudas · <code>{n_pagos_v2}</code> pagos registrados.</p>
    <h2>Saldo por grupo (desglose)</h2>
    <table><tr><th>Grupo</th><th style='text-align:right'>Viejo</th>
    <th style='text-align:right'>v2</th><th>¿Igual?</th></tr>
    {''.join(filas)}
    {('<tr><td colspan=4 style="color:#9aa;padding-top:14px">Deudas registradas</td></tr>' + ''.join(extra_rows)) if extra_rows else ''}
    </table>
    <h2>Total</h2>
    <p class=big>Viejo: <b>${tot_v:,}</b> &nbsp;·&nbsp; v2: <b>${tot_2:,}</b></p>
    <p class="big {'ok' if tot_v==tot_2 else 'bad'}">{total_ok}</p>
    {('<hr style="border-color:#262a33;margin:24px 0"><h1>Detalle de los grupos que NO cuadran</h1>' + drill) if drill else ''}
    <p style='color:#9aa;font-size:.85rem;margin-top:20px'>Este endpoint es solo lectura y no modifica nada.
    El sistema que usas sigue siendo el viejo; v2 corre en paralelo.</p>
    </body></html>"""
    return html


def cleanup_completed_goal_checkpoints():
    """Retira hitos completados hace más de 24 horas, como máximo una vez al día."""
    global _last_checkpoint_cleanup_day
    today = date.today().isoformat()
    if _last_checkpoint_cleanup_day == today:
        return
    cutoff = (datetime.now() - timedelta(days=CHECKPOINT_RETENTION_DAYS)).isoformat(timespec='seconds')
    d = db()
    # Los hitos completados antes de V117 no tenían completed_at; usamos su fecha de creación.
    d.execute(
        "UPDATE goal_checkpoints SET completed_at=created WHERE done=1 AND (completed_at='' OR completed_at IS NULL)"
    )
    d.execute(
        "DELETE FROM goal_checkpoints WHERE done=1 AND completed_at<>'' AND completed_at<?",
        (cutoff,),
    )
    d.commit()
    _last_checkpoint_cleanup_day = today


@app.get('/api/state')
def state():
    cleanup_completed_goal_checkpoints()
    d = db()
    # V226: repair gym schema before finance operations, never mid-transaction.
    try:
        d.execute('SELECT rir, set_type FROM gym_sets LIMIT 0')
    except Exception:
        d.rollback()
        ensure_gym_rir_schema(d)
    # V199: repair Wishlist planning columns before Wishlist is serialized.
    ensure_wishlist_target_year_schema(d)
    # V202: legacy Skincare normalization is best-effort. It must never block
    # the complete application state if an older production schema is partial.
    try:
        _ensure_skincare_unclaimed(d)
    except Exception:
        try:
            d.rollback()
        except Exception:
            pass
        logger.exception('V202: Skincare normalization skipped during /api/state')
    # V194: /api/state must be resilient to partially-applied production migrations.
    # Ensure the columns read below exist before selecting them.
    _ensure_card_balance_schema(d)
    # V225: retry the one-time payroll registration even if startup was deferred.
    try:
        _add_corpecol_viajes(d)
    except Exception:
        d.rollback()
        logger.exception('V225: Corpecol Viajes registration deferred; will retry on next state load')
    month = request.args.get('month', date.today().strftime('%Y-%m'))
    plan = json.loads(d.execute(
        "SELECT value FROM config WHERE key='plan'").fetchone()['value'])
    # V188: a recurring service configured with a credit card is only a payment
    # preference. A new month starts clean; the real card purchase is created only
    # when the user explicitly marks that service for that month.
    _cleanup_v188_auto_service_card_charges(d)
    _reconcile_legacy_card_checks_v171(d)
    debts = [dict(r) for r in d.execute(
        '''SELECT de.id, de.name, de.initial,
                  COALESCE(SUM(a.valor),0) AS abonado
           FROM debts de LEFT JOIN abonos a ON a.debt_id = de.id
           GROUP BY de.id ORDER BY de.initial DESC''')]
    # abonos a deudas principales (con debt_id) + abonos a deudas registradas (nota extra/extracheck)
    abonos_core = [dict(r) for r in d.execute(
        '''SELECT a.id, a.fecha, a.valor, de.name FROM abonos a
           JOIN debts de ON de.id = a.debt_id
           ORDER BY a.id DESC LIMIT 30''')]
    abonos_extra = []
    for r in d.execute(
        '''SELECT a.id, a.fecha, a.valor, a.nota FROM abonos a
           WHERE a.debt_id IS NULL AND a.nota != '' ORDER BY a.id DESC LIMIT 30''').fetchall():
        r = dict(r)
        # extraer el nombre según el tipo de nota
        nota = r['nota'] or ''
        nombre = '?'
        if nota.startswith('compra:'):
            # nota = compra:ID:Concepto  -> ataque a una compra a cuotas (ej. Internet)
            partes = nota.split(':', 2)
            nombre = partes[2] if len(partes) > 2 else 'Compra'
        else:
            ed_id = None
            if nota.startswith('extra:'):
                ed_id = nota.split(':')[1]
            elif nota.startswith('extracheck:'):
                ed_id = nota.split(':')[1]
            if ed_id:
                row = d.execute('SELECT name FROM extra_debts WHERE id=?', (int(ed_id),)).fetchone()
                if row:
                    nombre = dict(row)['name']
        abonos_extra.append({'id': r['id'], 'fecha': r['fecha'], 'valor': r['valor'], 'name': nombre})
    abonos = sorted(abonos_core + abonos_extra, key=lambda a: a['id'], reverse=True)[:30]

    # V192: Canonical "Historial de ataques". A monthly checklist payment can be
    # split internally between purchase allocations and the legacy/base principal.
    # The user nevertheless made ONE payment, whose full amount lives in
    # payment_checks.valor. Never expose only the residual base `abono` as if it
    # were the whole payment (e.g. ADDI 541,312 split into purchases + 221,579 base).
    # Manual attacks remain sourced from `abonos`; check-generated residual rows are
    # excluded to avoid duplicate/partial history entries.
    attack_history = []
    raw_attacks = d.execute(
        '''SELECT a.id, a.fecha, a.valor, a.nota, de.name AS debt_name
           FROM abonos a
           LEFT JOIN debts de ON de.id = a.debt_id
           ORDER BY a.id DESC'''
    ).fetchall()
    for raw in raw_attacks:
        a = dict(raw)
        nota = str(a.get('nota') or '')
        if nota.startswith('check:') or nota.startswith('extracheck:'):
            continue
        name = a.get('debt_name') or '?'
        if nota.startswith('compra:'):
            parts = nota.split(':', 2)
            name = parts[2] if len(parts) > 2 else 'Compra'
        elif nota.startswith('extra:'):
            parts = nota.split(':', 1)
            if len(parts) > 1:
                try:
                    er = d.execute('SELECT name FROM extra_debts WHERE id=?', (int(parts[1]),)).fetchone()
                    if er:
                        name = dict(er)['name']
                except (TypeError, ValueError):
                    pass
        attack_history.append({
            'kind': 'abono', 'id': a['id'], 'fecha': a.get('fecha') or '',
            'valor': int(a.get('valor') or 0), 'name': name
        })

    for raw in d.execute(
        '''SELECT item, month, COALESCE(paid_month, month) AS paid_month,
                  COALESCE(paid_date, '') AS paid_date, COALESCE(valor,0) AS valor,
                  COALESCE(source_type,'') AS source_type, COALESCE(payment_method,'') AS payment_method
           FROM payment_checks'''
    ).fetchall():
        r = dict(raw)
        # A zero-value row is state metadata, not a financial attack. V193 repairs
        # legacy service rows above; any unrelated $0 marker must not pollute history.
        if int(r.get('valor') or 0) <= 0:
            continue
        attack_history.append({
            'kind': 'check', 'id': f"check:{r['item']}:{r['month']}",
            'fecha': r.get('paid_date') or '', 'valor': int(r.get('valor') or 0),
            'name': r.get('item') or '?', 'item': r.get('item') or '',
            'month': r.get('month') or '', 'paid_month': r.get('paid_month') or r.get('month') or '',
            'source_type': r.get('source_type') or '', 'payment_method': r.get('payment_method') or ''
        })

    # ISO dates sort lexicographically. Keep a deterministic tie-breaker and the same
    # compact history size used by the previous UI.
    attack_history.sort(key=lambda x: (str(x.get('fecha') or ''), str(x.get('id') or '')), reverse=True)
    attack_history = attack_history[:30]
    habits = [dict(r) for r in d.execute('SELECT * FROM habits')]
    gym_sets = [dict(r) for r in d.execute('SELECT * FROM gym_sets ORDER BY date, id')]
    # Return the complete mark history. The frontend filters the visible month, while
    # streaks, Gym totals and achievements must continue across month boundaries.
    marks = [f"{r['habit_id']}|{r['day']}" for r in d.execute(
        "SELECT habit_id, day FROM habit_marks ORDER BY day, habit_id")]
    habit_recoveries = [dict(r) for r in d.execute(
        "SELECT * FROM habit_recoveries ORDER BY original_day DESC, id DESC")]
    history = [dict(r) for r in d.execute(
        'SELECT * FROM months_history ORDER BY label')]
    dreams = [dict(r) for r in d.execute(
        'SELECT * FROM dreams ORDER BY value DESC')]
    animes = [dict(r) for r in d.execute(
        'SELECT * FROM animes ORDER BY score DESC NULLS LAST, name')]
    books = [dict(r) for r in d.execute('SELECT * FROM books')]
    _ensure_card_balance_schema(d)
    compras = [dict(r) for r in d.execute('SELECT * FROM compras ORDER BY id DESC')]
    _sync_carrera_ingles(d)
    _sync_metas_carreras(d)
    goals = [dict(r) for r in d.execute('SELECT * FROM goals')]
    goal_checkpoints = [dict(r) for r in d.execute(
        'SELECT * FROM goal_checkpoints ORDER BY goal_id, position, id')]
    goal_logs = [dict(r) for r in d.execute(
        'SELECT * FROM goal_logs ORDER BY created DESC, id DESC')]
    goal_strategy = [dict(r) for r in d.execute('SELECT * FROM goal_strategy')]
    achievement_unlocks = [dict(r) for r in d.execute('SELECT * FROM achievement_unlocks ORDER BY unlocked_at DESC')]
    shifts = {r['weekday']: r['shift'] for r in d.execute('SELECT * FROM week_shifts')}
    life_shift_prepare_state(d)
    profile = {r['key']: r['value'] for r in d.execute('SELECT * FROM study_profile')}
    rdone = [f"{r['day']}|{r['activity']}" for r in d.execute('SELECT day, activity FROM routine_done')]
    careers = [dict(r) for r in d.execute('SELECT * FROM careers')]
    career_courses = [dict(r) for r in d.execute(
        'SELECT * FROM career_courses ORDER BY career_id, step, id')]
    courses_done = [dict(r) for r in d.execute('SELECT * FROM courses_done ORDER BY id DESC')]
    skills = [dict(r) for r in d.execute('SELECT * FROM skills ORDER BY name')]
    course_skills = [dict(r) for r in d.execute('SELECT * FROM course_skills ORDER BY course_id, skill_id')]
    routine_hidden = [f"{r['weekday']}|{r['akey']}" for r in d.execute('SELECT weekday, akey FROM routine_hidden')]
    routine_hidden_day = [f"{r['day']}|{r['akey']}" for r in d.execute('SELECT day, akey FROM routine_hidden_day')]
    journal = [dict(r) for r in d.execute('SELECT * FROM journal ORDER BY day DESC, id DESC')]
    assets = [dict(r) for r in d.execute('SELECT * FROM assets')]
    expenses = [dict(r) for r in d.execute('SELECT * FROM expenses ORDER BY id DESC')]
    month_income = {r['month']: r['income'] for r in d.execute('SELECT * FROM month_income')}
    services = [dict(r) for r in d.execute('SELECT * FROM services ORDER BY id')]
    _aplicar_aportes_fondo(d)
    fund = [dict(r) for r in d.execute('SELECT * FROM fund ORDER BY id')]
    piggy = [dict(r) for r in d.execute('SELECT * FROM piggy ORDER BY id')]
    piggy_moves = [dict(r) for r in d.execute('SELECT * FROM piggy_moves ORDER BY id DESC')]
    # V200: repair persisted manual order. V202 intentionally does not run the
    # V201 Wishlist-link ALTER TABLE during state loading: the link is ensured
    # lazily by Shopping create/complete/undo routes, where it is actually needed.
    _ensure_shopping_order_schema(d)
    shopping = [dict(r) for r in d.execute('SELECT * FROM shopping ORDER BY sort_order, id')]
    # V119: una sola limpieza por día. Los To-do marcados ayer o antes se retiran;
    # los completados hoy permanecen visibles y tachados durante el resto del día.
    today_iso = todo_life_today()
    todo_cleanup = d.execute("SELECT value FROM config WHERE key='todo_cleanup_day'").fetchone()
    last_cleanup = dict(todo_cleanup).get('value', '') if todo_cleanup else ''
    if last_cleanup != today_iso:
        # Detach retired note IDs but keep the one-shot activity and its history.
        # Negative extra IDs are unique tombstones, never live notebook IDs.
        d.execute("UPDATE routine_extra SET todo_id=-id WHERE todo_id IN (SELECT id FROM todos WHERE done=1 AND completed_at<>'' AND completed_at<?)", (today_iso,))
        d.execute("DELETE FROM todos WHERE done=1 AND completed_at<>'' AND completed_at<?", (today_iso,))
        d.execute("INSERT OR REPLACE INTO config (key,value) VALUES ('todo_cleanup_day',?)", (today_iso,))
        d.commit()
    routine_extra = [dict(r) for r in d.execute('SELECT * FROM routine_extra')]
    todos = [dict(r) for r in d.execute('SELECT * FROM todos ORDER BY done, id DESC')]
    extra_debts = [dict(r) for r in d.execute('SELECT * FROM extra_debts')]
    # 'abonado' de una deuda registrada = abono guardado en su columna (checks nuevos + abonos parciales)
    #  MÁS abonos históricos registrados en la tabla 'abonos' (compatibilidad con datos viejos).
    # V114: se consulta el historial una sola vez para evitar una consulta adicional por cada deuda.
    historicos_extra = {}
    for row in d.execute("""
        SELECT nota, COALESCE(SUM(valor), 0) AS ab
        FROM abonos
        WHERE nota LIKE ? OR nota LIKE ?
        GROUP BY nota
    """, ('extra:%', 'extracheck:%')):
        item = dict(row)
        nota = str(item.get('nota') or '')
        partes = nota.split(':')
        if len(partes) < 2:
            continue
        try:
            extra_id = int(partes[1])
        except (TypeError, ValueError):
            continue
        historicos_extra[extra_id] = historicos_extra.get(extra_id, 0) + (item.get('ab') or 0)
    for ed in extra_debts:
        ed['abonado'] = (ed.get('abonado') or 0) + historicos_extra.get(ed['id'], 0)
    core = [x[0] for x in _SEED['debts']]
    finance_cards = _finance_card_snapshots(d)
    return jsonify(dict(version=VERSION, core_debts=core, finance_cards=finance_cards, compras=compras, goals=goals, goal_checkpoints=goal_checkpoints, goal_logs=goal_logs, goal_strategy=goal_strategy, achievement_unlocks=achievement_unlocks, extra_debts=extra_debts, shifts=shifts, profile=profile, rdone=rdone, careers=careers, career_courses=career_courses, courses_done=courses_done, skills=skills, course_skills=course_skills, routine_extra=routine_extra, routine_hidden=routine_hidden, routine_hidden_day=routine_hidden_day, journal=journal, assets=assets, expenses=expenses, month_income=month_income, plan=plan, debts=debts, abonos=abonos, attack_history=attack_history, habits=habits, habit_recoveries=habit_recoveries,
                        marks=marks, history=history, dreams=dreams,
                        animes=animes, books=books, gym_sets=gym_sets,
                        servicios=services, fund=fund, piggy=piggy, piggy_moves=piggy_moves, shopping=shopping, todos=todos, detalle=_detalle_actual(d),
                        checks=[f"{r['item']}|{r['month']}" for r in d.execute(
                            'SELECT item, month FROM payment_checks')],
                        payment_check_records=[dict(r) for r in d.execute(
                            "SELECT item, month, COALESCE(paid_month, month) AS paid_month, "
                            "COALESCE(paid_date, '') AS paid_date, COALESCE(valor,0) AS valor, "
                            "debt_id, extra_id, COALESCE(source_type,'') AS source_type, COALESCE(payment_method,'') AS payment_method FROM payment_checks ORDER BY paid_date, item")],
                        today=date.today().isoformat()))



WORK_LEVELS = ('Foundation', 'Junior', 'Professional', 'Advanced')


def _work_skill_key(name):
    import re
    text = str(name or '').strip().lower()
    aliases = {
        'postgresql': 'sql', 'advanced sql': 'sql', 'sql avanzado': 'sql',
        'python programming': 'python', 'pandas python': 'python',
        'powerbi': 'power-bi', 'power bi': 'power-bi',
        'git/github': 'git', 'github': 'git',
        'cyber security': 'cybersecurity', 'security': 'cybersecurity',
        'machine learning': 'machine-learning', 'ml': 'machine-learning',
    }
    if text in aliases:
        return aliases[text]
    return re.sub(r'[^a-z0-9]+', '-', text).strip('-')[:80] or 'general'


def _work_readiness(con, role_code):
    approved = con.execute(
        "SELECT COUNT(*) AS n, COALESCE(AVG(review_score),0) AS avg_score FROM work_tickets WHERE role_code=? AND status='done' AND review_status='approved'",
        (role_code,),
    ).fetchone()
    approved_n = int(dict(approved).get('n') or 0)
    avg_score = float(dict(approved).get('avg_score') or 0)
    skill_n = int(con.execute(
        'SELECT COUNT(*) AS n FROM work_skill_evidence WHERE role_code=? AND approved_tickets>0',
        (role_code,),
    ).fetchone()['n'] or 0)
    mission_points = min(50, approved_n * 10)
    breadth_points = min(30, skill_n * 5)
    quality_points = min(20, round(avg_score * .2)) if approved_n else 0
    return min(100, mission_points + breadth_points + quality_points)


def _work_next_level(level_index):
    idx = max(0, min(len(WORK_LEVELS)-1, int(level_index or 0)))
    return WORK_LEVELS[min(len(WORK_LEVELS)-1, idx + 1)]


@app.get('/api/work/state')
def work_state():
    d = db()
    roles = [dict(r) for r in d.execute('SELECT * FROM work_roles ORDER BY id')]
    for role in roles:
        role['readiness'] = _work_readiness(d, role['code'])
        role['next_level'] = _work_next_level(role.get('level_index', 0))
    tickets = [dict(r) for r in d.execute('SELECT * FROM work_tickets ORDER BY id DESC')]
    sessions = [dict(r) for r in d.execute('SELECT * FROM work_sessions ORDER BY day DESC, id DESC LIMIT 100')]
    history = [dict(r) for r in d.execute('SELECT * FROM work_ticket_history ORDER BY id DESC LIMIT 250')]
    skills = [dict(r) for r in d.execute('SELECT * FROM work_skill_evidence ORDER BY role_code, approved_tickets DESC, evidence_count DESC, skill_name')]
    assessments = [dict(r) for r in d.execute('SELECT * FROM work_level_assessments ORDER BY id DESC LIMIT 50')]
    market_jobs = [dict(r) for r in d.execute('SELECT * FROM work_market_jobs WHERE active=1 ORDER BY captured_at DESC, id DESC LIMIT 200')]
    portfolio_projects = [dict(r) for r in d.execute('SELECT * FROM work_portfolio_projects ORDER BY updated_at DESC, id DESC LIMIT 100')]
    shifts = {r['weekday']: r['shift'] for r in d.execute('SELECT * FROM week_shifts')}
    return jsonify(dict(roles=roles, tickets=tickets, sessions=sessions, history=history, skills=skills, assessments=assessments, market_jobs=market_jobs, portfolio_projects=portfolio_projects, shifts=shifts, today=date.today().isoformat()))


@app.post('/api/work/role')
def work_role():
    code = str((request.json or {}).get('code') or '').strip().lower()
    with transaction() as con:
        if not con.execute('SELECT 1 FROM work_roles WHERE code=?', (code,)).fetchone():
            return jsonify(error='Professional role not found'), 404
        con.execute('UPDATE work_roles SET active=0')
        con.execute('UPDATE work_roles SET active=1, updated_at=? WHERE code=?',
                    (datetime.now().isoformat(timespec='seconds'), code))
    return jsonify(ok=True, active=code)


@app.post('/api/work/command')
def work_command():
    j = request.json or {}
    code = str(j.get('code') or '').strip().lower()
    company = str(j.get('company') or '').strip()[:100]
    sprint_name = str(j.get('sprint_name') or '').strip()[:100]
    sprint_goal = str(j.get('sprint_goal') or '').strip()[:500]
    sprint_start = str(j.get('sprint_start') or '').strip()[:10]
    sprint_end = str(j.get('sprint_end') or '').strip()[:10]
    try:
        weekly_minutes = max(30, min(2400, int(j.get('weekly_minutes') or 180)))
    except (TypeError, ValueError):
        return jsonify(error='Invalid weekly target'), 400
    if not company or not sprint_name or not sprint_goal:
        return jsonify(error='Company, sprint name and sprint goal are required'), 400
    if sprint_start and sprint_end and sprint_end < sprint_start:
        return jsonify(error='Sprint end cannot be before sprint start'), 400
    with transaction() as con:
        if not con.execute('SELECT 1 FROM work_roles WHERE code=?', (code,)).fetchone():
            return jsonify(error='Professional role not found'), 404
        con.execute(
            '''UPDATE work_roles SET company=?, sprint_name=?, sprint_goal=?, sprint_start=?,
               sprint_end=?, weekly_minutes=?, updated_at=? WHERE code=?''',
            (company, sprint_name, sprint_goal, sprint_start, sprint_end, weekly_minutes,
             datetime.now().isoformat(timespec='seconds'), code),
        )
    return jsonify(ok=True)


@app.post('/api/work/ticket/status')
def work_ticket_status():
    j = request.json or {}
    try:
        ticket_id = int(j.get('ticket_id'))
    except (TypeError, ValueError):
        return jsonify(error='Invalid ticket'), 400
    role_code = str(j.get('role_code') or '').strip().lower()
    status = str(j.get('status') or '').strip().lower()
    if status not in ('backlog', 'ready', 'in_progress', 'review', 'done'):
        return jsonify(error='Invalid ticket status'), 400
    with transaction() as con:
        ticket = con.execute('SELECT role_code,status FROM work_tickets WHERE id=?', (ticket_id,)).fetchone()
        if not ticket:
            return jsonify(error='Ticket not found'), 404
        if dict(ticket)['role_code'] != role_code:
            return jsonify(error='Ticket does not belong to the active role'), 400
        previous = dict(ticket).get('status', '') if 'status' in dict(ticket) else con.execute('SELECT status FROM work_tickets WHERE id=?', (ticket_id,)).fetchone()[0]
        now = datetime.now().isoformat(timespec='seconds')
        con.execute("UPDATE work_tickets SET status=?, blocked_reason=CASE WHEN ?='blocked' THEN blocked_reason ELSE '' END, updated_at=? WHERE id=?",
                    (status, status, now, ticket_id))
        con.execute('INSERT INTO work_ticket_history(ticket_id,role_code,event_type,from_status,to_status,note,created_at) VALUES(?,?,?,?,?,?,?)',
                    (ticket_id, role_code, 'status', previous, status, '', now))
    return jsonify(ok=True)


@app.post('/api/work/ticket')
def work_ticket_save():
    j = request.json or {}
    role_code = str(j.get('role_code') or '').strip().lower()
    title = str(j.get('title') or '').strip()[:140]
    description = str(j.get('description') or '').strip()[:1200]
    acceptance = str(j.get('acceptance') or '').strip()[:1200]
    deliverables = str(j.get('deliverables') or '').strip()[:1200]
    stakeholder = str(j.get('stakeholder') or '').strip()[:120]
    due_date = str(j.get('due_date') or '').strip()[:10]
    priority = str(j.get('priority') or 'medium').strip().lower()
    mission_type = str(j.get('mission_type') or 'standby').strip().lower()
    if not title or not description or not acceptance or not deliverables:
        return jsonify(error='Title, context, acceptance criteria and deliverables are required'), 400
    if priority not in ('low','medium','high','critical') or mission_type not in ('standby','focus'):
        return jsonify(error='Invalid mission configuration'), 400
    now = datetime.now().isoformat(timespec='seconds')
    with transaction() as con:
        if not con.execute('SELECT 1 FROM work_roles WHERE code=?', (role_code,)).fetchone():
            return jsonify(error='Professional role not found'), 404
        ticket_id = j.get('ticket_id')
        if ticket_id:
            try: ticket_id = int(ticket_id)
            except (TypeError, ValueError): return jsonify(error='Invalid ticket'), 400
            row = con.execute('SELECT role_code FROM work_tickets WHERE id=?', (ticket_id,)).fetchone()
            if not row or dict(row)['role_code'] != role_code:
                return jsonify(error='Ticket does not belong to the active role'), 400
            con.execute('''UPDATE work_tickets SET title=?,priority=?,mission_type=?,description=?,acceptance=?,stakeholder=?,due_date=?,deliverables=?,updated_at=? WHERE id=?''',
                        (title,priority,mission_type,description,acceptance,stakeholder,due_date,deliverables,now,ticket_id))
            event='edited'
        else:
            prefix={'data':'DATA','dev':'DEV','cyber':'CYBER','ml':'ML'}.get(role_code, role_code.upper())
            rows=con.execute('SELECT code FROM work_tickets WHERE role_code=?', (role_code,)).fetchall()
            nums=[]
            for row in rows:
                try: nums.append(int(dict(row)['code'].split('-')[-1]))
                except Exception: pass
            code=f'{prefix}-{max(nums or [0])+1:03d}'
            cur=con.execute('''INSERT INTO work_tickets(role_code,code,title,status,priority,mission_type,description,acceptance,stakeholder,due_date,deliverables,created_at,updated_at) VALUES(?,?,?,'backlog',?,?,?,?,?,?,?,?,?)''',
                            (role_code,code,title,priority,mission_type,description,acceptance,stakeholder,due_date,deliverables,now,now))
            ticket_id=cur.lastrowid
            event='created'
        con.execute('INSERT INTO work_ticket_history(ticket_id,role_code,event_type,note,created_at) VALUES(?,?,?,?,?)',
                    (ticket_id,role_code,event,'Mission definition saved',now))
    return jsonify(ok=True,ticket_id=ticket_id)


@app.post('/api/work/ticket/block')
def work_ticket_block():
    j=request.json or {}
    try: ticket_id=int(j.get('ticket_id'))
    except (TypeError,ValueError): return jsonify(error='Invalid ticket'),400
    role_code=str(j.get('role_code') or '').strip().lower()
    reason=str(j.get('reason') or '').strip()[:700]
    if not reason: return jsonify(error='A blocker reason is required'),400
    now=datetime.now().isoformat(timespec='seconds')
    with transaction() as con:
        row=con.execute('SELECT role_code,status FROM work_tickets WHERE id=?',(ticket_id,)).fetchone()
        if not row or dict(row)['role_code']!=role_code: return jsonify(error='Ticket not found for active role'),404
        previous=dict(row)['status']
        con.execute("UPDATE work_tickets SET status='blocked',blocked_reason=?,updated_at=? WHERE id=?",(reason,now,ticket_id))
        con.execute('INSERT INTO work_ticket_history(ticket_id,role_code,event_type,from_status,to_status,note,created_at) VALUES(?,?,?,?,?,?,?)',(ticket_id,role_code,'blocked',previous,'blocked',reason,now))
    return jsonify(ok=True)


@app.post('/api/work/ticket/review')
def work_ticket_review():
    j=request.json or {}
    try:
        ticket_id=int(j.get('ticket_id')); score=max(0,min(100,int(j.get('score'))))
    except (TypeError,ValueError): return jsonify(error='Invalid ticket or score'),400
    role_code=str(j.get('role_code') or '').strip().lower()
    decision=str(j.get('decision') or '').strip().lower()
    note=str(j.get('note') or '').strip()[:1500]
    if decision not in ('changes_requested','approved') or not note:
        return jsonify(error='Decision and review note are required'),400
    target='done' if decision=='approved' else 'in_progress'
    now=datetime.now().isoformat(timespec='seconds')
    with transaction() as con:
        row=con.execute('SELECT role_code,status FROM work_tickets WHERE id=?',(ticket_id,)).fetchone()
        if not row or dict(row)['role_code']!=role_code: return jsonify(error='Ticket not found for active role'),404
        previous=dict(row)['status']
        con.execute('UPDATE work_tickets SET status=?,review_note=?,review_score=?,blocked_reason=\'\',updated_at=? WHERE id=?',(target,note,score,now,ticket_id))
        con.execute('INSERT INTO work_ticket_history(ticket_id,role_code,event_type,from_status,to_status,note,score,created_at) VALUES(?,?,?,?,?,?,?,?)',(ticket_id,role_code,decision,previous,target,note,score,now))
    return jsonify(ok=True,status=target)


@app.post('/api/work/ticket/review/import')
def work_ticket_review_import():
    j = request.json or {}
    try:
        ticket_id = int(j.get('ticket_id'))
        score = max(0, min(100, int(j.get('score'))))
    except (TypeError, ValueError):
        return jsonify(error='Invalid ticket or score'), 400
    role_code = str(j.get('role_code') or '').strip().lower()
    decision = str(j.get('decision') or '').strip().lower()
    summary = str(j.get('summary') or '').strip()[:1800]
    if decision not in ('changes_requested', 'approved') or not summary:
        return jsonify(error='Decision and review summary are required'), 400

    def clean_list(value, limit=20, item_limit=500):
        if not isinstance(value, list):
            return []
        out = []
        for item in value[:limit]:
            text = str(item or '').strip()[:item_limit]
            if text:
                out.append(text)
        return out

    strengths = clean_list(j.get('strengths'), 12, 400)
    required_changes = clean_list(j.get('required_changes'), 20, 700)
    skills = clean_list(j.get('skills_demonstrated'), 20, 180)
    questions = clean_list(j.get('questions'), 12, 500)
    issues_raw = j.get('issues') if isinstance(j.get('issues'), list) else []
    issues = []
    for item in issues_raw[:20]:
        if not isinstance(item, dict):
            continue
        finding = str(item.get('finding') or '').strip()[:700]
        required_change = str(item.get('required_change') or '').strip()[:700]
        if not finding and not required_change:
            continue
        issues.append({
            'severity': str(item.get('severity') or 'medium').strip().lower()[:20],
            'area': str(item.get('area') or 'general').strip()[:120],
            'finding': finding,
            'required_change': required_change,
        })
    if decision == 'changes_requested' and not (required_changes or issues):
        return jsonify(error='Requested changes must include at least one correction'), 400

    payload = {
        'decision': decision, 'score': score, 'summary': summary,
        'strengths': strengths, 'issues': issues,
        'required_changes': required_changes, 'skills_demonstrated': skills,
        'questions': questions,
    }
    correction_items = list(required_changes)
    for issue in issues:
        if issue.get('required_change'):
            correction_items.append(issue['required_change'])
    correction_items = list(dict.fromkeys(correction_items))[:30]
    target = 'done' if decision == 'approved' else 'in_progress'
    now = datetime.now().isoformat(timespec='seconds')
    import json as _json
    with transaction() as con:
        row = con.execute('SELECT role_code,status,COALESCE(review_round,0) AS review_round FROM work_tickets WHERE id=?', (ticket_id,)).fetchone()
        if not row or dict(row)['role_code'] != role_code:
            return jsonify(error='Ticket not found for active role'), 404
        previous = dict(row)['status']
        review_round = int(dict(row).get('review_round') or 0) + 1
        con.execute(
            '''UPDATE work_tickets SET status=?, review_note=?, review_score=?, review_round=?,
               review_status=?, review_payload=?, correction_plan=?, reviewed_at=?, blocked_reason='', updated_at=?
               WHERE id=?''',
            (target, summary, score, review_round, decision,
             _json.dumps(payload, ensure_ascii=False),
             _json.dumps(correction_items, ensure_ascii=False), now, now, ticket_id),
        )
        if decision == 'approved':
            for skill_name in skills:
                skill_key = _work_skill_key(skill_name)
                existing = con.execute('SELECT id FROM work_skill_evidence WHERE role_code=? AND skill_key=?', (role_code, skill_key)).fetchone()
                if existing:
                    con.execute('''UPDATE work_skill_evidence SET skill_name=?, evidence_count=evidence_count+1,
                                   approved_tickets=approved_tickets+1, score_total=score_total+?,
                                   last_ticket_id=?, last_evidence_at=? WHERE role_code=? AND skill_key=?''',
                                (skill_name, score, ticket_id, now, role_code, skill_key))
                else:
                    con.execute('''INSERT INTO work_skill_evidence
                                   (role_code,skill_key,skill_name,evidence_count,approved_tickets,score_total,last_ticket_id,last_evidence_at)
                                   VALUES(?,?,?,?,?,?,?,?)''',
                                (role_code, skill_key, skill_name, 1, 1, score, ticket_id, now))
        event_note = f'AI review round {review_round}: {summary}'
        con.execute(
            'INSERT INTO work_ticket_history(ticket_id,role_code,event_type,from_status,to_status,note,score,created_at) VALUES(?,?,?,?,?,?,?,?)',
            (ticket_id, role_code, f'ai_{decision}', previous, target, event_note[:1800], score, now),
        )
    return jsonify(ok=True, status=target, review_round=review_round, corrections=correction_items)


@app.post('/api/work/level/assessment/request')
def work_level_assessment_request():
    j = request.json or {}
    role_code = str(j.get('role_code') or '').strip().lower()
    with transaction() as con:
        role = con.execute('SELECT * FROM work_roles WHERE code=?', (role_code,)).fetchone()
        if not role:
            return jsonify(error='Professional role not found'), 404
        role = dict(role)
        readiness = _work_readiness(con, role_code)
        if readiness < 70:
            return jsonify(error='Readiness must reach 70 before requesting an assessment', readiness=readiness), 400
        pending = con.execute("SELECT id FROM work_level_assessments WHERE role_code=? AND status IN ('pending','ready') ORDER BY id DESC LIMIT 1", (role_code,)).fetchone()
        if pending:
            return jsonify(error='An assessment is already open for this role'), 409
        target = _work_next_level(role.get('level_index', 0))
        if target == role.get('level'):
            return jsonify(error='Highest configured level already reached'), 400
        skills = [dict(r) for r in con.execute('SELECT skill_name,approved_tickets,score_total FROM work_skill_evidence WHERE role_code=? ORDER BY approved_tickets DESC', (role_code,))]
        prompt = f"Assess my readiness to move from {role.get('level')} to {target} as {role.get('name')}. Readiness score: {readiness}/100. Verified skills: " + ', '.join(x['skill_name'] for x in skills[:12]) + ". Create a practical assessment with one realistic case, objective acceptance criteria, defense questions and a strict JSON result using decision approved or not_ready, score, summary, strengths, gaps and required_actions. Do not promote me automatically."
        now = datetime.now().isoformat(timespec='seconds')
        cur = con.execute('''INSERT INTO work_level_assessments(role_code,from_level,target_level,status,readiness,prompt_snapshot,created_at)
                             VALUES(?,?,?,'pending',?,?,?)''', (role_code, role.get('level'), target, readiness, prompt, now))
    return jsonify(ok=True, assessment_id=cur.lastrowid, readiness=readiness, prompt=prompt)


@app.post('/api/work/level/assessment/import')
def work_level_assessment_import():
    import json as _json
    j = request.json or {}
    try:
        assessment_id = int(j.get('assessment_id'))
        score = max(0, min(100, int(j.get('score'))))
    except (TypeError, ValueError):
        return jsonify(error='Invalid assessment or score'), 400
    role_code = str(j.get('role_code') or '').strip().lower()
    decision = str(j.get('decision') or '').strip().lower()
    summary = str(j.get('summary') or '').strip()[:1800]
    if decision not in ('approved', 'not_ready') or not summary:
        return jsonify(error='Invalid assessment decision or summary'), 400
    payload = {
        'decision': decision, 'score': score, 'summary': summary,
        'strengths': j.get('strengths') if isinstance(j.get('strengths'), list) else [],
        'gaps': j.get('gaps') if isinstance(j.get('gaps'), list) else [],
        'required_actions': j.get('required_actions') if isinstance(j.get('required_actions'), list) else [],
    }
    now = datetime.now().isoformat(timespec='seconds')
    with transaction() as con:
        row = con.execute('SELECT * FROM work_level_assessments WHERE id=? AND role_code=?', (assessment_id, role_code)).fetchone()
        if not row:
            return jsonify(error='Assessment not found for active role'), 404
        status = 'ready' if decision == 'approved' else 'not_ready'
        con.execute('UPDATE work_level_assessments SET status=?,result_payload=?,summary=?,score=?,reviewed_at=? WHERE id=?',
                    (status, _json.dumps(payload, ensure_ascii=False), summary, score, now, assessment_id))
        con.execute('UPDATE work_roles SET promotion_ready=?,updated_at=? WHERE code=?', (1 if status == 'ready' else 0, now, role_code))
    return jsonify(ok=True, status=status)


@app.post('/api/work/level/promote')
def work_level_promote():
    j = request.json or {}
    role_code = str(j.get('role_code') or '').strip().lower()
    with transaction() as con:
        role = con.execute('SELECT * FROM work_roles WHERE code=?', (role_code,)).fetchone()
        if not role:
            return jsonify(error='Professional role not found'), 404
        role = dict(role)
        if not int(role.get('promotion_ready') or 0):
            return jsonify(error='No approved assessment is ready for promotion'), 400
        current_idx = int(role.get('level_index') or 0)
        next_idx = min(len(WORK_LEVELS)-1, current_idx + 1)
        if next_idx == current_idx:
            return jsonify(error='Highest configured level already reached'), 400
        next_level = WORK_LEVELS[next_idx]
        now = datetime.now().isoformat(timespec='seconds')
        con.execute('UPDATE work_roles SET level=?,level_index=?,promotion_ready=0,updated_at=? WHERE code=?',
                    (next_level, next_idx, now, role_code))
        con.execute("UPDATE work_level_assessments SET status='promoted',promoted_at=? WHERE id=(SELECT id FROM work_level_assessments WHERE role_code=? AND status='ready' ORDER BY id DESC LIMIT 1)", (now, role_code))
    return jsonify(ok=True, level=next_level)


@app.post('/api/work/market/job')
def work_market_job_save():
    import json as _json
    j = request.json or {}
    role_code = str(j.get('role_code') or '').strip().lower()
    title = str(j.get('title') or '').strip()[:180]
    company = str(j.get('company') or '').strip()[:140]
    source_url = str(j.get('source_url') or '').strip()[:900]
    if role_code not in ('data','dev','cyber','ml') or not title or not company or not source_url.startswith(('http://','https://')):
        return jsonify(error='Role, title, company and a valid source URL are required'), 400
    skills = j.get('skills') if isinstance(j.get('skills'), list) else [x.strip() for x in str(j.get('skills') or '').split(',') if x.strip()]
    skills = list(dict.fromkeys(str(x).strip()[:80] for x in skills if str(x).strip()))[:30]
    now = datetime.now().isoformat(timespec='seconds')
    with transaction() as con:
        existing = con.execute('SELECT id FROM work_market_jobs WHERE source_url=?', (source_url,)).fetchone()
        values=(role_code,title,company,str(j.get('location') or '').strip()[:140],str(j.get('source_name') or 'Manual source').strip()[:80],
                str(j.get('posted_date') or '').strip()[:20],now,_json.dumps(skills,ensure_ascii=False),str(j.get('notes') or '').strip()[:1500])
        if existing:
            con.execute('''UPDATE work_market_jobs SET role_code=?,title=?,company=?,location=?,source_name=?,posted_date=?,captured_at=?,skills_json=?,notes=?,active=1 WHERE id=?''', values+(dict(existing)['id'],))
            job_id=dict(existing)['id']
        else:
            cur=con.execute('''INSERT INTO work_market_jobs(role_code,title,company,location,source_name,source_url,posted_date,captured_at,skills_json,notes,active)
                               VALUES(?,?,?,?,?,?,?,?,?,?,1)''', values[:5]+(source_url,)+values[5:])
            job_id=cur.lastrowid
    return jsonify(ok=True, job_id=job_id, skills=skills)


@app.post('/api/work/market/job/archive')
def work_market_job_archive():
    j=request.json or {}
    try: job_id=int(j.get('job_id'))
    except (TypeError,ValueError): return jsonify(error='Invalid market source'),400
    role_code=str(j.get('role_code') or '').strip().lower()
    with transaction() as con:
        row=con.execute('SELECT role_code FROM work_market_jobs WHERE id=?',(job_id,)).fetchone()
        if not row or dict(row)['role_code']!=role_code: return jsonify(error='Market source not found for active role'),404
        con.execute('UPDATE work_market_jobs SET active=0 WHERE id=?',(job_id,))
    return jsonify(ok=True)


@app.post('/api/work/market/mission')
def work_market_mission():
    j=request.json or {}
    role_code=str(j.get('role_code') or '').strip().lower()
    skill_name=str(j.get('skill_name') or '').strip()[:80]
    if role_code not in ('data','dev','cyber','ml') or not skill_name:
        return jsonify(error='Role and market skill are required'),400
    now=datetime.now().isoformat(timespec='seconds')
    with transaction() as con:
        rows=con.execute('SELECT code FROM work_tickets WHERE role_code=?',(role_code,)).fetchall()
        numbers=[]
        for row in rows:
            m=re.search(r'(\d+)$',str(dict(row).get('code') or ''))
            if m: numbers.append(int(m.group(1)))
        prefix={'data':'DATA','dev':'DEV','cyber':'CYBER','ml':'ML'}[role_code]
        code=f'{prefix}-{max(numbers+[0])+1:03d}'
        title=f'Demonstrate {skill_name} in a realistic deliverable'
        role_context={
            'data':('Laura Gómez · Commercial Analytics Manager','Northstar Commerce needs evidence that this market skill can solve a measurable data problem.'),
            'dev':('Mateo Ruiz · Engineering Lead','Arc Systems Lab needs a safe, tested implementation that demonstrates this market skill.'),
            'cyber':('Sofía Torres · Security Operations Manager','Aegis Defense Unit needs a defensible security artifact that demonstrates this market skill.'),
            'ml':('Daniel Vega · Applied ML Lead','Vector Research Lab needs reproducible evidence that this market skill supports an ML delivery.'),
        }
        stakeholder,context=role_context[role_code]
        due=(date.today()+timedelta(days=7)).isoformat()
        acceptance=f'Demonstrate {skill_name} with reproducible evidence, validation, clear explanation, documented assumptions and an AI-review-ready result.'
        deliverables=f'Working artifact for {skill_name}; tests or validation evidence; concise README; short defense notes.'
        cur=con.execute('''INSERT INTO work_tickets(role_code,code,title,status,priority,mission_type,description,acceptance,stakeholder,due_date,deliverables,created_at,updated_at)
                           VALUES(?,?,?,'ready','high','focus',?,?,?,?,?,?,?)''',
                        (role_code,code,title,context,acceptance,stakeholder,due,deliverables,now,now))
        con.execute('INSERT INTO work_ticket_history(ticket_id,role_code,event_type,note,created_at) VALUES(?,?,?,?,?)',(cur.lastrowid,role_code,'market_mission_created',f'Created from market demand: {skill_name}',now))
    return jsonify(ok=True,ticket_id=cur.lastrowid,code=code)


@app.post('/api/work/portfolio/project')
def work_portfolio_project_save():
    import re
    j = request.json or {}
    role_code = str(j.get('role_code') or '').strip().lower()
    title = str(j.get('title') or '').strip()[:140]
    summary = str(j.get('summary') or '').strip()[:1200]
    repo_url = str(j.get('repo_url') or '').strip()[:500]
    linkedin_url = str(j.get('linkedin_url') or '').strip()[:500]
    interview_notes = str(j.get('interview_notes') or '').strip()[:3000]
    ticket_ids = []
    for value in (j.get('ticket_ids') or []):
        try:
            ticket_ids.append(int(value))
        except (TypeError, ValueError):
            pass
    ticket_ids = sorted(set(ticket_ids))[:50]
    if not role_code or not title:
        return jsonify(error='Role and project title are required'), 400
    slug = re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-')[:100] or 'portfolio-project'
    now = datetime.now().isoformat(timespec='seconds')
    checklist = {'approved_evidence': False, 'readme': False, 'setup': False, 'screenshots': False, 'tests': False, 'results': False, 'limitations': False, 'license': False, 'repo_public': False, 'linkedin_post': False}
    with transaction() as con:
        if not con.execute('SELECT 1 FROM work_roles WHERE code=?', (role_code,)).fetchone():
            return jsonify(error='Professional role not found'), 404
        approved_ids = {int(r['id']) for r in con.execute("SELECT id FROM work_tickets WHERE role_code=? AND status='done' AND review_status='approved'", (role_code,)).fetchall()}
        if any(tid not in approved_ids for tid in ticket_ids):
            return jsonify(error='Portfolio projects can only use approved missions from the same role'), 400
        checklist['approved_evidence'] = bool(ticket_ids)
        existing = con.execute('SELECT id,checklist_json FROM work_portfolio_projects WHERE role_code=? AND slug=?', (role_code, slug)).fetchone()
        if existing:
            old = json.loads(dict(existing).get('checklist_json') or '{}')
            old.update(checklist)
            con.execute('UPDATE work_portfolio_projects SET title=?,summary=?,ticket_ids_json=?,checklist_json=?,repo_url=?,linkedin_url=?,interview_notes=?,updated_at=? WHERE id=?', (title, summary, json.dumps(ticket_ids), json.dumps(old), repo_url, linkedin_url, interview_notes, now, dict(existing)['id']))
            project_id = dict(existing)['id']
        else:
            cur = con.execute('INSERT INTO work_portfolio_projects(role_code,title,slug,summary,status,ticket_ids_json,checklist_json,repo_url,linkedin_url,interview_notes,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)', (role_code, title, slug, summary, 'internal', json.dumps(ticket_ids), json.dumps(checklist), repo_url, linkedin_url, interview_notes, now, now))
            project_id = cur.lastrowid
    return jsonify(ok=True, id=project_id)


@app.post('/api/work/portfolio/checklist')
def work_portfolio_checklist():
    j = request.json or {}
    try:
        project_id = int(j.get('project_id'))
    except (TypeError, ValueError):
        return jsonify(error='Invalid project id'), 400
    key = str(j.get('key') or '').strip()
    allowed = {'approved_evidence','readme','setup','screenshots','tests','results','limitations','license','repo_public','linkedin_post'}
    if key not in allowed:
        return jsonify(error='Invalid checklist item'), 400
    value = bool(j.get('value'))
    with transaction() as con:
        row = con.execute('SELECT checklist_json FROM work_portfolio_projects WHERE id=?', (project_id,)).fetchone()
        if not row:
            return jsonify(error='Portfolio project not found'), 404
        checklist = json.loads(dict(row).get('checklist_json') or '{}')
        checklist[key] = value
        con.execute('UPDATE work_portfolio_projects SET checklist_json=?,updated_at=? WHERE id=?', (json.dumps(checklist), datetime.now().isoformat(timespec='seconds'), project_id))
    return jsonify(ok=True)


@app.post('/api/work/portfolio/status')
def work_portfolio_status():
    j = request.json or {}
    try:
        project_id = int(j.get('project_id'))
    except (TypeError, ValueError):
        return jsonify(error='Invalid project id'), 400
    status = str(j.get('status') or '').strip().lower()
    if status not in {'internal','ready','published'}:
        return jsonify(error='Invalid portfolio status'), 400
    with transaction() as con:
        row = con.execute('SELECT checklist_json,repo_url FROM work_portfolio_projects WHERE id=?', (project_id,)).fetchone()
        if not row:
            return jsonify(error='Portfolio project not found'), 404
        data = dict(row)
        checklist = json.loads(data.get('checklist_json') or '{}')
        core = ('approved_evidence','readme','setup','tests','results','limitations')
        if status in {'ready','published'} and not all(checklist.get(k) for k in core):
            return jsonify(error='Complete the core publication checklist first'), 400
        if status == 'published' and (not data.get('repo_url') or not checklist.get('repo_public')):
            return jsonify(error='A public repository URL and repo checklist confirmation are required'), 400
        now = datetime.now().isoformat(timespec='seconds')
        con.execute('UPDATE work_portfolio_projects SET status=?,published_at=?,updated_at=? WHERE id=?', (status, now if status=='published' else '', now, project_id))
    return jsonify(ok=True, status=status)


@app.post('/api/work/session')
def work_session():
    j = request.json or {}
    role_code = str(j.get('role_code') or '').strip().lower()
    try:
        minutes = max(1, min(720, int(j.get('minutes') or 0)))
    except (TypeError, ValueError):
        return jsonify(error='Invalid session duration'), 400
    session_type = str(j.get('session_type') or 'standby').strip().lower()
    result = str(j.get('result') or 'progress').strip().lower()
    if session_type not in ('standby', 'focus'):
        return jsonify(error='Invalid session type'), 400
    if result not in ('progress', 'blocked', 'review'):
        return jsonify(error='Invalid session result'), 400
    with transaction() as con:
        if not con.execute('SELECT 1 FROM work_roles WHERE code=?', (role_code,)).fetchone():
            return jsonify(error='Professional role not found'), 404
        ticket_id = j.get('ticket_id')
        if ticket_id in ('', None):
            ticket_id = None
        else:
            try:
                ticket_id = int(ticket_id)
            except (TypeError, ValueError):
                return jsonify(error='Invalid ticket'), 400
            ticket = con.execute('SELECT role_code FROM work_tickets WHERE id=?', (ticket_id,)).fetchone()
            if not ticket or dict(ticket)['role_code'] != role_code:
                return jsonify(error='Ticket does not belong to the active role'), 400
        con.execute(
            '''INSERT INTO work_sessions
               (role_code,ticket_id,day,minutes,session_type,result,note,created_at)
               VALUES (?,?,?,?,?,?,?,?)''',
            (role_code, ticket_id, str(j.get('day') or date.today().isoformat()), minutes,
             session_type, result, str(j.get('note') or '').strip()[:500],
             datetime.now().isoformat(timespec='seconds')),
        )
        if ticket_id and result == 'review':
            con.execute("UPDATE work_tickets SET status='review', updated_at=? WHERE id=?",
                        (datetime.now().isoformat(timespec='seconds'), ticket_id))
        elif ticket_id:
            con.execute("UPDATE work_tickets SET status='in_progress', updated_at=? WHERE id=? AND status='ready'",
                        (datetime.now().isoformat(timespec='seconds'), ticket_id))
    return jsonify(ok=True)


@app.post('/api/abono')
def abono():
    j = request.json or {}
    valor = to_int(j.get('valor'))
    if valor <= 0:
        return jsonify(error='El abono debe ser mayor a cero'), 400
    extra_id = j.get('extra_id')
    with transaction() as con:
        if extra_id is not None:
            try:
                extra_id = int(extra_id)
            except (TypeError, ValueError):
                return jsonify(error='Deuda inválida'), 400
            deuda = con.execute('SELECT total, abonado FROM extra_debts WHERE id=?', (extra_id,)).fetchone()
            if not deuda:
                return jsonify(error='La deuda ya no existe'), 404
            deuda = dict(deuda)
            saldo = max((deuda.get('total') or 0) - (deuda.get('abonado') or 0), 0)
            valor = min(valor, saldo)
            if valor <= 0:
                return jsonify(error='La deuda ya está pagada'), 409
            con.execute('INSERT INTO abonos (fecha, debt_id, valor, nota) VALUES (?,?,?,?)',
                        (j.get('fecha', date.today().isoformat()), None, valor, f'extra:{extra_id}'))
        else:
            try:
                debt_id = int(j.get('debt_id'))
            except (TypeError, ValueError):
                return jsonify(error='Deuda inválida'), 400
            deuda = con.execute('SELECT initial FROM debts WHERE id=?', (debt_id,)).fetchone()
            if not deuda:
                return jsonify(error='La deuda ya no existe'), 404
            pagado = con.execute('SELECT COALESCE(SUM(valor),0) AS s FROM abonos WHERE debt_id=?',
                                 (debt_id,)).fetchone()
            saldo = max((dict(deuda)['initial'] or 0) - (dict(pagado)['s'] or 0), 0)
            valor = min(valor, saldo)
            if valor <= 0:
                return jsonify(error='La deuda ya está pagada'), 409
            con.execute('INSERT INTO abonos (fecha, debt_id, valor) VALUES (?,?,?)',
                        (j.get('fecha', date.today().isoformat()), debt_id, valor))
    return jsonify(ok=True, aplicado=valor)


@app.delete('/api/abono/<int:aid>')
def abono_del(aid):
    db().execute('DELETE FROM abonos WHERE id=?', (aid,))
    db().commit()
    return jsonify(ok=True)


# V223: visual metadata only. Existing profile storage participates in backups.
BANK_VISUAL_ACCENTS = {'violet','blue','red','amber','green','cyan','pink','indigo','teal','gold','silver','black'}
BANK_VISUAL_ASSETS = {'nequi','daviplata','nu','bancolombia','davivienda','codensa','banco-bogota','addi'}
BANK_VISUAL_BASE_KEYS = {'Tarjeta DV','ADDI','Codensa','Banco de Bogotá','Tarjeta Nicole'}
BANK_VISUAL_RESERVED_METHODS = {'efectivo','nequi','daviplata','nu','bancolombia','davivienda','tarjeta dv','codensa','banco de bogotá','addi','tarjeta nicole'}


def _bank_visual_payload(j):
    accent = str(j.get('accent') or 'violet').strip().lower()
    if accent not in BANK_VISUAL_ACCENTS:
        raise ValueError('Choose a supported card color')
    logo = j.get('logo', 'default')
    if not isinstance(logo, str):
        raise ValueError('Invalid logo')
    if logo in {'default', 'none'} or logo in BANK_VISUAL_ASSETS:
        return {'accent': accent, 'logo': logo}
    # Accept only bounded raster images, decode and re-encode; never persist SVG or arbitrary URLs.
    match = re.fullmatch(r'data:image/(png|jpeg|webp);base64,([A-Za-z0-9+/=]+)', logo)
    if not match or len(logo) > 180000:
        raise ValueError('Use a PNG, JPEG or WebP logo (optimized size up to 128 KB)')
    try:
        raw = base64.b64decode(match.group(2), validate=True)
        if len(raw) > 131072:
            raise ValueError('Logo exceeds 128 KB')
        with Image.open(io.BytesIO(raw)) as im:
            if im.format not in {'PNG','JPEG','WEBP'} or im.width * im.height > 4_000_000 or getattr(im, 'n_frames', 1) != 1:
                raise ValueError('Use a single raster image up to 4 megapixels')
            im = ImageOps.exif_transpose(im).convert('RGBA')
            im.thumbnail((128,128), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            im.save(out, format='WEBP', quality=86, method=4)
            encoded = out.getvalue()
            if len(encoded) > 32768:
                raise ValueError('Optimized logo exceeds 32 KB')
    except (OSError, ValueError, binascii.Error, Image.DecompressionBombError) as exc:
        raise ValueError('Invalid or unsupported logo image') from exc
    return {'accent': accent, 'logo': 'data:image/webp;base64,' + base64.b64encode(encoded).decode('ascii')}


def _bank_visual_save(con, key, visual):
    con.execute('INSERT OR REPLACE INTO study_profile VALUES (?,?)',
                ('bank_visual_v223_' + key, json.dumps(visual, ensure_ascii=False)))


@app.post('/api/card/visual')
def card_visual():
    j = request.json or {}
    key = str(j.get('key') or '')
    try:
        visual = _bank_visual_payload(j)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    con = db()
    raw = con.execute("SELECT value FROM study_profile WHERE key='custom_credit_cards'").fetchone()
    cards = json.loads(dict(raw)['value']) if raw else []
    if key not in BANK_VISUAL_BASE_KEYS and not any(isinstance(c, dict) and c.get('key') == key for c in cards):
        return jsonify(error='Card not found'), 404
    with transaction() as tx:
        _bank_visual_save(tx, key, visual)
    return jsonify(ok=True)


@app.post('/api/card/new')
def card_new():
    """Crea una tarjeta propia adicional sin alterar las cuatro tarjetas base.
    La tarjeta usa la tabla debts para que pagos, compras y Debt Boss compartan
    una sola fuente de verdad; sus metadatos visuales se guardan livianos en profile.
    """
    j = request.json or {}
    name = str(j.get('name') or '').strip()
    limit_value = to_int(j.get('limit'))
    initial = to_int(j.get('initial'))
    accent = str(j.get('accent') or 'violet').strip().lower()
    allowed_accents = BANK_VISUAL_ACCENTS

    if len(name) < 2 or len(name) > 40:
        return jsonify(error='Use a card name between 2 and 40 characters'), 400
    if limit_value < 0 or initial < 0:
        return jsonify(error='Limit and current balance cannot be negative'), 400
    if limit_value and initial > limit_value:
        return jsonify(error='Current balance cannot be greater than the card limit'), 400
    if accent not in allowed_accents:
        accent = 'violet'
    if name.casefold() in BANK_VISUAL_RESERVED_METHODS or re.search(r"[<>&\"'\x00-\x1f]", name):
        return jsonify(error='Choose a distinct card name without markup characters'), 400
    try:
        visual = _bank_visual_payload({**j, 'accent': accent})
    except ValueError as exc:
        return jsonify(error=str(exc)), 400

    con = db()
    try:
        exists = con.execute('SELECT 1 FROM debts WHERE LOWER(name)=LOWER(?)', (name,)).fetchone()
        if exists:
            return jsonify(error='A debt or card with that name already exists'), 409

        raw = con.execute("SELECT value FROM study_profile WHERE key='custom_credit_cards'").fetchone()
        cards = []
        if raw:
            try:
                cards = json.loads(dict(raw).get('value') or '[]')
            except Exception:
                cards = []
        if any(str(c.get('key', '')).lower() == name.lower() for c in cards if isinstance(c, dict)):
            return jsonify(error='A card with that name already exists'), 409

        con.execute('INSERT INTO debts (name, initial) VALUES (?,?)', (name, initial))
        cards.append({'key': name, 'label': name, 'boss': name, 'creditor': name, 'accent': accent})
        con.execute('INSERT OR REPLACE INTO study_profile VALUES (?,?)',
                    ('custom_credit_cards', json.dumps(cards, ensure_ascii=False)))
        con.execute('INSERT OR REPLACE INTO study_profile VALUES (?,?)',
                    ('cupo_' + name, str(limit_value)))
        _bank_visual_save(con, name, visual)
        con.commit()
    except Exception:
        con.rollback()
        raise
    return jsonify(ok=True, card={'key': name, 'label': name, 'boss': name,
                                  'creditor': name, 'accent': accent})


@app.post('/api/card/pay')
def card_pay():
    """Pago realista a una tarjeta (tipo banco): un solo monto que se reparte.
    Primero liquida las compras a cuotas más antiguas de esa tarjeta (sube su 'abonado'),
    y lo que sobre se abona a la deuda base del jefe (tabla abonos). Así el pago se ve
    reflejado en TODO: panel de tarjetas, jefe, desglose y libertad."""
    j = request.json or {}
    boss = j.get('boss')            # nombre del jefe (ej. 'Codensa')
    creditor = j.get('creditor')    # nombre del creditor para compras (ej. 'Codensa')
    monto = to_int(j.get('monto'))
    if monto <= 0:
        return jsonify(error='Enter an amount greater than 0'), 400
    con = db()
    d = con.execute('SELECT * FROM debts WHERE name=?', (boss,)).fetchone()
    if not d:
        return jsonify(error='Card not found'), 404
    d = dict(d)
    restante = monto
    try:
        # 1) liquidar compras a cuotas de esta tarjeta, de la más antigua a la más nueva
        compras = [dict(r) for r in con.execute(
            'SELECT * FROM compras WHERE creditor=? ORDER BY id ASC', (creditor,)).fetchall()]
        for c in compras:
            if restante <= 0:
                break
            saldo_c = max((c['valor'] or 0) - (c.get('abonado') or 0), 0)
            if saldo_c <= 0:
                continue
            aplica = min(restante, saldo_c)
            nuevo = (c.get('abonado') or 0) + aplica
            # V171 keeps settled purchases as financial history so monthly-check undo
            # and recurring-service links can never point to a deleted purchase.
            con.execute('UPDATE compras SET abonado=? WHERE id=?',
                        (min(nuevo, c['valor'] or 0), c['id']))
            restante -= aplica
        # 2) lo que sobre baja el principal/base real. Davivienda owns that
        # principal in amort_dav; the other cards own it in debts + abonos.
        if restante > 0:
            if creditor == 'Tarjeta DV':
                base_saldo, A = _dav_current_principal(con)
                aplica = min(restante, base_saldo)
                if aplica > 0 and A is not None:
                    A['abonosExtra'] = int(A.get('abonosExtra') or 0) + aplica
                    con.execute('INSERT OR REPLACE INTO study_profile (key,value) VALUES (?,?)',
                                ('amort_dav', json.dumps(A, ensure_ascii=False)))
                    # Keep a human audit trail without using this row as Davivienda's
                    # principal source (the amortization tracker remains authoritative).
                    con.execute('INSERT INTO abonos (fecha, debt_id, valor, nota) VALUES (?,?,?,?)',
                                (date.today().isoformat(), d['id'], aplica, 'dav_extra:card_pay'))
                    restante -= aplica
            else:
                if creditor == 'Codensa':
                    # V181: Codensa's card header is its visible breakdown, so an explicit
                    # card payment must reduce those same obligations directly.
                    aplica = _allocate_card_detail_payment(con, creditor, restante)
                    if aplica > 0:
                        con.execute('INSERT INTO abonos (fecha, debt_id, valor, nota) VALUES (?,?,?,?)',
                                     (date.today().isoformat(), d['id'], aplica, 'card_pay:detail'))
                        restante -= aplica
                else:
                    row = con.execute('SELECT COALESCE(SUM(valor),0) AS s FROM abonos WHERE debt_id=?', (d['id'],)).fetchone()
                    ya_abonado = dict(row)['s'] if row else 0
                    base_saldo = max((d['initial'] or 0) - ya_abonado, 0)
                    aplica = min(restante, base_saldo)
                    if aplica > 0:
                        con.execute('INSERT INTO abonos (fecha, debt_id, valor) VALUES (?,?,?)',
                                     (date.today().isoformat(), d['id'], aplica))
                        restante -= aplica
        con.commit()
    except Exception:
        con.rollback()
        raise
    return jsonify(ok=True, aplicado=monto - restante, sobrante=restante)


@app.post('/api/habit')
def habit():
    j = request.get_json(silent=True) or {}
    day = str(j.get('day') or '')[:10]
    try:
        selected = date.fromisoformat(day)
    except ValueError:
        return jsonify(error='Invalid habit date'), 400
    if selected > date.fromisoformat(todo_life_today()):
        return jsonify(error='Future habit days cannot be marked as completed'), 400
    if life_vacation_contains(life_vacation_state(db()), day):
        return jsonify(error='Vacation is protected: Habit marks are neutral'), 409
    cur = db().execute('SELECT 1 FROM habit_marks WHERE habit_id=? AND day=?',
                       (j['habit_id'], day)).fetchone()
    if cur:
        db().execute('DELETE FROM habit_marks WHERE habit_id=? AND day=?',
                     (j['habit_id'], day))
    else:
        db().execute('INSERT INTO habit_marks VALUES (?,?)',
                     (j['habit_id'], day))
    db().commit()
    return jsonify(ok=True, marked=not cur)


@app.post('/api/close_month')
def close_month():
    j = request.json or {}
    label = str(j.get('label') or '').strip()
    month = str(j.get('month') or '').strip()
    try:
        pct_value = max(0.0, min(1.0, float(j.get('pct'))))
    except (TypeError, ValueError):
        return jsonify(error='Invalid monthly Haki percentage'), 400
    if not label:
        return jsonify(error='Month label is required'), 400
    # A past month may be closed later or recalculated after a recovered mark.
    # INSERT OR REPLACE keeps one definitive Haki result per month.
    db().execute('INSERT OR REPLACE INTO months_history VALUES (?,?)',
                 (label, pct_value))
    db().commit()
    return jsonify(ok=True, label=label, month=month, pct=pct_value)


@app.post('/api/dream')
def dream():
    j = request.get_json(silent=True) or {}
    field = j.get('field')
    if field == 'emoji':
        try:
            dream_id = int(j.get('id'))
        except (TypeError, ValueError):
            return jsonify(error='Invalid Wishlist item id'), 400
        emoji_value = str(j.get('value') or '').strip()
        if len(emoji_value) > 16 or any(ch in emoji_value for ch in '<>&"\''):
            return jsonify(error='Invalid emoji'), 400
        # Emoji and emoji variation/join characters are allowed; empty clears it.
        # Output is escaped in the frontend before rendering, so this is not HTML.
        if emoji_value and emoji_value not in ['i:0', 'i:1', 'i:2', 'i:3', 'i:4', 'i:5', 'i:6', 'i:7', 'i:8', 'i:9', 'i:10', 'i:11', 'i:12', 'i:13', 'i:14', 'i:15', 'i:16', 'i:17', 'i:18', 'i:19', 'i:20', 'i:21', 'i:22', 'i:23', 'i:24', 'i:25', 'i:26', 'i:27', 'i:28', 'i:29', 'i:30', 'i:31', 'i:32', 'i:33', 'i:34', 'i:35', 'i:36', 'i:37', 'i:38', 'i:39', 'i:40', 'i:41', 'i:42', 'i:43', 'i:44', 'i:45', 'i:46', 'i:47', 'i:48', 'i:49', 'i:50', 'i:51'] and not all(
            unicodedata.category(ch) in ('So', 'Sk', 'Mn', 'Cf')
            for ch in emoji_value
        ):
            return jsonify(error='Invalid emoji'), 400
        con = db()
        ensure_wishlist_target_year_schema(con)
        try:
            cur = con.execute('UPDATE dreams SET emoji=? WHERE id=?', (emoji_value or None, dream_id))
            con.commit()
        except Exception:
            con.rollback()
            logger.exception('Wishlist emoji update failed for dream id=%s', dream_id)
            return jsonify(error='No se pudo guardar el icono. Revisa el registro del servidor.'), 500
        if getattr(cur, 'rowcount', 1) == 0:
            return jsonify(error='Wishlist item not found'), 404
        return jsonify(ok=True, id=dream_id, emoji=emoji_value or None)
    if field in ('target_year', 'priority'):
        con = db()
        ensure_wishlist_target_year_schema(con)
        try:
            dream_id = int(j.get('id'))
        except (TypeError, ValueError):
            return jsonify(error='Invalid Wishlist item id'), 400

        raw_value = j.get('value')
        if raw_value is None or str(raw_value).strip() == '':
            value = None
        else:
            if field == 'priority':
                try:
                    numeric = float(str(raw_value).strip())
                    if not numeric.is_integer():
                        raise ValueError
                    value = int(numeric)
                except (TypeError, ValueError):
                    return jsonify(error='La prioridad debe ser un número entero'), 400
            else:
                value = to_int(raw_value)
            if field == 'target_year' and not 1900 <= value <= 2200:
                return jsonify(error='El año objetivo debe estar entre 1900 y 2200'), 400
            if field == 'priority' and not 1 <= value <= 9999:
                return jsonify(error='La prioridad debe estar entre 1 y 9999'), 400

        if field == 'priority':
            # A priority is a position within its own Wishlist category. Removing
            # the edited item and inserting it at the requested position keeps
            # every other assigned priority unique and contiguous (1, 2, 3...).
            with transaction() as tx:
                target_row = tx.execute(
                    'SELECT id, category FROM dreams WHERE id=?', (dream_id,)
                ).fetchone()
                if not target_row:
                    return jsonify(error='Wishlist item not found'), 404
                category = dict(target_row).get('category')
                all_rows = [dict(row) for row in tx.execute(
                    'SELECT id, category, priority FROM dreams'
                ).fetchall()]
                category_rows = [row for row in all_rows if row.get('category') == category]
                ranked = [row for row in category_rows
                          if int(row['id']) != dream_id
                          and row.get('priority') is not None
                          and 1 <= int(row['priority']) <= 9999]
                ranked.sort(key=lambda row: (int(row['priority']), int(row['id'])))
                effective_priority = None
                priority_updates = []
                if value is not None:
                    insert_at = min(max(value - 1, 0), len(ranked))
                    ranked.insert(insert_at, {'id': dream_id, 'category': category, 'priority': value})
                for position, row in enumerate(ranked, start=1):
                    row_id = int(row['id'])
                    tx.execute('UPDATE dreams SET priority=? WHERE id=?', (position, row_id))
                    priority_updates.append({'id': row_id, 'priority': position})
                    if row_id == dream_id:
                        effective_priority = position
                if value is None:
                    tx.execute('UPDATE dreams SET priority=NULL WHERE id=?', (dream_id,))
                    priority_updates.append({'id': dream_id, 'priority': None})
            return jsonify(ok=True, id=dream_id, priority=effective_priority,
                           priorities=priority_updates)

        try:
            cur = con.execute('UPDATE dreams SET target_year=? WHERE id=?', (value, dream_id))
            con.commit()
        except Exception:
            con.rollback()
            logger.exception('Wishlist target_year update failed for dream id=%s', dream_id)
            return jsonify(error='No se pudo guardar el cambio. Revisa el registro del servidor.'), 500
        if getattr(cur, 'rowcount', 1) == 0:
            return jsonify(error='Wishlist item not found'), 404
        return jsonify(ok=True, id=dream_id, target_year=value)

    if field == 'bought':
        try:
            dream_id = int(j.get('id'))
            bought_value = int(j.get('value') or 0)
        except (TypeError, ValueError):
            return jsonify(error='Invalid Wishlist item'), 400
        dream_row = db().execute(
            'SELECT category FROM dreams WHERE id=?', (dream_id,)
        ).fetchone()
        if not dream_row:
            return jsonify(error='Wishlist item not found'), 404
        if re.search(r'skincare', str(dict(dream_row).get('category') or ''), re.I) and bought_value:
            return jsonify(error='Skincare is replenishable and is not marked as claimed'), 409

    return safe_field_update('dreams', ('name', 'saved', 'value', 'bought'),
                              ('saved', 'value', 'bought'), j, default_field='saved')


BACKUP_TABLES = (
    'config', 'schema_migrations', 'debts', 'abonos', 'habits', 'gym_sets',
    'habit_marks', 'habit_recoveries', 'months_history', 'dreams', 'animes', 'books',
    'payment_checks', 'week_shifts', 'routine_done', 'study_profile',
    'careers', 'career_courses', 'courses_done', 'routine_extra', 'routine_hidden',
    'routine_hidden_day', 'journal', 'assets', 'expenses', 'month_income',
    'services', 'fund', 'piggy', 'piggy_moves', 'shopping', 'todos',
    'detalle_items', 'extra_debts', 'goals', 'goal_checkpoints', 'goal_logs',
    'goal_strategy', 'achievement_unlocks', 'skills', 'course_skills',
    'compras', 'debts_v2', 'payments'
)


@app.get('/api/backup')
def download_backup():
    """Exportación portable y de solo lectura; funciona con SQLite y PostgreSQL."""
    con = db()
    tables = {}
    counts = {}
    for table in BACKUP_TABLES:
        try:
            rows = [dict(r) for r in con.execute(f'SELECT * FROM {table}').fetchall()]
        except Exception as exc:
            logger.warning('Backup: no se pudo leer %s: %s', table, exc)
            continue
        tables[table] = rows
        counts[table] = len(rows)
    warnings = []
    required = {'config', 'debts', 'books', 'habits', 'goals'}
    missing = sorted(required - set(tables))
    if missing:
        warnings.append('Missing required tables: ' + ', '.join(missing))
    if counts.get('config', 0) == 0:
        warnings.append('The config table is empty')
    if counts.get('books', 0) and any(
        int(row.get('read_year') or 0) > date.today().year for row in tables.get('books', [])
    ):
        warnings.append('Some books contain a future read_year')

    canonical = json.dumps(
        tables, ensure_ascii=False, sort_keys=True, separators=(',', ':')
    ).encode('utf-8')
    payload = {
        'format': 'kevin-lifeos-backup-v2',
        'app_version': VERSION,
        'generated_at': datetime.now().isoformat(timespec='seconds'),
        'database': 'postgresql' if db_layer.IS_PG else 'sqlite',
        'table_count': len(tables),
        'counts': counts,
        'warnings': warnings,
        'data_sha256': hashlib.sha256(canonical).hexdigest(),
        'tables': tables,
    }
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode('utf-8')
    filename = f'kevin-lifeos-backup-{date.today().isoformat()}.json'
    return Response(
        raw,
        mimetype='application/json; charset=utf-8',
        headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Content-Length': str(len(raw)),
            'Cache-Control': 'no-store',
        },
    )


@app.get('/api/ping')
def ping():
    return jsonify(version=VERSION)


@app.post('/api/check')
def check():
    j = request.json or {}
    item = str(j.get('item') or '').strip()
    due_month = str(j.get('month') or '').strip()
    paid_month = str(j.get('paid_month') or due_month).strip() or due_month
    debt_id = j.get('debt_id')
    extra_id = j.get('extra_id')
    source_type = str(j.get('source_type') or '').strip()[:32]
    payment_method = str(j.get('payment_method') or '').strip()[:80]
    valor = max(0, int(j.get('valor') or 0))
    if not item or not due_month:
        return jsonify(error='Payment item and due month are required'), 400

    _ensure_card_balance_schema(db())
    with transaction() as con:
        cur = con.execute(
            'SELECT debt_id, extra_id, paid_month, valor, source_type, payment_method FROM payment_checks WHERE item=? AND month=?',
            (item, due_month)
        ).fetchone()
        if cur:
            # V192: payment_checks is the canonical transaction for a monthly check.
            # Undo must use the IDs stored with that transaction, not depend on the
            # browser sending them again. This prevents orphaned residual `abonos`
            # when a card payment was split between purchases and base principal.
            cur = dict(cur)
            stored_debt_id = cur.get('debt_id')
            stored_extra_id = cur.get('extra_id')
            _reverse_card_check_allocations(con, item, due_month)
            con.execute('DELETE FROM payment_checks WHERE item=? AND month=?', (item, due_month))
            if stored_debt_id:
                con.execute(
                    'DELETE FROM abonos WHERE debt_id=? AND nota=?',
                    (int(stored_debt_id), f'check:{item}:{due_month}')
                )
            if stored_extra_id:
                con.execute(
                    'DELETE FROM abonos WHERE nota=?',
                    (f'extracheck:{stored_extra_id}:{item}:{due_month}',)
                )
            return jsonify(ok=True, checked=False, due_month=due_month,
                           paid_month=cur.get('paid_month') or paid_month,
                           valor=int(cur.get('valor') or 0))

        con.execute(
            "INSERT INTO payment_checks (item, month, paid_month, paid_date, valor, debt_id, extra_id, source_type, payment_method) VALUES (?,?,?,?,?,?,?,?,?)",
            (item, due_month, paid_month, date.today().isoformat(), valor,
             int(debt_id) if debt_id else None,
             int(extra_id) if extra_id else None, source_type, payment_method)
        )
        if debt_id and valor > 0:
            # Card payments first satisfy installment purchases included in this
            # month's card row. Only the remainder reduces the legacy/base debt.
            allocated = _allocate_card_check_payment(con, item, due_month, valor)
            base_amount = max(valor - allocated, 0)
            if base_amount > 0:
                con.execute(
                    'INSERT INTO abonos (debt_id, fecha, valor, nota) VALUES (?,?,?,?)',
                    (int(debt_id), date.today().isoformat(), base_amount, f'check:{item}:{due_month}')
                )
        if extra_id and valor > 0:
            con.execute(
                'INSERT INTO abonos (debt_id, fecha, valor, nota) VALUES (?,?,?,?)',
                (None, date.today().isoformat(), valor,
                 f'extracheck:{extra_id}:{item}:{due_month}')
            )
            ed = con.execute('SELECT * FROM extra_debts WHERE id=?', (int(extra_id),)).fetchone()
            if ed:
                ed = dict(ed)
                paid = con.execute(
                    "SELECT COALESCE(SUM(valor),0) AS s FROM abonos WHERE nota=? OR nota LIKE ?",
                    (f"extra:{ed['id']}", f"extracheck:{ed['id']}:%")
                ).fetchone()
                paid_total = dict(paid)['s'] + (ed.get('abonado') or 0)
                if paid_total >= (ed['total'] or 0):
                    con.execute('DELETE FROM abonos WHERE nota LIKE ?',
                                (f'extracheck:{ed["id"]}:%',))
                    con.execute('DELETE FROM extra_debts WHERE id=?', (int(extra_id),))

    return jsonify(ok=True, checked=True, due_month=due_month, paid_month=paid_month)


@app.post('/api/debt/consolidate')
def debt_consolidate():
    """Suma el total de unas deudas registradas (extra_ids) al 'initial' de una
    deuda del plan (debt_id), y luego borra esas deudas registradas."""
    j = request.json
    debt_id = int(j['debt_id'])
    extra_ids = j.get('extra_ids', [])
    suma = 0
    for eid in extra_ids:
        row = db().execute('SELECT total FROM extra_debts WHERE id=?', (int(eid),)).fetchone()
        if row:
            suma += dict(row)['total']
    if suma > 0:
        db().execute('UPDATE debts SET initial = initial + ? WHERE id=?', (suma, debt_id))
        for eid in extra_ids:
            # mover también cualquier abono hecho a esa extra_debt al historial general
            db().execute('DELETE FROM abonos WHERE nota=? OR nota LIKE ?',
                         (f'extra:{int(eid)}', f'extracheck:{int(eid)}:%'))
            db().execute('DELETE FROM extra_debts WHERE id=?', (int(eid),))
    db().commit()
    return jsonify(ok=True, sumado=suma)


@app.post('/api/debt/new')
def debt_new():
    j = request.json
    valor = int(j['valor'])
    if valor <= 0 or not j['name'].strip():
        return jsonify(error='Nombre y valor mayor a cero'), 400
    cuotas = int(j.get('cuotas') or 0)
    start = int(j.get('start') or 0)
    cuota = round(valor / cuotas) if cuotas >= 1 else 0
    db().execute('''INSERT INTO extra_debts (name, total, cuota, cuotas, start, due_date)
                    VALUES (?,?,?,?,?,?)''',
                 (j['name'].strip(), valor, cuota, cuotas, start, j.get('due_date', '')))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/debt_extra/edit')
def debt_extra_edit():
    return safe_field_update('extra_debts', ('name', 'total', 'due_date'), ('total',), request.json or {})


@app.delete('/api/debt_extra/<int:i>')
def debt_extra_del(i):
    db().execute('DELETE FROM extra_debts WHERE id=?', (i,))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/recovery/sync')
def recovery_sync():
    """Rebuild pending missions safely and repair V141-V144 ghost completions.

    The endpoint intentionally returns HTTP 200 even when one malformed legacy row
    cannot be repaired. A single bad record must never hide every Pending Mission.
    """
    j = request.get_json(silent=True) or {}
    expected = j.get('expected') or []
    d = db()
    now = datetime.now().isoformat(timespec='seconds')
    warnings = []
    repaired = 0
    inserted = 0

    # REST is authoritative on the server. Merge the browser copy only as a
    # compatibility fallback, never as the sole source of truth.
    # V208: explicitly protect the six legacy REST dates confirmed by the user.
    # They are exclusions, not completions: no Habit marks are created here.
    legacy_confirmed_rest = {
        '2026-11-07', '2026-11-08', '2026-11-14',
        '2026-11-15', '2026-11-16', '2026-11-21',
    }
    rest_days = {str(x)[:10] for x in (j.get('rest_days') or []) if x}
    rest_days.update(legacy_confirmed_rest)
    try:
        # Persist confirmed legacy dates as historical REST across devices.
        history_row = d.execute("SELECT value FROM study_profile WHERE key='life_rest_history_dates'").fetchone()
        try:
            history = json.loads(history_row['value'] or '[]') if history_row else []
        except Exception:
            history = []
        history = sorted({str(x)[:10] for x in history if x} | legacy_confirmed_rest)
        d.execute("INSERT INTO study_profile (key,value) VALUES ('life_rest_history_dates',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (json.dumps(history, ensure_ascii=False),))
        d.commit()
    except Exception as exc:
        warnings.append('legacy_rest_persist_skipped')
        logger.warning('Could not persist confirmed legacy REST dates: %s', exc)
    try:
        rest_row = d.execute("SELECT value FROM study_profile WHERE key='life_rest_dates'").fetchone()
        if rest_row:
            try:
                server_rest = json.loads(rest_row['value'] or '[]')
                rest_days.update(str(x)[:10] for x in server_rest if x)
            except Exception:
                warnings.append('invalid_rest_profile')
        # V206: keep historical explicit REST dates separate from the current weekly
        # shift. Changing a weekday from REST to a work shift must not retroactively
        # create Recovery debt for dates that were intentionally protected.
        history_row = d.execute("SELECT value FROM study_profile WHERE key='life_rest_history_dates'").fetchone()
        if history_row:
            try:
                history_rest = json.loads(history_row['value'] or '[]')
                rest_days.update(str(x)[:10] for x in history_rest if x)
            except Exception:
                warnings.append('invalid_rest_history_profile')
        # Older REST actions may only exist as rest_exempt Recovery records.
        legacy_rest = d.execute("SELECT DISTINCT original_day FROM habit_recoveries WHERE status='rest_exempt'").fetchall()
        rest_days.update(str(dict(r).get('original_day'))[:10] for r in legacy_rest if dict(r).get('original_day'))
    except Exception as exc:
        warnings.append('rest_profile_unavailable')
        logger.warning('Recovery sync could not read REST profile: %s', exc)

    # Dated schedule is authoritative for the elapsed week, even on older clients.
    try:
        schedule = life_shift_ensure(d, todo_life_today())
        today_iso = todo_life_today()
        for key, value in schedule.items():
            if key.startswith('life_shift_date_') and key[-10:] < today_iso and value == 'descanso' and schedule.get('life_shift_unrest_'+key[-10:]) != '1':
                rest_days.add(key[-10:])
        d.commit()
    except Exception as exc:
        d.rollback()
        warnings.append('dated_schedule_unavailable')
        logger.warning('Could not read dated schedule: %s', exc)

    # V206: retroactively neutralize existing open Recovery records for archived REST dates.
    # Those dates are intentional rest and must never remain pending debt.
    try:
        for rest_day in rest_days:
            d.execute('''UPDATE habit_recoveries
                         SET status='rest_exempt',added_to_day='',updated_at=?
                         WHERE original_day=? AND status IN ('pending','scheduled')''',
                      (now, rest_day))
        d.commit()
    except Exception as exc:
        try: d.rollback()
        except Exception: pass
        warnings.append('rest_history_repair_skipped')
        logger.warning('Recovery historical REST repair skipped: %s', exc)

    # Preserve explicit vacation protection separately from editable REST.
    vacation = life_vacation_state(d)
    life_vacation_exempt_recoveries(d, vacation, todo_life_today())
    d.commit()

    expected_map = {}
    for raw in expected[:1500]:
        raw_ids = raw.get('habit_ids') or [raw.get('habit_id')]
        habit_ids = []
        for value in raw_ids:
            try:
                hid = int(value)
            except (TypeError, ValueError):
                continue
            if hid > 0 and hid not in habit_ids:
                habit_ids.append(hid)
        day = str(raw.get('original_day') or '')[:10]
        activity = str(raw.get('activity') or '').strip()[:120]
        title = str(raw.get('title') or '').strip()[:180]
        if habit_ids and day and activity:
            expected_map[(day, activity)] = {
                'habit_id': habit_ids[0], 'habit_ids': habit_ids,
                'original_day': day, 'activity': activity, 'title': title,
            }

    # Repair only evidence created by the recovery system itself. Manual Habit
    # checks have no matching "Recovered on ..." note and are never removed.
    try:
        legacy_rows = d.execute("""
            SELECT hr.id, hr.habit_id, hr.original_day, hr.activity, hr.status,
                   rd.note
            FROM habit_recoveries hr
            LEFT JOIN routine_done rd
              ON rd.day=hr.original_day AND rd.activity=hr.activity
            WHERE hr.status IN ('pending','scheduled')
        """).fetchall()
        for row in legacy_rows:
            row = dict(row)
            note = str(row.get('note') or '')
            if not note.startswith('Recovered on '):
                continue
            d.execute('DELETE FROM habit_marks WHERE habit_id=? AND day=?',
                      (row['habit_id'], row['original_day']))
            d.execute("DELETE FROM routine_done WHERE day=? AND activity=? AND note LIKE 'Recovered on %'",
                      (row['original_day'], row['activity']))
            d.execute("""UPDATE habit_recoveries
                         SET status='pending',added_to_day='',recovered_day='',updated_at=?
                         WHERE id=?""", (now, row['id']))
            repaired += 1
        d.commit()
    except Exception as exc:
        try: d.rollback()
        except Exception: pass
        warnings.append('legacy_repair_skipped')
        logger.warning('Recovery legacy repair skipped: %s', exc)

    # Consolidate legacy duplicates created when one activity fed several Habits.
    # Keep a scheduled row when one exists so a mission already added to today is
    # never silently unscheduled.
    try:
        open_rows = [dict(r) for r in d.execute("""
            SELECT id,habit_id,original_day,activity,status,added_to_day
            FROM habit_recoveries
            WHERE status IN ('pending','scheduled','rest_exempt')
            ORDER BY original_day,activity,
                     CASE WHEN status='scheduled' THEN 0 ELSE 1 END,id
        """).fetchall()]
        grouped = {}
        for rec in open_rows:
            grouped.setdefault((rec.get('original_day'), rec.get('activity')), []).append(rec)
        for same_activity in grouped.values():
            if len(same_activity) <= 1:
                continue
            for duplicate in same_activity[1:]:
                d.execute('DELETE FROM habit_recoveries WHERE id=?', (duplicate['id'],))
        d.commit()
    except Exception as exc:
        try: d.rollback()
        except Exception: pass
        warnings.append('activity_dedup_skipped')
        logger.warning('Recovery activity dedup skipped: %s', exc)

    # V183: a custom activity cannot owe Recovery for a day before it existed.
    # This also repairs legacy ghost rows caused by recurring activities being
    # projected backward immediately after creation.
    try:
        custom_open = [dict(r) for r in d.execute("""
            SELECT hr.id,hr.original_day,hr.activity,re.effective_from
            FROM habit_recoveries hr
            JOIN routine_extra re
              ON hr.activity=('extra_' || CAST(re.id AS TEXT))
            WHERE hr.status IN ('pending','scheduled','rest_exempt')
        """).fetchall()]
        for rec in custom_open:
            effective = str(rec.get('effective_from') or '')[:10]
            original = str(rec.get('original_day') or '')[:10]
            if effective and original and original < effective:
                d.execute('DELETE FROM habit_recoveries WHERE id=?', (rec['id'],))
        d.commit()
    except Exception as exc:
        try: d.rollback()
        except Exception: pass
        warnings.append('custom_effective_date_repair_skipped')
        logger.warning('Recovery custom effective-date repair skipped: %s', exc)

    # Recovery is activity-level, not habit-level. One Life mission can feed several
    # Habits, but it must appear only once in Pending Missions.
    for item in expected_map.values():
        habit_id = item['habit_id']; habit_ids = item['habit_ids']
        day = item['original_day']; activity = item['activity']
        if day in rest_days or life_vacation_contains(vacation, day):
            continue
        try:
            if d.execute('SELECT 1 FROM routine_done WHERE day=? AND activity=?',
                         (day, activity)).fetchone():
                continue
            marked = 0
            for hid in habit_ids:
                if d.execute('SELECT 1 FROM habit_marks WHERE habit_id=? AND day=?',
                             (hid, day)).fetchone():
                    marked += 1
            if marked == len(habit_ids):
                continue

            existing_rows = [dict(r) for r in d.execute("""
                SELECT id,status,added_to_day,habit_id FROM habit_recoveries
                WHERE original_day=? AND activity=?
                  AND status IN ('pending','scheduled','rest_exempt')
                ORDER BY CASE WHEN status='scheduled' THEN 0 ELSE 1 END,id
            """, (day, activity)).fetchall()]
            if existing_rows:
                keep = existing_rows[0]
                d.execute('UPDATE habit_recoveries SET habit_id=?,title=?,updated_at=? WHERE id=?',
                          (habit_id, item['title'], now, keep['id']))
                for duplicate in existing_rows[1:]:
                    d.execute('DELETE FROM habit_recoveries WHERE id=?', (duplicate['id'],))
                if keep.get('status') == 'rest_exempt' and day not in rest_days:
                    d.execute("""UPDATE habit_recoveries
                                 SET status='pending',added_to_day='',updated_at=? WHERE id=?""",
                              (now, keep['id']))
                d.commit()
                continue

            d.execute("""INSERT INTO habit_recoveries
                (habit_id,original_day,activity,title,status,added_to_day,recovered_day,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?)""",
                (habit_id, day, activity, item['title'], 'pending', '', '', now, now))
            d.commit()
            inserted += 1
        except Exception as exc:
            try: d.rollback()
            except Exception: pass
            warnings.append(f"insert_skipped:{habit_id}:{day}")
            logger.warning('Recovery item skipped habit=%s day=%s activity=%s: %s',
                           habit_id, day, activity, exc)

    try:
        # Re-read once after the batch in case another device toggled Vacation
        # while recovery sync was running. Do not add a database query per item.
        life_vacation_exempt_recoveries(d, life_vacation_state(d), todo_life_today())
        d.commit()
        rows = [dict(r) for r in d.execute(
            "SELECT * FROM habit_recoveries ORDER BY original_day DESC,id DESC")]
    except Exception as exc:
        logger.exception('Recovery history unavailable after sync')
        # Keep the UI usable and explain the degraded state without an HTTP 500 loop.
        return jsonify(ok=False, recoveries=[], inserted=inserted,
                       repaired_ghost_marks=repaired,
                       warnings=warnings + ['history_unavailable'],
                       detail=str(exc)[:300])

    return jsonify(ok=True, recoveries=rows, inserted=inserted,
                   repaired_ghost_marks=repaired, warnings=warnings,
                   rest_days=sorted(rest_days))


@app.post('/api/recovery/<int:i>/schedule')
def recovery_schedule(i):
    """Schedule a pending mission for a day without completing or marking Habits."""
    j = request.get_json(silent=True) or {}
    day = str(j.get('day') or date.today().isoformat())[:10]
    d = db()
    row = d.execute('SELECT * FROM habit_recoveries WHERE id=?', (i,)).fetchone()
    if not row:
        return jsonify(error='Recovery mission not found'), 404
    row = dict(row)
    if row.get('status') == 'recovered':
        return jsonify(error='Mission already recovered'), 409
    if row.get('status') in ('rest_exempt', 'vacation_exempt') or life_vacation_contains(life_vacation_state(d), row['original_day']):
        return jsonify(error='Mission belongs to a protected rest or Vacation day'), 409
    d.execute("UPDATE habit_recoveries SET status='scheduled',added_to_day=?,updated_at=? WHERE id=?",
              (day, datetime.now().isoformat(timespec='seconds'), i))
    d.commit()
    updated = d.execute('SELECT * FROM habit_recoveries WHERE id=?', (i,)).fetchone()
    return jsonify(ok=True, recovery=dict(updated) if updated else None)


@app.post('/api/recovery/rest-day')
def recovery_rest_day():
    """Protect an original date as REST while preserving an auditable record."""
    j = request.get_json(silent=True) or {}
    day = str(j.get('day') or '')[:10]
    if not day:
        return jsonify(error='REST date is required'), 400
    d = db()
    # V206: archive this exact date so future weekly-shift edits do not
    # resurrect activities from a day intentionally marked REST.
    row = d.execute("SELECT value FROM study_profile WHERE key='life_rest_history_dates'").fetchone()
    try:
        history = json.loads(row['value'] or '[]') if row else []
    except Exception:
        history = []
    history = sorted({str(x)[:10] for x in history if x} | {day})
    d.execute("""INSERT INTO study_profile (key,value) VALUES (?,?)
                 ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
              ('life_rest_history_dates', json.dumps(history, ensure_ascii=False)))
    d.execute("""UPDATE habit_recoveries
                 SET status='rest_exempt',added_to_day='',updated_at=?
                 WHERE status IN ('pending','scheduled') AND original_day=?""",
              (datetime.now().isoformat(timespec='seconds'), day))
    d.commit()
    return jsonify(ok=True, rest_days=history)


@app.post('/api/recovery/unrest-day')
def recovery_unrest_day():
    """Remove an accidental REST protection and make its missed missions eligible again."""
    j = request.get_json(silent=True) or {}
    day = str(j.get('day') or '')[:10]
    if not day:
        return jsonify(error='REST date is required'), 400
    d = db()
    try:
        row = d.execute("SELECT value FROM study_profile WHERE key='life_rest_dates'").fetchone()
        raw = row['value'] if row else '[]'
        try:
            dates = json.loads(raw or '[]')
        except Exception:
            dates = []
        dates = sorted({str(x)[:10] for x in dates if str(x)[:10] and str(x)[:10] != day})
        d.execute("""INSERT INTO study_profile (key,value) VALUES (?,?)
                     ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                  ('life_rest_dates', json.dumps(dates, ensure_ascii=False)))
        history_row = d.execute("SELECT value FROM study_profile WHERE key='life_rest_history_dates'").fetchone()
        try:
            history = json.loads(history_row['value'] or '[]') if history_row else []
        except Exception:
            history = []
        history = sorted({str(x)[:10] for x in history if x and str(x)[:10] != day})
        d.execute("""INSERT INTO study_profile (key,value) VALUES (?,?)
                     ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                  ('life_rest_history_dates', json.dumps(history, ensure_ascii=False)))
        if life_shift_resolve(life_shift_profile(d), day) == 'descanso':
            life_shift_put(d, 'life_shift_unrest_'+day, '1')
        d.execute("""UPDATE habit_recoveries
                     SET status='pending',added_to_day='',updated_at=?
                     WHERE original_day=? AND status='rest_exempt'""",
                  (datetime.now().isoformat(timespec='seconds'), day))
        d.commit()
    except Exception:
        d.rollback()
        raise
    return jsonify(ok=True, rest_days=dates)


@app.post('/api/recovery/<int:i>/complete')
def recovery_complete(i):
    """Complete only a mission explicitly scheduled for the supplied recovery day."""
    j = request.get_json(silent=True) or {}
    recovered_day = str(j.get('day') or date.today().isoformat())[:10]
    confirmed = bool(j.get('confirm_complete'))
    if not confirmed:
        return jsonify(error='Explicit completion confirmation is required'), 400
    d = db()
    row = d.execute('SELECT * FROM habit_recoveries WHERE id=?', (i,)).fetchone()
    if not row:
        return jsonify(error='Recovery mission not found'), 404
    row = dict(row)
    if row.get('status') == 'recovered':
        return jsonify(ok=True)
    if life_vacation_contains(life_vacation_state(d), row['original_day']):
        return jsonify(error='Original Vacation day is protected'), 409
    if row.get('status') != 'scheduled' or row.get('added_to_day') != recovered_day:
        return jsonify(error='Mission must be scheduled for this day before completion'), 409
    raw_ids = j.get('habit_ids') or [row['habit_id']]
    habit_ids = []
    for value in raw_ids:
        try:
            hid = int(value)
        except (TypeError, ValueError):
            continue
        if hid > 0 and hid not in habit_ids:
            habit_ids.append(hid)
    if int(row['habit_id']) not in habit_ids:
        habit_ids.insert(0, int(row['habit_id']))
    now = datetime.now().isoformat(timespec='seconds')
    try:
        for habit_id in habit_ids:
            if not d.execute('SELECT 1 FROM habit_marks WHERE habit_id=? AND day=?',
                             (habit_id, row['original_day'])).fetchone():
                d.execute('INSERT INTO habit_marks (habit_id,day) VALUES (?,?)',
                          (habit_id, row['original_day']))
        existing_done = d.execute('SELECT 1 FROM routine_done WHERE day=? AND activity=?',
                                  (row['original_day'], row['activity'])).fetchone()
        if existing_done:
            d.execute('UPDATE routine_done SET note=? WHERE day=? AND activity=?',
                      (f'Recovered on {recovered_day}', row['original_day'], row['activity']))
        else:
            d.execute('INSERT INTO routine_done (day,activity,note) VALUES (?,?,?)',
                      (row['original_day'], row['activity'], f'Recovered on {recovered_day}'))
        d.execute("UPDATE habit_recoveries SET status='recovered',recovered_day=?,added_to_day='',updated_at=? WHERE id=?",
                  (recovered_day, now, i))
        d.commit()
    except Exception:
        d.rollback()
        raise
    return jsonify(ok=True)


@app.post('/api/recovery/<int:i>/reopen')
def recovery_reopen(i):
    """Return a recovered mission to Pending without relying on legacy note columns."""
    d = db()
    row = d.execute('SELECT * FROM habit_recoveries WHERE id=?', (i,)).fetchone()
    if not row:
        return jsonify(error='Recovery mission not found'), 404
    row = dict(row)
    if row.get('status') != 'recovered':
        return jsonify(error='Only recovered missions can be reopened'), 409
    if life_vacation_contains(life_vacation_state(d), row['original_day']):
        return jsonify(error='Original Vacation day is protected'), 409

    j = request.get_json(silent=True) or {}
    raw_ids = j.get('habit_ids') or [row.get('habit_id')]
    habit_ids = []
    for value in raw_ids:
        try:
            hid = int(value)
        except (TypeError, ValueError):
            continue
        if hid > 0 and hid not in habit_ids:
            habit_ids.append(hid)
    if int(row.get('habit_id')) not in habit_ids:
        habit_ids.insert(0, int(row.get('habit_id')))
    now = datetime.now().isoformat(timespec='seconds')
    try:
        # Redo reverses the Habit evidence restored by the single activity-level
        # recovery mission, even when that activity feeds several Habits.
        for habit_id in habit_ids:
            d.execute('DELETE FROM habit_marks WHERE habit_id=? AND day=?',
                      (habit_id, row.get('original_day')))

        # Remove the matching Life completion row regardless of whether an older
        # Render schema has the optional note column.
        d.execute('DELETE FROM routine_done WHERE day=? AND activity=?',
                  (row.get('original_day'), row.get('activity')))

        d.execute("""UPDATE habit_recoveries
                     SET status='pending',added_to_day='',recovered_day='',updated_at=?
                     WHERE id=?""", (now, i))
        d.commit()
    except Exception as exc:
        d.rollback()
        app.logger.exception('Recovery reopen failed for id=%s: %s', i, exc)
        return jsonify(error='Could not reopen recovery mission', detail=str(exc)), 500

    updated = d.execute('SELECT * FROM habit_recoveries WHERE id=?', (i,)).fetchone()
    return jsonify(ok=True, recovery=dict(updated) if updated else None,
                   automatic_mark_removed=True)


@app.post('/api/recovery/<int:i>/unschedule')
def recovery_unschedule(i):
    d = db()
    d.execute("""UPDATE habit_recoveries
                 SET status='pending',added_to_day='',updated_at=?
                 WHERE id=? AND status='scheduled'""",
              (datetime.now().isoformat(timespec='seconds'), i))
    d.commit()
    updated = d.execute('SELECT * FROM habit_recoveries WHERE id=?', (i,)).fetchone()
    return jsonify(ok=True, recovery=dict(updated) if updated else None)


@app.post('/api/habit/new')
def habit_new():
    db().execute('INSERT INTO habits (name) VALUES (?)',
                 (request.json['name'].strip(),))
    db().commit()
    return jsonify(ok=True)


@app.delete('/api/habit/<int:i>')
def habit_del(i):
    db().execute('DELETE FROM habit_marks WHERE habit_id=?', (i,))
    db().execute('DELETE FROM habits WHERE id=?', (i,))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/goal/new')
def goal_new():
    name = request.json['name'].strip()
    db().execute('INSERT INTO goals (name) VALUES (?)', (name,))
    db().commit()
    row = db().execute('SELECT id FROM goals WHERE name=? ORDER BY id DESC', (name,)).fetchone()
    return jsonify(ok=True, id=dict(row)['id'] if row else None)


@app.post('/api/goal')
def goal_update():
    return safe_field_update('goals', ('name', 'why', 'target', 'status', 'pct', 'next_step'),
                              ('pct',), request.json or {})


@app.delete('/api/goal/<int:i>')
def goal_del(i):
    d = db()
    d.execute('DELETE FROM goal_checkpoints WHERE goal_id=?', (i,))
    d.execute('DELETE FROM goal_logs WHERE goal_id=?', (i,))
    d.execute('DELETE FROM goal_strategy WHERE goal_id=?', (i,))
    d.execute('DELETE FROM goals WHERE id=?', (i,))
    d.commit()
    return jsonify(ok=True)


@app.post('/api/goal/checkpoint')
def goal_checkpoint_new():
    j = request.json or {}
    goal_id = to_int(j.get('goal_id'))
    title = str(j.get('title') or '').strip()[:180]
    if goal_id <= 0 or not title:
        return jsonify(error='Goal and checkpoint title are required.'), 400
    d = db()
    if not d.execute('SELECT 1 FROM goals WHERE id=?', (goal_id,)).fetchone():
        return jsonify(error='Goal not found.'), 404
    row = d.execute('SELECT COALESCE(MAX(position), -1) AS p FROM goal_checkpoints WHERE goal_id=?', (goal_id,)).fetchone()
    pos = (dict(row).get('p') if row else -1) or -1
    d.execute('INSERT INTO goal_checkpoints (goal_id,title,position,created,completed_at) VALUES (?,?,?,?,?)',
              (goal_id, title, pos + 1, datetime.now().isoformat(timespec='seconds'), ''))
    d.commit()
    return jsonify(ok=True)


@app.post('/api/goal/checkpoint/toggle')
def goal_checkpoint_toggle():
    j = request.json or {}
    checkpoint_id = to_int(j.get('id'))
    done = 1 if to_int(j.get('done')) else 0
    d = db()
    row = d.execute('SELECT goal_id, done FROM goal_checkpoints WHERE id=?', (checkpoint_id,)).fetchone()
    if not row:
        return jsonify(error='Checkpoint not found.'), 404
    completed_at = datetime.now().isoformat(timespec='seconds') if done else ''
    d.execute(
        'UPDATE goal_checkpoints SET done=?, completed_at=? WHERE id=?',
        (done, completed_at, checkpoint_id),
    )
    d.commit()
    return jsonify(ok=True, retention_days=CHECKPOINT_RETENTION_DAYS)


@app.delete('/api/goal/checkpoint/<int:i>')
def goal_checkpoint_del(i):
    db().execute('DELETE FROM goal_checkpoints WHERE id=?', (i,))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/goal/log')
def goal_log_new():
    j = request.json or {}
    goal_id = to_int(j.get('goal_id'))
    note = str(j.get('note') or '').strip()[:600]
    if goal_id <= 0 or not note:
        return jsonify(error='Goal and field note are required.'), 400
    d = db()
    if not d.execute('SELECT 1 FROM goals WHERE id=?', (goal_id,)).fetchone():
        return jsonify(error='Goal not found.'), 404
    d.execute('INSERT INTO goal_logs (goal_id,note,created) VALUES (?,?,?)',
              (goal_id, note, datetime.now().isoformat(timespec='seconds')))
    d.commit()
    return jsonify(ok=True)


@app.post('/api/achievement/unlock')
def achievement_unlock():
    j = request.json or {}
    akey = re.sub(r'[^a-z0-9_-]', '', str(j.get('key') or '').lower())[:80]
    if not akey:
        return jsonify(error='Achievement key is required.'), 400
    d = db()
    if not d.execute('SELECT 1 FROM achievement_unlocks WHERE akey=?', (akey,)).fetchone():
        d.execute(
            'INSERT INTO achievement_unlocks (akey, unlocked_at) VALUES (?,?)',
            (akey, datetime.now().isoformat(timespec='seconds')),
        )
        d.commit()
    return jsonify(ok=True)


@app.delete('/api/goal/log/<int:i>')
def goal_log_del(i):
    db().execute('DELETE FROM goal_logs WHERE id=?', (i,))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/goal/strategy')
def goal_strategy_save():
    j = request.json or {}
    goal_id = to_int(j.get('goal_id'))
    if goal_id <= 0:
        return jsonify(error='Goal is required.'), 400
    threat = str(j.get('threat') or 'Stable').strip()[:30]
    allowed = {'Stable', 'Under watch', 'High risk', 'Critical'}
    if threat not in allowed:
        threat = 'Stable'
    values = (
        goal_id,
        str(j.get('obstacle') or '').strip()[:240],
        threat,
        str(j.get('strategy') or '').strip()[:400],
        str(j.get('next_action') or '').strip()[:240],
        datetime.now().isoformat(timespec='seconds'),
    )
    d = db()
    d.execute('DELETE FROM goal_strategy WHERE goal_id=?', (goal_id,))
    d.execute('INSERT INTO goal_strategy (goal_id,obstacle,threat,strategy,next_action,updated) VALUES (?,?,?,?,?,?)', values)
    d.commit()
    return jsonify(ok=True)


# Dated Life schedule: the weekly template is only the initial seed.
LIFE_SHIFT_ALLOWED = {'7-16', '8-17', '9-18', '10-19', '12-21', 'sabado', 'sabado11', 'libre', 'descanso'}


def life_shift_profile(d):
    # PGConn passes parameters to psycopg2 even on parameterless SQL. A literal
    # percent sign in a LIKE pattern is interpreted as a formatting marker.
    rows = d.execute(
        "SELECT key,value FROM study_profile WHERE key LIKE ? OR key LIKE ?",
        ('life_shift_%', 'life_rest_%'),
    )
    return {r['key']: r['value'] for r in rows
            if r['key'].startswith(('life_shift_', 'life_rest_'))}


def life_shift_prepare_state(d):
    """Schedule migration must never prevent the entire dashboard from loading."""
    # Finish prior state operations before the isolated schedule transaction.
    d.commit()
    try:
        life_shift_ensure(d, todo_life_today())
        d.commit()
    except Exception:
        d.rollback()
        logger.exception('Dated work schedule initialization failed; /api/state will continue with existing records')


def life_shift_put(d, key, value):
    d.execute("INSERT INTO study_profile (key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def life_shift_resolve(profile, day):
    """Known schedule only. Never infer a pre-migration weekday from today's template."""
    try:
        target = date.fromisoformat(day)
        seed = json.loads(profile.get('life_shift_seed', '{}'))
        if day < seed['start']:
            return None
        if profile.get('life_shift_unrest_'+day) == '1':
            return 'libre'
        wd = target.weekday()
        choices = [(k[-10:], v) for k, v in profile.items() if k.startswith('life_shift_date_')
                   and k[-10:] <= day and v in LIFE_SHIFT_ALLOWED and date.fromisoformat(k[-10:]).weekday() == wd]
        return max(choices)[1] if choices else seed['defaults'].get(str(wd), 'libre')
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def life_shift_ensure(d, today):
    """Persist the seed once and materialize elapsed dates, including offline weeks."""
    profile = life_shift_profile(d)
    if 'life_shift_seed' not in profile:
        defaults = {str(r['weekday']): r['shift'] for r in d.execute('SELECT weekday,shift FROM week_shifts')}
        seed = {'start': today, 'defaults': defaults}
        d.execute("INSERT INTO study_profile (key,value) VALUES (?,?) ON CONFLICT(key) DO NOTHING", ('life_shift_seed', json.dumps(seed)))
        # Retain only historical rests supported by an explicit legacy interval.
        try:
            history = set(json.loads(profile.get('life_rest_history_dates', '[]')))
        except (TypeError, ValueError):
            history = set()
        for wd, value in defaults.items():
            if value != 'descanso':
                continue
            try:
                cursor = date.fromisoformat(profile.get('life_rest_since_'+wd, ''))
            except (ValueError, TypeError):
                continue
            end = date.fromisoformat(today)
            while cursor < end:
                if cursor.weekday() == int(wd):
                    history.add(cursor.isoformat())
                cursor += timedelta(days=1)
        if history:
            life_shift_put(d, 'life_rest_history_dates', json.dumps(sorted(history)))
        profile = life_shift_profile(d)
    seed = json.loads(profile['life_shift_seed'])
    cursor = date.fromisoformat(profile.get('life_shift_closed_through', seed['start']))
    if 'life_shift_closed_through' in profile:
        cursor += timedelta(days=1)
    end = date.fromisoformat(today)
    while cursor < end:
        iso = cursor.isoformat()
        key = 'life_shift_date_'+iso
        value = life_shift_resolve(profile, iso)
        if key not in profile and value is not None:
            d.execute("INSERT INTO study_profile (key,value) VALUES (?,?) ON CONFLICT(key) DO NOTHING", (key, value))
            profile[key] = value
        cursor += timedelta(days=1)
    if end > date.fromisoformat(seed['start']):
        life_shift_put(d, 'life_shift_closed_through', (end-timedelta(days=1)).isoformat())
    return life_shift_profile(d)


@app.post('/api/shift')
def shift():
    """Change an exact upcoming date. Past days cannot be rewritten here."""
    j = request.json or {}
    try:
        weekday = int(j['weekday'])
    except (KeyError, TypeError, ValueError):
        return jsonify(error='Invalid weekday'), 400
    next_shift = str(j.get('shift') or '')
    if weekday not in range(7) or next_shift not in LIFE_SHIFT_ALLOWED:
        return jsonify(error='Invalid shift'), 400
    today = todo_life_today()
    now = date.fromisoformat(today)
    # Fixed Monday–Sunday block. Only Sunday advances to next week's Monday.
    # Past dates remain visible within the current block, but cannot be edited.
    start = now + timedelta(days=1) if now.weekday() == 6 else now - timedelta(days=now.weekday())
    try:
        target = date.fromisoformat(j.get('day') or (start+timedelta(days=weekday)).isoformat())
    except (TypeError, ValueError):
        return jsonify(error='Invalid date'), 400
    if target.weekday() != weekday or not start <= target <= start+timedelta(days=6) or target < now:
        return jsonify(error='Only today or a future date in the displayed work week can be edited'), 400
    day = target.isoformat()
    d = db()
    try:
        profile = life_shift_ensure(d, today)
        prev = life_shift_resolve(profile, day)
        life_shift_put(d, 'life_shift_date_'+day, next_shift)
        d.execute('DELETE FROM study_profile WHERE key=?', ('life_shift_unrest_'+day,))
        # Explicit future REST protection can be removed by choosing work/day off
        # for that SAME date only. Never touch an earlier date or its marks.
        if next_shift != 'descanso':
            for key in ('life_rest_dates','life_rest_history_dates'):
                try:
                    dates = json.loads(profile.get(key, '[]'))
                    if day in dates:
                        life_shift_put(d, key, json.dumps([x for x in dates if x != day]))
                except (ValueError, TypeError):
                    pass
            d.execute("UPDATE habit_recoveries SET status='pending',added_to_day='',updated_at=? WHERE original_day=? AND status='rest_exempt'", (datetime.now().isoformat(timespec='seconds'), day))
        d.commit()
    except Exception:
        d.rollback()
        raise
    return jsonify(ok=True, day=day, previous_shift=prev, shift=next_shift)


@app.post('/api/career/new')
def career_new():
    j = request.json
    name = j['name'].strip()
    icon = j.get('icon', '🎯')
    db().execute('INSERT INTO careers (name, icon) VALUES (?,?)', (name, icon))
    db().commit()
    row = db().execute('SELECT id FROM careers WHERE name=? AND icon=? ORDER BY id DESC', (name, icon)).fetchone()
    return jsonify(ok=True, id=dict(row)['id'] if row else None)


@app.post('/api/career')
def career_update():
    j = request.json or {}
    field = j.get('field')
    if field not in ('name', 'icon', 'step', 'course', 'pct', 'active', 'bank', 'goal_id'):
        return jsonify(error='Field not allowed'), 400
    try:
        cid = int(j.get('id'))
    except (TypeError, ValueError):
        return jsonify(error='Invalid career id'), 400
    if field in ('step', 'pct', 'bank'):
        row = db().execute('SELECT name FROM careers WHERE id=?', (cid,)).fetchone()
        if row and re.search(r'ingl|english', str(row['name'] or ''), re.I):
            return jsonify(error='English progress is derived from assessments'), 409
    if field == 'active':
        try:
            desired = 1 if int(j.get('value') or 0) else 0
        except (TypeError, ValueError):
            desired = 0
        if desired:
            current = db().execute('SELECT active FROM careers WHERE id=?', (cid,)).fetchone()
            if not current:
                return jsonify(error='Career not found'), 404
            if not int(dict(current).get('active') or 0):
                focused = db().execute('SELECT COUNT(*) AS n FROM careers WHERE active=1').fetchone()
                if int(dict(focused).get('n') or 0) >= 2:
                    return jsonify(error='Maximum 2 focus careers at the same time'), 409
            db().execute('UPDATE careers SET active=1 WHERE id=?', (cid,))
        else:
            db().execute('UPDATE careers SET active=0 WHERE id=?', (cid,))
    else:
        val = int(j.get('value') or 0) if field in ('step', 'pct', 'bank') else j.get('value')
        if field == 'goal_id' and (val == '' or val is None):
            val = None
        db().execute(f'UPDATE careers SET {field}=? WHERE id=?', (val, cid))
    db().commit()
    return jsonify(ok=True)


@app.delete('/api/career/<int:i>')
def career_del(i):
    db().execute('DELETE FROM career_courses WHERE career_id=?', (i,))
    db().execute('DELETE FROM careers WHERE id=?', (i,))
    db().commit()
    return jsonify(ok=True)


def _skill_normalized_name(value):
    value = re.sub(r'[^a-z0-9+#. ]+', ' ', str(value or '').strip().lower())
    return re.sub(r'\s+', ' ', value).strip()


def _save_course_skills(con, course_id, items, replace=False):
    if replace:
        con.execute('DELETE FROM course_skills WHERE course_id=?', (course_id,))
    seen = set()
    for raw in items or []:
        if isinstance(raw, dict):
            name = str(raw.get('name') or '').strip()
            source = str(raw.get('source') or 'suggested').strip() or 'suggested'
            category = str(raw.get('category') or 'General').strip() or 'General'
        else:
            name, source, category = str(raw or '').strip(), 'manual', 'General'
        normalized = _skill_normalized_name(name)
        if not name or not normalized or normalized in seen:
            continue
        seen.add(normalized)
        row = con.execute('SELECT id FROM skills WHERE normalized_name=?', (normalized,)).fetchone()
        if row:
            skill_id = dict(row)['id']
        else:
            con.execute(
                'INSERT INTO skills (name,normalized_name,category,created_at) VALUES (?,?,?,?)',
                (name[:120], normalized[:140], category[:80], datetime.now().isoformat(timespec='seconds'))
            )
            row = con.execute('SELECT id FROM skills WHERE normalized_name=?', (normalized,)).fetchone()
            skill_id = dict(row)['id']
        if not con.execute(
            'SELECT 1 FROM course_skills WHERE course_id=? AND skill_id=?',
            (course_id, skill_id)
        ).fetchone():
            con.execute(
                'INSERT INTO course_skills (course_id,skill_id,source,created_at) VALUES (?,?,?,?)',
                (course_id, skill_id, source[:30], datetime.now().isoformat(timespec='seconds'))
            )


@app.post('/api/career/course/new')
def career_course_new():
    j = request.json or {}
    title = str(j.get('title') or '').strip()
    platform = str(j.get('platform') or 'Other').strip()[:80] or 'Other'
    try:
        career_id = int(j.get('career_id'))
        step = max(0, min(3, int(j.get('step') or 0)))
        pct = max(0, min(100, int(j.get('pct') or 0)))
    except (TypeError, ValueError):
        return jsonify(error='Invalid course data'), 400
    if not title:
        return jsonify(error='Course name is required'), 400
    if not db().execute('SELECT 1 FROM careers WHERE id=?', (career_id,)).fetchone():
        return jsonify(error='Career not found'), 404
    active_count = db().execute('SELECT COUNT(*) AS n FROM career_courses WHERE career_id=?', (career_id,)).fetchone()
    if active_count and int(dict(active_count).get('n') or 0) >= 5:
        return jsonify(error='This route already has the maximum of 5 active courses'), 409
    now = datetime.now().isoformat(timespec='seconds')
    db().execute(
        '''INSERT INTO career_courses (career_id,step,title,platform,pct,created_at,updated_at)
           VALUES (?,?,?,?,?,?,?)''',
        (career_id, step, title[:180], platform, pct, now, now)
    )
    db().commit()
    row = db().execute('SELECT id FROM career_courses ORDER BY id DESC LIMIT 1').fetchone()
    return jsonify(ok=True, id=dict(row)['id'] if row else None)


@app.post('/api/career/course')
def career_course_update():
    j = request.json or {}
    field = str(j.get('field') or '')
    if field not in ('title', 'platform', 'pct', 'step'):
        return jsonify(error='Field not allowed'), 400
    try:
        course_id = int(j.get('id'))
    except (TypeError, ValueError):
        return jsonify(error='Invalid course id'), 400
    row = db().execute('SELECT * FROM career_courses WHERE id=?', (course_id,)).fetchone()
    if not row:
        return jsonify(error='Course not found'), 404
    value = j.get('value')
    if field == 'pct':
        try:
            value = max(0, min(100, int(value or 0)))
        except (TypeError, ValueError):
            return jsonify(error='Progress must be between 0 and 100'), 400
    elif field == 'step':
        try:
            value = max(0, min(3, int(value or 0)))
        except (TypeError, ValueError):
            return jsonify(error='Invalid stage'), 400
    else:
        value = str(value or '').strip()
        if field == 'title' and not value:
            return jsonify(error='Course name is required'), 400
        value = value[:180 if field == 'title' else 80]
    db().execute(
        f'UPDATE career_courses SET {field}=?, updated_at=? WHERE id=?',
        (value, datetime.now().isoformat(timespec='seconds'), course_id)
    )
    db().commit()
    return jsonify(ok=True)


@app.delete('/api/career/course/<int:i>')
def career_course_del(i):
    db().execute('DELETE FROM career_courses WHERE id=?', (i,))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/career/course/complete')
def career_course_complete():
    j = request.json or {}
    try:
        active_id = int(j.get('course_id'))
    except (TypeError, ValueError):
        return jsonify(error='Invalid course'), 400
    d = db()
    row = d.execute(
        '''SELECT cc.*, c.name AS career_name FROM career_courses cc
           JOIN careers c ON c.id=cc.career_id WHERE cc.id=?''',
        (active_id,)
    ).fetchone()
    if not row:
        return jsonify(error='Course not found'), 404
    course = dict(row)
    try:
        d.execute(
            '''INSERT INTO courses_done
               (career,title,finished_on,career_id,step,platform)
               VALUES (?,?,?,?,?,?)''',
            (course['career_name'], course['title'], date.today().isoformat(),
             course['career_id'], course['step'], course.get('platform') or 'Other')
        )
        done_row = d.execute('SELECT id FROM courses_done ORDER BY id DESC LIMIT 1').fetchone()
        done_id = dict(done_row)['id']
        _save_course_skills(d, done_id, j.get('skills') or [], replace=True)
        d.execute('DELETE FROM career_courses WHERE id=?', (active_id,))
        d.commit()
    except Exception:
        d.rollback()
        raise
    return jsonify(ok=True, id=done_id)


@app.post('/api/career/advance-stage')
def career_advance_stage():
    j = request.json or {}
    try:
        career_id = int(j.get('career_id'))
    except (TypeError, ValueError):
        return jsonify(error='Invalid career'), 400
    row = db().execute('SELECT * FROM careers WHERE id=?', (career_id,)).fetchone()
    if not row:
        return jsonify(error='Career not found'), 404
    career = dict(row)
    if re.search(r'ingl|english', str(career.get('name') or ''), re.I):
        return jsonify(error='English progress is derived from assessments'), 409
    current = max(0, min(3, int(career.get('step') or 0)))
    target = min(4, current + 1)
    bank = target * 25
    # step stays at 3 when the whole path is conquered; bank carries 100%.
    db().execute('UPDATE careers SET step=?, bank=?, course=?, pct=? WHERE id=?',
                 (min(target, 3), bank, '', 0, career_id))
    db().commit()
    return jsonify(ok=True, step=min(target, 3), bank=bank, completed=target >= 4)


@app.post('/api/course/done')
def course_done():
    j = request.json or {}
    title = str(j.get('title') or '').strip()
    if not title:
        return jsonify(error='Course name is required'), 400
    d = db()
    try:
        career_id = int(j.get('career_id')) if j.get('career_id') not in ('', None) else None
    except (TypeError, ValueError):
        career_id = None
    try:
        step = max(0, min(3, int(j.get('step') or 0)))
    except (TypeError, ValueError):
        step = 0
    career_name = str(j.get('career') or '').strip()
    platform = str(j.get('platform') or 'Other').strip()[:80] or 'Other'
    if career_id and not career_name:
        row = d.execute('SELECT name FROM careers WHERE id=?', (career_id,)).fetchone()
        if row:
            career_name = dict(row)['name']
    try:
        d.execute(
            'INSERT INTO courses_done (career,title,finished_on,career_id,step,platform) VALUES (?,?,?,?,?,?)',
            (career_name, title, j.get('finished_on') or date.today().isoformat(), career_id, step, platform)
        )
        row = d.execute('SELECT id FROM courses_done ORDER BY id DESC LIMIT 1').fetchone()
        course_id = dict(row)['id']
        _save_course_skills(d, course_id, j.get('skills') or [], replace=True)
        d.commit()
    except Exception:
        d.rollback()
        raise
    return jsonify(ok=True, id=course_id)


@app.post('/api/course/skills')
def course_skills_save():
    j = request.json or {}
    try:
        course_id = int(j.get('course_id'))
    except (TypeError, ValueError):
        return jsonify(error='Invalid course'), 400
    d = db()
    if not d.execute('SELECT 1 FROM courses_done WHERE id=?', (course_id,)).fetchone():
        return jsonify(error='Course not found'), 404
    try:
        _save_course_skills(d, course_id, j.get('skills') or [], replace=True)
        d.commit()
    except Exception:
        d.rollback()
        raise
    return jsonify(ok=True)


@app.delete('/api/course/<int:i>')
def course_del(i):
    d = db()
    try:
        d.execute('DELETE FROM course_skills WHERE course_id=?', (i,))
        d.execute('DELETE FROM courses_done WHERE id=?', (i,))
        d.commit()
    except Exception:
        d.rollback()
        raise
    return jsonify(ok=True)


@app.post('/api/routine_hide')
def routine_hide():
    j = request.json
    akey = j['akey']
    scope = j.get('scope', 'day')   # 'day' = solo esa fecha, 'week' = todos esos días
    if scope == 'week':
        wd = int(j['weekday'])
        cur = db().execute('SELECT 1 FROM routine_hidden WHERE weekday=? AND akey=?', (wd, akey)).fetchone()
        if cur:
            db().execute('DELETE FROM routine_hidden WHERE weekday=? AND akey=?', (wd, akey))
        else:
            db().execute('INSERT INTO routine_hidden (weekday, akey) VALUES (?,?)', (wd, akey))
    else:
        day = j['day']
        cur = db().execute('SELECT 1 FROM routine_hidden_day WHERE day=? AND akey=?', (day, akey)).fetchone()
        if cur:
            db().execute('DELETE FROM routine_hidden_day WHERE day=? AND akey=?', (day, akey))
        else:
            db().execute('INSERT INTO routine_hidden_day (day, akey) VALUES (?,?)', (day, akey))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/routine_extra/new')
def routine_extra_new():
    j = request.json
    explicit_day = str(j.get('day') or '').strip()[:10]
    effective_from = str(j.get('effective_from') or explicit_day or date.today().isoformat()).strip()[:10]
    db().execute('INSERT INTO routine_extra (time, title, descr, weekday, day, habit, scheduled, effective_from, weekdays_json) VALUES (?,?,?,?,?,?,?,?,?)',
                 (j.get('time', ''), j['title'].strip(), j.get('descr', ''),
                  int(j.get('weekday', -1)), explicit_day, j.get('habit', ''),
                  1 if j.get('scheduled') else 0, effective_from,
                  json.dumps(sorted(set(int(x) for x in (j.get('weekdays') or []) if int(x) in range(7))))))
    db().commit()
    return jsonify(ok=True)


@app.patch('/api/routine_extra/<int:i>')
def routine_extra_update(i):
    """V170: edit a custom Life activity without recreating or moving its schedule."""
    j = request.json or {}
    row = db().execute('SELECT * FROM routine_extra WHERE id=?', (i,)).fetchone()
    if not row:
        return jsonify(error='Activity not found'), 404
    title = str(j.get('title') or '').strip()
    if not title:
        return jsonify(error='Activity name is required'), 400
    with transaction() as con:
        todo_id = dict(row).get('todo_id')
        if todo_id:
            todo_life_lock(con, todo_id)
            if todo_life_checks(con, i):
                return jsonify(error='Completed activity history is protected'), 409
        con.execute("UPDATE routine_extra SET time=?, title=?, descr=?, habit=? WHERE id=?",
                    (str(j.get('time') or ''), title, str(j.get('descr') or ''),
                     str(j.get('habit') or ''), i))
        if todo_id:
            con.execute('UPDATE todos SET texto=? WHERE id=? AND done=0', (title, todo_id))
    return jsonify(ok=True)


@app.delete('/api/routine_extra/<int:i>')
def routine_extra_del(i):
    with transaction() as con:
        row = con.execute('SELECT todo_id FROM routine_extra WHERE id=?', (i,)).fetchone()
        todo_id = dict(row).get('todo_id') if row else None
        if todo_id:
            todo_life_lock(con, todo_id)
            if todo_life_checks(con, i):
                return jsonify(error='Completed activity history is protected'), 409
        # Removing a pending linked activity returns its note to the notebook.
        con.execute('DELETE FROM routine_extra WHERE id=?', (i,))
    return jsonify(ok=True)


@app.post('/api/shopping/new')
def shopping_new():
    j = request.get_json(silent=True) or {}
    name = str(j.get('name') or '').strip()
    if not name:
        return jsonify(error='Write the supply or errand first'), 400

    con = db()
    stage = 'shopping schema repair'
    try:
        # V203: /api/state can load successfully even when an old production DB
        # still has a partial V170 Shopping migration. New-item creation reads
        # bought_at and writes finance/link fields, so repair those columns here.
        _ensure_shopping_finance_schema(con)
        _ensure_shopping_order_schema(con)
        _ensure_wishlist_shopping_link_schema(con)

        # Skincare normalization is secondary to adding the Shopping copy. Its
        # helper now repairs a missing legacy dreams.bought column before UPDATE.
        stage = 'Wishlist Skincare normalization'
        _ensure_skincare_unclaimed(con)

        # Only explicit non-Skincare Wishlist copies carry a link back to their target.
        # Ordinary Shopping requests and replenishable Skincare copies remain unlinked.
        stage = 'Wishlist reference validation'
        wishlist_dream_id = None
        raw_dream_id = j.get('wishlist_dream_id')
        if raw_dream_id is not None and str(raw_dream_id).strip() != '':
            try:
                requested_dream_id = int(raw_dream_id)
            except (TypeError, ValueError):
                return jsonify(error='Invalid Wishlist reference'), 400
            dream_row = con.execute(
                'SELECT id, category FROM dreams WHERE id=?', (requested_dream_id,)
            ).fetchone()
            if not dream_row:
                return jsonify(error='Wishlist item not found'), 404
            if not re.search(r'skincare', str(dict(dream_row).get('category') or ''), re.I):
                wishlist_dream_id = requested_dream_id
                existing = con.execute(
                    'SELECT id, bought_at FROM shopping WHERE wishlist_dream_id=? ORDER BY id DESC LIMIT 1',
                    (wishlist_dream_id,)
                ).fetchone()
                if existing:
                    existing_item = dict(existing)
                    return jsonify(ok=True, already_exists=True,
                                   shopping_id=existing_item['id'],
                                   purchased=bool(str(existing_item.get('bought_at') or '').strip()))

        stage = 'Shopping item insert'
        next_order = con.execute(
            "SELECT COALESCE(MAX(sort_order),0)+1 AS next_order FROM shopping WHERE bought_at IS NULL OR bought_at=''"
        ).fetchone()
        position = int(dict(next_order).get('next_order') or 1) if next_order else 1
        con.execute(
            'INSERT INTO shopping (name, slots, done, created, sort_order, wishlist_dream_id) VALUES (?,?,?,?,?,?)',
            (name, int(j.get('slots') or 1), 0, date.today().isoformat(), position, wishlist_dream_id)
        )
        con.commit()
        return jsonify(ok=True, wishlist_dream_id=wishlist_dream_id)
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
        logger.exception('V203 /api/shopping/new failed during %s', stage)
        return jsonify(error='Could not add this item to Shopping. The server recorded the failure.'), 500


@app.post('/api/shopping/reorder')
def shopping_reorder():
    """Persist the exact visual order of pending Hunter Supply Request items."""
    j = request.json or {}
    raw_ids = j.get('ids')
    if not isinstance(raw_ids, list):
        return jsonify(error='Invalid shopping order'), 400
    try:
        ids = [int(value) for value in raw_ids]
    except (TypeError, ValueError):
        return jsonify(error='Invalid shopping item in order'), 400
    if any(value <= 0 for value in ids) or len(ids) != len(set(ids)):
        return jsonify(error='Shopping order contains invalid or repeated items'), 400

    con = db()
    _ensure_shopping_order_schema(con)
    with transaction() as tx:
        active_rows = tx.execute(
            "SELECT id FROM shopping WHERE bought_at IS NULL OR bought_at='' ORDER BY sort_order, id"
        ).fetchall()
        active_ids = [int(dict(row)['id']) for row in active_rows]
        if set(ids) != set(active_ids) or len(ids) != len(active_ids):
            return jsonify(error='The shopping list changed. Refresh and try again.'), 409
        for position, item_id in enumerate(ids, start=1):
            tx.execute(
                "UPDATE shopping SET sort_order=? WHERE id=? AND (bought_at IS NULL OR bought_at='')",
                (position, item_id)
            )
    return jsonify(ok=True, count=len(ids))


@app.post('/api/todo/new')
def todo_new():
    j = request.json or {}
    texto = (j.get('texto') or '').strip()
    if not texto:
        return jsonify(error='Write something first'), 400
    db().execute('INSERT INTO todos (texto, done, created, completed_at) VALUES (?,?,?,?)',
                 (texto, 0, date.today().isoformat(), ''))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/todo/schedule')
def todo_schedule():
    j = request.get_json(silent=True) or {}
    try:
        tid = int(j.get('id'))
    except (TypeError, ValueError):
        return jsonify(error='Invalid note'), 400
    today = todo_life_today()
    day = todo_life_date(j.get('day'))
    time = str(j.get('time') or '').strip()
    descr = str(j.get('descr') or '').strip()
    habit = str(j.get('habit') or '').strip()
    if not day or day < today or (time and not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', time)):
        return jsonify(error='Choose today or a future date and a valid time'), 400
    if len(descr) > 2000:
        return jsonify(error='Description is too long'), 400
    with transaction() as con:
        todo_life_lock(con, tid)
        note = con.execute('SELECT * FROM todos WHERE id=?', (tid,)).fetchone()
        if not note:
            return jsonify(error='Note not found'), 404
        note = dict(note)
        if note['done']:
            return jsonify(error='This note is already completed'), 409
        if habit and not con.execute('SELECT 1 FROM habits WHERE name=?', (habit,)).fetchone():
            return jsonify(error='Linked habit not found'), 400
        old = con.execute('SELECT id,title FROM routine_extra WHERE todo_id=?', (tid,)).fetchone()
        if old:
            eid = dict(old)['id']
            if todo_life_checks(con, eid):
                return jsonify(error='This activity is already completed'), 409
            con.execute('UPDATE routine_extra SET time=?,descr=?,day=?,effective_from=?,habit=? WHERE id=?',
                        (time, descr, day, day, habit, eid))
        else:
            con.execute("""INSERT INTO routine_extra
                (time,title,descr,weekday,day,habit,scheduled,effective_from,weekdays_json,todo_id)
                VALUES (?,?,?,-1,?,?,0,?,'',?)""",
                (time, note['texto'], descr, day, habit, day, tid))
            eid = dict(con.execute('SELECT id FROM routine_extra WHERE todo_id=?', (tid,)).fetchone())['id']
    return jsonify(ok=True, extra_id=eid, day=day)


@app.post('/api/todo/toggle')
def todo_toggle():
    j = request.json or {}
    tid = int(j['id'])
    with transaction() as con:
        todo_life_lock(con, tid)
        row = con.execute('SELECT done FROM todos WHERE id=?', (tid,)).fetchone()
        if not row:
            return jsonify(error='no encontrado'), 404
        if con.execute('SELECT 1 FROM routine_extra WHERE todo_id=?', (tid,)).fetchone():
            return jsonify(error='Complete or reopen this activity in Life'), 409
        next_done = 0 if dict(row)['done'] else 1
        completed_at = todo_life_today() if next_done else ''
        con.execute('UPDATE todos SET done=?, completed_at=? WHERE id=?',
                    (next_done, completed_at, tid))
    return jsonify(ok=True)


@app.delete('/api/todo/<int:i>')
def todo_del(i):
    with transaction() as con:
        todo_life_lock(con, i)
        linked = con.execute('SELECT id FROM routine_extra WHERE todo_id=?', (i,)).fetchone()
        if linked:
            eid = dict(linked)['id']
            if not todo_life_checks(con, eid):
                con.execute('DELETE FROM routine_extra WHERE id=?', (eid,))
            else:
                con.execute('UPDATE routine_extra SET todo_id=-id WHERE id=?', (eid,))
        con.execute('DELETE FROM todos WHERE id=?', (i,))
    return jsonify(ok=True)


@app.post('/api/todo/clear_done')
def todo_clear_done():
    """Elimina los pendientes completados en una sola operación atómica."""
    with transaction() as con:
        con.execute('UPDATE routine_extra SET todo_id=-id WHERE todo_id IN (SELECT id FROM todos WHERE done=1)')
        cur = con.execute('DELETE FROM todos WHERE done=1')
    return jsonify(ok=True, deleted=max(cur.rowcount or 0, 0))


SHOPPING_CARD_ROUTES = {
    'Davivienda': ('Tarjeta DV', 'Tarjeta DV — Jefe Final'),
    'Tarjeta DV': ('Tarjeta DV', 'Tarjeta DV — Jefe Final'),
    'ADDI': ('ADDI', 'ADDI'),
    'Codensa': ('Codensa', 'Codensa'),
    'Banco de Bogotá': ('Banco de Bogotá', 'Banco de Bogotá'),
    'Tarjeta Nicole': ('Tarjeta Nicole', 'Tarjeta Nicole'),
}
SHOPPING_CASH_METHODS = {'Efectivo', 'Nequi'}
CARD_PAYMENT_ITEMS = {
    'Tarjeta DV': 'Tarjeta DV',
    'Tarjeta DV — Jefe Final': 'Tarjeta DV',
    'ADDI': 'ADDI',
    'Codensa': 'Codensa',
    'Banco de Bogotá': 'Banco de Bogotá',
    'Tarjeta Nicole': 'Tarjeta Nicole',
}


def _ensure_card_balance_schema(con):
    """V176: self-heal every column/table used by card balance and rescheduling.
    This must remain independent from historical migration markers because production
    databases may already have V171 recorded before newer columns existed.
    """
    for table, col, decl in (
        ('services', 'card_charge_from', "TEXT DEFAULT ''"),
        ('compras', 'source_type', "TEXT DEFAULT ''"),
        ('compras', 'source_id', 'INTEGER DEFAULT NULL'),
        ('compras', 'source_month', "TEXT DEFAULT ''"),
        ('compras', 'refinance_baseline', 'INTEGER DEFAULT 0'),
        ('detalle_items', 'check_offset', 'INTEGER DEFAULT 0'),
        # V194: payment history columns are operational schema, not an optional
        # migration detail.  Production may contain the V193 marker even if an
        # ALTER failed during deploy, so self-heal them on every relevant request.
        ('payment_checks', 'source_type', "TEXT DEFAULT ''"),
        ('payment_checks', 'payment_method', "TEXT DEFAULT ''")):
        try:
            con.execute(f'ALTER TABLE {table} ADD COLUMN {col} {decl}')
            con.commit()
        except Exception:
            try: con.rollback()
            except Exception: pass
    con.execute('''CREATE TABLE IF NOT EXISTS service_card_charges (
        service_id INTEGER NOT NULL, month_key TEXT NOT NULL, compra_id INTEGER NOT NULL,
        amount INTEGER DEFAULT 0, method TEXT DEFAULT '', created TEXT DEFAULT '',
        PRIMARY KEY (service_id, month_key))''')
    con.execute('''CREATE TABLE IF NOT EXISTS card_payment_allocations (
        item TEXT NOT NULL, due_month TEXT NOT NULL, compra_id INTEGER NOT NULL,
        amount INTEGER DEFAULT 0, PRIMARY KEY (item, due_month, compra_id))''')
    con.commit()


def _plan_month_index(con, month_key):
    """Translate YYYY-MM to the current 12-month plan index."""
    try:
        year_s, month_s = str(month_key).split('-', 1)
        year, month_num = int(year_s), int(month_s)
    except Exception:
        return -1
    if not (1 <= month_num <= 12):
        return -1
    names = ('enero','febrero','marzo','abril','mayo','junio',
             'julio','agosto','septiembre','octubre','noviembre','diciembre')
    row = con.execute("SELECT value FROM config WHERE key='plan'").fetchone()
    if not row:
        return -1
    try:
        plan = json.loads(dict(row)['value'])
    except Exception:
        return -1
    needle_name, needle_year = names[month_num - 1], str(year)
    for i, label in enumerate(plan.get('months') or []):
        low = str(label or '').lower()
        if needle_name in low and needle_year in low:
            return i
    return -1


def _card_creditor_for_method(method):
    route = SHOPPING_CARD_ROUTES.get(str(method or '').strip())
    return route[0] if route else ''


def _card_creditor_for_item(item):
    return CARD_PAYMENT_ITEMS.get(str(item or '').strip(), '')


def _purchase_due_for_month(purchase, month_index):
    valor = int(purchase.get('valor') or 0)
    cuotas = max(1, int(purchase.get('cuotas') or 1))
    start = int(purchase.get('start') or 0)
    baseline = max(0, int(purchase.get('refinance_baseline') or 0))
    principal = max(valor - baseline, 0)
    if purchase.get('creditor') in ('Tarjeta DV', 'Codensa', 'Banco de Bogotá', 'ADDI'):
        # JavaScript Math.round: half values round up, unlike Python's banker round.
        cuota = (2 * principal + cuotas) // (2 * cuotas) if cuotas else 0
    else:
        cuota = round(principal / cuotas) if cuotas else 0
    if cuota <= 0:
        return 0
    num = month_index - start + 1
    if num < 1 or num > cuotas:
        return 0
    abonado = max(0, int(purchase.get('abonado') or 0))
    cubiertas = max(abonado - baseline, 0) // cuota
    if num <= cubiertas:
        return 0
    scheduled = max(valor - baseline - cuota * (num - 1), 0)
    if num == cubiertas + 1:
        parcial = max(abonado - baseline, 0) - cubiertas * cuota
        return max(min(cuota - parcial, scheduled, valor - abonado), 0)
    return max(min(cuota, scheduled, valor - abonado), 0)


def _sync_service_card_charge(con, service, month_key, *, cuotas=1, start_key=None):
    """Create exactly one recurring service charge on its credit card for month_key."""
    service = dict(service)
    creditor = _card_creditor_for_method(service.get('method'))
    amount = max(0, int(service.get('amount') or 0))
    if not creditor or amount <= 0:
        return None
    configured_from = str(service.get('card_charge_from') or '').strip()
    if configured_from and str(month_key) < configured_from:
        return None
    idx = _plan_month_index(con, start_key or month_key)
    if idx < 0:
        return None
    link = con.execute(
        'SELECT * FROM service_card_charges WHERE service_id=? AND month_key=?',
        (service['id'], month_key)).fetchone()
    if link:
        link = dict(link)
        purchase = con.execute('SELECT * FROM compras WHERE id=?', (link['compra_id'],)).fetchone()
        if purchase:
            purchase = dict(purchase)
            # Keep historical/partially-paid charges immutable. An unpaid current charge follows edits.
            if int(purchase.get('abonado') or 0) == 0:
                con.execute('''UPDATE compras SET creditor=?, concepto=?, valor=?,
                               source_type='service', source_id=?, source_month=? WHERE id=?''',
                            (creditor, str(service.get('name') or 'Service'), amount,
                             service['id'], month_key, purchase['id']))
                con.execute('UPDATE service_card_charges SET amount=?, method=? WHERE service_id=? AND month_key=?',
                            (amount, service.get('method') or '', service['id'], month_key))
        return link.get('compra_id')
    con.execute('''INSERT INTO compras
        (creditor, concepto, valor, cuotas, start, abonado, source_type, source_id, source_month)
        VALUES (?,?,?,?,?,0,'service',?,?)''',
        (creditor, str(service.get('name') or 'Service'), amount, cuotas, idx, service['id'], month_key))
    row = con.execute(
        "SELECT id FROM compras WHERE source_type='service' AND source_id=? AND source_month=? ORDER BY id DESC LIMIT 1",
        (service['id'], month_key)).fetchone()
    compra_id = dict(row)['id'] if row else None
    if compra_id is not None:
        con.execute('''INSERT INTO service_card_charges
            (service_id, month_key, compra_id, amount, method, created) VALUES (?,?,?,?,?,?)''',
            (service['id'], month_key, compra_id, amount, service.get('method') or '', date.today().isoformat()))
    return compra_id


def _remove_unpaid_service_card_charge(con, service_id, month_key, *, allow_closed_month=False):
    # V190: once a calendar month is closed, an explicit service-card charge is
    # financial history.  Starting a new month must never erase it just because
    # the service row resets to Pending this month.  The escape hatch is reserved
    # for one-time migrations/repairs that explicitly opt in.
    current_key = datetime.now(timezone(timedelta(hours=-5))).strftime('%Y-%m')
    if str(month_key) < current_key and not allow_closed_month:
        return False
    link = con.execute('SELECT * FROM service_card_charges WHERE service_id=? AND month_key=?',
                       (service_id, month_key)).fetchone()
    if not link:
        return False
    link = dict(link)
    purchase = con.execute('SELECT * FROM compras WHERE id=?', (link['compra_id'],)).fetchone()
    if purchase and int(dict(purchase).get('abonado') or 0) > 0:
        return False
    # Do not remove a purchase that already has a monthly check allocation.
    alloc = con.execute('SELECT 1 FROM card_payment_allocations WHERE compra_id=? LIMIT 1',
                        (link['compra_id'],)).fetchone()
    if alloc:
        return False
    con.execute('DELETE FROM compras WHERE id=?', (link['compra_id'],))
    con.execute('DELETE FROM service_card_charges WHERE service_id=? AND month_key=?',
                (service_id, month_key))
    return True


def _materialize_current_service_card_charges(con):
    _ensure_card_balance_schema(con)
    current_key = date.today().strftime('%Y-%m')
    if _plan_month_index(con, current_key) < 0:
        return 0
    made = 0
    for row in con.execute('SELECT * FROM services ORDER BY id').fetchall():
        service = dict(row)
        if not str(service.get('card_charge_from') or '').strip():
            con.execute('UPDATE services SET card_charge_from=? WHERE id=?', (current_key, service['id']))
            service['card_charge_from'] = current_key
        before = con.execute('SELECT 1 FROM service_card_charges WHERE service_id=? AND month_key=?',
                             (service['id'], current_key)).fetchone()
        cid = _sync_service_card_charge(con, service, current_key)
        if cid and not before:
            made += 1
    con.commit()
    return made


def _cleanup_v188_auto_service_card_charges(con):
    """One-time V188 repair: remove unpaid current-month service charges that V171
    materialized automatically. Paid/allocated history is never touched.
    """
    _ensure_card_balance_schema(con)
    flag = con.execute("SELECT value FROM config WHERE key='v188_explicit_service_card_charges'").fetchone()
    if flag:
        return 0
    current_key = date.today().strftime('%Y-%m')
    removed = 0
    links = con.execute(
        'SELECT service_id FROM service_card_charges WHERE month_key=? ORDER BY service_id',
        (current_key,)
    ).fetchall()
    for row in links:
        sid = int(dict(row)['service_id'])
        if _remove_unpaid_service_card_charge(con, sid, current_key):
            removed += 1
    con.execute(
        "INSERT OR REPLACE INTO config (key,value) VALUES (?,?)",
        ('v188_explicit_service_card_charges', json.dumps({
            'enabled': True, 'migrated_month': current_key, 'removed_unpaid_auto_charges': removed
        }, ensure_ascii=False))
    )
    con.commit()
    return removed


@app.post('/api/service/card-charge')
def service_card_charge_toggle():
    """Explicitly toggle a recurring service's real card purchase for one month."""
    j = request.json or {}
    try:
        sid = int(j.get('service_id'))
    except (TypeError, ValueError):
        return jsonify(error='Invalid service'), 400
    month_key = str(j.get('month') or '').strip()
    if not month_key:
        return jsonify(error='Month is required'), 400
    action = j.get('action')
    if action not in (None, 'create', 'remove'):
        return jsonify(error='Invalid card charge action'), 400
    _ensure_card_balance_schema(db())
    with transaction() as con:
        service = con.execute('SELECT * FROM services WHERE id=?', (sid,)).fetchone()
        if not service:
            return jsonify(error='Service not found'), 404
        service = dict(service)
        if not _card_creditor_for_method(service.get('method')):
            return jsonify(error='This service is not configured for a credit card'), 400
        if _plan_month_index(con, month_key) < 0:
            return jsonify(error='Month is outside the active plan'), 400
        current_key = datetime.now(timezone(timedelta(hours=-5))).strftime('%Y-%m')
        if month_key > current_key:
            return jsonify(error='A recurring service can only be charged when its month arrives'), 409
        existing = con.execute(
            'SELECT compra_id FROM service_card_charges WHERE service_id=? AND month_key=?',
            (sid, month_key)
        ).fetchone()
        if existing:
            if action == 'create':
                return jsonify(ok=True, checked=True, month=month_key, compra_id=dict(existing)['compra_id'])
            # Closed months are immutable history.  Their card purchase remains
            # in compras/service_card_charges even though the next month renders
            # the service as Pending again.
            if month_key < current_key:
                return jsonify(error='This charge belongs to a closed month and is kept as history'), 409
            if not _remove_unpaid_service_card_charge(con, sid, month_key):
                return jsonify(error='This card charge already has payment history and cannot be removed'), 409
            con.execute(
                "DELETE FROM payment_checks WHERE item=? AND month=? AND COALESCE(source_type,'')='service'",
                (service.get('name') or '', month_key)
            )
            return jsonify(ok=True, checked=False, month=month_key)
        # Historical backfill is still allowed when a closed month is missing a
        # record (useful for manual repair), but once created it becomes immutable.
        if action == 'remove':
            return jsonify(ok=True, checked=False, month=month_key)
        # Explicit installment terms apply only to new charges; the service
        # month remains the source_month and payment history month.
        cuotas = 1
        first_month = month_key
        if action == 'create' or 'cuotas' in j or 'start_month' in j:
            try:
                cuotas = int(j.get('cuotas'))
                if isinstance(j.get('cuotas'), bool) or float(j.get('cuotas')) != cuotas:
                    raise ValueError()
            except (TypeError, ValueError, OverflowError):
                return jsonify(error='Choose 1-60 installments'), 400
            first_month = str(j.get('start_month') or '')
            # Match the current calendar in Bogota, including December rollover.
            now = datetime.now(timezone(timedelta(hours=-5)))
            this_month = now.strftime('%Y-%m')
            next_month = (now.replace(day=28) + timedelta(days=4)).strftime('%Y-%m')
            if not 1 <= cuotas <= 60:
                return jsonify(error='Choose 1-60 installments'), 400
            if first_month not in (this_month, next_month) or _plan_month_index(con, first_month) < 0:
                return jsonify(error='First installment must be this or next month within the active plan'), 400
        compra_id = _sync_service_card_charge(con, service, month_key, cuotas=cuotas, start_key=first_month)
        if not compra_id:
            return jsonify(error='Could not create card charge for this month'), 400
        # V193: a service paid by credit card is still a real expense/payment event.
        # Keep the card purchase for debt mechanics AND one canonical payment_check
        # for human traceability. It is excluded from salary by the frontend because
        # service_card_charges remains the source of truth for card funding.
        con.execute(
            '''INSERT OR IGNORE INTO payment_checks
               (item, month, paid_month, paid_date, valor, debt_id, extra_id, source_type, payment_method)
               VALUES (?,?,?,?,?,NULL,NULL,'service',?)''',
            (service.get('name') or 'Service', month_key, month_key, date.today().isoformat(),
             max(0, int(service.get('amount') or 0)), service.get('method') or '')
        )
        return jsonify(ok=True, checked=True, month=month_key, compra_id=compra_id)


def _allocate_card_check_payment(con, item, due_month, amount):
    """Apply the purchase portion of a monthly card payment to card purchases first."""
    creditor = _card_creditor_for_item(item)
    amount = max(0, int(amount or 0))
    idx = _plan_month_index(con, due_month)
    if not creditor or amount <= 0 or idx < 0:
        return 0
    already = con.execute('SELECT COALESCE(SUM(amount),0) AS s FROM card_payment_allocations WHERE item=? AND due_month=?',
                          (item, due_month)).fetchone()
    if already and int(dict(already).get('s') or 0) > 0:
        return int(dict(already).get('s') or 0)
    remaining = amount
    allocated = 0
    purchases = [dict(r) for r in con.execute(
        'SELECT * FROM compras WHERE creditor=? ORDER BY start, id', (creditor,)).fetchall()]
    for purchase in purchases:
        if remaining <= 0:
            break
        due = _purchase_due_for_month(purchase, idx)
        if due <= 0:
            continue
        apply = min(remaining, due, max((purchase.get('valor') or 0) - (purchase.get('abonado') or 0), 0))
        if apply <= 0:
            continue
        con.execute('UPDATE compras SET abonado=? WHERE id=?',
                    (int(purchase.get('abonado') or 0) + apply, purchase['id']))
        con.execute('INSERT INTO card_payment_allocations (item,due_month,compra_id,amount) VALUES (?,?,?,?)',
                    (item, due_month, purchase['id'], apply))
        allocated += apply
        remaining -= apply
    return allocated


def _reverse_card_check_allocations(con, item, due_month):
    rows = [dict(r) for r in con.execute(
        'SELECT * FROM card_payment_allocations WHERE item=? AND due_month=?',
        (item, due_month)).fetchall()]
    for alloc in rows:
        purchase = con.execute('SELECT * FROM compras WHERE id=?', (alloc['compra_id'],)).fetchone()
        if purchase:
            purchase = dict(purchase)
            new_paid = max(int(purchase.get('abonado') or 0) - int(alloc.get('amount') or 0), 0)
            # A historical-check Undo may precede a later full-card refinance.
            # Its baseline cannot exceed the real surviving paid amount.
            baseline = min(int(purchase.get('refinance_baseline') or 0), new_paid)
            con.execute('UPDATE compras SET abonado=?, refinance_baseline=? WHERE id=?',
                        (new_paid, baseline, purchase['id']))
    con.execute('DELETE FROM card_payment_allocations WHERE item=? AND due_month=?', (item, due_month))
    return sum(int(x.get('amount') or 0) for x in rows)


def _detail_paid_amount(item):
    cuota = max(0, int(item.get('cuota') or 0))
    total = max(0, int(item.get('total') or 0))
    pagadas = max(0, min(int(item.get('pagadas') or 0), total))
    abonado = max(0, int(item.get('abonado_fijo') or 0))
    return min(cuota * pagadas + abonado, cuota * total)


def _set_detail_paid_amount(con, item, paid_amount):
    cuota = max(0, int(item.get('cuota') or 0))
    total = max(0, int(item.get('total') or 0))
    if cuota <= 0 or total <= 0:
        return 0
    cap = cuota * total
    paid = max(0, min(int(paid_amount or 0), cap))
    pagadas = min(paid // cuota, total)
    abonado = 0 if pagadas >= total else paid - pagadas * cuota
    con.execute('UPDATE detalle_items SET pagadas=?, abonado_fijo=? WHERE id=?',
                (pagadas, abonado, item['id']))
    return paid


def _allocate_card_detail_payment(con, creditor, amount):
    """Apply a direct card payment to the same visible legacy obligations.

    Home monthly checks keep their existing check-driven installment flow. This
    helper is only for explicit Pay this card money, which has no monthly check
    and therefore must reduce detail_items directly.
    """
    remaining = max(0, int(amount or 0))
    if remaining <= 0:
        return 0
    allocated = 0
    rows = [dict(r) for r in con.execute(
        'SELECT * FROM detalle_items WHERE grupo=? AND total>0 ORDER BY orden,id',
        (creditor,)).fetchall()]
    for item in rows:
        if remaining <= 0:
            break
        outstanding = _effective_card_detail_principal(con, item)
        if outstanding <= 0:
            continue
        apply = min(remaining, outstanding)
        before_paid = _detail_paid_amount(item)
        _set_detail_paid_amount(con, item, before_paid + apply)
        allocated += apply
        remaining -= apply
    return allocated


def _reconcile_legacy_card_checks_v171(con):
    """One-time repair for checks saved before V171 that paid base debt but not purchases."""
    if con.execute("SELECT 1 FROM config WHERE key='card_payment_reconcile_v171'").fetchone():
        return
    _ensure_card_balance_schema(con)
    for row in con.execute('SELECT * FROM payment_checks ORDER BY paid_date, item').fetchall():
        chk = dict(row)
        item = str(chk.get('item') or '')
        valor = max(0, int(chk.get('valor') or 0))
        debt_id = chk.get('debt_id')
        if not debt_id or valor <= 0 or not _card_creditor_for_item(item):
            continue
        allocated = _allocate_card_check_payment(con, item, chk.get('month') or '', valor)
        base_amount = max(valor - allocated, 0)
        note = f"check:{item}:{chk.get('month') or ''}"
        existing = con.execute('SELECT id FROM abonos WHERE debt_id=? AND nota=? ORDER BY id DESC LIMIT 1',
                               (int(debt_id), note)).fetchone()
        if existing:
            eid = dict(existing)['id']
            if base_amount > 0:
                con.execute('UPDATE abonos SET valor=? WHERE id=?', (base_amount, eid))
            else:
                con.execute('DELETE FROM abonos WHERE id=?', (eid,))
    con.execute("INSERT OR IGNORE INTO config VALUES ('card_payment_reconcile_v171','1')")
    con.commit()


def _ensure_shopping_order_schema(con):
    """V200: add a durable manual order without changing the legacy list order."""
    added = False
    try:
        con.execute('ALTER TABLE shopping ADD COLUMN sort_order INTEGER DEFAULT 0')
        con.commit()
        added = True
    except Exception:
        # Existing column is expected on later requests; recover cleanly on PG too.
        try:
            con.rollback()
        except Exception:
            pass

    if added:
        # Preserve the exact pre-V200 active-list order (done, then id) on migration.
        rows = con.execute('SELECT id FROM shopping ORDER BY done, id').fetchall()
        for position, row in enumerate(rows, start=1):
            con.execute('UPDATE shopping SET sort_order=? WHERE id=?', (position, int(dict(row)['id'])))
        con.commit()
    else:
        # Repair only unset values; never overwrite a user's saved drag-and-drop order.
        con.execute('UPDATE shopping SET sort_order=id WHERE sort_order IS NULL OR sort_order=0')
        con.commit()


def _ensure_skincare_unclaimed(con):
    """V203: Skincare is replenishable; repair the legacy bought column if needed."""
    if db_layer.IS_PG:
        rows = con.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name='dreams' AND table_schema=current_schema()"
        ).fetchall()
        columns = {str(dict(row)['column_name']) for row in rows}
    else:
        rows = con.execute('PRAGMA table_info(dreams)').fetchall()
        columns = {
            str((dict(row) if hasattr(row, 'keys') else {'name': row[1]})['name'])
            for row in rows
        }

    if 'bought' not in columns:
        try:
            con.execute('ALTER TABLE dreams ADD COLUMN bought INTEGER DEFAULT 0')
            con.commit()
        except Exception:
            # A concurrent worker may have completed the same repair.
            try:
                con.rollback()
            except Exception:
                pass
            if db_layer.IS_PG:
                rows = con.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name='dreams' AND table_schema=current_schema()"
                ).fetchall()
                columns = {str(dict(row)['column_name']) for row in rows}
            else:
                rows = con.execute('PRAGMA table_info(dreams)').fetchall()
                columns = {
                    str((dict(row) if hasattr(row, 'keys') else {'name': row[1]})['name'])
                    for row in rows
                }
            if 'bought' not in columns:
                raise

    # Bind the LIKE pattern instead of embedding literal percent signs.
    # PGConn always calls psycopg2 cursor.execute(sql, params), where literal
    # percent signs in SQL are treated as formatting markers.
    cur = con.execute(
        "UPDATE dreams SET bought=0 WHERE LOWER(COALESCE(category,'')) LIKE ? "
        "AND COALESCE(bought,0)<>0",
        ('%skincare%',)
    )
    if getattr(cur, 'rowcount', 0):
        con.commit()


def _ensure_wishlist_shopping_link_schema(con):
    """V201: persist the origin Wishlist item on Shopping copies."""
    if db_layer.IS_PG:
        rows = con.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name='shopping' AND table_schema=current_schema()"
        ).fetchall()
        columns = {str(dict(row)['column_name']) for row in rows}
    else:
        rows = con.execute('PRAGMA table_info(shopping)').fetchall()
        columns = {
            str((dict(row) if hasattr(row, 'keys') else {'name': row[1]})['name'])
            for row in rows
        }
    if 'wishlist_dream_id' not in columns:
        try:
            con.execute('ALTER TABLE shopping ADD COLUMN wishlist_dream_id INTEGER DEFAULT NULL')
            con.commit()
        except Exception:
            # A concurrent worker may have added the column after our inspection.
            try:
                con.rollback()
            except Exception:
                pass
            if db_layer.IS_PG:
                rows = con.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name='shopping' AND table_schema=current_schema()"
                ).fetchall()
                columns = {str(dict(row)['column_name']) for row in rows}
            else:
                rows = con.execute('PRAGMA table_info(shopping)').fetchall()
                columns = {
                    str((dict(row) if hasattr(row, 'keys') else {'name': row[1]})['name'])
                    for row in rows
                }
            if 'wishlist_dream_id' not in columns:
                raise


def _ensure_shopping_finance_schema(con):
    """V170 hotfix: self-heal legacy Shopping databases before a purchase.

    Some upgraded databases can contain the migration marker while one of the
    Shopping finance-link columns is still absent (for example after an older
    interrupted/partial migration).  Each ALTER is committed independently so
    SQLite and the Postgres compatibility layer remain safe when a column
    already exists.
    """
    columns = (
        ('bought_at', "TEXT DEFAULT ''"),
        ('cost', 'INTEGER DEFAULT 0'),
        ('method', "TEXT DEFAULT ''"),
        ('expense_id', 'INTEGER DEFAULT NULL'),
        ('compra_id', 'INTEGER DEFAULT NULL'),
    )
    for col, decl in columns:
        try:
            con.execute(f'ALTER TABLE shopping ADD COLUMN {col} {decl}')
            con.commit()
        except Exception:
            # Expected when the column already exists. PGConn rolls back the
            # failed statement; doing it explicitly keeps SQLite/PG equivalent.
            try:
                con.rollback()
            except Exception:
                pass


@app.post('/api/shopping/complete')
def shopping_complete():
    # V169 atomic Shopping flow: either every financial record is saved, or none is.
    j = request.json or {}
    try:
        iid = int(j.get('id'))
    except (TypeError, ValueError):
        return jsonify(error='Invalid shopping item'), 400
    cost = to_int(j.get('cost'))
    if cost < 0:
        return jsonify(error='Purchase amount cannot be negative'), 400
    method = str(j.get('method') or 'Efectivo').strip()
    month = str(j.get('month') or '').strip()
    is_card = method in SHOPPING_CARD_ROUTES
    if method not in SHOPPING_CASH_METHODS and not is_card:
        return jsonify(error='Unsupported shopping payment method'), 400

    cuotas = 0
    start_month = -1
    creditor = ''
    boss = ''
    if is_card and cost > 0:
        try:
            cuotas = int(j.get('cuotas') or 1)
            start_month = int(j.get('start'))
        except (TypeError, ValueError):
            return jsonify(error='Invalid installment configuration'), 400
        if cuotas < 1 or cuotas > 60 or not (0 <= start_month <= 11):
            return jsonify(error='Installments must be 1-60 and start month must be valid'), 400
        creditor, boss = SHOPPING_CARD_ROUTES[method]

    # Repair legacy/partially migrated databases before touching finance or Wishlist links.
    _ensure_shopping_finance_schema(db())
    _ensure_wishlist_shopping_link_schema(db())

    expense_id = None
    compra_id = None
    with transaction() as con:
        row = con.execute('SELECT * FROM shopping WHERE id=?', (iid,)).fetchone()
        if not row:
            return jsonify(error='Shopping item not found'), 404
        item = dict(row)
        if str(item.get('bought_at') or '').strip():
            return jsonify(error='This item is already in purchase history'), 409
        name = str(item.get('name') or '').strip() or 'Shopping purchase'

        if is_card and cost > 0:
            if not con.execute('SELECT 1 FROM debts WHERE name=?', (boss,)).fetchone():
                return jsonify(error=f'Credit card {method} is not configured in My credit cards'), 409
            con.execute('INSERT INTO compras (creditor, concepto, valor, cuotas, start) VALUES (?,?,?,?,?)',
                        (creditor, name, cost, cuotas, start_month))
            r = con.execute('SELECT id FROM compras WHERE creditor=? AND concepto=? AND valor=? AND cuotas=? AND start=? ORDER BY id DESC LIMIT 1',
                            (creditor, name, cost, cuotas, start_month)).fetchone()
            compra_id = dict(r)['id'] if r else None

        if cost > 0:
            con.execute('INSERT INTO expenses (name, amount, method, kind, month, created) VALUES (?,?,?,?,?,?)',
                        (name, cost, method, 'once', month, date.today().isoformat()))
            r = con.execute("SELECT id FROM expenses WHERE name=? AND amount=? AND method=? AND kind='once' AND month=? ORDER BY id DESC LIMIT 1",
                            (name, cost, method, month)).fetchone()
            expense_id = dict(r)['id'] if r else None

        con.execute('UPDATE shopping SET done=slots, bought_at=?, cost=?, method=?, expense_id=?, compra_id=? WHERE id=?',
                    (date.today().isoformat(), cost, method, expense_id, compra_id, iid))

        gift_shopping_update(con, iid, 'bought', todo_life_today(), cost)
        linked_dream_id = item.get('wishlist_dream_id')
        if linked_dream_id:
            linked_dream = con.execute(
                'SELECT category FROM dreams WHERE id=?', (linked_dream_id,)
            ).fetchone()
            if linked_dream and not re.search(
                r'skincare', str(dict(linked_dream).get('category') or ''), re.I
            ):
                con.execute('UPDATE dreams SET bought=1 WHERE id=?', (linked_dream_id,))

    return jsonify(ok=True, payment_type='card' if is_card else 'cash', expense_id=expense_id,
                   compra_id=compra_id, creditor=creditor, cuotas=cuotas, start=start_month,
                   wishlist_claimed=bool(item.get('wishlist_dream_id')))


@app.post('/api/shopping/bought')
def shopping_bought():
    # Backward compatibility for older browser bundles; V169 uses /api/shopping/complete.
    j = request.json or {}
    try:
        iid = int(j.get('id'))
    except (TypeError, ValueError):
        return jsonify(error='Invalid id'), 400
    con = db()
    _ensure_wishlist_shopping_link_schema(con)
    cost = to_int(j.get('cost'))
    method = j.get('method') or ''
    with transaction() as con:
        row = con.execute('SELECT * FROM shopping WHERE id=?', (iid,)).fetchone()
        if not row:
            return jsonify(error='Item not found'), 404
        item = dict(row)
        con.execute('UPDATE shopping SET done=slots, bought_at=?, cost=?, method=? WHERE id=?',
                    (date.today().isoformat(), cost, method, iid))
        gift_shopping_update(con, iid, 'bought', todo_life_today(), cost)
        linked_dream_id = item.get('wishlist_dream_id')
        if linked_dream_id:
            linked_dream = con.execute(
                'SELECT category FROM dreams WHERE id=?', (linked_dream_id,)
            ).fetchone()
            if linked_dream and not re.search(
                r'skincare', str(dict(linked_dream).get('category') or ''), re.I
            ):
                con.execute('UPDATE dreams SET bought=1 WHERE id=?', (linked_dream_id,))
    return jsonify(ok=True)


@app.post('/api/shopping/unbuy')
def shopping_unbuy():
    # Undo only records created and linked by V169 Shopping. Paid card purchases are protected.
    j = request.json or {}
    try:
        iid = int(j.get('id'))
    except (TypeError, ValueError):
        return jsonify(error='Invalid id'), 400
    con = db()
    _ensure_shopping_order_schema(con)
    _ensure_wishlist_shopping_link_schema(con)
    with transaction() as con:
        row = con.execute('SELECT * FROM shopping WHERE id=?', (iid,)).fetchone()
        if not row:
            return jsonify(error='Item not found'), 404
        item = dict(row)
        compra_id = item.get('compra_id')
        expense_id = item.get('expense_id')
        if compra_id:
            purchase = con.execute('SELECT abonado FROM compras WHERE id=?', (compra_id,)).fetchone()
            if purchase and (dict(purchase).get('abonado') or 0) > 0:
                return jsonify(error='This card purchase already has payments. Do not undo it from Shopping.'), 409
            con.execute('DELETE FROM compras WHERE id=?', (compra_id,))
        if expense_id:
            con.execute('DELETE FROM expenses WHERE id=?', (expense_id,))
        next_position_row = con.execute(
            "SELECT COALESCE(MAX(sort_order),0)+1 AS next_order FROM shopping WHERE bought_at IS NULL OR bought_at=''"
        ).fetchone()
        next_position = int(dict(next_position_row).get('next_order') or 1) if next_position_row else 1
        con.execute("UPDATE shopping SET bought_at='', done=0, cost=0, method='', expense_id=NULL, compra_id=NULL, sort_order=? WHERE id=?", (next_position, iid))
        gift_shopping_update(con, iid, 'unbuy')
        linked_dream_id = item.get('wishlist_dream_id')
        if linked_dream_id:
            linked_dream = con.execute(
                'SELECT category FROM dreams WHERE id=?', (linked_dream_id,)
            ).fetchone()
            if linked_dream and not re.search(
                r'skincare', str(dict(linked_dream).get('category') or ''), re.I
            ):
                con.execute('UPDATE dreams SET bought=0 WHERE id=?', (linked_dream_id,))
    return jsonify(ok=True)


@app.post('/api/shopping/tick')
def shopping_tick():
    """Suma una raya. Cuando done == slots, el item queda completado (tachado)."""
    j = request.json
    row = db().execute('SELECT slots, done FROM shopping WHERE id=?', (int(j['id']),)).fetchone()
    if not row:
        return jsonify(error='not found'), 404
    row = dict(row)
    nuevo = row['done'] + 1
    if nuevo > row['slots']:
        nuevo = 0   # si ya estaba completo y vuelven a tocar, reinicia (des-completar)
    db().execute('UPDATE shopping SET done=? WHERE id=?', (nuevo, int(j['id'])))
    db().commit()
    return jsonify(ok=True)


@app.delete('/api/shopping/<int:i>')
def shopping_del(i):
    with transaction() as con:
        gift_shopping_update(con, i, 'delete')
        con.execute('DELETE FROM shopping WHERE id=?', (i,))
    return jsonify(ok=True)


@app.post('/api/shopping/clear_done')
def shopping_clear():
    """Borra los items ya completados (done >= slots)."""
    db().execute("DELETE FROM shopping WHERE done >= slots AND slots > 0 AND (bought_at IS NULL OR bought_at = '')")
    db().commit()
    return jsonify(ok=True)


@app.post('/api/piggy/new')
def piggy_new():
    j = request.json
    db().execute('INSERT INTO piggy (name, kind, monthly, started, icon, goal) VALUES (?,?,?,?,?,?)',
                 (j['name'].strip(), j.get('kind', 'free'), int(j.get('monthly') or 0),
                  j.get('started', date.today().isoformat()), j.get('icon', '🐷'),
                  int(j.get('goal') or 0)))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/piggy/add')
def piggy_add():
    j = request.json or {}
    amount = to_int(j.get('amount'))
    if amount <= 0:
        return jsonify(error='El aporte debe ser mayor a cero'), 400
    db().execute('INSERT INTO piggy_moves (piggy_id, amount, day, note) VALUES (?,?,?,?)',
                 (int(j['piggy_id']), amount,
                  j.get('day', date.today().isoformat()), j.get('note', '')))
    db().commit()
    return jsonify(ok=True)


@app.delete('/api/piggy_move/<int:i>')
def piggy_move_del(i):
    db().execute('DELETE FROM piggy_moves WHERE id=?', (i,))
    db().commit()
    return jsonify(ok=True)


@app.delete('/api/piggy/<int:i>')
def piggy_del(i):
    db().execute('DELETE FROM piggy_moves WHERE piggy_id=?', (i,))
    db().execute('DELETE FROM piggy WHERE id=?', (i,))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/fund/new')
def fund_new():
    j = request.json
    db().execute('INSERT INTO fund (name, quota, frequency, last_deposit, saved) VALUES (?,?,?,?,?)',
                 (j['name'].strip(), to_int(j.get('quota')), j.get('frequency', 'Monthly'),
                  j.get('last_deposit', ''), to_int(j.get('saved'))))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/fund')
def fund_update():
    return safe_field_update('fund', ('name', 'quota', 'frequency', 'last_deposit', 'saved'),
                              ('quota', 'saved'), request.json or {}, coerce=to_int)


@app.delete('/api/fund/<int:i>')
def fund_del(i):
    db().execute('DELETE FROM fund WHERE id=?', (i,))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/service/new')
def service_new():
    j = request.json or {}
    name = str(j.get('name') or '').strip()
    if not name:
        return jsonify(error='Service name is required'), 400
    amount = max(0, int(j.get('amount') or 0))
    method = str(j.get('method') or 'Efectivo').strip()
    current_key = datetime.now(timezone(timedelta(hours=-5))).strftime('%Y-%m')
    charge_from = current_key if _card_creditor_for_method(method) else ''
    _ensure_card_balance_schema(db())
    with transaction() as con:
        con.execute('INSERT INTO services (name, amount, method, payday, card_charge_from) VALUES (?,?,?,?,?)',
                    (name, amount, method, str(j.get('payday') or ''), charge_from))
        # V188: choosing a card is only configuration. The month's purchase is
        # created later, explicitly, when the service is marked in Life & services.
    return jsonify(ok=True)


@app.post('/api/service')
def service_update():
    j = request.json or {}
    try:
        sid = int(j.get('id'))
    except (TypeError, ValueError):
        return jsonify(error='Invalid service'), 400
    field = str(j.get('field') or '')
    if field not in ('name', 'amount', 'method', 'payday'):
        return jsonify(error='Field not allowed'), 400
    value = j.get('value')
    if field == 'amount':
        value = max(0, int(value or 0))
    else:
        value = str(value or '').strip()
    current_key = datetime.now(timezone(timedelta(hours=-5))).strftime('%Y-%m')
    _ensure_card_balance_schema(db())
    with transaction() as con:
        row = con.execute('SELECT * FROM services WHERE id=?', (sid,)).fetchone()
        if not row:
            return jsonify(error='Service not found'), 404
        old = dict(row)
        old_card = bool(_card_creditor_for_method(old.get('method')))
        new_method = value if field == 'method' else old.get('method')
        new_card = bool(_card_creditor_for_method(new_method))
        if field == 'method' and old_card and str(new_method) != str(old.get('method')):
            _remove_unpaid_service_card_charge(con, sid, current_key)
        con.execute(f'UPDATE services SET {field}=? WHERE id=?', (value, sid))
        if field == 'method' and new_card:
            con.execute('UPDATE services SET card_charge_from=? WHERE id=?', (current_key, sid))
        updated = con.execute('SELECT * FROM services WHERE id=?', (sid,)).fetchone()
        # V188: editing a service must not auto-pay the month. If this month was
        # already explicitly charged, keep that existing unpaid charge in sync.
        if updated and new_card:
            existing = con.execute(
                'SELECT 1 FROM service_card_charges WHERE service_id=? AND month_key=?',
                (sid, current_key)).fetchone()
            if existing:
                _sync_service_card_charge(con, dict(updated), current_key)
    return jsonify(ok=True)


@app.delete('/api/service/<int:i>')
def service_del(i):
    current_key = datetime.now(timezone(timedelta(hours=-5))).strftime('%Y-%m')
    _ensure_card_balance_schema(db())
    with transaction() as con:
        _remove_unpaid_service_card_charge(con, i, current_key)
        con.execute('DELETE FROM services WHERE id=?', (i,))
    return jsonify(ok=True)


@app.post('/api/income')
def income_set():
    j = request.json or {}
    income = to_int(j.get('income'))
    if income < 0:
        return jsonify(error='El ingreso no puede ser negativo'), 400
    db().execute('INSERT OR REPLACE INTO month_income (month, income) VALUES (?,?)',
                 (j['month'], income))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/expense/new')
def expense_new():
    j = request.json or {}
    name = str(j.get('name') or '').strip()
    amount = to_int(j.get('amount'))
    if not name:
        return jsonify(error='Escribe el nombre del gasto'), 400
    if amount <= 0:
        return jsonify(error='El gasto debe ser mayor a cero'), 400
    db().execute('''INSERT INTO expenses (name, amount, method, kind, month, created)
                    VALUES (?,?,?,?,?,?)''',
                 (name, amount, j.get('method', 'Efectivo'),
                  j.get('kind', 'once'), j.get('month', ''), date.today().isoformat()))
    db().commit()
    return jsonify(ok=True)


@app.delete('/api/expense/<int:i>')
def expense_del(i):
    db().execute('DELETE FROM expenses WHERE id=?', (i,))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/journal/new')
def journal_new():
    j = request.json
    db().execute('INSERT INTO journal (day, mood, note) VALUES (?,?,?)',
                 (j.get('day', date.today().isoformat()), j.get('mood', ''), j['note'].strip()))
    db().commit()
    return jsonify(ok=True)


@app.delete('/api/journal/<int:i>')
def journal_del(i):
    db().execute('DELETE FROM journal WHERE id=?', (i,))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/asset/new')
def asset_new():
    j = request.json or {}
    name = str(j.get('name') or '').strip()
    value = to_int(j.get('value'))
    if not name:
        return jsonify(error='Escribe el nombre del activo'), 400
    if value < 0:
        return jsonify(error='El valor del activo no puede ser negativo'), 400
    db().execute('INSERT INTO assets (name, value) VALUES (?,?)',
                 (name, value))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/asset')
def asset_update():
    j = request.json
    db().execute('UPDATE assets SET value=? WHERE id=?', (int(j['value'] or 0), int(j['id'])))
    db().commit()
    return jsonify(ok=True)


@app.delete('/api/asset/<int:i>')
def asset_del(i):
    db().execute('DELETE FROM assets WHERE id=?', (i,))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/english/assessment')
def english_assessment_add():
    j = request.json or {}
    if not isinstance(j, dict):
        return jsonify(error='Invalid assessment payload'), 400
    kind = j.get('kind')
    skills = j.get('skills')
    source = str(j.get('source') or '').strip()
    evidence = str(j.get('evidence') or '').strip()
    if kind not in ('external', 'ai') or not source or len(source) > 160 or not evidence or len(evidence) > 2000:
        return jsonify(error='Source and evidence are required (max 160 / 2000 characters)'), 400
    if not isinstance(skills, dict) or any(k not in ENGLISH_SKILLS or v not in ENGLISH_LEVELS for k,v in skills.items()) or not skills:
        return jsonify(error='Select at least one assessed skill with a valid CEFR level'), 400
    trial = j.get('trial', 'general')
    if trial not in ('general', 'mini', 'hunter', 'rank'):
        return jsonify(error='Invalid trial type'), 400
    if trial == 'mini' and kind != 'ai':
        return jsonify(error='Mini Trials are formative AI practice'), 400
    if trial in ('hunter', 'rank') and not all(k in skills for k in ENGLISH_SKILLS):
        return jsonify(error='This trial requires all four skills'), 400
    if trial == 'rank' and kind != 'external':
        return jsonify(error='Rank exams require external evidence'), 400
    attempt = str(j.get('attempt_id') or '')
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,80}', attempt):
        return jsonify(error='Invalid assessment identifier'), 400
    today = datetime.now(timezone(timedelta(hours=-5))).date().isoformat()
    d = db()
    try:
        # Lock the history row on PostgreSQL before reading/appending.
        d.execute("INSERT INTO study_profile (key,value) VALUES ('english_assessments_v211','[]') ON CONFLICT(key) DO NOTHING")
        if db_layer.IS_PG:
            d.execute("SELECT value FROM study_profile WHERE key='english_assessments_v211' FOR UPDATE").fetchone()
        rank, demonstrated, rows = _english_mastery(d)
        if any(isinstance(r, dict) and r.get('id') == attempt for r in rows):
            d.commit()
            return jsonify(ok=True)
        pf = {r['key']: r['value'] for r in d.execute('SELECT key,value FROM study_profile')}
        if 'english_legacy_level_v211' not in pf:
            _english_profile_put(d, 'english_legacy_level_v211', pf.get('eng_real_level',''))
        rows.append({'id': attempt, 'date': today, 'kind': kind, 'source': source, 'evidence': evidence, 'skills': skills, 'trial': trial})
        _english_profile_put(d, 'english_assessments_v211', json.dumps(rows, ensure_ascii=False))
        new_rank, new_demonstrated, _ = _english_mastery(d)
        if new_demonstrated is not None:
            _english_profile_put(d, 'eng_real_level', ENGLISH_LEVELS[new_demonstrated])
            q = min(new_rank, 3)
            if pf.get('eng_q') != str(q):
                _english_profile_put(d, 'eng_q', str(q))
                _english_profile_put(d, 'eng_q_start_' + str(q), today)
        d.commit()
    except Exception:
        d.rollback()
        raise
    return jsonify(ok=True)


# V227 · Gift Planner: independent annual occasion data, stored in existing study_profile.
GIFT_KEY = 'gift_planner_v227'
GIFT_STATUSES = ('idea', 'searching', 'purchased', 'delivered', 'skipped')
GIFT_STAGES = ('ideas', 'review', 'buy', 'final', 'occasion')
# Independent keys so checking Nov 20 does not suppress Nov 30.
GIFT_CHRISTMAS_SCHEDULE = {
    'christmas_1105': ('11-05', 'ideas'),
    'christmas_1120': ('11-20', 'review'),
    'christmas_1130': ('11-30', 'review'),
    'christmas_1205': ('12-05', 'buy'),
    'christmas_1210': ('12-10', 'buy'),
    'christmas_1220': ('12-20', 'final'),
    'christmas_1225': ('12-25', 'occasion'),
}


def gift_stage_kind(stage):
    return GIFT_CHRISTMAS_SCHEDULE.get(stage, ('', stage))[1]


def gift_forget_purchase_checks(r):
    for stage in list(r.get('acks', {})):
        if gift_stage_kind(stage) in ('buy', 'final'):
            r['acks'].pop(stage, None)


def gift_reminder_day(ev, year, stage):
    # Christmas Life reminders use Dec 25 but do not change the stored occasion date.
    if ev['type'] == 'christmas':
        entry = GIFT_CHRISTMAS_SCHEDULE.get(stage)
        return gift_year_date(entry[0], year) if entry else None
    if stage not in GIFT_STAGES:
        return None
    event_date = gift_year_date(ev['md'], year)
    if stage == 'occasion':
        return event_date
    return (date.fromisoformat(event_date) - timedelta(days=ev['reminders'][GIFT_STAGES.index(stage)])).isoformat()



def gift_empty():
    return {'revision': 0, 'people': {}, 'events': {}, 'records': {}}


def gift_doc(con, lock=False):
    if lock:
        con.execute("INSERT INTO study_profile (key,value) VALUES (?,?) ON CONFLICT(key) DO NOTHING",
                    (GIFT_KEY, json.dumps(gift_empty())))
        con.execute('UPDATE study_profile SET value=value WHERE key=?', (GIFT_KEY,))
    row = con.execute('SELECT value FROM study_profile WHERE key=?', (GIFT_KEY,)).fetchone()
    if not row:
        return gift_empty()
    doc = json.loads(dict(row)['value'])
    if not isinstance(doc, dict) or not all(isinstance(doc.get(k), dict) for k in ('people','events','records')):
        raise ValueError('Gift Planner data needs review; no changes were made')
    return doc


def gift_write(con, doc):
    doc['revision'] = int(doc.get('revision', 0)) + 1
    con.execute('UPDATE study_profile SET value=? WHERE key=?', (json.dumps(doc, ensure_ascii=False), GIFT_KEY))


def gift_text(value, max_len, required=False):
    value = str(value or '').strip()
    if len(value) > max_len or (required and not value):
        raise ValueError('Check the required fields and text length')
    return value


def gift_month_day(value):
    value = str(value or '').strip()
    if not re.fullmatch(r'\d{2}-\d{2}', value):
        raise ValueError('Choose a valid month and day')
    date.fromisoformat('2000-' + value)
    return value


def gift_year_date(md, year):
    if md == '02-29':
        try:
            return date(year, 2, 29).isoformat()
        except ValueError:
            return date(year, 2, 28).isoformat()
    return date.fromisoformat(f'{year}-{md}').isoformat()


def gift_reminders(value):
    if not isinstance(value, list) or len(value) != 4 or any(type(n) is not int or not 0 <= n <= 365 for n in value):
        raise ValueError('Enter four reminder days between 0 and 365')
    if not (value[0] > value[1] > value[2] > value[3] >= 1):
        raise ValueError('Reminder days must decrease, with the last at least one day before')
    return value


def gift_record(doc, ev, year):
    key = f"{ev['id']}:{year}"
    r = doc['records'].get(key)
    if r is None:
        p = doc['people'][ev['person']]
        r = {'event': ev['id'], 'year': year, 'date': gift_year_date(ev['md'], year),
             'name': p['name'], 'label': ev['label'], 'status': 'idea', 'budget': 0,
             'idea': '', 'url': '', 'acks': {}, 'shopping_id': None}
        doc['records'][key] = r
    return r


def gift_shopping_update(con, iid, mode, purchased='', cost=0):
    # Ordinary Shopping requests never create a Gift Planner profile.
    try:
        doc = gift_doc(con)
    except (ValueError, TypeError, AttributeError):
        logger.warning('Gift Planner profile unreadable; ordinary Shopping stays available')
        return
    if not any(isinstance(r, dict) and r.get('shopping_id') == iid for r in doc['records'].values()):
        return
    doc = gift_doc(con, lock=True)
    changed = False
    for r in doc['records'].values():
        if r.get('shopping_id') != iid:
            continue
        if mode == 'bought':
            if r['status'] != 'delivered':
                r['status'] = 'purchased'
            r['purchased_at'] = purchased
            r['actual_cost'] = cost
        elif mode == 'unbuy':
            if r['status'] == 'purchased':
                r['status'] = 'searching'
            r.pop('purchased_at', None)
            r.pop('actual_cost', None)
            gift_forget_purchase_checks(r)
        elif mode == 'delete':
            r['shopping_id'] = None
        changed = True
    if changed:
        gift_write(con, doc)


@app.post('/api/gifts')
def gift_mutation():
    j = request.get_json(silent=True) or {}
    today = todo_life_today()
    action = j.get('action')
    try:
        with transaction() as con:
            doc = gift_doc(con, lock=True)
            if j.get('revision') != doc['revision']:
                return jsonify(error='Gift Planner changed on another device. Refresh before retrying.'), 409
            people, events = doc['people'], doc['events']
            if action == 'person':
                pid = j.get('id') or secrets.token_hex(8)
                if j.get('id') and pid not in people:
                    raise ValueError('Person not found')
                if not j.get('id') and len(people) >= 300:
                    raise ValueError('Person limit reached')
                name = gift_text(j.get('name'), 100, True)
                relationship = gift_text(j.get('relationship'), 40, True)
                birthday = gift_month_day(j['birthday']) if j.get('birthday') else ''
                p = {'id': pid, 'name': name, 'relationship': relationship,
                     'preferences': gift_text(j.get('preferences'), 600), 'archived': bool(people.get(pid,{}).get('archived'))}
                people[pid] = p
                for kind, md, enabled, label in [('birthday',birthday,bool(birthday),'Birthday'),
                                               ('christmas','12-24',j.get('christmas') is True,'Christmas')]:
                    eid = pid + '_' + kind
                    old = events.get(eid)
                    if old:
                        old['archived'] = not enabled
                        if md and kind == 'birthday':
                            old['md'] = md
                    elif enabled:
                        events[eid] = {'id':eid,'person':pid,'type':kind,'label':label,'md':md,
                                       'created':today,'archived':False,'reminders':[30,15,7,1]}
            elif action == 'archive_person':
                p = people.get(j.get('id'))
                if not p:
                    raise ValueError('Person not found')
                p['archived'] = j.get('archived') is True
            elif action == 'special':
                pid = j.get('person')
                if pid not in people or people[pid].get('archived'):
                    raise ValueError('Choose an active person')
                if len(events) >= 900:
                    raise ValueError('Event limit reached')
                eid = secrets.token_hex(8) + '_special'
                events[eid] = {'id':eid,'person':pid,'type':'special','label':gift_text(j.get('label'),80,True),
                               'md':gift_month_day(j.get('md')),'created':today,'archived':False,
                               'reminders':gift_reminders(j.get('reminders',[30,15,7,1]))}
            else:
                ev = events.get(j.get('event'))
                if not ev:
                    raise ValueError('Event not found')
                if action == 'archive_event':
                    ev['archived'] = j.get('archived') is True
                else:
                    if ev.get('archived') or people[ev['person']].get('archived'):
                        raise ValueError('Restore this event first')
                    year = j.get('year')
                    if type(year) is not int or not 1900 <= year <= int(today[:4])+1:
                        raise ValueError('Invalid event year')
                    if action == 'plan':
                        md = gift_month_day(j.get('md'))
                        reminders = gift_reminders(j.get('reminders'))
                        label = gift_text(j.get('label'),80,True) if ev['type']=='special' else ev['label']
                        budget = j.get('budget', 0)
                        if type(budget) is not int or not 0 <= budget <= 1000000000:
                            raise ValueError('Enter a valid COP budget')
                        idea = gift_text(j.get('idea'),600)
                        url = gift_text(j.get('url'),1000)
                        if url and (not re.match(r'^https?://[^\s]+$', url, re.I) or not urllib.parse.urlsplit(url).hostname):
                            raise ValueError('Use a valid http or https link')
                        status = j.get('status')
                        if status not in GIFT_STATUSES:
                            raise ValueError('Invalid gift status')
                        ev.update(md=md, reminders=reminders, label=label)
                        r = gift_record(doc,ev,year)
                        if r.get('shopping_id') and r.get('purchased_at') and status not in ('purchased','delivered'):
                            raise ValueError('Return the purchase to Shopping before changing this status')
                        if status in ('purchased','delivered') and r.get('shopping_id') and not r.get('purchased_at') and con.execute(
                            "SELECT id FROM shopping WHERE id=? AND (bought_at IS NULL OR bought_at='')", (r['shopping_id'],)).fetchone():
                            raise ValueError('Complete the linked Shopping item first to keep the purchase synchronized')
                        # Current occurrence can be edited; earlier recorded snapshots are untouched.
                        if r['date'] >= today:
                            r.update(date=gift_year_date(md,year),name=people[ev['person']]['name'],label=label)
                        if r['status'] in ('purchased','delivered','skipped') and status in ('idea','searching'):
                            gift_forget_purchase_checks(r)
                        r.update(budget=budget,idea=idea,url=url,status=status)
                    elif action == 'ack':
                        stage, day, done = j.get('stage'), j.get('day'), j.get('done')
                        if not isinstance(stage, str) or day != today or type(done) is not bool:
                            raise ValueError('Complete the reminder on the actual day')
                        event_date = gift_year_date('12-25' if ev['type']=='christmas' else ev['md'], year)
                        if event_date < ev['created'] or day < ev['created']:
                            raise ValueError('This occurrence predates the event')
                        if gift_reminder_day(ev,year,stage) != day:
                            raise ValueError('This reminder is not scheduled for today')
                        kind = gift_stage_kind(stage)
                        r = gift_record(doc,ev,year)
                        if done:
                            finished = r['status'] in ('purchased','delivered','skipped')
                            # Christmas stops entirely when the gift is bought. Other occasions
                            # still retain the celebration-day notice after purchase.
                            if finished and (ev['type']=='christmas' or kind!='occasion' or r['status']=='skipped') and r['acks'].get(stage)!=day:
                                raise ValueError('This gift no longer needs this reminder')
                            if kind in ('buy','final') and r['status'] not in ('delivered','skipped'):
                                if r.get('shopping_id') and not r.get('purchased_at') and con.execute(
                                    "SELECT id FROM shopping WHERE id=? AND (bought_at IS NULL OR bought_at='')", (r['shopping_id'],)).fetchone():
                                    raise ValueError('Complete the linked Shopping item first to keep the purchase synchronized')
                                r['status'] = 'purchased'
                            elif kind in ('ideas','review') and r['status']=='idea':
                                r['status'] = 'searching'
                            r['acks'][stage] = day
                        elif r['acks'].get(stage)==day:
                            r['acks'].pop(stage,None)
                            if kind in ('buy','final') and r['status']=='purchased' and not r.get('purchased_at') and not any(gift_stage_kind(k) in ('buy','final') for k in r['acks']):
                                r['status']='searching'
                    elif action == 'shopping':
                        r = gift_record(doc,ev,year)
                        if r['status'] in ('purchased','delivered','skipped'):
                            raise ValueError('This gift does not need a Shopping item')
                        if not r['idea']:
                            raise ValueError('Save a gift idea first')
                        if not r.get('shopping_id') or not con.execute('SELECT id FROM shopping WHERE id=?',(r['shopping_id'],)).fetchone():
                            order = dict(con.execute("SELECT COALESCE(MAX(sort_order),0)+1 AS n FROM shopping WHERE bought_at IS NULL OR bought_at=''").fetchone())['n']
                            item = con.execute('INSERT INTO shopping (name,slots,done,created,sort_order) VALUES (?,1,0,?,?) RETURNING id',
                                               (f"Gift for {r['name']}: {r['idea'][:160]} ({r['label']} {year})",today,order)).fetchone()
                            r['shopping_id'] = dict(item)['id']
                            r['status'] = 'searching'
                    else:
                        raise ValueError('Unknown Gift Planner action')
            gift_write(con,doc)
        return jsonify(ok=True, gift=doc)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        return jsonify(error=str(exc) if isinstance(exc, ValueError) else 'Invalid Gift Planner data'), 400


@app.post('/api/profile')
def profile_set():
    j = request.json
    if j.get('key') == 'life_vacation_v227':
        return jsonify(error='Use the Vacation switch to change its state'), 400
    db().execute('INSERT OR REPLACE INTO study_profile VALUES (?,?)',
                 (j['key'], j['value']))
    db().commit()
    return jsonify(ok=True)


def gym_food_search_rows(payload, query=''):
    # Search results are references, never synthetic nutritional values.
    import re
    import unicodedata

    def tokens(value):
        normalized = unicodedata.normalize('NFKD', value.lower())
        words = re.findall(r'[a-z0-9]+', ''.join(c for c in normalized if not unicodedata.combining(c)))
        plural = {'eggs':'egg', 'beans':'bean', 'lentils':'lentil', 'chickpeas':'chickpea',
                  'wings':'wing', 'breasts':'breast', 'thighs':'thigh', 'drumsticks':'drumstick',
                  'potatoes':'potato', 'tomatoes':'tomato', 'burgers':'burger', 'hamburgers':'hamburger',
                  'sandwiches':'sandwich', 'apples':'apple', 'carrots':'carrot'}
        return [plural.get(w, w) for w in words]

    def name_key(name):
        words = tokens(name)
        # Only normalize a safe preparation inversion ("Chicken, fried" = "fried chicken").
        # Do not collapse dishes with different main ingredients ("rice with chicken" vs reverse).
        prep = {'fried','grilled','roasted','boiled','cooked','baked','steamed','scrambled','raw','stewed'}
        if ',' in name and len(words) >= 2 and words[1] in prep and len(tokens(name.split(',', 1)[0])) == 1:
            words[0], words[1] = words[1], words[0]
        return tuple(words)

    wanted = tokens(query)
    requested = set(wanted)
    mixed = {'rice','sandwich','bun','bread','pizza','soup','salad','meal','combo','casserole',
             'pasta','wrap','burger','hamburger','vegetable','vegetables','potato','meatless','substitute',
             'imitation','frozen','restaurant','fast','food','with','sauce','gravy'}

    preparation = {'fried','fry','grilled','roasted','boiled','cooked','baked','steamed','scrambled',
                   'raw','stewed','breaded','coated','pan','deep','with','and','in','of','the','a','fresh'}
    ingredients = requested - preparation
    brands = {'kfc','popeyes','cracker','barrel','mcdonalds','wendys','tyson'}
    generic_chicken = requested == {'fried','chicken'}

    def rank(name):
        words = tokens(name)
        found = set(words)
        extra = found - requested
        missing = requested - found
        head = set(tokens(name.split(',',1)[0]))
        exact = name_key(name) == name_key(query)
        penalties = extra & mixed
        score = (1000 if exact else 0) + 40 * len(requested & found) - 100 * len(missing)
        score += 20 * len(requested & head) - 28 * len(penalties) - 3 * len(extra)
        descriptor = ' '.join(words)
        special = bool(extra & {'giblets','giblet','liver','heart','gizzard','gizzards','neck','back','offal','bone','bones'})
        special |= bool(re.search(r'\b(?:skin|breading|batter|flour) only\b|\bskin and breading\b',descriptor) and 'meat' not in found and not ('eaten' in found) and not (requested & {'skin','breading','batter','flour'}))
        branded = bool(extra & brands)
        if generic_chicken and not missing and not penalties and not special and not branded:
            # Whole/unspecified portion first, then familiar cuts, without preferring giblets,
            # skin-only, restaurant brands or plant-based substitutes.
            cut = next((c for c in ('breast','thigh','drumstick','leg','wing') if c in found),None)
            if not cut:
                score += 350
                if 'as to part' in descriptor and 'eaten' in found and 'not' not in found:
                    score += 100
                elif 'meat and skin' in descriptor:
                    score += 30
            else:
                score += {'breast':200,'thigh':190,'drumstick':180,'leg':170,'wing':160}[cut]
                if 'meat only' in descriptor:
                    score += 20
        if special or branded:
            score -= 250
        return score, not missing and not penalties and not special and not branded

    def display_name(name):
        # Keep the exact source description as name/usdaDescription. Only simplify
        # known chicken entries, and never collapse different edible portions.
        words = set(tokens(name))
        d = ' '.join(tokens(name))
        if not {'chicken','fried'} <= words or not rank(name)[1] or not generic_chicken:
            # Non-chicken queries get a conservative exact food/preparation inversion;
            # do not rename a composite food or discard a source qualifier.
            normalized = name_key(name)
            if normalized != tuple(tokens(name)) and len(normalized) == 2:
                return ' '.join(normalized).capitalize()
            return name
        cut = next((c for c in ('breast','thigh','drumstick','leg','wing') if c in words),None)
        label = 'Fried chicken' + (' '+cut if cut else '')
        if 'meat only' in d:
            return label+' (meat only)'
        if 'not eaten' in d:
            return label+' (skin/coating not eaten)'
        if 'skin coating eaten' in d:
            return label+' (skin/coating eaten)'
        if 'meat and skin' in d:
            if 'batter' in words:
                return label+' (meat, skin & batter)'
            if 'flour' in words:
                return label+' (meat, skin & flour)'
            return label+' (meat & skin)'
        if 'coated' in words or 'breaded' in words:
            if 'pre cooked' in d:
                return label+' (coated, from pre-cooked)'
            if 'from raw' in d:
                return label+' (coated, from raw)'
            return label+' (coated)'
        if set(tokens(name)) == {'chicken','fried'}:
            return label
        return name

    rows = []
    if not isinstance(payload, dict) or not isinstance(payload.get('foods'), list):
        return rows
    for food in payload['foods']:
        if not isinstance(food, dict):
            continue
        nutrients = food.get('foodNutrients') or []
        if not isinstance(nutrients, list):
            continue
        def amount(number, unit):
            for n in nutrients:
                if not isinstance(n, dict):
                    continue
                if str(n.get('nutrientNumber')) == number and str(n.get('unitName', '')).upper() == unit:
                    try:
                        v = float(n['value'])
                        if math.isfinite(v):
                            return v
                    except (ValueError, TypeError, KeyError):
                        pass
            return None
        protein, kcal = amount('203', 'G'), amount('208', 'KCAL')
        if protein is None or kcal is None or not (0 <= protein <= 100 and 0 <= kcal <= 900 and protein*4 <= kcal+5):
            continue
        name = food.get('description')
        if not isinstance(name, str) or not name.strip():
            continue
        if ingredients and not ingredients.intersection(tokens(name)):
            continue
        rows.append(dict(name=name, protein=protein, kcal=kcal,
                         portion=100, source='USDA FoodData Central '+str(food.get('fdcId', '')), fdcId=food.get('fdcId')))
    if not wanted:
        return rows
    rows.sort(key=lambda row: rank(row['name'])[0], reverse=True)
    seen_names, seen_ids, result = set(), set(), []
    for row in rows:
        key = name_key(row['name'])
        fid = row['fdcId']
        fid = str(fid) if fid is not None else None
        if key in seen_names or (fid and fid in seen_ids):
            continue
        seen_names.add(key)
        if fid:
            seen_ids.add(fid)
        row['closeMatch'] = rank(row['name'])[1]
        row['displayName'] = display_name(row['name'])
        row['usdaDescription'] = row['name']
        if generic_chicken and row['closeMatch']:
            words = set(tokens(row['name']))
            row['matchGroup'] = next((c for c in ('breast','thigh','drumstick','leg','wing') if c in words),'generic')
        result.append(row)
    # Keep additional results available, even when no close match exists.
    return result


@app.get('/api/gym/food-search')
def gym_food_search():
    query = request.args.get('q', '').strip()
    if not 2 <= len(query) <= 100:
        return jsonify(error='Enter 2–100 characters'), 400
    key = os.environ.get('USDA_FDC_API_KEY', '').strip()
    if not key:
        return jsonify(error='USDA_FDC_API_KEY is not configured'), 503
    url = 'https://api.nal.usda.gov/fdc/v1/foods/search?' + urllib.parse.urlencode({'api_key': key})
    payload = json.dumps({'query': query, 'dataType': ['SR Legacy', 'Survey (FNDDS)'], 'pageSize': 50}).encode()
    try:
        req = urllib.request.Request(url, data=payload, headers={'Content-Type': 'application/json'}, method='POST')
        with urllib.request.urlopen(req, timeout=8) as response:
            data = json.loads(response.read(4000000))
        return jsonify(foods=gym_food_search_rows(data, query))
    except (OSError, ValueError, TypeError):
        return jsonify(error='USDA search temporarily unavailable'), 502


@app.post('/api/gym/set')
def gym_set_add():
    j = request.json or {}
    ex = (j.get('exercise') or '').strip()
    if not ex:
        return jsonify(error='No exercise given'), 400
    d = (str(j.get('date') or '').strip()) or date.today().isoformat()

    def to_num(v, integer=False):
        try:
            n = float(str(v).lower().replace(',', '.').replace('kg', '').replace('reps', '').strip() or 0)
        except (ValueError, TypeError):
            n = 0
        if not math.isfinite(n):
            raise ValueError('Set values must be finite')
        return int(n) if integer else n
    try:
        weight = to_num(j.get('weight'))
        reps = to_num(j.get('reps'), integer=True)
        if reps <= 0:
            raise ValueError('Repetitions or seconds must be positive')
    except (ValueError, OverflowError) as exc:
        return jsonify(error=str(exc)), 400
    try:
        rir = parse_gym_rir(j.get('rir'))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    set_type = j.get('set_type')
    if set_type not in (None, 'work', 'warmup'):
        return jsonify(error='Invalid set type'), 400
    created = datetime.now().isoformat()
    try:
        con = db()
        # No ALTER on normal requests; repair only a partially migrated schema.
        try:
            con.execute('SELECT rir, set_type FROM gym_sets LIMIT 0')
        except Exception:
            con.rollback()
            ensure_gym_rir_schema(con)
        con.execute(
            'INSERT INTO gym_sets (date, exercise, weight, reps, created, rir, set_type) VALUES (?,?,?,?,?,?,?)',
            (d, ex, weight, reps, created, rir, set_type))
        # recuperar el id de forma portable (SQLite y Postgres), antes del commit
        row = con.execute(
            'SELECT id FROM gym_sets WHERE date=? AND exercise=? AND created=? ORDER BY id DESC',
            (d, ex, created)).fetchone()
        if row is None:
            raise RuntimeError('Set id could not be recovered')
        new_id = dict(row)['id']
        con.commit()
        return jsonify(ok=True, id=new_id)
    except Exception as e:
        db().rollback()
        return jsonify(error='Could not save the set: ' + str(e)), 400


@app.delete('/api/gym/set/<int:i>')
def gym_set_del(i):
    db().execute('DELETE FROM gym_sets WHERE id=?', (i,))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/routine')
def routine():
    j = request.json
    activity = str(j['activity'])
    match = re.fullmatch(r'extra_(\d+)', activity)
    if match:
        con = db()
        eid = int(match.group(1))
        raw = con.execute('SELECT * FROM routine_extra WHERE id=?', (eid,)).fetchone()
        if isinstance(j.get('done'), bool) and (not raw or not dict(raw).get('todo_id')):
            return jsonify(error='Linked activity no longer exists; refresh Life'), 409
        if raw and dict(raw).get('todo_id'):
            tid = dict(raw)['todo_id']
            with transaction() as tx:
                todo_life_lock(tx, tid)
                tx.execute('UPDATE routine_extra SET todo_id=todo_id WHERE id=?', (eid,))
                raw = tx.execute('SELECT * FROM routine_extra WHERE id=? AND todo_id=?', (eid, tid)).fetchone()
                if not raw:
                    return jsonify(error='Activity was removed; refresh Life'), 409
                extra = dict(raw)
                day = todo_life_date(j.get('day'))
                if not day or day < extra['day'] or day > todo_life_today():
                    return jsonify(error='Check this activity on or after its scheduled date, not in the future'), 400
                checks = todo_life_checks(tx, eid)
                # An explicit target state makes retries safe and prevents double checks.
                desired = j.get('done')
                if not isinstance(desired, bool):
                    desired = day not in checks
                if desired:
                    if any(d != day for d in checks):
                        return jsonify(error='This activity was already completed on another date'), 409
                    if day not in checks:
                        tx.execute('INSERT INTO routine_done (day,activity,note) VALUES (?,?,?)',
                                   (day, activity, j.get('note', '')))
                        tx.execute('UPDATE todos SET done=1,completed_at=? WHERE id=?',
                                   (todo_life_today(), tid))
                elif day in checks:
                    tx.execute('DELETE FROM routine_done WHERE day=? AND activity=?', (day, activity))
                    # Undo is explicit: restore a note even if daily cleanup retired it.
                    # Use a fresh ID when detached, rather than reusing an old notebook ID.
                    if tid < 0:
                        new_note = tx.execute("INSERT INTO todos (texto,done,created,completed_at) VALUES (?,0,?,'') RETURNING id",
                                              (extra['title'], todo_life_today())).fetchone()
                        tx.execute('UPDATE routine_extra SET todo_id=? WHERE id=?', (dict(new_note)['id'], eid))
                    else:
                        tx.execute("UPDATE todos SET done=0,completed_at='' WHERE id=?", (tid,))
            return jsonify(ok=True, done=desired)
    cur = db().execute('SELECT 1 FROM routine_done WHERE day=? AND activity=?',
                       (j['day'], j['activity'])).fetchone()
    if cur:
        db().execute('DELETE FROM routine_done WHERE day=? AND activity=?',
                     (j['day'], j['activity']))
    else:
        db().execute('INSERT INTO routine_done (day, activity, note) VALUES (?,?,?)',
                     (j['day'], j['activity'], j.get('note', '')))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/compra')
def compra():
    j = request.json
    valor, cuotas, start = int(j['valor']), int(j['cuotas']), int(j['start'])
    if valor <= 0 or cuotas < 1 or not (0 <= start <= 11) or not j['concepto'].strip():
        return jsonify(error='Revisa: valor > 0, cuotas >= 1, mes válido y concepto'), 400
    db().execute('INSERT INTO compras (creditor, concepto, valor, cuotas, start) VALUES (?,?,?,?,?)',
                 (j['creditor'], j['concepto'].strip(), valor, cuotas, start))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/detalle/redefer')
def detalle_redefer():
    """Redifiere una compra del desglose original: toma el saldo restante y lo
    reparte en N cuotas nuevas, empezando en el mes 'start' que elija el usuario.
    id = id del detalle_items."""
    j = request.json
    iid = int(j['id'])
    nuevas = int(j['cuotas'])
    start = int(j.get('start', -1))
    if nuevas < 1:
        return jsonify(error='cuotas inválidas'), 400
    row = db().execute('SELECT * FROM detalle_items WHERE id=?', (iid,)).fetchone()
    if not row:
        return jsonify(error='no encontrado'), 404
    it = dict(row)
    monto = int(j.get('monto') or 0)
    restantes = max((it['total'] or 0) - (it['pagadas'] or 0), 0)
    saldo = monto if monto > 0 else (it['cuota'] or 0) * restantes
    if it['grupo'] in ('Codensa', 'Banco de Bogotá', 'ADDI'):
        _ensure_card_balance_schema(db())
        # V179: a monthly check/calendar position is not principal payment. Only
        # money explicitly recorded on this line can reduce the amount refinanced.
        saldo = monto if monto > 0 else _raw_detail_principal(it)
        nueva_cuota = (saldo + nuevas - 1) // nuevas if saldo > 0 else 0
        if saldo <= 0:
            return jsonify(error='This line is already paid off'), 400
        padding = nueva_cuota * nuevas - saldo
        checks = db().execute('SELECT COUNT(*) AS n FROM payment_checks WHERE item=?',
                              (it['grupo'],)).fetchone()['n']
        db().execute('UPDATE detalle_items SET cuota=?, pagadas=0, total=?, '
                     'abonado_fijo=?, start_month=?, check_offset=? WHERE id=?',
                     (nueva_cuota, nuevas, padding, start, checks, iid))
    else:
        nueva_cuota = round(saldo / nuevas)
        # Existing rescheduling semantics of every other debt remain untouched.
        db().execute('UPDATE detalle_items SET cuota=?, pagadas=0, total=?, start_month=? WHERE id=?',
                     (nueva_cuota, nuevas, start, iid))
    db().commit()
    return jsonify(ok=True, cuota=nueva_cuota, saldo=saldo)


@app.post('/api/detalle/abonar')
def detalle_abonar():
    """Abona un MONTO en pesos a una línea de cuotas del desglose.
    Regla (como banco / como dar check en Home):
      - cada vez que el abono cubre el valor de una cuota, se marca 1 cuota como pagada
        (pagadas += 1) → la cuota sale 'paid', baja del total del mes y le pega al jefe.
      - el sobrante que no completa otra cuota se guarda como capital (abonado_fijo) y
        acorta el plazo. (Compat: acepta 'cuotas_pagadas'.)"""
    j = request.json
    iid = int(j['id'])
    row = db().execute('SELECT * FROM detalle_items WHERE id=?', (iid,)).fetchone()
    if not row:
        return jsonify(error='no encontrado'), 404
    it = dict(row)
    total = it['total'] or 0
    cuota = it['cuota'] or 0
    pagadas = it['pagadas'] or 0
    yaAbonado = it.get('abonado_fijo') or 0
    saldoTotal = cuota * total
    if 'monto' in j:
        monto = to_int(j.get('monto'))
    else:
        monto = cuota * max(1, int(j.get('cuotas_pagadas', 1)))
    if monto <= 0:
        return jsonify(error='Enter an amount greater than 0'), 400

    # cuánto queda pendiente hoy (cuotas por pagar + capital ya abonado)
    saldoActual = max(saldoTotal - cuota * pagadas - yaAbonado, 0)
    aplicar = min(monto, saldoActual)     # no se puede abonar más de lo que se debe

    # 1) el abono cubre cuotas completas -> avanzan como si fueran checks
    cuotasNuevas = 0
    sobrante = aplicar
    if cuota > 0:
        # capital ya guardado + este abono, ¿cuántas cuotas completas suma?
        disponible = yaAbonado + aplicar
        cuotasNuevas = min(disponible // cuota, total - pagadas)
        sobrante = disponible - cuotasNuevas * cuota     # capital que queda tras cubrir cuotas
    nuevasPagadas = pagadas + cuotasNuevas
    nuevoAbonado = sobrante if cuota > 0 else (yaAbonado + aplicar)

    if nuevasPagadas >= total:
        # saldada del todo: desaparece del desglose
        db().execute('UPDATE detalle_items SET pagadas=?, abonado_fijo=? WHERE id=?', (total, 0, iid))
    else:
        db().execute('UPDATE detalle_items SET pagadas=?, abonado_fijo=? WHERE id=?',
                     (nuevasPagadas, nuevoAbonado, iid))

    # 2) el abono le pega al JEFE de esta tarjeta (para que baje el Boss y salga en historial)
    #    grupo del detalle -> jefe en tabla debts (directo o por mapeo)
    GRUPO_TO_DEBT = {'Tarjeta DV': 'Tarjeta DV — Jefe Final'}
    jefe_name = GRUPO_TO_DEBT.get(it['grupo'], it['grupo'])
    jefe = db().execute('SELECT id FROM debts WHERE name=?', (jefe_name,)).fetchone()
    if jefe:
        jid = dict(jefe)['id']
        db().execute('INSERT INTO abonos (debt_id, fecha, valor, nota) VALUES (?,?,?,?)',
                     (jid, date.today().isoformat(), aplicar, f'detalle:{iid}'))
    db().commit()
    nuevoSaldo = max(saldoTotal - cuota * nuevasPagadas - nuevoAbonado, 0)
    return jsonify(ok=True, saldo=nuevoSaldo, cuotas_pagadas=cuotasNuevas)


@app.delete('/api/detalle/<int:i>')
def detalle_del(i):
    con = db()
    _ensure_card_balance_schema(con)
    with transaction() as con:
        row = con.execute('SELECT * FROM detalle_items WHERE id=?', (i,)).fetchone()
        if not row:
            return jsonify(error='no encontrado'), 404
        it = dict(row)
        # Credit card base balances already include their original breakdown lines.
        # Deleting a line cancels the outstanding obligation rather than recording a fictitious payment.
        if it['grupo'] in ('Codensa', 'Banco de Bogotá', 'ADDI', 'Tarjeta Nicole') and it.get('total'):
            remaining = _raw_detail_principal(it)
            boss = con.execute('SELECT id, initial FROM debts WHERE name=?',
                               (it['grupo'],)).fetchone()
            if boss and remaining:
                paid = con.execute('SELECT COALESCE(SUM(valor),0) AS paid FROM abonos WHERE debt_id=?',
                                   (boss['id'],)).fetchone()['paid'] or 0
                new_initial = max(paid, (boss['initial'] or 0) - remaining)
                con.execute('UPDATE debts SET initial=? WHERE id=?', (new_initial, boss['id']))
        con.execute('DELETE FROM detalle_items WHERE id=?', (i,))
    return jsonify(ok=True)


@app.post('/api/detalle/abonar_fijo')
def detalle_abonar_fijo():
    """Abona a un cargo de SALDO FIJO (préstamos sin cuotas: Estiven, Jean Karlo, etc.).
    monto = cantidad a abonar; si full=True, salda todo el saldo restante.
    Cuando el saldo llega a 0, la línea desaparece del desglose (queda en la tabla con
    abonado_fijo == fijo, para trazabilidad; no se borra)."""
    j = request.json or {}
    try:
        iid = int(j.get('id'))
    except (TypeError, ValueError):
        return jsonify(error='Invalid id'), 400
    row = db().execute('SELECT * FROM detalle_items WHERE id=?', (iid,)).fetchone()
    if not row:
        return jsonify(error='Loan not found'), 404
    it = dict(row)
    fijo = it.get('fijo') or 0
    if not fijo or it.get('total'):
        return jsonify(error='This line is not a fixed-balance loan'), 400
    ya = it.get('abonado_fijo') or 0
    restante = max(fijo - ya, 0)
    if j.get('full'):
        monto = restante
    else:
        monto = to_int(j.get('monto'))
        if monto <= 0:
            return jsonify(error='Enter an amount greater than 0'), 400
    nuevo = min(ya + monto, fijo)
    db().execute('UPDATE detalle_items SET abonado_fijo=? WHERE id=?', (nuevo, iid))
    db().commit()
    return jsonify(ok=True, abonado=nuevo, saldo=max(fijo - nuevo, 0))


@app.post('/api/extra_debt/abonar')
def extra_debt_abonar():
    """Abona un MONTO en pesos a una deuda registrada: baja el total. Si llega a 0, la borra.
    (Compatibilidad: si llega 'cuotas_pagadas' en vez de 'monto', lo convierte a monto = cuota * n.)"""
    j = request.json
    did = int(j['id'])
    d = db().execute('SELECT * FROM extra_debts WHERE id=?', (did,)).fetchone()
    if not d:
        return jsonify(error='no encontrado'), 404
    d = dict(d)
    saldo = max((d['total'] or 0) - (d.get('abonado') or 0), 0)
    if 'monto' in j:
        monto = min(to_int(j.get('monto')), saldo)
    else:
        cuota = d['cuota'] or (round(d['total'] / d['cuotas']) if d['cuotas'] else 0)
        monto = min(cuota * max(1, int(j.get('cuotas_pagadas', 1))), saldo)
    if monto <= 0:
        return jsonify(error='Enter an amount greater than 0'), 400
    nuevo_abonado = (d.get('abonado') or 0) + monto
    if nuevo_abonado >= (d['total'] or 0):
        db().execute('DELETE FROM extra_debts WHERE id=?', (did,))
    else:
        db().execute('UPDATE extra_debts SET abonado=? WHERE id=?', (nuevo_abonado, did))
    db().commit()
    return jsonify(ok=True, saldo=max((d['total'] or 0) - nuevo_abonado, 0))


def _card_detail_paid_checks(con, item):
    """Checks for an original card line, excluding the old schedule and months
    before the new start (both matter when a user reschedules repeatedly)."""
    group = item['grupo']
    months = [r['month'] for r in con.execute(
        'SELECT month FROM payment_checks WHERE item=?', (group,)).fetchall()]
    start = int(item.get('start_month') if item.get('start_month') is not None else -1)
    prestart = sum(1 for month in months if start >= 0 and
                   0 <= _plan_month_index(con, month) < start)
    offset = int(item.get('check_offset') or 0)
    return max(0, len(months) - max(offset, prestart))


@app.post('/api/card/redefer-all')
def card_redefer_all():
    """V175: jointly reschedule outstanding lines without destroying per-line controls.
    The individual detalle/compra rescheduling endpoints are intentionally unchanged.
    """
    j = request.get_json(silent=True) or {}
    creditor = str(j.get('creditor') or '')
    if creditor not in ('Tarjeta DV', 'Codensa', 'Banco de Bogotá', 'ADDI'):
        return jsonify(error='Card not supported for full refinancing'), 400
    try:
        cuotas = int(j.get('cuotas'))
        start = int(j.get('start'))
    except (ValueError, TypeError):
        return jsonify(error='Invalid installments or start'), 400
    if not (1 <= cuotas <= 60 and 0 <= start <= 11):
        return jsonify(error='Choose 1-60 installments and a valid start month'), 400
    _ensure_card_balance_schema(db())
    with transaction() as con:
        planrow = con.execute("SELECT value FROM config WHERE key='plan'").fetchone()
        plan = json.loads(planrow['value'])
        if creditor not in plan.get('creditors', {}):
            return jsonify(error='Card not found in plan'), 404
        checks = con.execute('SELECT COUNT(*) AS n FROM payment_checks WHERE item=?',
                             (creditor,)).fetchone()['n']
        total = 0
        details = 0
        if creditor != 'Tarjeta DV':
            snapshots = _finance_card_snapshots(con)
            base_target = int((snapshots.get(creditor) or {}).get('base_balance') or 0)
            rows = [dict(r) for r in con.execute(
                'SELECT * FROM detalle_items WHERE grupo=? AND total>0 ORDER BY orden,id',
                (creditor,)).fetchall()]
            raw = [(_raw_detail_principal(item), item) for item in rows]
            raw_total = sum(v for v, _ in raw)
            eligible = [(v, item) for v, item in raw if v > 0]
            allocations = []
            if base_target <= raw_total and raw_total > 0:
                # Historical payments were not allocated to individual lines. During a
                # full-card refinance, distribute the REAL surviving base principal
                # proportionally so every surviving line remains traceable and the sum
                # is exact. This changes schedules, never payment history.
                fractions = []
                used = 0
                for raw_remaining, item in eligible:
                    exact = base_target * raw_remaining / raw_total
                    share = int(exact)
                    allocations.append([share, item])
                    fractions.append((exact - share, len(allocations) - 1))
                    used += share
                for _, idx in sorted(fractions, reverse=True)[:max(base_target - used, 0)]:
                    allocations[idx][0] += 1
                remaining_target = 0
            else:
                allocations = [[raw_remaining, item] for raw_remaining, item in eligible]
                remaining_target = max(base_target - raw_total, 0)

            allocated_ids = set()
            for remaining, item in allocations:
                allocated_ids.add(item['id'])
                if remaining <= 0:
                    con.execute('UPDATE detalle_items SET pagadas=total, abonado_fijo=0 WHERE id=?',
                                (item['id'],))
                    continue
                nueva_cuota = (remaining + cuotas - 1) // cuotas
                con.execute('UPDATE detalle_items SET cuota=?, pagadas=0, total=?, '
                            'abonado_fijo=?, start_month=?, check_offset=? WHERE id=?',
                            (nueva_cuota, cuotas, nueva_cuota * cuotas - remaining,
                             start, checks, item['id']))
                total += remaining
                details += 1
            # Any old line with no surviving principal is marked paid instead of being
            # deleted, preserving its identity/history for audits.
            if base_target <= raw_total:
                for raw_remaining, item in raw:
                    if raw_remaining > 0 and item['id'] not in allocated_ids:
                        con.execute('UPDATE detalle_items SET pagadas=total, abonado_fijo=0 WHERE id=?',
                                    (item['id'],))
            if remaining_target > 0:
                cuota_gap = (remaining_target + cuotas - 1) // cuotas
                con.execute('INSERT INTO detalle_items '
                            '(grupo,nombre,cuota,pagadas,total,fijo,orden,abonado_fijo,start_month,check_offset) '
                            'VALUES (?,?,?,?,?,?,?,?,?,?)',
                            (creditor, 'Saldo pendiente sin desglose (verificar extracto)',
                             cuota_gap, 0, cuotas, 0, 9999,
                             cuota_gap * cuotas - remaining_target, start, checks))
                total += remaining_target
                details += 1
            # Plan values are only a fallback: actual monthly card amounts come from detail.
            # An old static plan must never resurface after all detail lines were deleted.
            plan['creditors'][creditor] = [0] * len(plan['creditors'][creditor])
        else:
            # Davivienda owns its principal through the existing amortization tracker.
            # The browser provides its effective outstanding principal (same tracker used
            # by My credit cards); the stored tracker is preserved in refinance_history.
            dav = j.get('dav')
            if not isinstance(dav, dict):
                return jsonify(error='Davivienda amortization snapshot required'), 400
            try:
                saldo = int(dav['saldo'])
                A = dav['amort']
                assert isinstance(A, dict) and 0 <= saldo
                if not 0 <= float(A['ea']) <= 100: raise ValueError()
            except (KeyError, ValueError, TypeError, AssertionError):
                return jsonify(error='Invalid Davivienda balance'), 400
            previous = con.execute("SELECT value FROM study_profile WHERE key='amort_dav'").fetchone()
            if previous:
                stored = json.loads(previous['value'])
                if stored != A:
                    return jsonify(error='Davivienda balance changed. Reload before refinancing.'), 409
            A['refinance_history'] = (A.get('refinance_history') or []) + [{
                'capital': A.get('capital'), 'cuotas': A.get('cuotas'),
                'cuota': A.get('cuota'), 'start': A.get('start', 0),
                'saldo_refinanced': saldo, 'new_start': start}]
            A.update(capital=saldo, saldoCapital=saldo, cuotas=cuotas, cuota=0,
                     cuotasPagadas=0, abonosExtra=0, start=start,
                     paid_offset=checks)
            total += saldo
        purchases = 0
        for row in con.execute('SELECT * FROM compras WHERE creditor=?',
                               (creditor,)).fetchall():
            c = dict(row)
            remaining = max((c['valor'] or 0) - (c.get('abonado') or 0), 0)
            if remaining <= 0:
                continue
            # Retain abonado and its allocations so previous monthly-check Undo
            # still refers to the original purchase; only refinance its unpaid part.
            con.execute('UPDATE compras SET cuotas=?, start=?, refinance_baseline=? WHERE id=?',
                        (cuotas, start, c.get('abonado') or 0, c['id']))
            total += remaining
            purchases += 1
        if not total:
            return jsonify(error='This card has no outstanding lines to refinance'), 400
        if creditor == 'Tarjeta DV':
            con.execute('INSERT OR REPLACE INTO study_profile (key,value) VALUES (?,?)',
                        ('amort_dav', json.dumps(A, ensure_ascii=False)))
        else:
            con.execute("UPDATE config SET value=? WHERE key='plan'",
                        (json.dumps(plan, ensure_ascii=False),))
    return jsonify(ok=True, saldo=total, cuotas=cuotas, details=details, purchases=purchases)


@app.post('/api/creditor/redefer')
def creditor_redefer():
    """Redifiere una deuda principal del plan (Tarjeta DV, Crédito Nicole, etc.).
    Toma el saldo restante desde el mes actual y lo reparte en N cuotas iguales."""
    j = request.json
    nombre = j['name']
    nuevas = int(j['cuotas'])
    desde = int(j.get('start', 0))    # mes desde el que aplica el nuevo plan
    if nuevas < 1:
        return jsonify(error='cuotas inválidas'), 400
    row = db().execute("SELECT value FROM config WHERE key='plan'").fetchone()
    if not row:
        return jsonify(error='sin plan'), 404
    plan = json.loads(dict(row)['value'])
    cred = plan.get('creditors', {})
    if nombre not in cred:
        return jsonify(error='deuda no encontrada'), 404
    arr = cred[nombre]
    # saldo restante = suma de las cuotas desde 'desde'; o el monto correcto si lo mandan
    monto = int(j.get('monto') or 0)
    saldo = monto if monto > 0 else sum(arr[desde:])
    cuota = round(saldo / nuevas)
    # reescribir el array: 0 antes de 'desde', luego 'nuevas' cuotas, luego 0
    nuevo_arr = []
    for i in range(len(arr)):
        if i < desde:
            nuevo_arr.append(0)               # ya no se debe nada antes del nuevo plan
        elif i < desde + nuevas:
            nuevo_arr.append(cuota)
        else:
            nuevo_arr.append(0)
    # si las nuevas cuotas se pasan de los 12 meses, ajustamos la última visible
    cred[nombre] = nuevo_arr
    plan['creditors'] = cred
    db().execute("UPDATE config SET value=? WHERE key='plan'",
                 (json.dumps(plan, ensure_ascii=False),))
    db().commit()
    return jsonify(ok=True, cuota=cuota, saldo=saldo)


@app.post('/api/compra/redefer')
def compra_redefer():
    """Redifiere una compra: toma el SALDO RESTANTE (lo que falta por pagar) y lo
    reparte en el nuevo número de cuotas, desde el mes elegido. Como un banco."""
    j = request.json
    cid = int(j['id'])
    nuevas = int(j['cuotas'])
    start = int(j.get('start', 0))
    pagadas = int(j.get('pagadas', 0))   # cuántas cuotas ya se pagaron (lo calcula el frontend)
    c = db().execute('SELECT * FROM compras WHERE id=?', (cid,)).fetchone()
    if not c or nuevas < 1:
        return jsonify(error='datos inválidos'), 400
    c = dict(c)
    monto = int(j.get('monto') or 0)
    # V179 bank invariant: passing calendar months never pays principal.
    # Rescheduling always uses the real monetary balance, regardless of which
    # month the frontend is currently viewing.
    saldo = monto if monto > 0 else max(c['valor'] - (c.get('abonado') or 0), 0)
    # Keep historical payments and any existing allocation references intact.
    # The refinanced principal excludes everything already paid.
    previous_paid = int(c.get('abonado') or 0)
    db().execute('UPDATE compras SET valor=?, cuotas=?, start=?, refinance_baseline=? WHERE id=?',
                 (saldo + previous_paid, nuevas, start, previous_paid, cid))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/extra_debt/redefer')
def extra_debt_redefer():
    """Redifiere una deuda registrada: toma el saldo restante y lo reparte en
    el nuevo número de cuotas, desde el mes elegido."""
    j = request.json
    did = int(j['id'])
    nuevas = int(j['cuotas'])
    start = int(j.get('start', 0))
    pagadas = int(j.get('pagadas', 0))
    d = db().execute('SELECT * FROM extra_debts WHERE id=?', (did,)).fetchone()
    if not d or nuevas < 1:
        return jsonify(error='datos inválidos'), 400
    d = dict(d)
    monto = int(j.get('monto') or 0)
    pagadas = max(0, min(pagadas, d['cuotas'] or 0))
    saldo = monto if monto > 0 else max(d['total'] - (d['cuota'] or 0) * pagadas, 0)
    nueva_cuota = round(saldo / nuevas)
    db().execute('UPDATE extra_debts SET total=?, cuotas=?, cuota=?, start=? WHERE id=?',
                 (saldo, nuevas, nueva_cuota, start, did))
    db().commit()
    return jsonify(ok=True)


@app.delete('/api/compra/<int:i>')
def compra_del(i):
    db().execute('DELETE FROM compras WHERE id=?', (i,))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/compra/abonar')
def compra_abonar():
    """Abona un MONTO en pesos a una compra a cuotas.
    Regla (como pediste): si el abono cubre el valor de una cuota, esa cuota cuenta como
    pagada (baja del saldo y del mes); el sobrante va a capital. El abono le pega al Boss
    (compradoEn resta 'abonado') y NO toca el check (ese sigue manual en Home).
    Devuelve cuotas_pagadas para que la UI muestre 'installment paid'."""
    j = request.json
    cid = int(j['id'])
    c = db().execute('SELECT * FROM compras WHERE id=?', (cid,)).fetchone()
    if not c:
        return jsonify(error='no encontrado'), 404
    c = dict(c)
    valor = c['valor'] or 0
    cuotas = c['cuotas'] or 1
    cuota = round(valor / cuotas) if cuotas else 0
    yaAbonado = c.get('abonado') or 0
    saldo = max(valor - yaAbonado, 0)
    if 'monto' in j:
        monto = min(to_int(j.get('monto')), saldo)
    else:
        monto = min(cuota * max(1, int(j.get('cuotas_pagadas', 1))), saldo)
    if monto <= 0:
        return jsonify(error='Enter an amount greater than 0'), 400
    nuevo_abonado = yaAbonado + monto
    # ¿cuántas cuotas completas cubre este abono (para el mensaje/UI)?
    cuotas_nuevas = 0
    if cuota > 0:
        cuotas_nuevas = (nuevo_abonado // cuota) - (yaAbonado // cuota)
    # V171 preserves settled purchases as traceable history instead of deleting them.
    db().execute('UPDATE compras SET abonado=? WHERE id=?', (min(nuevo_abonado, valor), cid))
    # registrar el ataque en el HISTORIAL (debt_id=None: el boss ya lo cuenta vía 'abonado')
    db().execute('INSERT INTO abonos (debt_id, fecha, valor, nota) VALUES (?,?,?,?)',
                 (None, date.today().isoformat(), monto, f'compra:{cid}:{c["concepto"]}'))
    db().commit()
    return jsonify(ok=True, saldo=max(valor - nuevo_abonado, 0), cuotas_pagadas=int(cuotas_nuevas))


@app.delete('/api/dream/<int:i>')
def dream_del(i):
    db().execute('DELETE FROM dreams WHERE id=?', (i,))
    db().commit()
    return jsonify(ok=True)


@app.delete('/api/book/<int:i>')
def book_del(i):
    db().execute('DELETE FROM books WHERE id=?', (i,))
    db().commit()
    return jsonify(ok=True)


@app.delete('/api/anime/<int:i>')
def anime_del(i):
    db().execute('DELETE FROM animes WHERE id=?', (i,))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/debt/edit')
def debt_edit():
    return safe_field_update('debts', ('name', 'initial'), ('initial',), request.json or {})


@app.delete('/api/debt/<int:i>')
def debt_del(i):
    db().execute('DELETE FROM abonos WHERE debt_id=?', (i,))
    db().execute('DELETE FROM debts WHERE id=?', (i,))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/dream/new')
def dream_new():
    con = db()
    ensure_wishlist_target_year_schema(con)
    j = request.get_json(silent=True) or {}
    category = str(j.get('category') or '').strip()
    name = str(j.get('name') or '').strip()
    value = to_int(j.get('value'))
    raw_target_year = j.get('target_year')
    target_year = None if raw_target_year is None or str(raw_target_year).strip() == '' else to_int(raw_target_year)
    if not category or not name:
        return jsonify(error='Completa la categoría y el nombre'), 400
    if value < 0:
        return jsonify(error='El valor no puede ser negativo'), 400
    if target_year is not None and not 1900 <= target_year <= 2200:
        return jsonify(error='El año objetivo debe estar entre 1900 y 2200'), 400
    con.execute(
        'INSERT INTO dreams (category, name, value, target_year, priority) VALUES (?,?,?,?,NULL)',
        (category, name, value, target_year),
    )
    con.commit()
    return jsonify(ok=True)


@app.post('/api/book/new')
def book_new():
    j = request.json or {}
    title = str(j.get('title') or '').strip()
    if not title:
        return jsonify(error='Escribe el título del libro'), 400
    if len(title) > 180:
        return jsonify(error='El título es demasiado largo'), 400
    fields = ('author','category','subcategory','cover_url','external_id','cover_source')
    vals = [str(j.get(f) or '').strip() for f in fields]
    status = str(j.get('status') or 'Por leer')
    if status not in ('Por comprar','Por leer','Leyendo','Terminado'):
        status = 'Por leer'
    try:
        pages = max(0, int(j.get('pages') or 0))
    except (TypeError, ValueError):
        pages = 0
    con = db()
    try:
        params = (title, status, pages, *vals)
        if db_layer.IS_PG:
            # PostgreSQL cursors do not expose sqlite's lastrowid. RETURNING keeps
            # the same record and preserves all existing book progress/data.
            row = con.execute(
                'INSERT INTO books (title,status,pages,author,category,subcategory,cover_url,external_id,cover_source) '
                'VALUES (?,?,?,?,?,?,?,?,?) RETURNING id', params).fetchone()
            book_id = int(row['id'])
        else:
            cur = con.execute(
                'INSERT INTO books (title,status,pages,author,category,subcategory,cover_url,external_id,cover_source) '
                'VALUES (?,?,?,?,?,?,?,?,?)', params)
            book_id = int(cur.lastrowid)
        con.commit()
    except Exception:
        con.rollback()
        logger.exception('Book creation failed for title=%r', title)
        return jsonify(error='The book could not be created. Reload the app and try again.'), 500
    created = con.execute('SELECT * FROM books WHERE id=?', (book_id,)).fetchone()
    return jsonify(ok=True, id=book_id, book=dict(created) if created else {'id': book_id, 'title': title})


_BOOK_SEARCH_CACHE = {}

def _book_results_google(query):
    url = 'https://www.googleapis.com/books/v1/volumes?' + urllib.parse.urlencode({'q': query, 'maxResults': 8, 'printType':'books'})
    req = urllib.request.Request(url, headers={'User-Agent': f'KevinLifeOS/{VERSION} book-cover-search','Accept':'application/json'})
    payload = _fetch_json(req, timeout=9)
    out=[]
    for item in (payload.get('items') or [])[:8]:
        info=item.get('volumeInfo') or {}; imgs=info.get('imageLinks') or {}
        cover=imgs.get('extraLarge') or imgs.get('large') or imgs.get('medium') or imgs.get('thumbnail') or imgs.get('smallThumbnail') or ''
        cover=cover.replace('http://','https://')
        if not cover: continue
        out.append({'external_id':'google:'+str(item.get('id') or ''),'title':info.get('title') or query,'author':', '.join(info.get('authors') or []),'pages':info.get('pageCount') or 0,'cover_url':cover,'source':'Google Books'})
    return out

def _book_results_openlibrary(query):
    url='https://openlibrary.org/search.json?'+urllib.parse.urlencode({'q':query,'limit':8,'fields':'key,title,author_name,cover_i,number_of_pages_median,isbn'})
    req=urllib.request.Request(url,headers={'User-Agent':f'KevinLifeOS/{VERSION} book-cover-search','Accept':'application/json'})
    payload=_fetch_json(req,timeout=9); out=[]
    for item in (payload.get('docs') or [])[:8]:
        cid=item.get('cover_i'); isbn=(item.get('isbn') or [''])[0]
        cover=(f'https://covers.openlibrary.org/b/id/{cid}-L.jpg' if cid else (f'https://covers.openlibrary.org/b/isbn/{isbn}-L.jpg' if isbn else ''))
        if not cover: continue
        out.append({'external_id':'openlibrary:'+str(item.get('key') or ''),'title':item.get('title') or query,'author':', '.join(item.get('author_name') or []),'pages':item.get('number_of_pages_median') or 0,'cover_url':cover,'source':'Open Library'})
    return out

@app.get('/api/book/search')
def book_search():
    query=str(request.args.get('q') or '').strip()
    if len(query)<2: return jsonify(results=[])
    if len(query)>160: return jsonify(error='La búsqueda es demasiado larga'),400
    key=query.lower(); cached=_BOOK_SEARCH_CACHE.get(key)
    if cached and datetime.now(timezone.utc).timestamp()-cached['at']<1800:
        return jsonify(results=cached['results'])
    results=[]; providers=[]
    for name,fn in (('Google Books',_book_results_google),('Open Library',_book_results_openlibrary)):
        try:
            found=fn(query); providers.append({'name':name,'ok':True})
            seen={x['cover_url'] for x in results}; results.extend(x for x in found if x['cover_url'] not in seen)
            if len(results)>=6: break
        except Exception as exc:
            app.logger.warning('Book cover provider %s failed: %s',name,exc); providers.append({'name':name,'ok':False})
    results=results[:8]; _BOOK_SEARCH_CACHE[key]={'at':datetime.now(timezone.utc).timestamp(),'results':results}
    # External cover providers are optional. Their outage must never block the library UI.
    return jsonify(results=results, providers=providers, available=any(p.get('ok') for p in providers))

@app.post('/api/book/<int:i>/cover-upload')
def book_cover_upload(i):
    row=db().execute('SELECT id FROM books WHERE id=?',(i,)).fetchone()
    if not row: return jsonify(error='Libro no encontrado'),404
    f=request.files.get('cover')
    if not f or not f.filename: return jsonify(error='Selecciona una imagen'),400
    ext=os.path.splitext(f.filename)[1].lower()
    if ext not in ('.jpg','.jpeg','.png','.webp','.gif'): return jsonify(error='Formato no permitido. Usa JPG, PNG, WEBP o GIF.'),400
    data=f.read(5*1024*1024+1)
    if len(data)>5*1024*1024: return jsonify(error='La imagen supera 5 MB'),400
    folder=os.path.join(BASE,'static','uploads','books'); os.makedirs(folder,exist_ok=True)
    filename=f'book_{i}_{secrets.token_hex(6)}{ext}'; path=os.path.join(folder,filename)
    with open(path,'wb') as out: out.write(data)
    url=f'/static/uploads/books/{filename}'
    db().execute('UPDATE books SET cover_url=?,cover_source=? WHERE id=?',(url,'Local upload',i)); db().commit()
    return jsonify(ok=True,cover_url=url,cover_source='Local upload')

@app.get('/api/anime/search')
def anime_search():
    query = str(request.args.get('q') or '').strip()
    if len(query) < 2:
        return jsonify(results=[])
    if len(query) > 120:
        return jsonify(error='La búsqueda es demasiado larga'), 400

    cleaned = _anime_title_hint(query)
    cached = _anime_cache_get(cleaned)
    if cached is not None:
        return jsonify(results=cached, provider='cache')

    failures = []
    providers = (
        ('jikan', _search_jikan),
        ('anilist', _search_anilist),
    )
    for provider, search_fn in providers:
        if not _provider_available(provider):
            failures.append(provider + ': cooldown')
            continue
        try:
            results = search_fn(cleaned)
            if results:
                _anime_cache_set(cleaned, results)
                return jsonify(results=results, provider=provider, normalized_query=cleaned)
            failures.append(provider + ': no results')
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError, KeyError) as exc:
            _mark_provider_down(provider)
            failures.append(provider + ': ' + str(exc))
            logger.warning('Anime cover provider %s failed for %r: %s', provider, cleaned, exc)

    logger.warning('Anime cover search unavailable for %r (%s)', cleaned, '; '.join(failures))
    return jsonify(
        error='Cover providers are temporarily unavailable. Your anime progress is safe.',
        results=[],
        provider_unavailable=True,
        retry_after=_ANIME_PROVIDER_COOLDOWN_SECONDS,
    ), 503


@app.post('/api/anime/new')
def anime_new():
    j = request.json or {}
    name = str(j.get('name') or '').strip()
    if not name:
        return jsonify(error='Escribe el nombre del anime'), 400
    if len(name) > 180:
        return jsonify(error='El nombre es demasiado largo'), 400
    cols = ['name', 'score']
    vals = [name, None]
    for b in ('t1', 't2', 't3', 't4', 't5', 't6', 't7', 'peliculas', 'ovas', 'especiales'):
        cols.append(b)
        vals.append(str(j.get(b, '') or ''))
    for field in ('cover_url', 'external_id', 'cover_source'):
        cols.append(field)
        vals.append(str(j.get(field, '') or '').strip())
    ph = ','.join('?' * len(cols))
    db().execute(f'INSERT INTO animes ({",".join(cols)}) VALUES ({ph})', vals)
    db().commit()
    return jsonify(ok=True)


@app.post('/api/anime/<int:i>/cover-upload')
def anime_cover_upload(i):
    row = db().execute('SELECT id FROM animes WHERE id=?', (i,)).fetchone()
    if not row:
        return jsonify(error='Anime no encontrado'), 404
    f = request.files.get('cover')
    if not f or not f.filename:
        return jsonify(error='Selecciona una imagen'), 400
    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in ('.jpg', '.jpeg', '.png', '.webp', '.gif'):
        return jsonify(error='Formato no permitido. Usa JPG, PNG, WEBP o GIF.'), 400
    data = f.read(5 * 1024 * 1024 + 1)
    if len(data) > 5 * 1024 * 1024:
        return jsonify(error='La imagen supera 5 MB'), 400
    if not data:
        return jsonify(error='La imagen está vacía'), 400
    folder = os.path.join(BASE, 'static', 'uploads', 'anime')
    os.makedirs(folder, exist_ok=True)
    filename = f'anime_{i}_{secrets.token_hex(6)}{ext}'
    path = os.path.join(folder, filename)
    with open(path, 'wb') as out:
        out.write(data)
    url = f'/static/uploads/anime/{filename}'
    db().execute('UPDATE animes SET cover_url=?, cover_source=? WHERE id=?', (url, 'Local upload', i))
    db().commit()
    return jsonify(ok=True, cover_url=url, cover_source='Local upload')


@app.post('/api/anime')
def anime():
    j = request.json or {}
    field = j.get('field', 'score')
    bloques = ('t1','t2','t3','t4','t5','t6','t7','peliculas','ovas','especiales')
    vistos = tuple('v_' + b for b in bloques)
    text_fields = ('estado', 'cover_url', 'external_id', 'cover_source', 'name')
    if field not in (('score',) + text_fields + bloques + vistos):
        return jsonify(error='Campo no permitido'), 400
    v = j.get('value')
    if field == 'score':
        v = None if v in (None, '') else max(0, min(100, float(v)))
    elif field in vistos:
        v = max(0, int(v or 0))
    elif field == 'name':
        v = str(v or '').strip()[:180]
        if not v:
            return jsonify(error='Nombre inválido'), 400
    else:
        v = str(v or '').strip()
    db().execute(f'UPDATE animes SET {field}=? WHERE id=?', (v, int(j['id'])))
    db().commit()
    return jsonify(ok=True)


@app.post('/api/book')
def book():
    j = request.json or {}
    try:
        book_id = int(j.get('id'))
    except (TypeError, ValueError):
        return jsonify(error='Libro inválido'), 400

    field = j.get('field')
    if field not in ('status', 'pages', 'current', 'read_year', 'title', 'author', 'category', 'subcategory', 'cover_url', 'external_id', 'cover_source'):
        return jsonify(error='Campo no permitido'), 400

    row = db().execute('SELECT * FROM books WHERE id=?', (book_id,)).fetchone()
    if not row:
        return jsonify(error='Libro no encontrado'), 404
    current_book = dict(row)

    value = j.get('value')
    if field in ('pages', 'current'):
        try:
            value = max(0, int(value or 0))
        except (TypeError, ValueError):
            return jsonify(error='Número de páginas inválido'), 400
    elif field == 'read_year':
        try:
            value = int(value or 0)
        except (TypeError, ValueError):
            return jsonify(error='Año inválido'), 400
        current_year = date.today().year
        if value and not (1900 <= value <= current_year):
            return jsonify(error=f'El año debe estar entre 1900 y {current_year}'), 400
    elif field in ('title','author','category','subcategory','cover_url','external_id','cover_source'):
        value = str(value or '').strip()
        if field == 'title' and not value:
            return jsonify(error='El título no puede quedar vacío'), 400
        if len(value) > 500:
            return jsonify(error='Texto demasiado largo'), 400
    elif field == 'status':
        allowed = ('Por comprar', 'Por leer', 'Leyendo', 'Terminado')
        if value not in allowed:
            return jsonify(error='Estado no permitido'), 400

    db().execute(f'UPDATE books SET {field}=? WHERE id=?', (value, book_id))

    # Al terminar un libro por estado o por páginas, registra el año actual
    # únicamente cuando todavía no se ha asignado uno manualmente.
    should_finish = field == 'status' and value == 'Terminado'
    if field in ('pages', 'current'):
        pages = value if field == 'pages' else int(current_book.get('pages') or 0)
        current = value if field == 'current' else int(current_book.get('current') or 0)
        should_finish = pages > 0 and current >= pages
    if should_finish and not int(current_book.get('read_year') or 0):
        db().execute('UPDATE books SET read_year=? WHERE id=?', (date.today().year, book_id))

    db().commit()
    updated = db().execute('SELECT * FROM books WHERE id=?', (book_id,)).fetchone()
    return jsonify(ok=True, book=dict(updated) if updated else None)


# Inicializar BD al importar (gunicorn en Render no usa __main__)
try:
    with app.app_context():
        init_db()  # arranque
except Exception as _e:
    print('init_db diferido:', _e)


if __name__ == '__main__':
    init_db()
    print('✦ KEVIN LIFE OS corriendo en  →  http://localhost:5000')
    app.run(debug=False, port=5000, host='0.0.0.0')
