from collections import deque
from datetime import datetime, timedelta, timezone
from functools import wraps
from flask import Flask, request, jsonify
from flask_cors import CORS
from firebase_admin import auth as firebase_auth
import json
import sys
import os
import threading
import urllib.error
import urllib.request

# Añadir el directorio actual al path para importar scraper y firebase_service
sys.path.append(os.path.dirname(os.path.abspath(__file__)))
from actualizador import scraper
from actualizador import firebase_service
from actualizador.api_auth import extract_bearer_token, is_valid_bearer_token

app = Flask(__name__)
# Configuración explícita de CORS para permitir peticiones desde cualquier origen (GitHub Pages, localhost, etc.)
CORS(app, resources={r"/*": {"origins": "*"}}, supports_credentials=True)

# Variable global para la referencia de la base de datos
DB_REF = None

# Buffer en memoria con el progreso en vivo del proceso (Gunicorn: 1 worker, 4 threads)
UY_TZ = timezone(timedelta(hours=-3))
LIVE_LOCK = threading.Lock()
LIVE_EVENTS = deque(maxlen=300)
LIVE_SEQ = 0
PLAYER_NAMES = {}


def cache_player_names(players):
    """Guarda en memoria el mapa DNI -> NOMBRE a partir de /players."""
    if not isinstance(players, dict):
        return
    with LIVE_LOCK:
        for dni, player in players.items():
            if not isinstance(player, dict):
                continue
            personal = player.get('datosPersonales')
            if isinstance(personal, dict):
                nombre = (personal.get('NOMBRE') or '').strip()
                if nombre:
                    PLAYER_NAMES[str(dni).strip()] = nombre


def resolve_player_label(dni):
    """Devuelve el nombre del jugador si está disponible; si no, hace fallback a DNI."""
    dni_str = str(dni or '').strip()
    if not dni_str:
        return 'Jugador desconocido'

    with LIVE_LOCK:
        cached = PLAYER_NAMES.get(dni_str)
    if cached:
        return cached

    try:
        db = get_db()
        if db is not None:
            nombre = db.child('jugadores').child(dni_str).child('datosPersonales').child('NOMBRE').get()
            if isinstance(nombre, str) and nombre.strip():
                clean_name = nombre.strip()
                with LIVE_LOCK:
                    PLAYER_NAMES[dni_str] = clean_name
                return clean_name
    except Exception:
        pass

    return f"DNI {dni_str}"


def append_live_event(message, level='info'):
    """Guarda un evento en memoria con hora de Uruguay para la consola en vivo."""
    global LIVE_SEQ
    now_uy = datetime.now(UY_TZ).strftime('%H:%M:%S')
    with LIVE_LOCK:
        LIVE_SEQ += 1
        LIVE_EVENTS.append({
            'seq': LIVE_SEQ,
            'time': now_uy,
            'level': level,
            'message': str(message),
        })
        return LIVE_SEQ


def get_live_events_since(since_seq):
    with LIVE_LOCK:
        events = [ev for ev in LIVE_EVENTS if ev['seq'] > since_seq]
        return events, LIVE_SEQ


def current_live_seq():
    with LIVE_LOCK:
        return LIVE_SEQ


def github_api_get(url, github_token):
    req = urllib.request.Request(
        url,
        method='GET',
        headers={
            'Accept': 'application/vnd.github+json',
            'Authorization': f'Bearer {github_token}',
            'User-Agent': 'DSC-Render-Backend',
            'X-GitHub-Api-Version': '2022-11-28',
        }
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode('utf-8'))

def require_automation_token(view_function):
    """Limita las rutas de datos a llamadas desde el automatismo de GitHub."""
    @wraps(view_function)
    def wrapped(*args, **kwargs):
        expected_token = os.environ.get('FICHAS_AUTOMATION_TOKEN')
        if not expected_token or len(expected_token.strip()) < 32:
            return jsonify({'error': 'La clave del automatismo no está configurada correctamente en Render.'}), 503

        authorization = request.headers.get('Authorization', '')
        if not is_valid_bearer_token(expected_token, authorization):
            return jsonify({'error': 'No autorizado.'}), 401

        return view_function(*args, **kwargs)

    return wrapped

def require_firebase_admin(view_function):
    """Limita las rutas web a administradores autenticados con Firebase Auth."""
    @wraps(view_function)
    def wrapped(*args, **kwargs):
        id_token = extract_bearer_token(request.headers.get('Authorization', ''))
        if not id_token:
            return jsonify({'ok': False, 'error': 'Token de sesión requerido.'}), 401

        db = get_db()
        if not db:
            return jsonify({'ok': False, 'error': 'Firebase no inicializado en el servidor.'}), 503

        try:
            decoded = firebase_auth.verify_id_token(id_token)
            uid = decoded.get('uid')
        except Exception as e:
            print(f"!!! Token de Firebase inválido: {e}")
            return jsonify({'ok': False, 'error': 'Sesión inválida o expirada. Vuelve a iniciar sesión.'}), 401

        if not uid or not isinstance(uid, str):
            return jsonify({'ok': False, 'error': 'Usuario inválido.'}), 401

        try:
            admin_data = db.child('admins').child(uid).get()
        except Exception as e:
            print(f"!!! Error verificando admin en Firebase: {e}")
            return jsonify({'ok': False, 'error': 'No se pudo verificar el permiso de administrador.'}), 503

        if admin_data is None:
            return jsonify({'ok': False, 'error': 'Acceso restringido a administradores.'}), 403

        return view_function(*args, **kwargs)

    return wrapped

def get_db():
    global DB_REF
    if DB_REF is None:
        print(">>> Inicializando Firebase (lazy-loading)...")
        DB_REF = firebase_service.initialize_firebase()
    return DB_REF

@app.route('/', methods=['GET'])
def index():
    return jsonify({'status': 'online', 'message': 'Servicio de Scraping Activo'})

@app.route('/health', methods=['GET'])
def health():
    return jsonify({'status': 'ok'})

@app.route('/players', methods=['GET'])
@require_automation_token
def get_players():
    season = request.args.get('season')
    print(f">>> Solicitud de lista de jugadores recibida (Temporada: {season or 'Todas'})")
    append_live_event(f"Cargando jugadores (Temporada: {season or 'Todas'})...")
    
    db = get_db()
    if not db:
        return jsonify({'error': 'Firebase no inicializado'}), 500
    
    if season and season.lower() != 'todas':
        players = firebase_service.get_seasonal_players(db, season)
    else:
        players = firebase_service.get_players(db)

    cache_player_names(players)
    count = len(players) if isinstance(players, dict) else 0
    append_live_event(f"Temporada {season or 'Todas'}: {count} registro(s) leídos.")
    return jsonify(players)

@app.route('/seasons', methods=['GET'])
@require_automation_token
def get_seasons():
    print(">>> Solicitud de lista de temporadas recibida")
    db = get_db()
    if not db:
        return jsonify({'error': 'Firebase no inicializado'}), 500
    seasons = firebase_service.get_seasons(db)
    return jsonify(seasons)

@app.route('/auto_seasons', methods=['GET'])
@require_automation_token
def get_auto_seasons():
    """Devuelve solo las temporadas activas configuradas en /AutoSeasons."""
    print(">>> Solicitud de temporadas activas recibida")
    db = get_db()
    if not db:
        return jsonify({'error': 'Firebase no inicializado'}), 503

    try:
        seasons = firebase_service.get_auto_seasons(db)
    except ValueError as e:
        print(f"!!! Configuración AutoSeasons inválida: {e}")
        return jsonify({'error': 'La configuración de AutoSeasons no es válida.'}), 422
    except Exception as e:
        print(f"!!! No se pudo leer AutoSeasons: {e}")
        return jsonify({'error': 'No se pudo leer la configuración AutoSeasons.'}), 503

    if not seasons:
        return jsonify({
            'error': 'El nodo AutoSeasons no existe o está vacío.',
            'seasons': []
        }), 422

    append_live_event(f"Temporadas activas a revisar: {', '.join(seasons)}")
    return jsonify(seasons)

@app.route('/report_emails', methods=['GET'])
@require_automation_token
def get_report_emails():
    """Destinatarios del informe; accesibles solo al automatismo autenticado."""
    try:
        db = get_db()
        if db is None:
            return jsonify({'error': 'Firebase no inicializado'}), 503
        recipients = firebase_service.get_report_emails(db)
    except ValueError as e:
        return jsonify({'error': str(e)}), 422
    except Exception:
        return jsonify({'error': 'No se pudo leer la configuración REPORT_EMAIL.'}), 503

    if not recipients:
        return jsonify({'error': 'El nodo REPORT_EMAIL no existe o está vacío.'}), 422

    append_live_event(f"Destinatarios del informe verificados ({len(recipients)}).")
    response = jsonify(recipients)
    response.headers['Cache-Control'] = 'no-store'
    return response

@app.route('/scrape', methods=['POST'])
@require_automation_token
def scrape():
    data = request.json
    dni = data.get('dni')
    player_label = resolve_player_label(dni)
    print(f">>> Solicitud de scraping recibida para DNI: {dni}")
    append_live_event(f"Consultando SND: {player_label}...")
    
    try:
        scraper.initialize_driver(logger=print)
        desde, hasta = scraper.scrape_player_data(dni, logger=print)
        
        if desde and hasta:
            append_live_event(f"SND {player_label} → Ficha vigente hasta {hasta}", level='success')
            response = {'success': True, 'desde': desde, 'hasta': hasta}
        else:
            append_live_event(f"SND {player_label} → Sin fecha registrada", level='warning')
            response = {'success': False, 'desde': desde, 'hasta': hasta}
    except Exception as e:
        print(f"!!! Error durante el scraping: {e}")
        append_live_event(f"Error consultando {player_label}: {e}", level='error')
        response = {'success': False, 'error': str(e)}
    
    return jsonify(response)

@app.route('/update_player', methods=['POST'])
@require_automation_token
def update_player():
    data = request.json
    dni = data.get('dni')
    desde = data.get('desde')
    hasta = data.get('hasta')
    player_label = resolve_player_label(dni)
    
    print(f">>> Solicitud de actualización en Firebase para DNI: {dni}")
    db = get_db()
    if not db:
        return jsonify({'error': 'Firebase no inicializado'}), 500
    success = firebase_service.update_player_fm(db, dni, desde, hasta)
    if success:
        append_live_event(f"Guardado en Firebase: {player_label} → hasta {hasta}", level='success')
    else:
        append_live_event(f"No se pudo guardar en Firebase: {player_label}", level='error')
    
    return jsonify({'success': success})

@app.route('/trigger_fichas', methods=['POST'])
@require_firebase_admin
def trigger_fichas():
    """Dispara el workflow actualizar-fichas.yml en GitHub Actions vía workflow_dispatch."""
    github_token = os.environ.get('GITHUB_DISPATCH_TOKEN', '').strip()
    if not github_token:
        return jsonify({
            'ok': False,
            'error': 'GITHUB_DISPATCH_TOKEN no está configurado en Render.'
        }), 503

    repo = os.environ.get('GITHUB_REPOSITORY', 'appsparavos-ops/DSC').strip()
    workflow = os.environ.get('GITHUB_FICHAS_WORKFLOW', 'actualizar-fichas.yml').strip()
    ref = os.environ.get('GITHUB_FICHAS_REF', 'main').strip()

    payload = request.get_json(silent=True) or {}
    dry_run_bool = payload.get('dry_run') is True
    dry_run_str = 'true' if dry_run_bool else 'false'

    since_seq = current_live_seq()
    triggered_at = (datetime.now(timezone.utc) - timedelta(seconds=10)).strftime('%Y-%m-%dT%H:%M:%SZ')

    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches"
    body_bytes = json.dumps({
        'ref': ref,
        'inputs': {'dry_run': dry_run_str}
    }).encode('utf-8')

    req = urllib.request.Request(
        url,
        data=body_bytes,
        method='POST',
        headers={
            'Accept': 'application/vnd.github+json',
            'Authorization': f'Bearer {github_token}',
            'User-Agent': 'DSC-Render-Backend',
            'Content-Type': 'application/json',
            'X-GitHub-Api-Version': '2022-11-28',
        }
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.getcode()
        print(f">>> Workflow {workflow} disparado en GitHub Actions (HTTP {status}, dry_run={dry_run_str}).")
        append_live_event(f"Disparo manual enviado a GitHub Actions ({workflow}).")
        return jsonify({
            'ok': True,
            'message': 'Actualización de fichas médicas iniciada en GitHub Actions.',
            'dry_run': dry_run_bool,
            'since_seq': since_seq,
            'triggered_at': triggered_at,
        })
    except urllib.error.HTTPError as e:
        error_body = e.read().decode('utf-8', errors='replace')
        print(f"!!! Error de GitHub API ({e.code}): {error_body}")
        return jsonify({
            'ok': False,
            'error': f'GitHub API respondió HTTP {e.code}.'
        }), 502
    except Exception as e:
        print(f"!!! Error conectando con GitHub API: {e}")
        return jsonify({
            'ok': False,
            'error': 'No se pudo conectar con GitHub Actions.'
        }), 502


@app.route('/fichas_status', methods=['GET'])
@require_firebase_admin
def fichas_status():
    """Devuelve el estado del workflow en GitHub Actions y los eventos recientes de Render."""
    try:
        since_seq = int(request.args.get('since', 0))
    except (TypeError, ValueError):
        since_seq = 0

    after = (request.args.get('after') or '').strip()
    events, last_seq = get_live_events_since(since_seq)

    github_token = os.environ.get('GITHUB_DISPATCH_TOKEN', '').strip()
    repo = os.environ.get('GITHUB_REPOSITORY', 'appsparavos-ops/DSC').strip()
    workflow = os.environ.get('GITHUB_FICHAS_WORKFLOW', 'actualizar-fichas.yml').strip()

    run_info = None
    run_pending = False
    github_error = None

    if github_token:
        try:
            runs_url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/runs?per_page=1"
            runs_data = github_api_get(runs_url, github_token)
            runs = runs_data.get('workflow_runs') or []
            if runs:
                latest = runs[0]
                created_at = latest.get('created_at') or ''
                if after and created_at and created_at < after:
                    run_pending = True
                else:
                    current_step = None
                    if latest.get('status') != 'completed' and latest.get('id'):
                        try:
                            jobs_url = f"https://api.github.com/repos/{repo}/actions/runs/{latest['id']}/jobs?per_page=5"
                            jobs_data = github_api_get(jobs_url, github_token)
                            jobs = jobs_data.get('jobs') or []
                            if jobs:
                                steps = jobs[0].get('steps') or []
                                active = [s for s in steps if s.get('status') == 'in_progress']
                                if active:
                                    current_step = active[-1].get('name')
                                else:
                                    done = [s for s in steps if s.get('status') == 'completed']
                                    if done:
                                        current_step = done[-1].get('name')
                        except Exception:
                            pass

                    run_info = {
                        'id': latest.get('id'),
                        'run_number': latest.get('run_number'),
                        'status': latest.get('status'),
                        'conclusion': latest.get('conclusion'),
                        'created_at': created_at,
                        'updated_at': latest.get('updated_at'),
                        'html_url': latest.get('html_url'),
                        'current_step': current_step,
                    }
            elif after:
                run_pending = True
        except Exception as e:
            print(f"!!! Error consultando estado en GitHub API: {e}")
            github_error = 'No se pudo consultar el estado en GitHub.'

    return jsonify({
        'ok': True,
        'run': run_info,
        'run_pending': run_pending,
        'github_error': github_error,
        'events': events,
        'last_seq': last_seq,
    })


@app.route('/cancel_fichas', methods=['POST'])
@require_firebase_admin
def cancel_fichas():
    """Cancela la corrida activa del workflow actualizar-fichas.yml en GitHub Actions."""
    github_token = os.environ.get('GITHUB_DISPATCH_TOKEN', '').strip()
    if not github_token:
        return jsonify({
            'ok': False,
            'error': 'GITHUB_DISPATCH_TOKEN no está configurado en Render.'
        }), 503

    repo = os.environ.get('GITHUB_REPOSITORY', 'appsparavos-ops/DSC').strip()
    workflow = os.environ.get('GITHUB_FICHAS_WORKFLOW', 'actualizar-fichas.yml').strip()

    payload = request.get_json(silent=True) or {}
    raw_run_id = payload.get('run_id')
    run_id = None
    if raw_run_id is not None:
        try:
            parsed = int(raw_run_id)
            if parsed > 0:
                run_id = parsed
        except (TypeError, ValueError):
            return jsonify({'ok': False, 'error': 'run_id inválido.'}), 400

    try:
        if run_id is None:
            runs_url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/runs?per_page=1"
            runs_data = github_api_get(runs_url, github_token)
            runs = runs_data.get('workflow_runs') or []
            active_run = next((r for r in runs if r.get('status') != 'completed'), None)
            if not active_run or not active_run.get('id'):
                return jsonify({
                    'ok': False,
                    'error': 'No hay ninguna ejecución activa para cancelar.'
                }), 409
            run_id = active_run['id']

        cancel_url = f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/cancel"
        req = urllib.request.Request(
            cancel_url,
            data=b'',
            method='POST',
            headers={
                'Accept': 'application/vnd.github+json',
                'Authorization': f'Bearer {github_token}',
                'User-Agent': 'DSC-Render-Backend',
                'X-GitHub-Api-Version': '2022-11-28',
            }
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.getcode()

        print(f">>> Cancelación solicitada para run {run_id} en GitHub Actions (HTTP {status}).")
        append_live_event("Cancelación solicitada por administrador. Deteniendo ejecución...", level='warning')
        return jsonify({
            'ok': True,
            'message': 'Solicitud de cancelación enviada a GitHub Actions.',
            'run_id': run_id,
        })
    except urllib.error.HTTPError as e:
        error_body = e.read().decode('utf-8', errors='replace')
        print(f"!!! Error cancelando run {run_id} en GitHub API ({e.code}): {error_body}")
        if e.code == 409:
            return jsonify({
                'ok': False,
                'error': 'La ejecución ya finalizó y no se puede cancelar.'
            }), 409
        return jsonify({
            'ok': False,
            'error': f'GitHub API respondió HTTP {e.code}.'
        }), 502
    except Exception as e:
        print(f"!!! Error conectando con GitHub API al cancelar: {e}")
        return jsonify({
            'ok': False,
            'error': 'No se pudo conectar con GitHub Actions para cancelar.'
        }), 502

if __name__ == '__main__':
    # El puerto lo asigna la plataforma de hosting (Render/Railway/etc)
    port = int(os.environ.get('PORT', 5000))
    
    print(f"====================================================")
    print(f" SERVICIO DE PROXY Y SCRAPING ACTIVO - PUERTO {port}")
    print(f"====================================================")
    
    app.run(host='0.0.0.0', port=port)
