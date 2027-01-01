from __future__ import annotations

from flask import Flask, render_template, request, jsonify, url_for, redirect, flash, session, current_app, Response, send_from_directory
import os
import io
import json
import hashlib
import secrets
from html import escape as html_escape
from pathlib import Path
from typing import Any, cast

import pandas as pd
from werkzeug.utils import secure_filename
from datetime import datetime, timedelta
from marketplace import marketplace, load_listings, recommend_aircraft, get_current_user
import pricing as pricing_module
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import generate_password_hash, check_password_hash
from functools import wraps
import stripe
# stripe 7.8 leaves these namespaces as None until the submodules are imported.
# Without this, Checkout and the billing portal never open.
import stripe.billing_portal  # noqa: F401
import stripe.checkout  # noqa: F401
import stripe._payment_link  # noqa: F401
import logging

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Optional integrations (see integrations/ folder)
try:
    from integrations import enhanced_data_manager, avinode_client
except ImportError:
    enhanced_data_manager = None
    avinode_client = None

app = Flask(__name__)
# Railway terminates TLS and forwards the public host. Checkout return URLs use that host.
if os.environ.get('RAILWAY_ENVIRONMENT'):
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1, x_prefix=1)
app.secret_key = os.environ.get('SECRET_KEY') or 'dev-only-change-me'
if os.environ.get('RAILWAY_ENVIRONMENT') and app.secret_key == 'dev-only-change-me':
    logger.error('SECRET_KEY is not set. Set it in Railway variables before relying on Flask sessions.')

app.config['UPLOAD_FOLDER'] = 'uploads'  # ephemeral only; long-term media lives in R2
# Allow large uploads so listing videos can be sent to R2 in one request.
# Per-file caps are enforced in r2_storage.py (PHOTO_MAX_BYTES, VIDEO_MAX_BYTES).
app.config['MAX_CONTENT_LENGTH'] = 300 * 1024 * 1024  # 300MB total request size

# Global scoring dataset (set per-request to ensure normalization uses the current filtered set)
SCORING_DATASET = None

# Stripe configuration
stripe.api_key = os.environ.get('STRIPE_SECRET_KEY', 'sk_test_...')  # Replace with your actual test key
STRIPE_PUBLISHABLE_KEY = os.environ.get('STRIPE_PUBLISHABLE_KEY', 'pk_test_...')  # Replace with your actual test key

# Individual subscription price IDs
CHARTER_SEARCH_PRICE_ID = os.environ.get('STRIPE_CHARTER_SEARCH_PRICE_ID', 'price_charter_50')  # $50/month
EMPTY_LEG_PRICE_ID = os.environ.get('STRIPE_EMPTY_LEG_PRICE_ID', 'price_empty_leg_10')  # $10/month
PARTS_PRICE_ID = os.environ.get('STRIPE_PARTS_PRICE_ID', 'price_parts_10')  # $10/month

# Legacy Pro subscription removed - no longer offered

# Per-use pricing
ADVANCED_ACQUISITION_PRICE = 5.00  # $5 per search
SERVICE_PROVIDER_PRICE = 5.00  # $5 per search

# Add built-in functions to Jinja2 environment
app.jinja_env.globals.update(max=max, min=min, len=len, range=range)
app.jinja_env.globals.update(stripe_publishable_key=STRIPE_PUBLISHABLE_KEY)

# Register blueprints
app.register_blueprint(marketplace)
from product import product as product_blueprint
app.register_blueprint(product_blueprint)

# Database: PostgreSQL (Railway) or SQLite (local) via db module
import db as db_module
import sections as sections_module
import advisory
import aircraft_model_photos

def init_db():
    """Create users, user_listings, user_subscriptions, per_use_purchases tables (Postgres or SQLite)."""
    db_module.init_db()

# Initialize database on startup
init_db()

# User management: delegate to db module
def get_user_by_id(user_id):
    return db_module.get_user_by_id(user_id)

def get_user_by_email(email):
    return db_module.get_user_by_email(email)

def create_user(email, password, first_name, last_name, company=None, phone=None, profile_role=None, profile_location=None):
    password_hash = generate_password_hash(password)
    return db_module.create_user(email, password_hash, first_name, last_name, company, phone, profile_role=profile_role, profile_location=profile_location)

def get_user_subscriptions(user_id):
    return db_module.get_user_subscriptions(user_id)

def get_user_subscription(user_id, subscription_type=None):
    return db_module.get_user_subscription(user_id, subscription_type)

def update_user_subscription(user_id, subscription_type, stripe_customer_id=None,
                           stripe_subscription_id=None, subscription_status=None,
                           activated_at=None, expires_at=None):
    return db_module.update_user_subscription(user_id, subscription_type,
        stripe_customer_id=stripe_customer_id, stripe_subscription_id=stripe_subscription_id,
        subscription_status=subscription_status, activated_at=activated_at, expires_at=expires_at)

def has_active_subscription(user_id, subscription_type):
    subscription = get_user_subscription(user_id, subscription_type)
    if not subscription:
        return False
    if subscription.get('subscription_status') not in ('active', 'past_due'):
        return False
    if subscription.get('expires_at'):
        try:
            expires_at = datetime.fromisoformat(str(subscription['expires_at']).replace('Z', '+00:00'))
        except Exception:
            return False
        if expires_at.tzinfo:
            from datetime import timezone
            if expires_at < datetime.now(timezone.utc):
                return False
        else:
            if expires_at < datetime.now():
                return False
    return True

def record_per_use_purchase(user_id, service_type, amount, stripe_payment_intent_id=None):
    return db_module.record_per_use_purchase(user_id, service_type, amount, stripe_payment_intent_id)

def use_per_use_purchase(user_id, service_type):
    return db_module.use_per_use_purchase(user_id, service_type)

# =============================================================================
# Auth layer (jet_session HttpOnly cookie + Flask session for backward compat).
#
# Truth source for "who is logged in":
#   1. `jet_session` cookie  -> db_module.get_user_by_session_token()
#   2. Flask `session['user_id']` (legacy form-based login)
# All routes derive the current user via get_current_user_from_request().
# Never trust user_id from the request body or query string.
# =============================================================================
import secrets

JET_SESSION_COOKIE = 'jet_session'
JET_SESSION_DAYS = 30
# Secure cookie when running on Railway/Postgres (production).
# Locally on SQLite + HTTP, leave Secure=False so the cookie still sets.
_PRODUCTION = bool(os.environ.get('DATABASE_URL', '').startswith('postgres')) or os.environ.get('FLASK_ENV') == 'production'


def _new_session_token() -> str:
    """Cryptographically strong opaque token stored in jet_session cookie + DB."""
    return secrets.token_hex(64)  # 128 hex chars


def _set_jet_session_cookie(response, token: str):
    """Apply jet_session cookie settings. HttpOnly, SameSite=Lax, Secure in prod."""
    response.set_cookie(
        JET_SESSION_COOKIE,
        token,
        max_age=JET_SESSION_DAYS * 24 * 60 * 60,
        httponly=True,
        secure=_PRODUCTION,
        samesite='Lax',
        path='/',
    )


def _clear_jet_session_cookie(response):
    response.set_cookie(
        JET_SESSION_COOKIE, '', max_age=0,
        httponly=True, secure=_PRODUCTION, samesite='Lax', path='/',
    )


def _start_jet_session(user_id: int) -> str:
    """Create a new DB-backed session for a user; returns the token to put in the cookie."""
    token = _new_session_token()
    db_module.create_user_session(
        user_id=user_id,
        token=token,
        expires_at=datetime.utcnow() + timedelta(days=JET_SESSION_DAYS),
    )
    return token


def _maybe_promote_admin(user_id: int, email: str) -> None:
    """Admin bootstrap: auto-promote emails listed in ADMIN_EMAILS env var.

    Set ADMIN_EMAILS=you@example.com,other@example.com in Railway and those
    accounts become admins on their next login — no SQL required.
    """
    admin_emails = {e.strip().lower() for e in (os.environ.get('ADMIN_EMAILS') or '').split(',') if e.strip()}
    if email and email.lower() in admin_emails:
        try:
            db_module.set_user_admin(user_id, True)
        except Exception:
            logger.exception('ADMIN_EMAILS promotion failed for %s', email)


def get_current_user_from_request():
    """Return current user dict or None. Checks cookie first, then legacy Flask session.

    This is the only function trusted to identify the logged-in user.
    """
    token = request.cookies.get(JET_SESSION_COOKIE)
    if token:
        user = db_module.get_user_by_session_token(token)
        if user:
            return user
    if 'user_id' in session:
        user = get_user_by_id(session['user_id'])
        if user:
            return user
    return None


def _is_api_request() -> bool:
    """True if the request looks like an API/AJAX call (return JSON 401/403, not redirect)."""
    if request.path.startswith('/api/'):
        return True
    accept = request.headers.get('Accept', '')
    if 'application/json' in accept:
        return True
    return request.headers.get('X-Requested-With') == 'XMLHttpRequest'


def require_auth(f):
    """Decorator: require any logged-in user (cookie or Flask session).

    - API requests: returns JSON 401 with `{'error': 'not_logged_in'}`.
    - Page requests: redirects to /login?next=<current url>.
    """
    @wraps(f)
    def wrapper(*args, **kwargs):
        user = get_current_user_from_request()
        if not user:
            if _is_api_request():
                return jsonify({'error': 'not_logged_in'}), 401
            return redirect(url_for('login', next=request.url))
        request.current_user = user  # type: ignore[attr-defined]
        return f(*args, **kwargs)
    return wrapper


def require_admin(f):
    """Decorator: require logged-in user with is_admin=True.

    - API: JSON 401 if anon, 403 if non-admin.
    - Page: redirect to /login if anon, return 403 page if non-admin.
    """
    @wraps(f)
    def wrapper(*args, **kwargs):
        user = get_current_user_from_request()
        if not user:
            if _is_api_request():
                return jsonify({'error': 'not_logged_in'}), 401
            return redirect(url_for('login', next=request.url))
        if not user.get('is_admin'):
            if _is_api_request():
                return jsonify({'error': 'forbidden'}), 403
            return ('Admin access required.', 403)
        request.current_user = user  # type: ignore[attr-defined]
        return f(*args, **kwargs)
    return wrapper


@app.before_request
def _protect_aircraft_spreadsheet():
    """The aircraft spreadsheet stays on the server. Public visitors only see approved listings."""
    path = request.path or ''
    low = path.lower()
    if low.endswith(('.csv', '.xlsx', '.xls')) or 'aircraft_data' in low or 'aircraft data' in low:
        return jsonify({'error': 'not_found'}), 404
    protected = (
        path == '/api/aircraft'
        or path.startswith('/api/aircraft-data')
        or path.startswith('/api/aircraft-detail')
        or path.startswith('/api/aircraft/')
        or path.startswith('/api/available-columns')
        or path.startswith('/api/market-insights')
        or path.startswith('/api/calculate-aircraft')
        or path.startswith('/api/calculate-priority-ranking')
        or path.startswith('/api/aircraft-scoring')
        or path.startswith('/api/ai-recommendations')
        or path.startswith('/api/diagnostic')
        or path.startswith('/api/scoring')
        or path.startswith('/api/test-scoring')
        or path.startswith('/api/scenario-analysis')
        or path.startswith('/api/stock-market')
        or path.startswith('/admin/populate-profiles')
    )
    if not protected:
        return None
    user = get_current_user_from_request()
    if user and user.get('is_admin'):
        return None
    return jsonify({'error': 'not_found'}), 404


@app.after_request
def _no_cache_auth_endpoints(response):
    """Force no-cache for any auth/dashboard/admin/API path so Cloudflare/browsers never serve stale data."""
    path = request.path or ''
    if (path.startswith('/api/') or path.startswith('/admin') or path in (
        '/login', '/logout', '/register', '/dashboard', '/profile', '/my-listings', '/create-listing',
        '/charter', '/charter-search', '/mechanics', '/service-providers', '/brokers', '/off-market',
        '/settings',
    )):
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
    return response


# Existing legacy decorator (Flask-session based) kept for old routes still using flash/redirect.
def login_required(f):
    """Decorator to require user login (legacy: redirects to /login)."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if get_current_user_from_request() is None:
            flash('Please log in to access this page.', 'error')
            return redirect(url_for('login', next=request.url))
        return f(*args, **kwargs)
    return decorated_function

def subscription_required(subscription_type, price_per_month=None):
    """Decorator factory to require specific subscription type"""
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if 'user_id' not in session:
                flash('Please log in to access this page.', 'error')
                return redirect(url_for('login', next=request.url))
            
            user = get_user_by_id(session['user_id'])
            if not user:
                flash('User not found. Please log in again.', 'error')
                return redirect(url_for('login'))
            
            # Check if user has active subscription for this type
            if not has_active_subscription(user['id'], subscription_type):
                price_text = f"${price_per_month}/month" if price_per_month else "subscription required"
                flash(f'This feature requires a {subscription_type.replace("_", " ").title()} subscription ({price_text}).', 'info')
                return redirect(url_for('pricing'))
            
            return f(*args, **kwargs)
        return decorated_function
    return decorator

def per_use_required(service_type, price_per_use):
    """Decorator factory to require per-use purchase"""
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if 'user_id' not in session:
                flash('Please log in to access this page.', 'error')
                return redirect(url_for('login', next=request.url))
            
            user = get_user_by_id(session['user_id'])
            if not user:
                flash('User not found. Please log in again.', 'error')
                return redirect(url_for('login'))
            
            # Check if user has unused purchase for this service
            if not use_per_use_purchase(user['id'], service_type):
                flash(f'This feature requires a ${price_per_use} per-use purchase.', 'info')
                return redirect(url_for('pricing'))
            
            return f(*args, **kwargs)
        return decorated_function
    return decorator

# Specific decorators for each subscription type
@app.route('/charter')
@app.route('/charter-search')
def charter_search():
    """Compare aircraft models for a charter mission. Estimates are not bookings."""
    return render_template('charter_finder.html')


@app.route('/charter/inquire')
def charter_inquire():
    """Charter contact page. The trip details come from the aircraft the renter selected."""
    raw = request.args.get('price') or ''
    try:
        price_label = f'${int(float(raw)):,}'
    except (TypeError, ValueError):
        price_label = ''
    return render_template('charter_inquire.html', price_label=price_label)

@app.route('/empty-legs')
def empty_legs():
    """Unfinished empty-leg product. Send people to the aircraft finder."""
    return redirect(url_for('home'))

@app.route('/parts-marketplace')
def parts_marketplace():
    """Unfinished parts product. Send people to the aircraft finder."""
    return redirect(url_for('home'))

def _mechanic_directory(query):
    """Shops plus mechanic profiles that have not published a shop."""
    cards = []
    seen_ids = set()
    for service_type in ('mechanic', 'maintenance'):
        for shop in db_module.search_service_providers(service_type=service_type, location=query or None, limit=100):
            if shop.get('id') in seen_ids:
                continue
            seen_ids.add(shop.get('id'))
            shop['display_name'] = shop.get('business_name')
            cards.append(shop)
    needle = (query or '').strip().lower()
    shop_users = {shop.get('user_id') for shop in cards}
    for person in db_module.list_users_by_role('mechanic'):
        if person.get('id') in shop_users:
            continue
        location = person.get('profile_location') or ''
        blob = ' '.join(filter(None, [
            person.get('company'), person.get('first_name'), person.get('last_name'), location,
        ])).lower()
        if needle and needle not in blob:
            continue
        name = ' '.join(filter(None, [person.get('first_name'), person.get('last_name')])) or person.get('company') or 'Mechanic'
        cards.append({
            'id': person.get('id'),
            'user_id': person.get('id'),
            'business_name': person.get('company') or name,
            'display_name': name,
            'city': location,
            'state': '',
            'description': '',
            'phone': person.get('phone'),
            'email': person.get('email'),
            'website': None,
            'service_subcategory': 'Mechanic',
            'latitude': None,
            'longitude': None,
            'profile_location': location,
        })
    return cards


def _directory_map_points(cards):
    points = []
    for card in cards:
        lat = card.get('latitude')
        lon = card.get('longitude')
        place = card.get('profile_location') or ', '.join(part for part in [card.get('city'), card.get('state')] if part)
        if lat is None or lon is None:
            airport = sections_module.resolve_place(place, sections_module.us_country_hint(card.get('state')))
            if airport:
                lat = airport.get('lat')
                lon = airport.get('lon')
        if lat is None or lon is None:
            continue
        points.append({
            'lat': lat,
            'lon': lon,
            'label': card.get('business_name') or card.get('display_name') or 'Mechanic',
            'place': place,
        })
    return points


@app.route('/mechanics', methods=['GET', 'POST'])
@app.route('/service-providers', methods=['GET', 'POST'])
def service_providers():
    """Mechanic directory stays closed while the service model is still being built."""
    return render_template(
        'coming_soon.html',
        product='Maintenance',
        summary='Find a shop and see what they offer.',
    )
    form_error = None
    if request.method == 'POST':
        user = get_current_user_from_request()
        if not user:
            return redirect(url_for('login', next=url_for('service_providers')))
        business = (request.form.get('business_name') or '').strip()
        city = (request.form.get('city') or '').strip()
        state = (request.form.get('state') or '').strip()
        phone = (request.form.get('phone') or '').strip()
        email = (request.form.get('email') or '').strip()
        if not all([business, city, state, phone, email]) or '@' not in email:
            form_error = 'Business name, city, state, phone, and a real email are required.'
        else:
            airport = sections_module.resolve_place(city, sections_module.us_country_hint(state))
            db_module.create_service_provider(user['id'], {
                'business_name': business,
                'service_type': 'mechanic',
                'service_subcategory': (request.form.get('specialty') or '').strip() or None,
                'description': (request.form.get('description') or '').strip() or None,
                'city': city,
                'state': state,
                'phone': phone,
                'email': email,
                'latitude': airport.get('lat') if airport else None,
                'longitude': airport.get('lon') if airport else None,
            })
            return redirect(url_for('service_providers', listed=1))
    query = (request.args.get('q') or '').strip()
    shops = _mechanic_directory(query)
    return render_template(
        'mechanics.html',
        shops=shops,
        query=query,
        map_points=_directory_map_points(shops),
        form_error=form_error,
        form_ok=request.args.get('listed') == '1',
    )


def _point_geography(place, lat=None, lon=None, city='', state=''):
    """City, airport code, and coordinates for a broker pin and its search text."""
    found = sections_module.resolve_place(place) if place else None
    found = found or {}
    if found.get('lat') is not None and found.get('lon') is not None:
        lat = found.get('lat')
        lon = found.get('lon')
    return {
        'lat': lat,
        'lon': lon,
        'iata': found.get('iata') or '',
        'icao': found.get('icao') or '',
        'airport_name': found.get('name') or '',
        'city': city or found.get('city') or '',
        'region': state or '',
        'country': found.get('country') or '',
    }


def _team_map_point(team):
    place = team.get('location') or ', '.join(part for part in [team.get('city'), team.get('state')] if part)
    geography = _point_geography(place, team.get('latitude'), team.get('longitude'), team.get('city') or '', team.get('state') or '')
    members = db_module.list_team_members(team['id'], status='active')
    return {
        'id': team.get('id'),
        'display_name': team.get('name') or 'Team',
        'place': place,
        'logo': team.get('logo_url') or '',
        'bio': team.get('bio') or '',
        'member_count': len(members),
        'category': team.get('category') or '',
        'leader': next((' '.join(part for part in [member.get('first_name'), member.get('last_name')] if part) for member in members if member.get('is_admin')), ''),
        **geography,
    }


def _brokerage_map_point(team_id):
    """One pin for the brokerage. Every broker on it is listed under that pin."""
    team = db_module.get_broker_team(team_id) or {}
    members = db_module.list_team_members(team_id, status='active')
    names = []
    for member in members:
        name = ' '.join(part for part in [member.get('first_name'), member.get('last_name')] if part) or 'Broker'
        names.append(name)
    place = team.get('location') or ', '.join(part for part in [team.get('city'), team.get('state')] if part)
    geography = _point_geography(
        place, team.get('latitude'), team.get('longitude'), team.get('city') or '', team.get('state') or '',
    )
    leader = next((name for name, member in zip(names, members) if member.get('is_admin')), names[0] if names else '')
    return {
        'kind': 'brokerage',
        'pin_id': f'team-{team_id}',
        'id': team_id,
        'user_id': team.get('admin_user_id'),
        'display_name': team.get('name') or 'Brokerage',
        'place': place,
        'logo': team.get('logo_url') or '',
        'bio': '',
        'specialties': '',
        'years': None,
        'team_name': team.get('name') or '',
        'is_main': True,
        'member_count': len(members) or 1,
        'member_names': names,
        'category': team.get('name') or 'Brokerage',
        'leader': leader,
        **geography,
    }


@app.route('/brokers')
def brokers_page():
    """Map of brokerages. Everyone on a team is found under that one brokerage."""
    people = []
    seen = set()
    for broker in db_module.list_directory_brokers():
        team_id = broker.get('team_id')
        if team_id:
            if team_id in seen:
                continue
            seen.add(team_id)
            people.append(_brokerage_map_point(team_id))
            continue
        geography = _point_geography(broker.get('place') or '', broker.get('lat'), broker.get('lon'))
        people.append({
            'kind': 'broker',
            'pin_id': f"broker-{broker['id']}",
            'id': broker['id'],
            'user_id': broker['id'],
            'display_name': broker.get('name') or 'Broker',
            'place': broker.get('place') or '',
            'logo': broker.get('photo') or '',
            'bio': broker.get('bio') or '',
            'specialties': broker.get('specialties') or '',
            'years': broker.get('years'),
            'team_name': broker.get('team_name') or '',
            'is_main': True,
            'member_count': 1,
            'member_names': [broker.get('name') or 'Broker'],
            'category': broker.get('company') or 'Broker',
            'leader': broker.get('name') or '',
            **geography,
        })
    canonical = _public_base() + '/brokers'
    site = _public_base() + '/'
    return render_template(
        'brokers.html',
        map_points=people,
        seo_canonical=canonical,
        seo_noindex=True,
        seo_image=_public_base() + url_for('static', filename='images/jetschool-logo8.png'),
        seo_schema={
            '@context': 'https://schema.org',
            '@type': 'CollectionPage',
            'name': 'Jetschool: Broker Map',
            'url': canonical,
            'description': 'Search aircraft brokers by airport or city.',
            'isPartOf': {'@type': 'WebSite', 'name': 'Jetschool', 'url': site},
            'mainEntity': {
                '@type': 'ItemList',
                'itemListElement': [
                    {
                        '@type': 'ListItem',
                        'position': index,
                        'name': person.get('display_name') or 'Broker',
                        'description': person.get('place') or '',
                    }
                    for index, person in enumerate(people[:24], start=1)
                ],
            },
        },
    )


@app.route('/api/broker-teams/<int:team_id>')
def api_broker_team_detail(team_id):
    """Brokers on a team, and each broker's own listings."""
    team = db_module.get_broker_team(team_id)
    if not team or team.get('subscription_status') != 'active':
        return jsonify({'error': 'not_found'}), 404
    viewer = get_current_user_from_request()
    include_off_market = _broker_market_access(viewer)
    people = []
    for member in db_module.list_team_members(team_id, status='active'):
        name = ' '.join(part for part in [member.get('first_name'), member.get('last_name')] if part) or 'Broker'
        people.append({
            'user_id': member.get('user_id'),
            'name': name,
            'photo': member.get('profile_photo_url') or '',
            'specialties': member.get('broker_specialties') or '',
            'years': member.get('broker_years'),
            'bio': member.get('broker_bio') or '',
            'is_admin': bool(member.get('is_admin')),
            'listings': [
                dict(item, title=_listing_title(item.get('year'), item.get('model'), item.get('title'), item.get('manufacturer')))
                for item in db_module.listings_for_user(member.get('user_id'), include_off_market=include_off_market)
            ],
        })
    return jsonify({
        'id': team.get('id'),
        'name': team.get('name'),
        'place': team.get('location') or '',
        'logo': team.get('logo_url') or '',
        'category': team.get('category') or '',
        'brokers': people,
    })


@app.route('/api/broker-teams/<int:team_id>/join', methods=['POST'])
@require_auth
def api_broker_team_join(team_id):
    """Ask a team admin to add this individual broker. Joining is free."""
    user = request.current_user  # type: ignore[attr-defined]
    current = db_module.team_membership(user['id'])
    if current and current.get('id') != team_id:
        return jsonify({'error': 'already_on_team', 'message': 'You already belong to a team request. One team at a time.'}), 400
    status = db_module.request_team_join(team_id, user['id'])
    if not status:
        return jsonify({'error': 'not_found'}), 404
    if status == 'pending':
        team = db_module.get_broker_team(team_id) or {}
        leader = get_user_by_id(team.get('admin_user_id')) if team.get('admin_user_id') else None
        applicant = ' '.join(part for part in [user.get('first_name'), user.get('last_name')] if part) or user.get('email')
        if leader:
            db_module.notify_user(
                leader['id'],
                'team',
                'A broker wants to join your brokerage',
                f'{applicant} asked to join {team.get("name") or "your brokerage"}. Approve them in Alerts or Manage members. They do not pay.',
                '/dashboard#members',
                leader.get('email'),
            )
    return jsonify({'ok': True, 'status': status}), 200


@app.route('/api/broker-teams/<int:team_id>/members/<int:member_id>/allow', methods=['POST'])
@require_auth
def api_broker_team_allow(team_id, member_id):
    """The team admin lets an individual onto the team. That person pays nothing."""
    user = request.current_user  # type: ignore[attr-defined]
    if not db_module.allow_team_member(team_id, user['id'], member_id):
        team = db_module.get_broker_team(team_id) or {}
        if team.get('admin_user_id') == user['id'] and team.get('subscription_status') != 'active':
            return jsonify({
                'error': 'payment_required',
                'message': 'Pay the brokerage subscription before adding someone.',
            }), 402
        return jsonify({'error': 'forbidden'}), 403
    _seat_broker_on_team(member_id)
    return jsonify({'ok': True}), 200


@app.route('/api/broker-teams/<int:team_id>/members', methods=['POST'])
@require_auth
def api_broker_team_add(team_id):
    """The main account adds a person to the paid subscription."""
    user = request.current_user  # type: ignore[attr-defined]
    email = ((request.get_json(silent=True) or {}).get('email') or '').strip()
    added = db_module.add_team_member_by_email(team_id, user['id'], email)
    if added == 'unpaid':
        return jsonify({
            'error': 'payment_required',
            'message': 'Pay the brokerage subscription before adding someone.',
        }), 402
    if added == 'missing':
        return jsonify({'error': 'not_found', 'message': 'No account uses that email.'}), 404
    if added == 'already_on_team':
        return jsonify({'error': 'already_on_team', 'message': 'That person is already on a brokerage.'}), 400
    if not added:
        return jsonify({'error': 'forbidden'}), 403
    _seat_broker_on_team(added)
    person = get_user_by_id(added) or {}
    team = db_module.get_broker_team(team_id) or {}
    db_module.notify_user(
        added, 'team', 'You are on the brokerage',
        f'{team.get("name") or "The brokerage"} added you. Your listings stay on your account.',
        '/dashboard', person.get('email'),
    )
    return jsonify({'ok': True, 'user_id': added}), 200


@app.route('/api/broker-teams/<int:team_id>/members/<int:member_id>', methods=['DELETE'])
@require_auth
def api_broker_team_remove(team_id, member_id):
    """The main account revokes a team seat or declines a request."""
    user = request.current_user  # type: ignore[attr-defined]
    person = get_user_by_id(member_id) or {}
    if not db_module.remove_team_member(team_id, user['id'], member_id):
        return jsonify({'error': 'forbidden'}), 403
    _release_team_seat(member_id)
    team = db_module.get_broker_team(team_id) or {}
    if person:
        db_module.notify_user(
            member_id, 'team', 'You are no longer on the brokerage',
            f'{team.get("name") or "The brokerage"} removed you.',
            '/dashboard', person.get('email'),
        )
    return jsonify({'ok': True}), 200


@app.route('/api/account/team')
@require_auth
def api_account_team():
    """Pending requests and current brokers for the main brokerage account."""
    user = request.current_user  # type: ignore[attr-defined]
    membership = db_module.team_membership(user['id'])
    if not membership or not membership.get('is_admin') or membership.get('subscription_status') != 'active':
        return jsonify({'team': None, 'pending': [], 'members': []}), 200

    def pack(rows):
        people = []
        for member in rows:
            name = ' '.join(part for part in [member.get('first_name'), member.get('last_name')] if part) or member.get('email') or 'Broker'
            people.append({
                'user_id': member.get('user_id'),
                'name': name,
                'email': member.get('email') or '',
                'is_admin': bool(member.get('is_admin')),
            })
        return people

    team_id = membership['id']
    return jsonify({
        'team': {'id': team_id, 'name': membership.get('name') or ''},
        'pending': pack(db_module.list_team_members(team_id, status='pending')),
        'members': pack(db_module.list_team_members(team_id, status='active')),
    }), 200


def _seat_broker_on_team(user_id):
    """A person added by a paid brokerage is a broker. They do not pay on their own."""
    db_module.update_user_profile(user_id, {'profile_role': 'broker'})
    db_module.set_broker_application(user_id, 'approved')
    _place_approved_broker(user_id)


def _release_team_seat(user_id):
    """A removed member is no longer a broker unless they pay for their own brokerage."""
    if db_module.user_on_active_team(user_id):
        return
    if has_active_subscription(user_id, 'broker') or has_active_subscription(user_id, 'broker_team'):
        return
    person = get_user_by_id(user_id) or {}
    if person.get('profile_role') == 'broker':
        db_module.update_user_profile(user_id, {'profile_role': 'buyer'})
    if person.get('broker_application_status') == 'approved':
        db_module.set_broker_application(user_id, None)


@app.route('/api/account/team-checkout', methods=['POST'])
@require_auth
def api_team_checkout():
    """Start the $19.99/month charge for a new broker team."""
    user = request.current_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    current = db_module.team_membership(user['id'])
    if current and current.get('subscription_status') == 'active':
        return jsonify({'error': 'already_on_team', 'message': 'You already belong to a team.'}), 400
    if current and not current.get('is_admin'):
        return jsonify({'error': 'already_on_team', 'message': 'You already asked to join a team.'}), 400
    name = (data.get('name') or '').strip()
    city = (data.get('city') or '').strip()
    state = (data.get('state') or '').strip()
    if current and current.get('is_admin'):
        team_id = current['id']
        name = name or current.get('name') or ''
    else:
        if not name or not city or not state:
            return jsonify({'error': 'missing_fields', 'message': 'Team name, city, and state are required.'}), 400
        place = sections_module.resolve_place(f'{city}, {state}', country='US')
        team_id = db_module.create_broker_team(
            user['id'], name, city, state,
            latitude=(place or {}).get('lat'),
            longitude=(place or {}).get('lon'),
            logo_url=user.get('company_logo_url'),
            active=False,
        )
    _queue_broker_submission(user['id'])
    if not _stripe_configured():
        return jsonify({
            'error': 'payment_not_ready',
            'team_id': team_id,
            'application': 'pending',
            'message': 'This brokerage is waiting for approval.',
        }), 503
    base = _public_base()
    try:
        team_meta = {
            'user_id': str(user['id']),
            'purpose': 'broker_team',
            'team_id': str(team_id),
        }
        checkout = _open_paid_checkout(
            user, team_meta, BROKER_FEE_CENTS,
            f'JetSchool broker team — {name} — {BROKER_FEE_LABEL} per month',
            'Broker access to the broker map and the off-market section. $19.99 per month.',
            f'{base}/dashboard?team=1&session_id={{CHECKOUT_SESSION_ID}}',
            f'{base}/dashboard?team=0',
            f"broker-team-{user['id']}-{team_id}",
            price_id=_configured_price_id('STRIPE_BROKER_PRICE_ID'),
        )
        if not checkout:
            return jsonify({'error': 'stripe_error', 'message': 'Checkout could not be started.'}), 500
        return jsonify({'url': _stripe_field(checkout, 'url'), 'team_id': team_id}), 200
    except Exception:
        logger.exception('Team checkout creation failed')
        return jsonify({'error': 'stripe_error', 'message': 'Checkout could not be started.'}), 500


@app.route('/off-market')
@require_auth
def off_market_page():
    """Approved broker-only listings. Hidden from the public and from buyers."""
    user = get_current_user_from_request()
    if not _broker_market_access(user):
        return render_template('brokers_only.html'), 403
    rows = db_module.get_off_market_listings()
    aircraft_map = {aircraft.get('id'): aircraft for aircraft in get_unified_aircraft_data()}
    listings = []
    for row in rows:
        combined = _row_to_combined_listing(row, aircraft_map) or {}
        city = (row.get('city') or '').strip()
        state = (row.get('state') or '').strip()
        place = ', '.join(part for part in (city, state) if part)
        if not place:
            raw_place = (row.get('location') or '').strip()
            place = '' if raw_place.isalpha() and len(raw_place) <= 4 else raw_place
        owner = db_module.get_user_by_id(row.get('user_id')) if row.get('user_id') else None
        contact_name = ''
        contact_email = ''
        contact_phone = ''
        contact_company = ''
        if owner:
            contact_name = ' '.join(
                part for part in (owner.get('first_name'), owner.get('last_name')) if part
            ).strip()
            contact_email = owner.get('email') or ''
            contact_phone = owner.get('phone') or ''
            contact_company = owner.get('company') or ''
        listings.append({
            'id': row.get('id'),
            'title': combined.get('title') or row.get('title') or 'Aircraft',
            'price': row.get('price'),
            'year': row.get('year'),
            'hours': row.get('hours'),
            'location': place,
            'manufacturer': row.get('manufacturer') or combined.get('manufacturer') or '',
            'model': combined.get('aircraft_name') or combined.get('model') or '',
            'serial_number': row.get('serial_number') or '',
            'intent': 'wanted' if str(row.get('listing_intent') or '').lower() == 'wanted' else 'sale',
            'contact': {
                'name': contact_name,
                'email': contact_email,
                'phone': contact_phone,
                'company': contact_company,
            },
        })
    return render_template('off_market.html', listings=listings)


@app.route('/api/charter/estimate', methods=['POST'])
def api_charter_estimate():
    """Estimate a charter from stored aircraft performance. Not a live booking."""
    data = request.get_json(silent=True) or {}
    try:
        passengers = int(data.get('passengers') or 1)
    except (TypeError, ValueError):
        passengers = 1
    passengers = max(1, min(passengers, 19))
    result = sections_module.estimate_charter(
        data.get('departure_airport') or data.get('departure') or '',
        data.get('arrival_airport') or data.get('arrival') or '',
        passengers,
        get_unified_aircraft_data(),
    )
    return jsonify(result), (200 if result.get('ok') else 400)


@app.route('/api/charter/inquiry', methods=['POST'])
def api_charter_inquiry():
    """Save a charter request. Mail goes out only when an email provider is configured."""
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    email = (data.get('email') or '').strip()
    departure = (data.get('departure_airport') or '').strip()
    arrival = (data.get('arrival_airport') or '').strip()
    if not name or '@' not in email or not departure or not arrival:
        return jsonify({'error': 'Name, email, and both airports are required.'}), 400
    try:
        passengers = int(data.get('passengers') or 1)
    except (TypeError, ValueError):
        passengers = 1
    price = data.get('estimated_price')
    try:
        price = float(price) if price not in (None, '') else None
    except (TypeError, ValueError):
        price = None
    user = get_current_user_from_request()
    inquiry_id = db_module.create_charter_inquiry({
        'user_id': user['id'] if user else None,
        'name': name,
        'email': email,
        'phone': data.get('phone'),
        'departure_airport': departure,
        'arrival_airport': arrival,
        'departure_date': data.get('departure_date'),
        'passengers': passengers,
        'aircraft_name': data.get('aircraft_name'),
        'estimated_price': price,
    })
    _notify_admins_charter(inquiry_id, name, email, departure, arrival, data.get('aircraft_name'))
    return jsonify({
        'ok': True,
        'id': inquiry_id,
        'message': 'Request saved. A coordinator will follow up.',
    }), 201

# Pro subscription removed - legacy decorator removed

# Specific subscription decorators
def charter_search_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        
        # Check if user has charter search subscription
        has_subscription = has_active_subscription(session['user_id'], 'charter_search')
        if not has_subscription:
            flash('Charter Search requires an active subscription. Please subscribe to access this feature.', 'warning')
            return redirect(url_for('pricing'))
        
        return f(*args, **kwargs)
    return decorated_function

def empty_leg_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        
        # Check if user has empty leg subscription
        has_subscription = has_active_subscription(session['user_id'], 'empty_leg')
        if not has_subscription:
            flash('Empty Leg access requires an active subscription. Please subscribe to access this feature.', 'warning')
            return redirect(url_for('pricing'))
        
        return f(*args, **kwargs)
    return decorated_function

def parts_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        
        # Check if user has parts subscription
        has_subscription = has_active_subscription(session['user_id'], 'parts')
        if not has_subscription:
            flash('Parts access requires an active subscription. Please subscribe to access this feature.', 'warning')
            return redirect(url_for('pricing'))
        
        return f(*args, **kwargs)
    return decorated_function

def service_provider_search_required(f):
    """Require $5 per-use payment for service provider search (uses DB layer for Railway)."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify({'error': 'Authentication required', 'redirect': '/login'}), 401
        if db_module.has_unused_service_provider_credit(session['user_id']):
            return f(*args, **kwargs)
        return jsonify({
            'error': 'Service provider search requires $5 payment',
            'service_type': 'service_provider_search',
            'price': 5.00,
            'redirect': '/pricing'
        }), 402
    return decorated_function

def safe_int_convert_form(value):
    """Safely convert form value to int, handling None and empty strings"""
    if not value or not value.strip():
        return None
    try:
        return int(value)
    except (ValueError, TypeError):
        return None

# Service Provider Management (DB layer for Railway Postgres)
def create_service_provider(user_id, provider_data):
    """Create a new service provider listing."""
    return db_module.create_service_provider(user_id, provider_data)


def search_service_providers(service_type=None, location=None, radius=50, keywords=None,
                           verified_only=False, sort_by='rating', limit=20):
    """Search service providers with filters."""
    return db_module.search_service_providers(
        service_type=service_type, location=location, radius=radius, keywords=keywords,
        verified_only=verified_only, sort_by=sort_by, limit=limit,
    )


def get_service_provider_details(provider_id):
    """Get detailed information about a service provider."""
    return db_module.get_service_provider_details(provider_id)


def contact_service_provider(provider_id, customer_data):
    """Record a contact request to a service provider."""
    return db_module.contact_service_provider(provider_id, customer_data)

def get_service_categories():
    """Get available service categories"""
    return [
        'Aircraft Maintenance',
        'Avionics Installation',
        'Interior Refurbishment', 
        'Paint & Exterior',
        'Engine Services',
        'Flight Training',
        'Aircraft Management',
        'Insurance Services',
        'Legal Services',
        'Financing',
        'Aircraft Sales',
        'Parts & Components',
        'Ground Support',
        'Hangar Services',
        'Fuel Services',
        'Catering',
        'Transportation',
        'Consulting'
    ]

def _is_railway_postgres():
    """True when running on Railway with Postgres (public site). No file fallback in this case."""
    url = os.environ.get('DATABASE_URL', '')
    return url.startswith('postgres') or url.startswith('postgresql')


def load_aircraft_data() -> list[dict[str, Any]]:
    """Load aircraft from DB (seeded from CSV on first run). On Railway/Postgres: DB only, no file fallback."""
    try:
        aircraft = db_module.get_all_aircraft_profiles()
        if aircraft:
            logger.info("Loaded %d aircraft from database", len(aircraft))
            return aircraft
        db_module.seed_aircraft_and_airports()
        aircraft = db_module.get_all_aircraft_profiles()
        if aircraft:
            logger.info("Loaded %d aircraft from DB (seeded)", len(aircraft))
            return aircraft
    except Exception as e:
        logger.warning("DB aircraft load failed: %s", e, exc_info=True)
    if _is_railway_postgres():
        logger.warning("Railway/Postgres: no file fallback; aircraft data is empty until seed succeeds")
        return []
    try:
        from data_loader import load_aircraft_from_csv
        _base = Path(__file__).resolve().parent
        for p in [_base / 'static' / 'data' / 'aircraft_data.csv', _base / 'Aircraft Data - Aircraft Data (1).csv']:
            if p.is_file():
                out = load_aircraft_from_csv(str(p))
                if out:
                    logger.info("Loaded %d aircraft from file (local fallback)", len(out))
                    return out
    except Exception as e:
        logger.warning("File aircraft load failed: %s", e)
    return []


# Load aircraft data at startup (from DB, seeded from CSV on first run)
AIRCRAFT_DATA: list[dict[str, Any]] = load_aircraft_data()

# Unified data function: on Railway (Postgres) use only DB so public URL search uses Postgres
def get_unified_aircraft_data() -> list[dict[str, Any]]:
    """Aircraft for search/listings. On Railway: Postgres only. Local: Postgres or file fallback."""
    try:
        aircraft = db_module.get_all_aircraft_profiles()
        if aircraft:
            return aircraft
        db_module.seed_aircraft_and_airports()
        aircraft = db_module.get_all_aircraft_profiles()
        if aircraft:
            return aircraft
    except Exception as e:
        logger.warning("get_unified_aircraft_data: DB failed: %s", e)
    if _is_railway_postgres():
        return []  # Railway: never serve file/cache; search must come from Postgres
    return list(AIRCRAFT_DATA) if AIRCRAFT_DATA else []



def _sheet_fleet(rows):
    """Compact Aircraft Data rows used to score listings against the whole spreadsheet."""
    fleet = []
    for row in rows or []:
        try:
            price = float(row.get('price') or 0)
            speed = float(row.get('speed') or 0)
        except (TypeError, ValueError):
            continue
        if price <= 0 or speed <= 0:
            continue

        def num(key, source=row):
            try:
                return float(source.get(key) or 0)
            except (TypeError, ValueError):
                return 0

        fleet.append({
            's': speed,
            'x': num('range'),
            'z': num('passengers'),
            'p': price,
            'f': num('total_fixed_cost'),
            'v': num('total_variable_cost'),
            'b': num('cabin_volume'),
            'c': row.get('category') or '',
        })
    return fleet


_RUNWAY_FEET = None


def _runway_feet_table():
    """Longest open runway in feet, keyed by IATA and ICAO."""
    global _RUNWAY_FEET
    if _RUNWAY_FEET is None:
        path = os.path.join(os.path.dirname(__file__), 'static', 'data', 'airport_runways.json')
        try:
            with open(path, encoding='utf-8') as handle:
                loaded = json.load(handle)
            _RUNWAY_FEET = loaded if isinstance(loaded, dict) else {}
        except Exception:
            _RUNWAY_FEET = {}
    return _RUNWAY_FEET


def _longest_runway_ft(iata, icao):
    table = _runway_feet_table()
    for code in (icao, iata):
        key = str(code or '').strip().upper()
        if not key or key not in table:
            continue
        try:
            feet = int(table[key])
        except (TypeError, ValueError):
            continue
        if feet > 0:
            return feet
    return None


def _sheet_scale(rows):
    """Fleet min and max for the spreadsheet per-dollar columns. Lower is better."""
    fields = {
        'speed': 'best_speed_dollar',
        'range': 'best_range_dollar',
        'performance': 'best_performance_dollar',
        'efficiency': 'best_efficiency_dollar',
        'allAround': 'best_all_around_dollar',
    }
    scale = {}
    for name, field in fields.items():
        values = []
        for row in rows or []:
            try:
                number = float(row.get(field) or 0)
            except (TypeError, ValueError):
                continue
            if number > 0:
                values.append(number)
        scale[name] = {'min': min(values) if values else 0, 'max': max(values) if values else 0}
    return scale


@app.route('/jet-finder')
def jet_finder_alias():
    """One public URL for Jet Finder. The old path stays as a permanent redirect."""
    return redirect(url_for('home'), code=301)


def _google_site_verification():
    """Search Console HTML-tag token, or nothing. A bad value is ignored.

    Railway may hold the token alone or the whole meta tag Google shows.
    """
    raw = (os.environ.get('GOOGLE_SITE_VERIFICATION') or '').strip().strip('"').strip("'")
    marker = 'content='
    lowered = raw.lower()
    if marker in lowered:
        rest = raw[lowered.find(marker) + len(marker):].lstrip()
        if rest[:1] in ('"', "'"):
            end = rest.find(rest[0], 1)
            raw = rest[1:end] if end > 1 else ''
        else:
            raw = rest.split()[0].strip(' />')
    if 8 <= len(raw) <= 128 and all(ch.isalnum() or ch in '-_' for ch in raw):
        return raw
    return ''


@app.route('/')
def home():
    """Home route - Jet Finder with comprehensive scoring and pagination"""
    # Get query parameters for filtering
    budget = request.args.get('budget', type=int)
    range_requirement = request.args.get('range_requirement', type=int)
    passengers = request.args.get('passengers', type=int)
    sort_by = request.args.get('sort', 'score_desc')  # Default to score-based sorting
    search_query = request.args.get('q', '')
    page = request.args.get('page', 1, type=int)
    
    # Financial analysis filters
    max_annual_cost = request.args.get('max_annual_cost', type=float)
    max_hourly_cost = request.args.get('max_hourly_cost', type=float)
    
    # Advanced analysis filters
    min_speed = request.args.get('min_speed', type=int)
    min_altitude = request.args.get('min_altitude', type=int)
    max_runway = request.args.get('max_runway', type=int)
    min_cabin_volume = request.args.get('min_cabin_volume', type=int)
    fuel_price = request.args.get('fuel_price', type=float)
    ownership_years = request.args.get('ownership_years', type=int)
    
    # Get user priority selections from dropdowns
    priority_1st = request.args.get('priority_1st', 'best_speed_dollar')
    priority_2nd = request.args.get('priority_2nd', 'best_range_dollar')
    priority_3rd = request.args.get('priority_3rd', 'best_performance_dollar')
    priority_4th = request.args.get('priority_4th', 'best_efficiency_dollar')
    priority_5th = request.args.get('priority_5th', 'best_all_around_dollar')
    
    # Collect all selected priorities (skip empty selections)
    selected_priorities = []
    if priority_1st:
        selected_priorities.append(priority_1st)
    if priority_2nd:
        selected_priorities.append(priority_2nd)
    if priority_3rd:
        selected_priorities.append(priority_3rd)
    if priority_4th:
        selected_priorities.append(priority_4th)
    if priority_5th:
        selected_priorities.append(priority_5th)
    
    # Calculate equal weight for each selected priority
    equal_weight = 1.0 / len(selected_priorities) if selected_priorities else 0
    
    # Build user priorities dictionary from selections with equal weights
    user_priorities = {}
    for priority in selected_priorities:
        if priority in user_priorities:
            # If duplicate selection, add the weights together
            user_priorities[priority] += equal_weight
        else:
            user_priorities[priority] = equal_weight
    
    # Also check for legacy priority parameters for backwards compatibility
    legacy_priorities = {
        'price': float(request.args.get('priority_price', 0)),
        'range': float(request.args.get('priority_range', 0)),
        'speed': float(request.args.get('priority_speed', 0)),
        'passengers': float(request.args.get('priority_passengers', 0)),
        'total_hourly_cost': float(request.args.get('priority_operating_cost', 0)),
        'runway_length': float(request.args.get('priority_runway', 0))
    }
    
    # Merge legacy priorities into user_priorities
    for key, value in legacy_priorities.items():
        if value > 0:
            user_priorities[key] = user_priorities.get(key, 0) + value
    
    # Start with unified data (CSV + marketplace)
    catalog = get_unified_aircraft_data()
    sheet_scale = _sheet_scale(catalog)
    sheet_fleet = _sheet_fleet(catalog)
    filtered_aircraft = catalog

    
    # Apply search filter (manufacturer/model/name)
    if search_query:
        filtered_aircraft = [
            aircraft for aircraft in filtered_aircraft
            if search_query.lower() in aircraft.get('aircraft_name', '').lower() or
               search_query.lower() in aircraft.get('manufacturer', '').lower() or
               search_query.lower() in aircraft.get('model', '').lower()
        ]
    
    # Apply basic filters
    if budget:
        # Exclude unknown price (0) when budget filter is set
        filtered_aircraft = [
            a for a in filtered_aircraft
            if a.get('price', 0) > 0 and a.get('price', 0) <= budget
        ]
    
    if range_requirement:
        filtered_aircraft = [a for a in filtered_aircraft if a.get('range', 0) >= range_requirement]
    
    if passengers:
        filtered_aircraft = [a for a in filtered_aircraft if a.get('passengers', 0) >= passengers]
    
    # Apply financial analysis filters
    if max_annual_cost:
        filtered_aircraft = [a for a in filtered_aircraft if a.get('adjusted_annual_budget', 0) <= max_annual_cost]
    
    if max_hourly_cost:
        filtered_aircraft = [a for a in filtered_aircraft if a.get('total_hourly_cost', 0) <= max_hourly_cost]
    
    # Apply advanced analysis filters
    min_speed = request.args.get('min_speed', type=int)
    min_altitude = request.args.get('min_altitude', type=int)
    max_runway = request.args.get('max_runway', type=int)
    min_cabin_volume = request.args.get('min_cabin_volume', type=int)
    lowest_year = request.args.get('lowest_year', type=int)
    
    if min_speed:
        filtered_aircraft = [a for a in filtered_aircraft if a.get('speed', 0) >= min_speed]
    
    if min_altitude:
        filtered_aircraft = [a for a in filtered_aircraft if a.get('max_altitude', 0) >= min_altitude]
    
    if max_runway:
        filtered_aircraft = [a for a in filtered_aircraft if a.get('runway_length', 0) <= max_runway]
    
    if min_cabin_volume:
        filtered_aircraft = [a for a in filtered_aircraft if a.get('cabin_volume', 0) >= min_cabin_volume]

    if lowest_year:
        filtered_aircraft = [a for a in filtered_aircraft if a.get('year', 0) >= lowest_year]
    
    # Build user inputs for scoring
    user_inputs = {
        'budget': budget or 0,
        'range_requirement': range_requirement or 0,
        'passengers': passengers or 0,
        'max_annual_cost': max_annual_cost or 0,
        'max_hourly_cost': max_hourly_cost or 0,
        'min_speed': request.args.get('min_speed', type=int) or 0,
        'min_altitude': request.args.get('min_altitude', type=int) or 0,
        'max_runway': request.args.get('max_runway', type=int) or 0,
        'min_cabin_volume': request.args.get('min_cabin_volume', type=int) or 0,
    }

    # Use the filtered set for normalization during this request
    global SCORING_DATASET
    SCORING_DATASET = filtered_aircraft

    # Apply final scoring using strict 50/50 methodology
    for aircraft in filtered_aircraft:
        score_result = calculate_final_recommendation_score(aircraft, user_priorities, user_inputs)
        aircraft['display_score'] = score_result['final_score']
        aircraft['score_breakdown'] = {
            'final_score': score_result['final_score'],
            'spreadsheet_score': score_result['spreadsheet_score'],
            'priority_score': score_result['priority_score'],
            'value_rating': 'Excellent' if score_result['final_score'] <= 20 else \
                            'Very Good' if score_result['final_score'] <= 40 else \
                            'Good' if score_result['final_score'] <= 60 else \
                            'Fair' if score_result['final_score'] <= 80 else 'Poor'
        }

    # Annotate upgrade/value intelligence to help decide on deals
    annotate_deal_intelligence(filtered_aircraft, SCORING_DATASET)
    
    # Reset scoring dataset after scoring
    SCORING_DATASET = None

    # Apply sorting (LOWEST SCORE FIRST)
    if sort_by == 'score_desc':
        filtered_aircraft.sort(key=lambda x: x.get('display_score', 0))  # Ascending: lowest is best
    elif sort_by == 'score_asc':
        filtered_aircraft.sort(key=lambda x: x.get('display_score', 0), reverse=True)
    elif sort_by == 'price_asc':
        filtered_aircraft.sort(key=lambda x: x.get('price', 0))
    elif sort_by == 'price_desc':
        filtered_aircraft.sort(key=lambda x: x.get('price', 0), reverse=True)
    elif sort_by == 'name':
        filtered_aircraft.sort(key=lambda x: x.get('aircraft_name', ''))
    elif sort_by == 'passengers':
        filtered_aircraft.sort(key=lambda x: x.get('passengers', 0), reverse=True)
    elif sort_by == 'range':
        filtered_aircraft.sort(key=lambda x: x.get('range', 0), reverse=True)
    
    # Implement proper pagination with configurable aircraft per page
    total = len(filtered_aircraft)
    per_page = request.args.get('per_page', 12, type=int)
    pages = (total + per_page - 1) // per_page  # Ceiling division
    
    # Calculate start and end indices for current page
    start_idx = (page - 1) * per_page
    end_idx = start_idx + per_page
    aircraft_page = filtered_aircraft[start_idx:end_idx]
    
    # Create pagination object
    pagination = {
        'page': page,
        'per_page': per_page,
        'total': total,
        'pages': pages,
        'has_prev': page > 1,
        'has_next': page < pages,
        'prev_num': page - 1 if page > 1 else None,
        'next_num': page + 1 if page < pages else None
    }
    
    # Build priority selections for template
    priority_selections = {
        'priority_1st': priority_1st,
        'priority_2nd': priority_2nd,
        'priority_3rd': priority_3rd,
        'priority_4th': priority_4th,
        'priority_5th': priority_5th
    }
    
    return render_template('index.html',
                         sheet_scale=sheet_scale,
                         sheet_fleet=sheet_fleet,
                         filtered_aircraft=aircraft_page,
                         pagination=pagination,
                         total_aircraft=total,
                         search_query=search_query,
                         user_priorities=user_priorities,
                         priority_selections=priority_selections,
                         seo_canonical=_public_base() + '/',
                         seo_noindex=bool(request.args),
                         seo_image=_public_base() + url_for('static', filename='images/jetschool-logo8.png'),
                         current_criteria={
                             'budget': budget,
                             'range_requirement': range_requirement,
                             'passengers': passengers,
                             'max_annual_cost': max_annual_cost,
                             'max_hourly_cost': max_hourly_cost,
                             'sort_by': sort_by
                         })

# Unify aircraft listings under Jet Finder
@app.route('/aircraft-listings')
def aircraft_listings():
    return redirect(url_for('home'))


@app.route('/compare')
def compare_aircraft():
    """Side-by-side view of approved marketplace listings. Usage: /compare?ids=1,2,3"""
    ids_param = request.args.get('ids', '').strip()
    if not ids_param:
        flash('No aircraft selected for comparison.', 'info')
        return redirect(url_for('home'))
    try:
        ids = [int(i) for i in ids_param.replace(' ', '').split(',') if i.isdigit()]
        by_id = {row.get('id'): row for row in _active_market_listings()}
        selected = [by_id[i] for i in ids if i in by_id]
    except Exception:
        selected = []
    if not selected:
        flash('Could not find selected listings to compare.', 'warning')
        return redirect(url_for('home'))

    # Metrics to render in comparison table
    metrics = [
        ('price', 'Price', 'USD'),
        ('year', 'Year', ''),
        ('passengers', 'Passengers', ''),
        ('range', 'Range (nm)', ''),
        ('speed', 'Speed (kts)', ''),
        ('max_altitude', 'Ceiling (ft)', ''),
        ('runway_length', 'Runway (ft)', ''),
        ('cabin_volume', 'Cabin Volume (ft³)', ''),
        ('baggage_volume', 'Baggage Volume (ft³)', ''),
        ('total_hourly_cost', 'Hourly Cost (USD)', ''),
        ('best_all_around_dollar', 'All-Around $', ''),
    ]
    return render_template('compare.html', aircraft=selected, metrics=metrics)

@app.route('/aircraft-detail/<int:aircraft_id>')
def aircraft_details(aircraft_id):
    """Old catalog detail page. The marketplace is the homepage."""
    return redirect(url_for('home'))

@app.route('/marketplace-search')
def marketplace_search():
    """Old JSON marketplace. The live search is the homepage."""
    return redirect(url_for('home'))

def _listing_fee_is_paid(row) -> bool:
    """True once the listing fee is recorded, including a live listing subscription."""
    if not row:
        return False
    if row.get('payment_status') in ('paid', 'past_due'):
        return True
    if row.get('stripe_subscription_id'):
        return True
    subscription = db_module.open_listing_subscription(row.get('id'))
    return bool(subscription and subscription.get('status') in ('active', 'trialing', 'past_due'))


@app.route('/dashboard')
@app.route('/profile')
@login_required
def dashboard():
    """Customer profile: aircraft they sell, and aircraft they are watching."""
    user = get_current_user_info()
    person, membership, pending_members, teams, team_people = _profile_page_context(user)
    submitted_paid = False
    submitted_raw = request.args.get('submitted')
    if submitted_raw and str(submitted_raw).isdigit() and person:
        submitted_row = db_module.get_listing_with_owner(int(submitted_raw))
        if submitted_row and submitted_row.get('user_id') == person.get('id'):
            submitted_paid = _listing_fee_is_paid(submitted_row)
    return render_template(
        'dashboard.html',
        user=person,
        is_owner=True,
        subscription=_account_subscription(person['id']) if person else None,
        billing_customer=bool(person and db_module.listing_stripe_customer(person['id'])),
        membership=membership,
        pending_members=pending_members,
        teams=teams,
        team_people=team_people,
        submitted_paid=submitted_paid,
        broker_number=_broker_subscription_number(person['id']) if person else None,
    )


def _live_broker_subscription(user_id):
    """The brokerage subscription shown on this account's subscription bar."""
    row = _account_subscription(user_id) or {}
    if row.get('subscription_type') not in ('broker', 'broker_team'):
        return None
    if row.get('subscription_status') not in ('active', 'past_due', 'trialing'):
        return None
    return row


def _broker_billing_row(user_id):
    """The live brokerage subscription on this account, with its own Stripe subscription id."""
    row = _live_broker_subscription(user_id)
    if not row or not row.get('stripe_customer_id') or not row.get('stripe_subscription_id'):
        return None
    return row


def _broker_portal_params(row, return_url):
    """Portal session for this account's brokerage subscription id only."""
    sub_id = row['stripe_subscription_id']
    done = {'type': 'redirect', 'redirect': {'return_url': return_url}}
    return {
        'customer': row['stripe_customer_id'],
        'return_url': return_url,
        'configuration': _portal_configuration_id(),
        'flow_data': {
            'type': 'subscription_update',
            'subscription_update': {'subscription': sub_id},
            'after_completion': done,
        },
    }


def _open_broker_portal(row, return_url):
    """Open the customer portal on this account's brokerage subscription, not a listing fee."""
    sub_id = row['stripe_subscription_id']
    first = _broker_portal_params(row, return_url)
    cancel = {
        'type': 'subscription_cancel',
        'subscription_cancel': {'subscription': sub_id},
        'after_completion': {'type': 'redirect', 'redirect': {'return_url': return_url}},
    }
    flows = (first['flow_data'], cancel)
    last_error = None
    common = {key: value for key, value in first.items() if key != 'flow_data'}
    for flow in flows:
        params = dict(common)
        params['flow_data'] = flow
        try:
            return stripe.billing_portal.Session.create(**params)
        except Exception as exc:
            last_error = exc
            logger.exception('Broker portal could not open %s for %s', flow['type'], sub_id)
    raise last_error


def _account_subscription(user_id):
    """The brokerage subscription for the account bar. An active one wins over a newer inactive row."""
    rows = []
    for kind in ('broker', 'broker_team'):
        row = get_user_subscription(user_id, kind)
        if row:
            rows.append(row)
    live = [row for row in rows if row.get('subscription_status') in ('active', 'past_due', 'trialing')]
    billed = [row for row in live if row.get('stripe_customer_id')]
    if billed:
        return billed[0]
    if live:
        return live[0]
    return rows[0] if rows else None


def _place_parts(location):
    text = (location or '').strip()
    if ',' not in text:
        return text, ''
    city, state = text.split(',', 1)
    return city.strip(), state.strip()


def _profile_page_context(person):
    """Public profile fields plus brokerage details for the account owner."""
    if not person:
        return person, None, [], [], []
    person = {key: value for key, value in person.items() if key not in {'password_hash', 'verification_documents'}}
    city, state = _place_parts(person.get('profile_location'))
    person['profile_city'] = city
    person['profile_state'] = state
    membership = db_module.team_membership(person['id'])
    pending_members = []
    team_people = []
    paid_team = membership and membership.get('subscription_status') == 'active'
    if paid_team and membership.get('is_admin'):
        pending_members = db_module.list_team_members(membership['id'], status='pending')
    if paid_team and membership.get('admin_user_id') == person.get('id'):
        for member in db_module.list_team_members(membership['id'], status='active'):
            team_people.append({
                'user_id': member.get('user_id'),
                'name': ' '.join(part for part in [member.get('first_name'), member.get('last_name')] if part) or 'Broker',
                'photo': member.get('profile_photo_url') or '',
                'specialties': member.get('broker_specialties') or '',
                'is_admin': bool(member.get('is_admin')),
            })
    teams = db_module.list_public_teams()
    return person, membership, pending_members, teams, team_people


@app.route('/people/<int:user_id>')
def public_profile(user_id):
    """A visitable profile. The edit controls render only for the account owner."""
    person = get_user_by_id(user_id)
    if not person or person.get('is_suspended'):
        return render_template('error.html', error_code=404, message='Profile not found'), 404
    viewer = get_current_user_from_request()
    is_owner = bool(viewer and viewer.get('id') == person.get('id'))
    if not is_owner:
        team = db_module.user_on_active_team(user_id)
        main_id = team.get('admin_user_id') if team else None
        if main_id and int(main_id) != int(user_id):
            return redirect(url_for('public_profile', user_id=int(main_id)))
    person, membership, pending_members, teams, team_people = _profile_page_context(person)
    if not is_owner:
        pending_members = []
        teams = []
    seo = _public_profile_seo(person)
    return render_template(
        'profile_public.html',
        user=person,
        is_owner=is_owner,
        membership=membership,
        pending_members=pending_members,
        teams=teams,
        team_people=team_people,
        broker_number=_broker_subscription_number(person['id']) if is_owner else None,
        subscription=_account_subscription(person['id']) if is_owner else None,
        seo_title=seo['title'],
        seo_description=seo['description'],
        seo_canonical=seo['canonical'],
        seo_noindex=seo['noindex'] or bool(request.args),
        seo_image=seo['image'],
        seo_schema=seo['schema'],
    )


@app.route('/api/people/<int:user_id>/listings')
def api_public_person_listings(user_id):
    """Active listings a visitor can see on a seller or broker profile."""
    person = get_user_by_id(user_id)
    if not person or person.get('is_suspended'):
        return jsonify({'error': 'not_found'}), 404
    viewer = get_current_user_from_request()
    include_off_market = _broker_market_access(viewer)
    team = db_module.user_on_active_team(user_id)
    if team and team.get('admin_user_id') == user_id:
        listings = db_module.listings_for_team(team['id'], include_off_market=include_off_market)
    else:
        listings = db_module.listings_for_user(user_id, include_off_market=include_off_market)
    media = db_module.list_media_for_listings([row['id'] for row in listings if row.get('id')])
    for listing in listings:
        listing['title'] = _listing_title(
            listing.get('year'), listing.get('model'), listing.get('title'), listing.get('manufacturer'),
        )
        photos = []
        for item in media.get(int(listing['id']), []):
            if item.get('media_type') not in (None, '', 'photo'):
                continue
            url = item.get('url') or item.get('thumbnail_url')
            if url:
                photos.append(url)
        listing['photos'] = photos
    return jsonify({'listings': listings})

@app.route('/airplane-stock-market')
def airplane_stock_market():
    """Unfinished stock-market demo. Send people to the aircraft finder."""
    return redirect(url_for('home'))

@app.route('/api/stock-market-overview')
def api_stock_market_overview():
    """Get Robinhood-style aircraft market data with all 316 aircraft as tradeable assets"""
    try:
        import random
        from datetime import datetime, timedelta
        
        # Use real aircraft data from CSV - all 316 aircraft
        aircraft_models = []
        
        for aircraft in AIRCRAFT_DATA:
            # Get price data - if no price, assign reasonable value based on category
            current_price = aircraft.get('price', 0)
            if current_price <= 0:
                # Assign reasonable default prices based on aircraft type
                manufacturer = aircraft.get('manufacturer', '').lower()
                model = aircraft.get('model', '').lower()
                passengers = aircraft.get('passengers', 0)
                
                if 'piston' in model or passengers <= 4:
                    current_price = 150000  # Small piston aircraft
                elif 'turboprop' in model or passengers <= 8:
                    current_price = 2500000  # Turboprop
                elif passengers <= 12:
                    current_price = 8000000  # Light jet
                else:
                    current_price = 25000000  # Heavy jet
                
            manufacturer = aircraft.get('manufacturer', 'Unknown')
            model = aircraft.get('model', 'Unknown')
            
            # Generate realistic price movements (±5% variation)
            price_variation = random.uniform(-0.05, 0.05)
            price_change = int(current_price * price_variation)
            price_change_percent = round(price_variation * 100, 2)
            
            # Determine aircraft category
            category = categorize_aircraft(aircraft)
            
            # Generate market data for different time periods
            def generate_market_data(base_price, volatility_factor):
                return {
                    'high': int(base_price * (1 + random.uniform(0.02, 0.08) * volatility_factor)),
                    'low': int(base_price * (1 - random.uniform(0.02, 0.08) * volatility_factor)),
                    'volume': random.randint(1, 15),
                    'listings': random.randint(3, 25)
                }
            
            aircraft_model = {
                'id': aircraft.get('id', len(aircraft_models) + 1),
                'manufacturer': manufacturer,
                'model': model,
                'category': category,
                'current_price': current_price,
                'price_change': price_change,
                'price_change_percent': price_change_percent,
                'year': aircraft.get('year', 2020),
                'range': aircraft.get('range', 0),
                'speed': aircraft.get('speed', 0),
                'passengers': aircraft.get('passengers', 0),
                'market_data': {
                    '1d': generate_market_data(current_price, 0.3),
                    '1w': generate_market_data(current_price, 0.5),
                    '1m': generate_market_data(current_price, 0.8),
                    '3m': generate_market_data(current_price, 1.2),
                    '6m': generate_market_data(current_price, 1.5),
                    '1y': generate_market_data(current_price, 2.0),
                    'max': generate_market_data(current_price, 3.0)
                },
                'chart_data': {
                    '1d': [current_price + random.randint(-50000, 50000) for _ in range(24)],
                    '1w': [current_price + random.randint(-200000, 200000) for _ in range(7)],
                    '1m': [current_price + random.randint(-500000, 500000) for _ in range(30)],
                    '3m': [current_price + random.randint(-800000, 800000) for _ in range(90)],
                    '6m': [current_price + random.randint(-1200000, 1200000) for _ in range(180)],
                    '1y': [current_price + random.randint(-1500000, 1500000) for _ in range(365)],
                    'max': [current_price + random.randint(-2000000, 2000000) for _ in range(1000)]
                }
            }
            aircraft_models.append(aircraft_model)
        
        # Sort by price change percentage for "biggest movers" by default
        aircraft_models.sort(key=lambda x: abs(x['price_change_percent']), reverse=True)
        
        # Calculate market summary statistics
        total_models = len(aircraft_models)
        gainers = len([x for x in aircraft_models if x['price_change'] > 0])
        decliners = len([x for x in aircraft_models if x['price_change'] < 0])
        unchanged = total_models - gainers - decliners
        
        avg_price = sum(x['current_price'] for x in aircraft_models) / total_models if total_models > 0 else 0
        total_volume = sum(x['market_data']['1d']['volume'] for x in aircraft_models)
        
        return jsonify({
            'aircraft_models': aircraft_models,
            'market_summary': {
                'total_models': total_models,
                'gainers': gainers,
                'decliners': decliners,
                'unchanged': unchanged,
                'avg_price': avg_price,
                'total_volume': total_volume,
                'last_updated': datetime.now().isoformat()
            }
        })
        
    except Exception as e:
        print(f"Error in stock market API: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/stock-market-test')
def api_stock_market_test():
    """Test endpoint to verify data loading"""
    try:
        return jsonify({
            'status': 'success',
            'total_aircraft_in_csv': len(AIRCRAFT_DATA),
            'total_aircraft_loaded': len(AIRCRAFT_DATA),
            'sample_aircraft_names': [aircraft.get('aircraft_name', 'Unknown') for aircraft in AIRCRAFT_DATA[:5]],
            'api_endpoint_available': True
        })
    except Exception as e:
        return jsonify({'error': str(e), 'status': 'error'}), 500


# Lightweight aircraft details API for comparison/details modals
@app.route('/api/aircraft-detail/<int:aircraft_id>')
def api_aircraft_detail(aircraft_id: int):
    """Return a single aircraft by id (from DB-backed aircraft data)."""
    try:
        aircraft_data = get_unified_aircraft_data()
        for aircraft in aircraft_data:
            if aircraft.get('id') == aircraft_id:
                return jsonify({'success': True, 'aircraft': aircraft})
        return jsonify({'success': False, 'error': 'Aircraft not found'}), 404
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/aircraft-data')
def api_aircraft_data():
    """Get all aircraft data for JavaScript frontend"""
    try:
        aircraft_data = get_unified_aircraft_data()
        return jsonify(aircraft_data)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/aircraft')
def api_aircraft():
    """Alias for static/app.js: returns aircraft list as { success, aircraft }."""
    try:
        raw = get_unified_aircraft_data()
        aircraft = []
        for ac in raw:
            aircraft.append({
                'name': ac.get('aircraft_name') or ac.get('name') or ac.get('model', 'Unknown'),
                'manufacturer': ac.get('manufacturer', 'Unknown'),
                'type': ac.get('category') or ac.get('type', 'N/A'),
                'range': ac.get('range') or ac.get('range_nm') or 'N/A',
                'cruise_speed': ac.get('speed') or ac.get('cruise_speed') or 'N/A',
                'price': ac.get('price'),
            })
        return jsonify({'success': True, 'aircraft': aircraft})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/aircraft/ranges')
def api_aircraft_ranges():
    """Aircraft ranges for charts (static/app.js)."""
    try:
        raw = get_unified_aircraft_data()
        ranges = []
        for ac in raw:
            r = ac.get('range') or ac.get('range_nm')
            if r is not None:
                try:
                    r = float(r)
                except (TypeError, ValueError):
                    continue
            name = ac.get('aircraft_name') or ac.get('name') or ac.get('model', 'Unknown')
            ranges.append({'name': name, 'range': r if r is not None else 0})
        return jsonify({'success': True, 'ranges': ranges})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

# Fallback airport list when JSON file is missing (e.g. on some hosts)
_AIRPORTS_FALLBACK = [
    {'iata': 'LAX', 'icao': 'KLAX', 'name': 'Los Angeles International', 'city': 'Los Angeles', 'country': 'United States', 'lat': 33.9425, 'lon': -118.4081},
    {'iata': 'JFK', 'icao': 'KJFK', 'name': 'John F Kennedy International', 'city': 'New York', 'country': 'United States', 'lat': 40.6398, 'lon': -73.7789},
    {'iata': 'ORD', 'icao': 'KORD', 'name': 'Chicago O\'Hare International', 'city': 'Chicago', 'country': 'United States', 'lat': 41.9786, 'lon': -87.9047},
    {'iata': 'DFW', 'icao': 'KDFW', 'name': 'Dallas Fort Worth International', 'city': 'Dallas', 'country': 'United States', 'lat': 32.8968, 'lon': -97.0380},
    {'iata': 'ATL', 'icao': 'KATL', 'name': 'Hartsfield-Jackson Atlanta International', 'city': 'Atlanta', 'country': 'United States', 'lat': 33.6367, 'lon': -84.4281},
]

def _load_airports_data():
    """Load airports from DB (seeded from JSON on first run). On Railway/Postgres: DB only, no file fallback."""
    try:
        airports = db_module.get_all_airports()
        if airports:
            return airports
        db_module.seed_aircraft_and_airports()
        airports = db_module.get_all_airports()
        if airports:
            return airports
    except Exception as e:
        logger.warning("DB airports load failed: %s", e, exc_info=True)
    if _is_railway_postgres():
        return []  # Railway: never serve file; airport search must come from Postgres
    _base = Path(__file__).resolve().parent
    for _path in [_base / 'static' / 'data' / 'airports.json', _base / 'airports.json']:
        if _path.is_file():
            try:
                with open(_path, 'r') as f:
                    return json.load(f)
            except Exception as e:
                logger.warning("Could not load %s: %s", _path, e)
    return _AIRPORTS_FALLBACK

@app.route('/api/debug')
def api_debug():
    """Debug route to verify app.py is running"""
    return jsonify({
        'app': 'app.py',
        'routes': ['/api/airports', '/api/user-listings'],
        'airports_route_exists': True
    }), 200

@app.route('/api/health')
def api_health():
    """Public health check. Catalog size only; no account or session counts."""
    try:
        db_status = db_module.get_database_status()
        airports_data = _load_airports_data()
        airports_count = len(airports_data) if isinstance(airports_data, list) else 0
        aircraft_data = get_unified_aircraft_data()
        aircraft_count = len(aircraft_data)
        is_pg = _is_railway_postgres()
        aircraft_src = 'postgres' if (aircraft_count and db_status['db_ok']) else ('postgres_empty' if is_pg else 'file_or_cache')
        airports_src = 'postgres' if (airports_count and db_status['db_ok']) else ('postgres_empty' if is_pg else 'file_or_fallback')
        return jsonify({
            'status': 'ok' if db_status['db_ok'] else 'db_error',
            'timestamp': int(datetime.now().timestamp() * 1000),
            'db_ok': db_status['db_ok'],
            'database_type': db_status['database_type'],
            'db_error': bool(db_status.get('connection_error')),
            'aircraft_count': aircraft_count,
            'airports_count': airports_count,
            'aircraft_source': aircraft_src,
            'airports_source': airports_src,
            'data_loaded': {'airports': airports_count, 'aircraft': aircraft_count},
            'message': 'Search data from Postgres' if (db_status['db_ok'] and (aircraft_count or airports_count)) else (
                'Search data empty - check Postgres seed and Railway logs' if is_pg else 'Using file/cache fallback'
            ),
        }), 200
    except Exception:
        logger.exception("Error in /api/health")
        return jsonify({'status': 'error', 'db_error': True}), 500


@app.route('/api/data-safety')
def api_data_safety():
    """Production data-safety posture.

    Returns:
      - is_production (per FLASK_ENV / RAILWAY_ENVIRONMENT / DATABASE_URL)
      - destructive_ops_blocked (True when guards are active)
      - listings_storage: should be 'postgres' in production (never 'json_file')
      - row counts for users / user_sessions / user_listings
    Use this after each deploy to confirm production data is intact.
    """
    try:
        safety = db_module.safety_status()
        listings_storage = 'postgres' if safety.get('database_type') == 'postgresql' else 'sqlite_or_other'
        try:
            r2 = _r2.storage_status()
        except Exception:
            r2 = {'r2_configured': False}
        return jsonify({
            'is_production': safety['is_production'],
            'destructive_ops_blocked': safety['is_production'] and not safety['destructive_ops_override_set'],
            'database_type': safety['database_type'],
            'listings_storage': listings_storage,
            'media_storage': 'cloudflare_r2' if r2.get('r2_configured') else (
                'local_dev_fallback' if r2.get('local_dev_fallback_active') else 'not_configured'
            ),
            'r2_configured': bool(r2.get('r2_configured')),
            'json_file_writes_blocked_in_prod': True,
            'init_db_is_additive_only': True,
        }), 200
    except Exception:
        logger.exception('api_data_safety failed')
        return jsonify({'error': 'unavailable'}), 500


@app.route('/api/data-source')
def api_data_source():
    """Explicit report of where search data comes from (for public URL debugging)."""
    try:
        db_status = db_module.get_database_status()
        aircraft = get_unified_aircraft_data()
        airports = _load_airports_data()
        ac_count = len(aircraft)
        ap_count = len(airports) if isinstance(airports, list) else 0
        is_pg = _is_railway_postgres()
        return jsonify({
            'database_connected': db_status['db_ok'],
            'database_type': db_status['database_type'],
            'db_error': bool(db_status.get('connection_error')),
            'aircraft_count': ac_count,
            'airports_count': ap_count,
            'aircraft_source': 'postgres' if (ac_count and db_status['db_ok']) else ('postgres_empty' if is_pg else 'file_or_cache'),
            'airports_source': 'postgres' if (ap_count and db_status['db_ok']) else ('postgres_empty' if is_pg else 'file_or_fallback'),
            'message': 'Search data is served from Postgres' if (db_status['db_ok'] and (ac_count or ap_count)) else (
                'Search data is empty - check seed and Railway logs' if is_pg else 'Search data from file/cache (local fallback)'
            ),
        }), 200
    except Exception:
        logger.exception("Error in /api/data-source")
        return jsonify({'error': 'unavailable'}), 500


@app.route('/api/diagnostic')
def api_diagnostic():
    """Public diagnostic. Catalog size and database reachability only."""
    db_status = db_module.get_database_status()
    ap_data = _load_airports_data()
    airports_count = len(ap_data) if isinstance(ap_data, list) else 0
    ac_data = get_unified_aircraft_data()
    return jsonify({
        'has_database_url': bool(os.environ.get('DATABASE_URL')),
        'database_type': db_status['database_type'],
        'db_ok': db_status['db_ok'],
        'db_error': bool(db_status.get('connection_error')),
        'aircraft_count': len(ac_data),
        'airports_count': airports_count,
    }), 200

@app.route('/api/airports')
def api_airports():
    """Airport search: data from Postgres (airports table) or SQLite, seeded from static JSON."""
    try:
        query = request.args.get('q', '').strip().upper()
        
        if not query or len(query) < 2:
            return jsonify([])
        
        airports = _load_airports_data()
        
        # Search airports by IATA code, ICAO code, name, or city
        matching_airports = []
        for airport in airports:
            # Check IATA code (primary search)
            if airport.get('iata', '').upper().startswith(query):
                matching_airports.append({
                    'iata': airport.get('iata', ''),
                    'icao': airport.get('icao', ''),
                    'name': airport.get('name', ''),
                    'city': airport.get('city', ''),
                    'country': airport.get('country', ''),
                    'lat': airport.get('lat', 0),
                    'lon': airport.get('lon', 0),
                    'match_type': 'iata'
                })
            # Check ICAO code
            elif airport.get('icao', '').upper().startswith(query):
                matching_airports.append({
                    'iata': airport.get('iata', ''),
                    'icao': airport.get('icao', ''),
                    'name': airport.get('name', ''),
                    'city': airport.get('city', ''),
                    'country': airport.get('country', ''),
                    'lat': airport.get('lat', 0),
                    'lon': airport.get('lon', 0),
                    'match_type': 'icao'
                })
            # Check name and city (partial matches)
            elif (query in airport.get('name', '').upper() or 
                  query in airport.get('city', '').upper()):
                matching_airports.append({
                    'iata': airport.get('iata', ''),
                    'icao': airport.get('icao', ''),
                    'name': airport.get('name', ''),
                    'city': airport.get('city', ''),
                    'country': airport.get('country', ''),
                    'lat': airport.get('lat', 0),
                    'lon': airport.get('lon', 0),
                    'match_type': 'name_city'
                })
        
        # Sort by match type priority (IATA first, then ICAO, then name/city)
        # and limit results to prevent overwhelming the UI
        matching_airports.sort(key=lambda x: (
            0 if x['match_type'] == 'iata' else 
            1 if x['match_type'] == 'icao' else 2,
            x['name']
        ))
        
        limited = matching_airports[:20]
        for airport in limited:
            airport['longest_runway_ft'] = _longest_runway_ft(airport.get('iata'), airport.get('icao'))
        return jsonify(limited)
        
    except Exception as e:
        print(f"Error in airports API: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/available-columns')
def api_available_columns():
    """Get available CSV columns for dynamic filtering"""
    try:
        # Return the available columns from the aircraft data
        if not AIRCRAFT_DATA:
            return jsonify([])
        
        # Get all keys from the first aircraft record
        sample_aircraft = AIRCRAFT_DATA[0]
        columns = list(sample_aircraft.keys())
        
        # Filter out technical fields and return user-friendly column names
        user_friendly_columns = []
        for col in columns:
            if col not in ['id', 'image', 'description']:
                # Convert snake_case to Title Case
                friendly_name = col.replace('_', ' ').title()
                user_friendly_columns.append({
                    'key': col,
                    'name': friendly_name,
                    'type': 'numeric' if isinstance(sample_aircraft.get(col), (int, float)) else 'text'
                })
        
        return jsonify(user_friendly_columns)
        
    except Exception as e:
        print(f"Error in available columns API: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/priority-metrics')
def api_priority_metrics():
    """Get priority metrics for aircraft analysis"""
    try:
        # Return standard priority metrics used in aircraft evaluation
        metrics = [
            {
                'key': 'price',
                'name': 'Purchase Price',
                'description': 'Aircraft acquisition cost',
                'weight': 25,
                'type': 'numeric',
                'unit': 'USD',
                'lower_is_better': True
            },
            {
                'key': 'range',
                'name': 'Range',
                'description': 'Maximum flight range',
                'weight': 20,
                'type': 'numeric',
                'unit': 'NM',
                'lower_is_better': False
            },
            {
                'key': 'speed',
                'name': 'Cruise Speed',
                'description': 'Normal cruise speed',
                'weight': 15,
                'type': 'numeric',
                'unit': 'KTS',
                'lower_is_better': False
            },
            {
                'key': 'passengers',
                'name': 'Passenger Capacity',
                'description': 'Maximum number of passengers',
                'weight': 15,
                'type': 'numeric',
                'unit': 'seats',
                'lower_is_better': False
            },
            {
                'key': 'total_hourly_cost',
                'name': 'Hourly Operating Cost',
                'description': 'Total cost per flight hour',
                'weight': 15,
                'type': 'numeric',
                'unit': 'USD/hr',
                'lower_is_better': True
            },
            {
                'key': 'runway_length',
                'name': 'Runway Length Required',
                'description': 'Minimum runway length needed',
                'weight': 10,
                'type': 'numeric',
                'unit': 'ft',
                'lower_is_better': True
            }
        ]
        
        return jsonify(metrics)
        
    except Exception as e:
        print(f"Error in priority metrics API: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/calculate-priority-ranking', methods=['POST'])
def api_calculate_priority_ranking():
    """Calculate priority ranking based on user weightings using the new scoring system"""
    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'No data provided'}), 400
        
        priorities = data.get('priorities', {})
        user_inputs = data.get('user_inputs', {})
        
        # Validate priorities have weights
        if not priorities:
            return jsonify({'error': 'No priorities specified'}), 400
        
        # Calculate final recommendation scores for all aircraft
        # First, filter aircraft based on hard requirements
        filtered_aircraft = []
        
        for aircraft in AIRCRAFT_DATA:
            # Check if aircraft meets all hard requirements
            meets_requirements = True
            
            # Budget filter - exclude aircraft over budget
            budget = user_inputs.get('budget', 0)
            if budget and aircraft.get('price', 0) > budget:
                meets_requirements = False
                continue
            
            # Range filter - exclude aircraft with insufficient range
            required_range = user_inputs.get('range_requirement', 0)
            if required_range and aircraft.get('range', 0) < required_range:
                meets_requirements = False
                continue
            
            # Passenger filter - exclude aircraft with insufficient capacity
            required_passengers = user_inputs.get('passengers', 0)
            if required_passengers and aircraft.get('passengers', 0) < required_passengers:
                meets_requirements = False
                continue
            
            # Year filter - exclude aircraft older than specified
            lowest_year = user_inputs.get('lowest_year', 0)
            if lowest_year and aircraft.get('year', 0) < lowest_year:
                meets_requirements = False
                continue
            
            # Speed filter - exclude aircraft below minimum speed
            min_speed = user_inputs.get('min_speed', 0)
            if min_speed and aircraft.get('speed', 0) < min_speed:
                meets_requirements = False
                continue
            
            # Altitude filter - exclude aircraft below minimum altitude
            min_altitude = user_inputs.get('min_altitude', 0)
            if min_altitude and aircraft.get('max_altitude', 0) < min_altitude:
                meets_requirements = False
                continue
            
            # Runway filter - exclude aircraft requiring longer runways
            max_runway = user_inputs.get('max_runway', 0)
            if max_runway and aircraft.get('runway_length', 0) > max_runway:
                meets_requirements = False
                continue
            
            # Cabin volume filter - exclude aircraft with insufficient cabin space
            min_cabin_volume = user_inputs.get('min_cabin_volume', 0)
            if min_cabin_volume and aircraft.get('cabin_volume', 0) < min_cabin_volume:
                meets_requirements = False
                continue
            
            # Annual cost filter - exclude aircraft over annual cost limit
            max_annual_cost = user_inputs.get('max_annual_cost', 0)
            if max_annual_cost and aircraft.get('total_hourly_cost', 0) * user_inputs.get('yearly_trips', 100) > max_annual_cost:
                meets_requirements = False
                continue
            
            # Hourly cost filter - exclude aircraft over hourly cost limit
            max_hourly_cost = user_inputs.get('max_hourly_cost', 0)
            if max_hourly_cost and aircraft.get('total_hourly_cost', 0) > max_hourly_cost:
                meets_requirements = False
                continue
            
            # If aircraft meets all requirements, add to filtered list
            if meets_requirements:
                filtered_aircraft.append(aircraft)
        
        # Calculate scores for filtered aircraft only
        ranked_aircraft = []
        
        for aircraft in filtered_aircraft:
            # Calculate final recommendation score using the new system
            score_result = calculate_final_recommendation_score(aircraft, priorities, user_inputs)
            
            ranked_aircraft.append({
                'aircraft': aircraft,
                'final_score': score_result['final_score'],
                'spreadsheet_score': score_result['spreadsheet_score'],
                'priority_score': score_result['priority_score'],
                'combined_score': score_result['combined_score'],
                'all_around_score': score_result['all_around_score'],
                'scoring_breakdown': score_result['breakdown']
            })
        
        # Sort by final score (highest first)
        ranked_aircraft.sort(key=lambda x: x['final_score'], reverse=True)
        
        return jsonify({
            'rankings': ranked_aircraft,  # Return all filtered aircraft
            'total_filtered': len(filtered_aircraft),
            'total_available': len(AIRCRAFT_DATA),
            'filters_applied': user_inputs,
            'scoring_methodology': {
                'step_1': 'Calculate spreadsheet score (average of 5 per-dollar metrics)',
                'step_2': 'Calculate priority score (weighted user preferences)',
                'step_3': 'Average spreadsheet and priority scores',
                'step_4': 'Average result with all-around/$ score',
                'step_5': 'Final recommendation percentage',
                'description': 'Comprehensive scoring combining objective performance metrics with user priorities'
            }
        })
        
    except Exception as e:
        print(f"Error in priority ranking API: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/calculate-aircraft', methods=['POST'])
def api_calculate_aircraft():
    """Calculate aircraft recommendations based on user inputs and mission requirements"""
    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'No data provided'}), 400
        
        user_inputs = data.get('user_inputs', {})
        mission_profile = data.get('mission_profile', {})
        
        # Get unified data (CSV + marketplace listings)
        all_aircraft = get_unified_aircraft_data()
        
        # First, apply strict hard filtering - aircraft that don't meet criteria are EXCLUDED
        filtered_aircraft = []
        filters_applied = {}
        
        for aircraft in all_aircraft:
            # STRICT HARD FILTERING - Aircraft not meeting ANY criteria are excluded
            meets_requirements = True
            exclusion_reasons = []
            
            # Budget filter - HARD EXCLUDE aircraft over budget
            budget = user_inputs.get('budget', 0)
            if budget and budget > 0:
                filters_applied['budget'] = budget
                aircraft_price = aircraft.get('price', 0)
                if aircraft_price > budget:
                    meets_requirements = False
                    exclusion_reasons.append(f"Price ${aircraft_price:,} exceeds budget ${budget:,}")
                    continue
            
            # Range filter - exclude aircraft with insufficient range
            required_range = user_inputs.get('range_requirement', 0)
            if required_range and aircraft.get('range', 0) < required_range:
                meets_requirements = False
                continue
            
            # Passenger filter - exclude aircraft with insufficient capacity
            required_passengers = user_inputs.get('passengers', 0)
            if required_passengers and aircraft.get('passengers', 0) < required_passengers:
                meets_requirements = False
                continue
            
            # Year filter - exclude aircraft older than specified
            lowest_year = user_inputs.get('lowest_year', 0)
            if lowest_year and aircraft.get('year', 0) < lowest_year:
                meets_requirements = False
                continue
            
            # Speed filter - exclude aircraft below minimum speed
            min_speed = user_inputs.get('min_speed', 0)
            if min_speed and aircraft.get('speed', 0) < min_speed:
                meets_requirements = False
                continue
            
            # Altitude filter - exclude aircraft below minimum altitude
            min_altitude = user_inputs.get('min_altitude', 0)
            if min_altitude and aircraft.get('max_altitude', 0) < min_altitude:
                meets_requirements = False
                continue
            
            # Runway filter - exclude aircraft requiring longer runways
            max_runway = user_inputs.get('max_runway', 0)
            if max_runway and aircraft.get('runway_length', 0) > max_runway:
                meets_requirements = False
                continue
            
            # Cabin volume filter - exclude aircraft with insufficient cabin space
            min_cabin_volume = user_inputs.get('min_cabin_volume', 0)
            if min_cabin_volume and aircraft.get('cabin_volume', 0) < min_cabin_volume:
                meets_requirements = False
                continue
            
            # Annual cost filter - exclude aircraft over annual cost limit
            max_annual_cost = user_inputs.get('max_annual_cost', 0)
            if max_annual_cost and aircraft.get('total_hourly_cost', 0) * user_inputs.get('yearly_trips', 100) > max_annual_cost:
                meets_requirements = False
                continue
            
            # Hourly cost filter - exclude aircraft over hourly cost limit
            max_hourly_cost = user_inputs.get('max_hourly_cost', 0)
            if max_hourly_cost and aircraft.get('total_hourly_cost', 0) > max_hourly_cost:
                meets_requirements = False
                continue
            
            # If aircraft meets all requirements, add to filtered list
            if meets_requirements:
                filtered_aircraft.append(aircraft)
        
        # Calculate comprehensive scores for filtered aircraft only using the 50/50 system
        recommendations = []
        
        # Convert mission_profile to priorities format for scoring
        priorities = {}
        if mission_profile:
            for key, value in mission_profile.items():
                if value and value != '':
                    priorities[value] = 1.0  # Equal weight for selected priorities
        
        for aircraft in filtered_aircraft:
            # Use the bulletproof 50/50 scoring system
            score_result = calculate_final_recommendation_score(aircraft, priorities, user_inputs)
            
            recommendations.append({
                'aircraft': aircraft,
                'total_score': score_result['final_score'],
                'final_score': score_result['final_score'],
                'scoring_details': {
                    'final_score': score_result['final_score'],
                    'spreadsheet_score': score_result['spreadsheet_score'],
                    'priority_score': score_result['priority_score'],
                    'breakdown': score_result['breakdown']
                },
                'display_score': score_result['final_score'],  # For compatibility
                'recommendation_reason': f"Score: {100 - score_result['final_score']:.1f}% (Spreadsheet: {100 - score_result['spreadsheet_score']:.1f}%, Priority: {100 - score_result['priority_score']:.1f}%)"
            })
        
        # Sort by final score (lower is better, so ascending)
        recommendations.sort(key=lambda x: x['final_score'])
        
        return jsonify({
            'success': True,
            'recommendations': recommendations,
            'total_filtered': len(filtered_aircraft),
            'total_available': len(all_aircraft),
            'filters_applied': filters_applied,
            'scoring_methodology': {
                'spreadsheet_weight': 50,
                'priority_weight': 50,
                'description': 'Strict 50/50 weighting between spreadsheet and priority scores'
            }
        })
        
    except Exception as e:
        print(f"Error in aircraft calculation API: {e}")
        return jsonify({'error': str(e)}), 500

def calculate_spreadsheet_score(aircraft, user_inputs=None):
    """
    Calculate spreadsheet-based score using the 5 key per-dollar metrics
    Returns a percentage score (0-100) based on performance per dollar
    """
    try:
        # Get the 5 key spreadsheet metrics (all normalized per-dollar values)
        speed_dollar = aircraft.get('normalized_speed_dollar', 0)
        range_dollar = aircraft.get('normalized_range_dollar', 0)
        performance_dollar = aircraft.get('normalized_performance_dollar', 0)
        efficiency_dollar = aircraft.get('normalized_efficiency_dollar', 0)
        all_around_dollar = aircraft.get('best_all_around_dollar', 0)
        
        # Collect valid metrics (non-zero values)
        valid_metrics = []
        for metric in [speed_dollar, range_dollar, performance_dollar, efficiency_dollar, all_around_dollar]:
            if metric and metric > 0:
                # Convert to percentage scale (0-100)
                percentage = min(100, max(0, metric * 10))  # Scale factor of 10
                valid_metrics.append(percentage)
        
        # Calculate average of valid metrics
        if valid_metrics:
            spreadsheet_score = sum(valid_metrics) / len(valid_metrics)
        else:
            spreadsheet_score = 0
        
        return max(0, min(100, spreadsheet_score))
        
    except Exception as e:
        print(f"Error calculating spreadsheet score: {e}")
        return 100

def calculate_priority_score(aircraft, priorities):
    """
    Calculate user priority score based on weighted preferences
    Returns a percentage score (0-100) based on how well aircraft matches user priorities
    """
    try:
        if not priorities:
            return 50  # Default score if no priorities specified
        
        weighted_scores = []
        total_weight = 0
        
        for metric_key, weight in priorities.items():
            if weight <= 0:
                continue
            
            # Get aircraft value for this metric
            aircraft_value = aircraft.get(metric_key, 0)
            if aircraft_value is None:
                continue
            
            # Normalize each metric to 0-100 scale
            normalized_score = normalize_metric_to_percentage(metric_key, aircraft_value)
            
            # Apply weight
            weighted_scores.append(normalized_score * weight)
            total_weight += weight
        
        # Calculate weighted average
        if total_weight > 0:
            priority_score = sum(weighted_scores) / total_weight
        else:
            priority_score = 50  # Default if no valid priorities
        
        return max(0, min(100, priority_score))
        
    except Exception as e:
        print(f"Error calculating priority score: {e}")
        return 100

def get_metric_bounds(metric_key):
    """
    Get the minimum and maximum values for a metric across all aircraft
    Returns (min_value, max_value) for proper 0-100% normalization
    """
    try:
        # Use current request's scoring dataset if available to ensure context-aware normalization
        global SCORING_DATASET
        source = SCORING_DATASET if SCORING_DATASET is not None else AIRCRAFT_DATA
        values = []
        for aircraft in source:
            value = aircraft.get(metric_key, 0)
            if value is not None and value > 0:
                values.append(value)
        
        if not values:
            return (0, 1)  # Default bounds if no valid values
        
        min_val = min(values)
        max_val = max(values)
        
        # Ensure we don't have division by zero
        if min_val == max_val:
            return (min_val, max_val + 1)
        
        return (min_val, max_val)
        
    except Exception as e:
        print(f"Error getting bounds for metric {metric_key}: {e}")
        return (0, 1)

def normalize_metric_to_percentage(metric_key, value):
    """
    Normalize different metrics to 0-100 percentage scale based on actual min/max values
    Best performing aircraft gets 100%, worst gets 0% (LOWER IS BETTER: lower value = higher score)
    """
    try:
        if value is None or value <= 0:
            return 0  # Worst
        # Get actual bounds for this metric across all aircraft
        min_val, max_val = get_metric_bounds(metric_key)
        # Handle edge case where all values are the same
        if min_val == max_val:
            return 50  # Middle score if all values are identical
        # Determine if higher or lower values are better
        higher_is_better = True  # Default assumption
        lower_is_better_metrics = [
            'price', 'total_hourly_cost', 'hourly_variable_cost', 
            'cost_per_mile', 'cost_per_seat_mile', 'runway_length',
            'depreciation_rate', 'variable_cost_per_seat', 
            'variable_cost_per_mile', 'variable_cost_per_seat_mile'
        ]
        if metric_key in lower_is_better_metrics:
            higher_is_better = False
        # Calculate normalized score (0-100, higher is always better)
        if higher_is_better:
            # Higher values are better: best gets 100, worst gets 0
            normalized = ((value - min_val) / (max_val - min_val)) * 100
        else:
            # Lower values are better: best gets 100, worst gets 0
            normalized = ((max_val - value) / (max_val - min_val)) * 100
        # Ensure score is within 0-100 range
        return max(0, min(100, normalized))
    except Exception as e:
        print(f"Error normalizing metric {metric_key}: {e}")
        return 0


# ===== Deal intelligence and upgrade detection =====
def _safe_lower(text):
    try:
        return (text or '').lower()
    except Exception:
        return ''


from typing import Tuple, List


def detect_upgrade_highlights(aircraft: dict) -> Tuple[bool, List[str]]:
    """Detect upgrade signals (interior/paint/avionics) from listing fields."""
    highlights = []
    desc = _safe_lower(aircraft.get('description', ''))
    avionics = _safe_lower(aircraft.get('avionics') or aircraft.get('avionics_description', ''))

    # Interior/paint cues
    interior_cues = ['new interior', 'refurb', 'interior redone', 'vvi', 'vip interior']
    paint_cues = ['new paint', 'repaint', 'fresh paint']
    if any(c in desc for c in interior_cues):
        highlights.append('Recent interior refurbishment')
    if any(c in desc for c in paint_cues):
        highlights.append('Recent exterior paint')

    # Avionics cues (tiers)
    superior_avionics = ['g5000', 'g3000', 'pro line fusion', 'symmetry flight deck', 'eas y iii', 'ace avionics']
    modern_avionics = ['pro line 21', 'g1000', 'perspective', 'avidyne r9']
    if any(a in avionics or a in desc for a in superior_avionics):
        highlights.append('Superior avionics suite')
    elif any(a in avionics or a in desc for a in modern_avionics):
        highlights.append('Modern avionics')

    is_upgraded = len(highlights) > 0
    return is_upgraded, highlights


def compute_category_medians(dataset: list) -> dict:
    """Compute median price per inferred category over dataset."""
    from statistics import median
    buckets = {}
    for a in dataset:
        price = a.get('price', 0) or 0
        if price <= 0:
            continue
        cat = categorize_aircraft(a)
        buckets.setdefault(cat, []).append(price)
    med = {}
    for cat, prices in buckets.items():
        try:
            med[cat] = median(prices)
        except Exception:
            if prices:
                med[cat] = prices[len(prices)//2]
    return med


def annotate_deal_intelligence(aircraft_list: list, reference_dataset: list):
    """Annotate each aircraft with deal intelligence: upgrade flags and value tags.
    Uses category median price as a simple market baseline.
    """
    medians = compute_category_medians(reference_dataset)
    for a in aircraft_list:
        is_upgraded, highlights = detect_upgrade_highlights(a)
        price = a.get('price', 0) or 0
        cat = categorize_aircraft(a)
        median_price = medians.get(cat)
        value_tag = 'Unknown'
        relative_price = 'Unknown'
        if price > 0 and median_price:
            ratio = price / median_price
            if ratio <= 0.85:
                value_tag = 'Great Deal'
                relative_price = 'Below Market'
            elif ratio <= 1.05:
                value_tag = 'Fair Value'
                relative_price = 'At Market'
            else:
                value_tag = 'Premium'
                relative_price = 'Above Market'
        a['deal_info'] = {
            'is_upgraded': is_upgraded,
            'highlights': highlights,
            'relative_price': relative_price,
            'value_tag': value_tag,
        }

def calculate_final_recommendation_score(aircraft, priorities, user_inputs=None):
    """
    Calculate the final recommendation score with STRICT 50/50 weighting:
    1. Calculate spreadsheet score (average of 5 per-dollar metrics) - 50%
    2. Calculate priority score (weighted user preferences) - 50%
    3. Final score = (Spreadsheet Score × 0.5) + (Priority Score × 0.5)
    4. Return final recommendation percentage (LOWER IS BETTER)
    """
    try:
        # Step 1: Calculate spreadsheet score (0-100, lower is better)
        spreadsheet_score = calculate_spreadsheet_score(aircraft, user_inputs)
        
        # Step 2: Calculate priority score (0-100, lower is better)
        priority_score = calculate_priority_score(aircraft, priorities)
        
        # Step 3: ENFORCED 50/50 weighting - NO averaging with all-around score
        final_score = (spreadsheet_score * 0.5) + (priority_score * 0.5)
        final_score = max(0, min(100, final_score))
        
        # Get all-around/$ for reference but don't include in final score
        all_around_dollar = aircraft.get('best_all_around_dollar', 0)
        all_around_percentage = (all_around_dollar * 10) if all_around_dollar > 0 else 0
        all_around_percentage = max(0, min(100, all_around_percentage))
        
        return {
            'final_score': final_score,
            'spreadsheet_score': spreadsheet_score,
            'priority_score': priority_score,
            'spreadsheet_weight': 50.0,
            'priority_weight': 50.0,
            'all_around_score': all_around_percentage,  # For reference only
            'breakdown': {
                'calculation': f"({spreadsheet_score:.1f} × 0.5) + ({priority_score:.1f} × 0.5) = {final_score:.1f}",
                'spreadsheet_components': get_spreadsheet_breakdown(aircraft),
                'priority_components': get_priority_breakdown(aircraft, priorities),
                'all_around_value': all_around_dollar,
                'scoring_method': 'Strict 50/50 weighting between spreadsheet and priority scores'
            }
        }
        
    except Exception as e:
        print(f"Error calculating final recommendation score: {e}")
        return {
            'final_score': 100,
            'spreadsheet_score': 100,
            'priority_score': 100,
            'combined_score': 100,
            'all_around_score': 100,
            'breakdown': {}
        }

def get_spreadsheet_breakdown(aircraft):
    """Get detailed breakdown of spreadsheet metrics"""
    return {
        'speed_per_dollar': aircraft.get('normalized_speed_dollar', 0),
        'range_per_dollar': aircraft.get('normalized_range_dollar', 0),
        'performance_per_dollar': aircraft.get('normalized_performance_dollar', 0),
        'efficiency_per_dollar': aircraft.get('normalized_efficiency_dollar', 0),
        'all_around_per_dollar': aircraft.get('best_all_around_dollar', 0)
    }

def get_priority_breakdown(aircraft, priorities):
    """Get detailed breakdown of priority scoring"""
    breakdown = {}
    for metric_key, weight in priorities.items():
        aircraft_value = aircraft.get(metric_key, 0)
        normalized_score = normalize_metric_to_percentage(metric_key, aircraft_value)
        breakdown[metric_key] = {
            'raw_value': aircraft_value,
            'normalized_score': normalized_score,
            'weight': weight,
            'weighted_score': normalized_score * weight
        }
    return breakdown

def calculate_mission_fit_score(aircraft, user_inputs, mission_profile):
    """Calculate how well aircraft fits mission requirements"""
    try:
        score = 100
        
        # Check range requirements
        required_range = user_inputs.get('range_requirement', 0)
        if required_range and aircraft.get('range', 0) < required_range:
            score -= 30  # Major penalty for insufficient range
        
        # Check passenger requirements
        required_passengers = user_inputs.get('passengers', 0)
        if required_passengers and aircraft.get('passengers', 0) < required_passengers:
            score -= 25  # Major penalty for insufficient capacity
        
        # Check budget constraints
        budget = user_inputs.get('budget', 0)
        if budget and aircraft.get('price', 0) > budget:
            score -= 40  # Major penalty for over budget
        
        # Check runway requirements
        runway_available = user_inputs.get('runway_length', 0)
        runway_required = aircraft.get('runway_length', 0)
        if runway_available and runway_required and runway_required > runway_available:
            score -= 20  # Penalty for runway incompatibility
        
        return max(0, score)
        
    except Exception as e:
        print(f"Error calculating mission fit score: {e}")
        return 50

def calculate_value_performance_score(aircraft):
    """Calculate value performance based on spreadsheet metrics"""
    try:
                # Use the comprehensive value metrics from spreadsheet
        value_metrics = [
            aircraft.get('best_speed_dollar', 0),
            aircraft.get('best_range_dollar', 0),
            aircraft.get('best_performance_dollar', 0),
            aircraft.get('best_efficiency_dollar', 0),
            aircraft.get('best_all_around_dollar', 0)
        ]
        
        # Normalize and average
        normalized_values = []
        for metric in value_metrics:
            if metric and metric > 0:
                normalized_values.append(min(100, metric * 5))  # Scale factor
        
        score = sum(normalized_values) / len(normalized_values) if normalized_values else 50
        return max(0, min(100, score))
        
    except Exception as e:
        print(f"Error calculating value performance score: {e}")
        return 100

def calculate_efficiency_score(aircraft, user_inputs):
    """Calculate operational efficiency score"""
    try:
        efficiency_factors = []
        
        # Operating cost efficiency
        hourly_cost = aircraft.get('total_hourly_cost', 0)
        if hourly_cost:
            # Lower cost per seat is better
            passengers = aircraft.get('passengers', 1)
            cost_per_seat = hourly_cost / passengers
            efficiency_factors.append(max(0, 100 - (cost_per_seat / 1000)))  # Normalize
        
        # Fuel efficiency (cost per mile)
        cost_per_mile = aircraft.get('cost_per_mile', 0)
        if cost_per_mile:
            efficiency_factors.append(max(0, 100 - cost_per_mile))
        
        # Range efficiency
        range_value = aircraft.get('range', 0)
        price = aircraft.get('price', 1)
        if range_value and price:
            range_efficiency = (range_value / price) * 1000000  # Normalize
            efficiency_factors.append(min(100, range_efficiency))
        
        score = sum(efficiency_factors) / len(efficiency_factors) if efficiency_factors else 50
        return max(0, min(100, score))
        
    except Exception as e:
        print(f"Error calculating efficiency score: {e}")
        return 100

def get_value_metrics(aircraft):
    """Get detailed value metrics for breakdown"""
    return {
        'speed_per_dollar': aircraft.get('best_speed_dollar', 0),
        'range_per_dollar': aircraft.get('best_range_dollar', 0),
        'performance_per_dollar': aircraft.get('best_performance_dollar', 0),
        'efficiency_per_dollar': aircraft.get('best_efficiency_dollar', 0),
        'all_around_value': aircraft.get('best_all_around_dollar', 0)
    }

def get_operational_fit(aircraft, user_inputs):
    """Get operational fit metrics"""
    return {
        'range_adequacy': aircraft.get('range', 0) >= user_inputs.get('range_requirement', 0),
        'passenger_adequacy': aircraft.get('passengers', 0) >= user_inputs.get('passengers', 0),
        'budget_fit': aircraft.get('price', 0) <= user_inputs.get('budget', float('inf')),
        'runway_compatibility': aircraft.get('runway_length', 0) <= user_inputs.get('runway_length', float('inf'))
    }

def get_priority_alignment(aircraft, priorities):
    """Get priority alignment scores"""
    alignment = {}
    for metric, weight in priorities.items():
        value = aircraft.get(metric, 0)
        alignment[metric] = {
            'value': value,
            'weight': weight,
            'normalized_score': calculate_priority_score(aircraft, {metric: weight})
        }
    return alignment

def generate_recommendation_reason(aircraft, user_inputs, mission_score, value_score, efficiency_score):
    """Generate explanation for recommendation"""
    reasons = []
    
    if mission_score >= 80:
        reasons.append("Excellent mission fit")
    elif mission_score >= 60:
        reasons.append("Good mission compatibility")
    
    if value_score >= 80:
        reasons.append("Outstanding value for money")
    elif value_score >= 60:
        reasons.append("Good performance per dollar")
    
    if efficiency_score >= 80:
        reasons.append("Highly efficient operations")
    elif efficiency_score >= 60:
        reasons.append("Reasonable operating costs")
    
    if not reasons:
        reasons.append("Meets basic requirements")
    
    return "; ".join(reasons)

def categorize_aircraft(aircraft):
    """Categorize aircraft based on various attributes"""
    price = aircraft.get('price', 0)
    passengers = aircraft.get('passengers', 0)
    manufacturer = aircraft.get('manufacturer', '').lower()
    model = aircraft.get('model', '').lower()
    multi_engine = aircraft.get('multi_engine', '').lower()
    
    # Light Aircraft (under $10M, typically 4-8 passengers)
    if price < 10000000 or passengers <= 8:
        if 'turboprop' in model or 'prop' in model or multi_engine == 'no':
            return 'Turboprop'
        return 'Light Jet'
    
    # Midsize Aircraft ($10M-$40M, typically 8-12 passengers)
    elif price < 40000000 or passengers <= 12:
        return 'Midsize Jet'
    
    # Heavy Aircraft (over $40M or more than 12 passengers)
    else:
        return 'Heavy Jet'

def get_current_user_info():
    """Get current user information for templates (cookie session, then Flask session)."""
    user = get_current_user_from_request()
    if not user:
        return None
    for key in ('created_at', 'updated_at'):
        val = user.get(key)
        if val is not None and not isinstance(val, str):
            user[key] = val.isoformat() if hasattr(val, 'isoformat') else str(val)
    user['subscription'] = get_user_subscription(user['id'])
    return user

# Setup Jinja globals now that get_current_user_info is defined
def setup_jinja_globals():
    """Setup Jinja2 global functions"""
    app.jinja_env.globals.update(get_current_user_info=get_current_user_info)

# Call setup immediately
setup_jinja_globals()

def _safe_next(target):
    """Only allow same-site relative redirects."""
    if not target or not isinstance(target, str):
        return None
    if not target.startswith('/') or target.startswith('//') or '\\' in target:
        return None
    return target


# Authentication routes (HTML form posts; also set jet_session cookie)
@app.route('/login', methods=['GET', 'POST'])
def login():
    """User login page"""
    if request.method == 'POST':
        if _auth_rate_limited():
            flash('Too many attempts. Wait a minute and try again.', 'error')
            return render_template('auth/login.html'), 429
        email = (request.form.get('email') or '').strip().lower()
        password = request.form.get('password') or ''
        user = get_user_by_email(email)
        if user and password and check_password_hash(user['password_hash'], password):
            user_id = int(user['id'])
            session['user_id'] = user_id
            token = _start_jet_session(user_id)
            _maybe_promote_admin(user_id, email)
            flash('Successfully logged in!', 'success')
            next_page = _safe_next(request.args.get('next')) or url_for('dashboard')
            resp = redirect(next_page)
            _set_jet_session_cookie(resp, token)
            return resp
        flash('Invalid email or password', 'error')
    return render_template('auth/login.html')


def _register_page(**extra):
    return render_template('auth/register.html')


@app.route('/register', methods=['GET', 'POST'])
def register():
    """User registration page"""
    if request.method == 'POST':
        if _auth_rate_limited():
            flash('Too many attempts. Wait a minute and try again.', 'error')
            return _register_page(), 429
        email = (request.form.get('email') or '').strip().lower()
        password = request.form.get('password') or ''
        first_name = request.form.get('first_name')
        last_name = request.form.get('last_name')
        company = request.form.get('company')
        phone = request.form.get('phone')
        profile_role = request.form.get('profile_role')
        if (profile_role or '').strip().lower() == 'broker':
            profile_role = 'buyer'
        profile_city = (request.form.get('profile_city') or '').strip()
        profile_state = (request.form.get('profile_state') or '').strip()
        profile_location = (request.form.get('profile_location') or '').strip()
        if profile_city or profile_state:
            profile_location = ', '.join(part for part in (profile_city, profile_state) if part)

        if not email or not password:
            flash('Email and password are required', 'error')
            return _register_page()
        elif get_user_by_email(email):
            flash('Email already registered', 'error')
        else:
            user_id = create_user(email, password, first_name, last_name, company, phone,
                profile_role=profile_role, profile_location=profile_location)
            if user_id is not None:
                user_id_int = cast(int, user_id)
                session['user_id'] = user_id_int
                token = _start_jet_session(user_id_int)
                _maybe_promote_admin(user_id_int, email)
                flash('Account created successfully!', 'success')
                resp = redirect(url_for('dashboard'))
                _set_jet_session_cookie(resp, token)
                return resp
            else:
                flash('Error creating account', 'error')
    return _register_page()


def _csrf_token() -> str:
    token = session.get('_csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['_csrf_token'] = token
    return str(token)


def _csrf_matches() -> bool:
    sent = request.form.get('csrf_token') or request.headers.get('X-CSRF-Token') or ''
    expected = session.get('_csrf_token') or ''
    if not sent or not expected:
        return False
    return secrets.compare_digest(str(expected), str(sent))


def _billing_request_ok() -> bool:
    """Same-site billing changes must carry the session token. A cross-site Origin is refused."""
    origin = (request.headers.get('Origin') or '').rstrip('/')
    if not origin:
        return True
    if origin != request.host_url.rstrip('/'):
        return False
    return _csrf_matches()


@app.context_processor
def _inject_csrf():
    return {
        'csrf_token': _csrf_token,
        'public_base': _public_base(),
        'google_site_verification': _google_site_verification(),
    }


@app.route('/logout', methods=['GET', 'POST'])
def logout():
    """Log out only from a same-session POST. A plain GET cannot clear the cookie."""
    if request.method != 'POST' or not _csrf_matches():
        return render_template('logout_confirm.html'), (200 if request.method == 'GET' else 400)
    token = request.cookies.get(JET_SESSION_COOKIE)
    if token:
        try:
            db_module.delete_user_session_token(token)
        except Exception:
            logger.exception("Failed to delete session token on logout")
    session.clear()
    flash('Successfully logged out', 'success')
    resp = redirect(url_for('home'))
    _clear_jet_session_cookie(resp)
    return resp


# =============================================================================
# Google OAuth login ("Continue with Google").
# Active only when GOOGLE_CLIENT_ID + GOOGLE_CLIENT_SECRET are set.
# Creates (or links by email) a normal user account, then issues the same
# jet_session cookie as password login.
# =============================================================================
GOOGLE_CLIENT_ID = os.environ.get('GOOGLE_CLIENT_ID')
GOOGLE_CLIENT_SECRET = os.environ.get('GOOGLE_CLIENT_SECRET')
_google_oauth = None
if GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET:
    try:
        from authlib.integrations.flask_client import OAuth  # type: ignore[import-not-found]
        _oauth_registry = OAuth(app)
        _google_oauth = _oauth_registry.register(
            name='google',
            client_id=GOOGLE_CLIENT_ID,
            client_secret=GOOGLE_CLIENT_SECRET,
            server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
            client_kwargs={'scope': 'openid email profile'},
        )
    except ImportError:
        logger.warning("Authlib not installed; Google login disabled. Add 'Authlib' to requirements.txt.")
app.jinja_env.globals.update(google_login_enabled=bool(_google_oauth))


@app.route('/auth/google')
def auth_google():
    """Kick off the Google OAuth flow."""
    if not _google_oauth:
        flash('Google login is not configured yet.', 'error')
        return redirect(url_for('login'))
    redirect_uri = url_for('auth_google_callback', _external=True, _scheme='https' if _PRODUCTION else 'http')
    return _google_oauth.authorize_redirect(redirect_uri)


@app.route('/auth/google/callback')
def auth_google_callback():
    """Google redirects here. Find-or-create the user, then start a session."""
    if not _google_oauth:
        return redirect(url_for('login'))
    try:
        token = _google_oauth.authorize_access_token()
        info = token.get('userinfo') or {}
        email = (info.get('email') or '').strip().lower()
        if not email:
            flash('Google did not return an email address.', 'error')
            return redirect(url_for('login'))
        user = get_user_by_email(email)
        if user:
            user_id = int(user['id'])
        else:
            # New account via Google: random password (they can set one via reset later)
            user_id = cast(int, create_user(
                email, secrets.token_hex(32),
                info.get('given_name'), info.get('family_name'),
            ))
        session['user_id'] = user_id
        jet_token = _start_jet_session(user_id)
        _maybe_promote_admin(user_id, email)
        flash('Signed in with Google!', 'success')
        resp = redirect(url_for('dashboard'))
        _set_jet_session_cookie(resp, jet_token)
        return resp
    except Exception:
        logger.exception('Google OAuth callback failed')
        flash('Google sign-in failed. Please try again or use email/password.', 'error')
        return redirect(url_for('login'))


# =============================================================================
# Password reset (forgot password) flow.
# Email provider configured via email_service.py (Resend or SMTP).
# =============================================================================
import email_service as _email  # type: ignore[import-not-found]  # local module

RESET_TOKEN_HOURS = 2


@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    """Request a password reset link by email."""
    sent = False
    if request.method == 'POST':
        if _auth_rate_limited():
            flash('Too many requests. Please wait a minute and try again.', 'error')
            return render_template('auth/forgot_password.html', sent=False)
        email = (request.form.get('email') or '').strip().lower()
        user = get_user_by_email(email) if email else None
        # Always claim success so the form can't be used to probe which emails exist.
        sent = True
        if user:
            token = secrets.token_urlsafe(48)
            db_module.create_password_reset_token(
                int(user['id']), token,
                datetime.utcnow() + timedelta(hours=RESET_TOKEN_HOURS),
            )
            reset_url = url_for('reset_password', token=token, _external=True,
                                _scheme='https' if _PRODUCTION else 'http')
            ok = _email.send_email(
                email,
                'Reset your JetSchool password',
                f'<p>Click the link below to reset your password. It expires in {RESET_TOKEN_HOURS} hours.</p>'
                f'<p><a href="{reset_url}">{reset_url}</a></p>'
                f'<p>If you did not request this, you can ignore this email.</p>',
                text=f'Reset your password (expires in {RESET_TOKEN_HOURS}h): {reset_url}',
            )
            if not ok and not _email.is_configured():
                logger.warning('Password reset link (email not configured): %s', reset_url)
    return render_template('auth/forgot_password.html', sent=sent)


@app.route('/reset-password/<token>', methods=['GET', 'POST'])
def reset_password(token):
    """Set a new password using a valid reset token."""
    row = db_module.get_valid_reset_token(token)
    if not row:
        flash('This reset link is invalid or has expired. Please request a new one.', 'error')
        return redirect(url_for('forgot_password'))
    if request.method == 'POST':
        pw = request.form.get('password') or ''
        confirm = request.form.get('confirm_password') or ''
        if len(pw) < 8:
            flash('Password must be at least 8 characters.', 'error')
        elif pw != confirm:
            flash('Passwords do not match.', 'error')
        else:
            uid = db_module.use_reset_token_and_set_password(token, generate_password_hash(pw))
            if uid:
                flash('Password updated. Please log in.', 'success')
                return redirect(url_for('login'))
            flash('Could not reset password. The link may have already been used.', 'error')
            return redirect(url_for('forgot_password'))
    return render_template('auth/reset_password.html', token=token)


# =============================================================================
# Legal pages (required for Google OAuth consent screen approval).
# =============================================================================
@app.route('/privacy')
def privacy():
    return render_template('legal/privacy.html')


@app.route('/terms')
def terms():
    return render_template('legal/terms.html')


@app.route('/refunds')
def refunds():
    return render_template('legal/refunds.html')


def _account_export(user):
    """A copy of this account for the person who owns it. No password hash."""
    person = _user_public_dict(user)
    hidden = {'password_hash', 'verification_documents', 'subscription'}
    info = {key: value for key, value in person.items() if key not in hidden}
    listings = db_module.get_listings_by_user_id(user['id']) or []
    return {
        'account': info,
        'listings': [
            {
                'id': row.get('id'),
                'title': row.get('title'),
                'status': row.get('status'),
                'market': row.get('market'),
                'location': row.get('location'),
            }
            for row in listings
        ],
    }


@app.route('/settings', methods=['GET', 'POST'])
@login_required
def account_settings():
    """Password, email choices, and privacy controls for this account."""
    user = get_current_user_info()
    message = None
    error = None
    if request.method == 'POST':
        if not _csrf_matches():
            error = 'That form expired. Submit it again.'
        elif request.form.get('action') == 'password':
            current = request.form.get('current_password') or ''
            new_password = request.form.get('new_password') or ''
            confirm = request.form.get('confirm_password') or ''
            stored = get_user_by_id(user['id']) or {}
            if not check_password_hash(stored.get('password_hash') or '', current):
                error = 'The current password is not right.'
            elif len(new_password) < 8:
                error = 'The new password needs at least 8 characters.'
            elif new_password != confirm:
                error = 'The new passwords do not match.'
            elif not db_module.set_user_password(user['id'], generate_password_hash(new_password)):
                error = 'The password could not be changed.'
            else:
                message = 'Password updated.'
        elif request.form.get('action') == 'email':
            opted_in = '1' in request.form.getlist('email_opt_in')
            db_module.set_email_opt_in(user['id'], opted_in)
            user = get_current_user_info()
            message = 'Email preference saved.'
    return render_template('settings.html', user=user, settings_message=message, settings_error=error)


@app.route('/settings/download')
@login_required
def account_download():
    """Give the account owner a copy of the information JetSchool stores about them."""
    user = get_current_user_from_request()
    response = jsonify(_account_export(user))
    response.headers['Content-Disposition'] = 'attachment; filename="jetschool-account.json"'
    return response


@app.route('/contact')
def contact():
    return render_template('contact.html')


def _looks_like_email(value: str) -> bool:
    if not value or len(value) > 254 or '@' not in value or ' ' in value:
        return False
    local, _, domain = value.partition('@')
    return bool(local) and '.' in domain and len(domain) > 2


@app.route('/api/contact', methods=['POST'])
def api_contact():
    """Save a public contact-card message and alert every admin."""
    if _auth_rate_limited():
        return jsonify({'error': 'rate_limited'}), 429
    if not _csrf_matches():
        return jsonify({'error': 'csrf'}), 403
    data = request.get_json(silent=True) or {}
    if (data.get('company_url') or '').strip():
        return jsonify({'ok': True})
    name = ' '.join(str(data.get('name') or '').split())[:120]
    email = str(data.get('email') or '').strip().lower()[:254]
    phone = ' '.join(str(data.get('phone') or '').split())[:40]
    message = str(data.get('message') or '').strip()[:4000]
    if len(name) < 2 or not _looks_like_email(email) or len(message) < 10:
        return jsonify({'error': 'Please enter your name, a valid email, and a message.'}), 400
    try:
        db_module.create_contact_message(name, email, phone, message)
        body = f'{email}' + (f'\n{phone}' if phone else '') + f'\n\n{message}'
        for admin_id in db_module.list_admin_user_ids():
            db_module.create_notification(admin_id, 'contact', f'Contact from {name}', body, '/admin#alerts')
    except Exception:
        logger.exception('contact message failed')
        return jsonify({'error': 'Could not send that message.'}), 500
    return jsonify({'ok': True})


_INQUIRY_LABELS = {
    'charter': 'Charter inquiry',
    'purchase': 'Listing inquiry',
    'advising': 'Advising call',
    'seller': 'Seller inquiry',
}


def _inquiry_alert_text(row):
    """The same details an admin reads for a contact message."""
    lines = []
    aircraft = str(row.get('aircraft_name') or '').strip()
    if aircraft:
        lines.append(aircraft)
    route = ' → '.join(part for part in (
        str(row.get('departure_airport') or '').strip(),
        str(row.get('arrival_airport') or '').strip(),
    ) if part)
    route_notes = str(row.get('route_notes') or '').strip()
    if route_notes:
        lines.append(route_notes)
    elif route:
        lines.append(route)
    departure = ' '.join(part for part in (
        str(row.get('departure_date') or '').strip(),
        str(row.get('departure_time') or '').strip(),
    ) if part)
    if departure:
        lines.append(departure)
    return_date = str(row.get('return_date') or '').strip()
    if return_date:
        lines.append('Return ' + return_date)
    if row.get('passengers'):
        lines.append(f"{row['passengers']} passengers")
    if row.get('estimated_price'):
        lines.append(f"Estimate ${float(row['estimated_price']):,.0f}")
    for key in ('timeline', 'budget', 'preferred_time', 'mission', 'notes'):
        value = str(row.get(key) or '').strip()
        if value:
            lines.append(value)
    return '\n'.join(lines) or 'Inquiry received.'


def _admin_alert_rows():
    """Contact messages and every inquiry, newest first, in one admin inbox."""
    rows = []
    for message in db_module.list_contact_messages():
        rows.append({
            'id': message.get('id'),
            'name': message.get('name') or '',
            'email': message.get('email') or '',
            'phone': message.get('phone') or '',
            'message': message.get('message') or '',
            'created_at': message.get('created_at') or '',
            'kind': 'contact',
            'label': 'Message',
        })
    for inquiry in db_module.list_advisory_inquiries():
        rows.append({
            'id': inquiry.get('id'),
            'name': inquiry.get('name') or '',
            'email': inquiry.get('email') or '',
            'phone': inquiry.get('phone') or '',
            'message': _inquiry_alert_text(inquiry),
            'created_at': inquiry.get('created_at') or '',
            'kind': inquiry.get('inquiry_type') or 'inquiry',
            'label': _INQUIRY_LABELS.get(inquiry.get('inquiry_type'), 'Inquiry'),
        })
    rows.sort(key=lambda row: row.get('created_at') or '', reverse=True)
    return rows[:100]


@app.route('/api/admin/contacts')
@require_admin
def api_admin_contacts():
    try:
        return jsonify({'messages': _admin_alert_rows()})
    except Exception:
        logger.exception('api_admin_contacts failed')
        return jsonify({'error': 'server_error'}), 500


@app.route('/api/admin/alerts/<kind>/<int:alert_id>', methods=['DELETE'])
@require_admin
def api_admin_alert_delete(kind, alert_id):
    """Remove one contact message or inquiry from the admin Alerts tab."""
    if not _billing_request_ok():
        return jsonify({'error': 'forbidden', 'message': 'Reload the page and try again.'}), 403
    if kind == 'contact':
        removed = db_module.delete_contact_message(alert_id)
    else:
        removed = db_module.delete_advisory_inquiry(alert_id)
    if not removed:
        return jsonify({'error': 'not_found'}), 404
    return jsonify({'ok': True})


@app.route('/api/admin/alerts', methods=['DELETE'])
@require_admin
def api_admin_alerts_clear():
    """Remove every contact message and inquiry from the admin Alerts tab."""
    if not _billing_request_ok():
        return jsonify({'error': 'forbidden', 'message': 'Reload the page and try again.'}), 403
    db_module.delete_all_admin_alerts()
    return jsonify({'ok': True})


_SITEMAP_PAGES = ('/', '/aircraft', '/charter', '/about', '/privacy', '/terms', '/refunds', '/contact', '/aircraft-for-sale')
_ROBOTS_PRIVATE = (
    '/admin', '/api/', '/dashboard', '/profile', '/my-listings', '/create-listing',
    '/seller', '/off-market', '/brokers', '/logout', '/login', '/register',
    '/forgot-password', '/reset-password',
)


def _sitemap_day(value):
    """YYYY-MM-DD for a sitemap lastmod, or nothing."""
    if value is None:
        return ''
    if hasattr(value, 'strftime'):
        try:
            return value.strftime('%Y-%m-%d')
        except Exception:
            return ''
    text = str(value).strip()
    if len(text) >= 10 and text[4] == '-' and text[7] == '-':
        return text[:10]
    return ''


def _public_person_id(user_id):
    """The profile URL Google should keep. A team member points at the brokerage."""
    try:
        user_id = int(user_id)
    except (TypeError, ValueError):
        return None
    team = db_module.user_on_active_team(user_id)
    main_id = team.get('admin_user_id') if team else None
    if main_id:
        return int(main_id)
    return user_id


def _person_has_public_listing(user_id):
    for row in db_module.get_active_user_listings():
        if sections_module.normalize_market(row.get('market')) != 'public':
            continue
        if row.get('paused'):
            continue
        try:
            if int(row.get('user_id') or 0) == int(user_id):
                return True
        except (TypeError, ValueError):
            continue
    return False


def _profile_is_indexable(person):
    """Approved brokerages and sellers with a live public listing. Empty accounts stay out."""
    if not person or person.get('is_suspended'):
        return False
    user_id = person.get('id')
    if person.get('broker_application_status') == 'approved':
        return _public_person_id(user_id) == int(user_id)
    return _person_has_public_listing(user_id)


def _public_profile_seo(person):
    from urllib.parse import quote
    name = ' '.join(part for part in (person.get('first_name'), person.get('last_name')) if part).strip() or 'Profile'
    place = ' '.join(str(person.get('profile_location') or '').split())
    broker = person.get('broker_application_status') == 'approved' and _public_person_id(person.get('id')) == int(person['id'])
    selling = _person_has_public_listing(person.get('id'))
    if broker:
        description = f'{name} is an aircraft broker on JetSchool.'
        title = f'{name}, Aircraft Broker'
    elif selling:
        description = f'{name} lists aircraft for sale on JetSchool.'
        title = name
    else:
        description = f'{name} on JetSchool.'
        title = name
    if place:
        description += f' Based in {place}.'
    specialties = ' '.join(str(person.get('broker_specialties') or '').split())
    if broker and specialties and len(specialties) <= 80:
        description += f' Aircraft: {specialties}.'
    description = description[:180]
    base = _public_base()
    canonical = f"{base}/people/{int(person['id'])}"
    photo = ' '.join(str(person.get('profile_photo_url') or '').split())
    if photo.startswith('http://') or photo.startswith('https://'):
        image = photo
    elif photo.startswith('/'):
        image = base + photo
    elif photo:
        image = base + '/' + quote(photo)
    else:
        image = base + '/static/images/jetschool-logo8.png'
    schema = {
        '@context': 'https://schema.org',
        '@type': 'ProfilePage',
        'name': f'Jetschool: {title}',
        'url': canonical,
        'description': description,
        'mainEntity': {
            '@type': 'Person',
            'name': name,
            'url': canonical,
        },
    }
    if broker:
        schema['mainEntity']['jobTitle'] = 'Aircraft broker'
    if image:
        schema['mainEntity']['image'] = image
    return {
        'title': title,
        'description': description,
        'canonical': canonical,
        'noindex': not _profile_is_indexable(person),
        'image': image,
        'schema': schema,
    }


def _sale_name(name):
    """Readable name. All-caps words become title case. A model code keeps its digits."""
    name = ' '.join(str(name or '').split())
    if not name.isupper():
        return name
    words = []
    for word in name.split(' '):
        short = len(word) <= 2 and word.isalpha()
        words.append(word if any(ch.isdigit() for ch in word) or short else word.title())
    return ' '.join(words)


def _sale_model(maker, model):
    """The catalog model Google can rank. A blank model has no page."""
    model = _sale_name(model)
    maker = _sale_name(maker)
    if not model:
        return '', ''
    if maker and not model.lower().startswith(maker.lower()):
        label = f'{maker} {model}'
    else:
        label = model
    return label, _sale_slug(label)


def _sale_slug(name):
    """A stable URL piece. Empty when the name is blank."""
    parts = []
    for ch in str(name or '').strip().lower():
        parts.append(ch if ch.isalnum() else '-')
    slug = ''.join(parts)
    while '--' in slug:
        slug = slug.replace('--', '-')
    return slug.strip('-')


def _sale_place(city, state):
    """A city label and URL slug. A blank city has no page. A two-letter state stays uppercase."""
    city = ' '.join(str(city or '').split())
    state = ' '.join(str(state or '').split())
    if not city:
        return '', ''
    city_label = city.title() if city.isupper() else city
    if len(state) == 2:
        state_label = state.upper()
    elif state.isupper():
        state_label = state.title()
    else:
        state_label = state
    label = ', '.join(part for part in (city_label, state_label) if part)
    slug = _sale_slug(city_label)
    if state_label:
        slug = f'{slug}-{_sale_slug(state_label)}'
    return label, slug


def _public_sale_rows():
    """Approved public aircraft that are for sale. Wanted and off-market rows stay out."""
    profiles = {item.get('id'): item for item in db_module.get_all_aircraft_profiles()}
    rows = []
    for row in db_module.get_active_user_listings():
        if sections_module.normalize_market(row.get('market')) != 'public' or row.get('paused'):
            continue
        if str(row.get('listing_intent') or 'sale').strip().lower() == 'wanted':
            continue
        profile = profiles.get(row.get('profile_id')) or {}
        maker = _sale_name(profile.get('manufacturer') or row.get('manufacturer'))
        model_name, model_slug = _sale_model(maker, profile.get('aircraft_name') or profile.get('name'))
        title = _listing_title(
            row.get('year'),
            profile.get('aircraft_name') or profile.get('name'),
            row.get('title'),
            maker,
        )
        place_name, place_slug = _sale_place(row.get('city'), row.get('state'))
        place = place_name or ' '.join(str(row.get('location') or '').split())
        try:
            price = float(row.get('price') or 0)
        except (TypeError, ValueError):
            price = 0
        image = ''
        for url in str(row.get('images') or '').split(','):
            url = url.strip()
            if url:
                image = url
                break
        rows.append({
            'id': int(row['id']),
            'title': title,
            'manufacturer': maker,
            'slug': _sale_slug(maker),
            'model_name': model_name,
            'model_slug': model_slug,
            'place': place,
            'place_name': place_name,
            'place_slug': place_slug,
            'price_text': f'${price:,.0f}' if price > 0 else '',
            'image': image,
            'updated': _sitemap_day(row.get('updated_at') or row.get('created_at')),
        })
    rows.sort(key=lambda item: item['title'].lower())
    return rows


def _sale_makers(rows):
    seen = set()
    makers = []
    for row in rows:
        if not row.get('slug') or row['slug'] in seen:
            continue
        seen.add(row['slug'])
        makers.append({'name': row['manufacturer'], 'slug': row['slug']})
    makers.sort(key=lambda item: item['name'].lower())
    return makers


def _sale_places(rows):
    seen = set()
    places = []
    for row in rows:
        if not row.get('place_slug') or row['place_slug'] in seen:
            continue
        seen.add(row['place_slug'])
        places.append({'name': row['place_name'], 'slug': row['place_slug']})
    places.sort(key=lambda item: item['name'].lower())
    return places


def _sale_models(rows):
    seen = set()
    models = []
    for row in rows:
        if not row.get('model_slug') or row['model_slug'] in seen:
            continue
        seen.add(row['model_slug'])
        models.append({'name': row['model_name'], 'slug': row['model_slug']})
    models.sort(key=lambda item: item['name'].lower())
    return models


def _sitemap_entries():
    """Public URLs worth submitting. Private accounts and off-market listings stay out."""
    base = _public_base()
    entries = []
    for path in _SITEMAP_PAGES:
        loc = base + '/' if path == '/' else base + path
        entries.append((loc, ''))
    seen_models = set()
    for row in get_unified_aircraft_data():
        model_slug = advisory.slug_for(row)
        if not model_slug or model_slug in seen_models:
            continue
        seen_models.add(model_slug)
        entries.append((f'{base}/aircraft/{model_slug}', ''))
    sale_rows = _public_sale_rows()
    if sale_rows:
        by_slug = {}
        for row in sale_rows:
            if not row['slug']:
                continue
            if row['updated'] > by_slug.get(row['slug'], ''):
                by_slug[row['slug']] = row['updated']
        for slug, day in sorted(by_slug.items()):
            entries.append((f'{base}/aircraft-for-sale/{slug}', day))
        by_place = {}
        for row in sale_rows:
            if not row['place_slug']:
                continue
            if row['updated'] > by_place.get(row['place_slug'], ''):
                by_place[row['place_slug']] = row['updated']
        for slug, day in sorted(by_place.items()):
            entries.append((f'{base}/aircraft-for-sale/in/{slug}', day))
        by_model = {}
        for row in sale_rows:
            if not row['model_slug']:
                continue
            if row['updated'] > by_model.get(row['model_slug'], ''):
                by_model[row['model_slug']] = row['updated']
        for slug, day in sorted(by_model.items()):
            entries.append((f'{base}/aircraft-for-sale/model/{slug}', day))
    people = set()
    for row in db_module.get_active_user_listings():
        if sections_module.normalize_market(row.get('market')) != 'public' or row.get('paused'):
            continue
        listing_id = int(row['id'])
        entries.append((f'{base}/listing/{listing_id}', _sitemap_day(row.get('updated_at') or row.get('created_at'))))
        person_id = _public_person_id(row.get('user_id'))
        if person_id:
            people.add(person_id)
    for broker in db_module.list_approved_brokers():
        person_id = _public_person_id(broker.get('id'))
        if person_id:
            people.add(person_id)
    for person_id in sorted(people):
        person = db_module.get_user_by_id(person_id)
        if not _profile_is_indexable(person):
            continue
        entries.append((
            f'{base}/people/{person_id}',
            _sitemap_day((person or {}).get('updated_at')),
        ))
    return entries


@app.route('/favicon.ico')
def favicon():
    """Root icon Googlebot requests even before it reads the HTML links."""
    return send_from_directory(app.static_folder, 'favicon.ico', mimetype='image/vnd.microsoft.icon')


@app.route('/robots.txt')
def robots_txt():
    base = _public_base()
    lines = [
        'User-agent: *',
        'Allow: /favicon.ico',
        'Allow: /static/favicon-48.png',
        'Allow: /static/favicon-192.png',
        'Allow: /',
    ]
    lines.extend(f'Disallow: {path}' for path in _ROBOTS_PRIVATE)
    lines.append(f'Sitemap: {base}/sitemap.xml')
    return Response('\n'.join(lines) + '\n', mimetype='text/plain')


@app.route('/sitemap.xml')
def sitemap_xml():
    """Public pages, live listings, and the people behind them. Off-market rows stay out."""
    body = ['<?xml version="1.0" encoding="UTF-8"?>',
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for loc, day in _sitemap_entries():
        line = f'<url><loc>{html_escape(loc)}</loc>'
        if day:
            line += f'<lastmod>{day}</lastmod>'
        body.append(line + '</url>')
    body.append('</urlset>')
    return Response('\n'.join(body) + '\n', mimetype='application/xml')


def _render_sale_catalog(rows, heading, title, description, canonical, current_slug='', current_place='', current_model=''):
    catalog = _public_sale_rows()
    base = _public_base()
    schema = {
        '@context': 'https://schema.org',
        '@type': 'CollectionPage',
        'name': f'Jetschool: {title}',
        'url': canonical,
        'description': description,
        'isPartOf': {'@type': 'WebSite', 'name': 'Jetschool', 'url': base + '/'},
        'mainEntity': {
            '@type': 'ItemList',
            'numberOfItems': len(rows),
            'itemListElement': [
                {
                    '@type': 'ListItem',
                    'position': index,
                    'url': f"{base}/listing/{row['id']}",
                    'name': row['title'],
                }
                for index, row in enumerate(rows, start=1)
            ],
        },
    }
    return render_template(
        'aircraft_for_sale.html',
        heading=heading,
        seo_title=title,
        seo_description=description[:180],
        seo_canonical=canonical,
        seo_noindex=bool(request.args) or not rows,
        seo_schema=schema,
        rows=rows,
        makers=_sale_makers(catalog),
        places=_sale_places(catalog),
        models=_sale_models(catalog),
        current_slug=current_slug,
        current_place=current_place,
        current_model=current_model,
    )


@app.route('/aircraft-for-sale/model/<slug>')
def aircraft_for_sale_model(slug):
    """Listings of one catalog model. A model with nothing listed returns 404."""
    catalog = _public_sale_rows()
    chosen = next((item for item in _sale_models(catalog) if item['slug'] == slug), None)
    if not chosen:
        return render_template('error.html', error_code=404, message='No aircraft of that model are for sale'), 404
    rows = [row for row in catalog if row['model_slug'] == slug]
    name = chosen['name']
    noun = 'listing' if len(rows) == 1 else 'listings'
    return _render_sale_catalog(
        rows,
        f'{name} for sale',
        f'{name} for Sale',
        (
            f'{name} for sale on JetSchool. {len(rows)} live {noun}. '
            'Open one to see price, range, and the other data.'
        ),
        _public_base() + f'/aircraft-for-sale/model/{slug}',
        current_model=slug,
    )


@app.route('/aircraft-for-sale/in/<slug>')
def aircraft_for_sale_in(slug):
    """Listings in one city. A city with nothing listed returns 404."""
    catalog = _public_sale_rows()
    chosen = next((item for item in _sale_places(catalog) if item['slug'] == slug), None)
    if not chosen:
        return render_template('error.html', error_code=404, message='No aircraft in that city are for sale'), 404
    rows = [row for row in catalog if row['place_slug'] == slug]
    name = chosen['name']
    noun = 'listing' if len(rows) == 1 else 'listings'
    return _render_sale_catalog(
        rows,
        f'Aircraft for sale in {name}',
        f'Aircraft for Sale in {name}',
        (
            f'Aircraft for sale in {name}. {len(rows)} live {noun}. '
            'Open one to see price, range, and the other data.'
        ),
        _public_base() + f'/aircraft-for-sale/in/{slug}',
        current_place=slug,
    )


@app.route('/aircraft-for-sale')
@app.route('/aircraft-for-sale/<slug>')
def aircraft_for_sale(slug=None):
    """One index of live listings, plus a page for each make that has one."""
    rows = _public_sale_rows()
    makers = _sale_makers(rows)
    if slug is not None:
        chosen = next((item for item in makers if item['slug'] == slug), None)
        if not chosen:
            return render_template('error.html', error_code=404, message='No aircraft of that make are for sale'), 404
        rows = [row for row in rows if row['slug'] == slug]
        name = chosen['name']
        noun = 'listing' if len(rows) == 1 else 'listings'
        heading = f'{name} for sale'
        title = f'{name} for Sale'
        description = (
            f'{name} aircraft for sale on JetSchool. {len(rows)} live {noun}. '
            'Open one to see price, range, and the other data.'
        )
        canonical = _public_base() + f'/aircraft-for-sale/{slug}'
        return _render_sale_catalog(
            rows, heading, title, description, canonical, current_slug=slug,
        )
    catalog = get_unified_aircraft_data()
    return render_template(
        'index.html',
        marketplace=True,
        page_title='Aircraft for Sale',
        sheet_scale=_sheet_scale(catalog),
        sheet_fleet=_sheet_fleet(catalog),
        seo_canonical=_public_base() + '/aircraft-for-sale',
        seo_noindex=bool(request.args),
        seo_image=_public_base() + url_for('static', filename='images/jetschool-logo8.png'),
    )


# =============================================================================
# /api/auth/* JSON endpoints (used by SPA-style fetch calls).
# All set/clear the `jet_session` HttpOnly cookie.
# Frontends MUST call these with `credentials: 'include'`.
# =============================================================================

_AUTH_MAX_PER_MIN = 10


def _auth_rate_limited() -> bool:
    """True when this client is over the shared per-minute budget.

    The counter lives in the database, so both Gunicorn workers share it.
    In production the closest proxy hop is used. A caller-supplied first hop is not.
    Local development stays unlimited so a single test process is not locked out.
    """
    if not db_module.is_production():
        return False
    forwarded = request.headers.get('X-Forwarded-For', '')
    parts = [part.strip() for part in forwarded.split(',') if part.strip()]
    if db_module.is_production() and parts:
        ip = parts[-1]
    else:
        ip = request.remote_addr or (parts[0] if parts else 'unknown')
    bucket = hashlib.sha256(ip.encode('utf-8')).hexdigest()
    return db_module.consume_auth_rate(bucket, limit=_AUTH_MAX_PER_MIN, window_seconds=60)


def _save_broker_application_details(user_id, source):
    """Keep aircraft specialty and years in business with a broker application."""
    specialties = (source.get('broker_specialties') or source.get('specialty') or '')
    if not isinstance(specialties, str):
        specialties = str(specialties or '')
    fields = {}
    if specialties.strip():
        fields['broker_specialties'] = specialties.strip()[:500]
    years_raw = source.get('broker_years')
    if years_raw in (None, ''):
        years_raw = source.get('years_in_business')
    if years_raw not in (None, ''):
        try:
            years = int(years_raw)
        except (TypeError, ValueError):
            years = None
        if years is not None and 0 <= years <= 80:
            fields['broker_years'] = years
    if fields:
        db_module.update_user_profile(user_id, fields)


def _user_public_dict(user) -> dict:
    """Strip sensitive fields before returning user JSON to the client."""
    if not user:
        return {}
    out = {k: v for k, v in user.items() if k not in {'password_hash', 'verification_documents', 'stripe_customer_id'}}
    if out.get('created_at') and not isinstance(out['created_at'], str):
        try:
            out['created_at'] = out['created_at'].isoformat()
        except Exception:
            out['created_at'] = str(out['created_at'])
    if out.get('updated_at') and not isinstance(out['updated_at'], str):
        try:
            out['updated_at'] = out['updated_at'].isoformat()
        except Exception:
            out['updated_at'] = str(out['updated_at'])
    return out


@app.route('/api/auth/signup', methods=['POST'])
def api_auth_signup():
    """Create account, hash password, start session, set jet_session cookie."""
    if _auth_rate_limited():
        return jsonify({'error': 'rate_limited'}), 429
    data = request.get_json(silent=True) or {}
    email = (data.get('email') or '').strip().lower()
    password = data.get('password') or ''
    if not email or not password:
        return jsonify({'error': 'missing_fields', 'message': 'email and password are required'}), 400
    if len(password) < 8:
        return jsonify({'error': 'weak_password', 'message': 'Password must be at least 8 characters'}), 400
    if get_user_by_email(email):
        return jsonify({'error': 'email_in_use'}), 400
    try:
        requested_role = (data.get('profile_role') or '').strip().lower()
        user_id = create_user(
            email, password,
            data.get('first_name'), data.get('last_name'),
            data.get('company'), data.get('phone'),
            profile_role='buyer' if requested_role == 'broker' else data.get('profile_role'),
            profile_location=data.get('profile_location'),
        )
    except Exception:
        logger.exception('signup failed')
        return jsonify({'error': 'server_error'}), 500
    if user_id is None:
        return jsonify({'error': 'server_error'}), 500
    user_id = cast(int, user_id)
    _save_broker_application_details(user_id, data)
    session['user_id'] = user_id
    token = _start_jet_session(user_id)
    _maybe_promote_admin(user_id, email)
    user = get_user_by_id(user_id)
    resp = jsonify({
        'ok': True,
        'user': _user_public_dict(user),
        'broker_checkout_required': False,
    })
    _set_jet_session_cookie(resp, token)
    return resp, 201


@app.route('/api/auth/login', methods=['POST'])
def api_auth_login():
    """Verify email+password, start session, set jet_session cookie."""
    if _auth_rate_limited():
        return jsonify({'error': 'rate_limited'}), 429
    data = request.get_json(silent=True) or {}
    email = (data.get('email') or '').strip().lower()
    password = data.get('password') or ''
    if not email or not password:
        return jsonify({'error': 'missing_fields'}), 400
    user = get_user_by_email(email)
    if not user or not check_password_hash(user['password_hash'], password):
        return jsonify({'error': 'invalid_credentials'}), 401
    user_id = int(user['id'])
    session['user_id'] = user_id
    token = _start_jet_session(user_id)
    _maybe_promote_admin(user_id, email)
    resp = jsonify({'ok': True, 'user': _user_public_dict(user)})
    _set_jet_session_cookie(resp, token)
    return resp, 200


@app.route('/api/auth/logout', methods=['POST'])
def api_auth_logout():
    """Delete session row from DB and clear cookie. Cross-site Origin is refused."""
    origin = (request.headers.get('Origin') or '').rstrip('/')
    if origin and origin != request.host_url.rstrip('/'):
        return jsonify({'error': 'csrf'}), 403
    token = request.cookies.get(JET_SESSION_COOKIE)
    if token:
        try:
            db_module.delete_user_session_token(token)
        except Exception:
            logger.exception('logout: failed to delete session row')
    session.clear()
    resp = jsonify({'ok': True})
    _clear_jet_session_cookie(resp)
    return resp, 200


def _subscription_id_from(value):
    if isinstance(value, dict):
        return value.get('id')
    return value if isinstance(value, str) else None


def _cancel_listing_fee(row):
    """Stop this listing's Stripe subscription before the listing leaves the site.

    Returns (True, None) when there is nothing left to bill or Stripe confirmed
    the cancel. Returns (False, message) when Stripe could not be reached or
    refused the cancel. A failure does not archive the listing. Canceling does
    not refund money already collected. Calling it again after a confirmed
    cancel is a no-op.
    """
    if not row:
        return False, 'Listing not found.'
    listing_id = row.get('id')
    stored = db_module.open_listing_subscription(listing_id) or db_module.listing_subscription_by_stripe_id(row.get('stripe_subscription_id'))
    if stored and stored.get('status') == 'canceled':
        return True, None
    subscription_id = (stored or {}).get('stripe_subscription_id') or row.get('stripe_subscription_id')
    paid = row.get('payment_status') in ('paid', 'past_due') or (stored and stored.get('status') in ('active', 'trialing', 'past_due', 'unpaid'))
    if not subscription_id and paid and _stripe_configured():
        subscription_id = _find_listing_subscription_id(row)
    if not subscription_id:
        if paid and _stripe_configured():
            return False, 'This listing is off the site. Its Stripe subscription was not found, so cancellation is not confirmed.'
        if paid and not _stripe_configured():
            return False, 'This listing is off the site. Billing could not be reached, so cancellation is not confirmed.'
        return True, None
    if db_module.find_subscription_by_stripe_id(subscription_id):
        return False, 'That Stripe subscription belongs to a broker account, not this listing. The listing was left up.'
    if not _stripe_configured():
        return False, 'Billing is not available, so this listing was left on the site.'
    try:
        remote = stripe.Subscription.retrieve(subscription_id)
        remote_status = _stripe_field(remote, 'status')
    except Exception as exc:
        if getattr(exc, 'code', None) == 'resource_missing' or 'No such subscription' in str(exc):
            db_module.mark_listing_subscription_canceled(stripe_subscription_id=subscription_id, listing_id=listing_id)
            return True, None
        logger.exception('Could not read listing subscription %s', subscription_id)
        return False, 'This listing is off the site. Stripe could not confirm the cancellation, so billing is not stopped yet.'
    if remote_status == 'canceled':
        db_module.mark_listing_subscription_canceled(stripe_subscription_id=subscription_id, listing_id=listing_id)
        return True, None
    try:
        stripe.Subscription.delete(subscription_id, prorate=False, invoice_now=False)
    except Exception as exc:
        if getattr(exc, 'code', None) == 'resource_missing' or 'No such subscription' in str(exc):
            db_module.mark_listing_subscription_canceled(stripe_subscription_id=subscription_id, listing_id=listing_id)
            return True, None
        logger.exception('Could not cancel listing subscription %s', subscription_id)
        db_module.save_listing_subscription(
            user_id=row.get('user_id'),
            listing_id=listing_id,
            stripe_subscription_id=subscription_id,
            stripe_customer_id=row.get('stripe_customer_id'),
            cancellation_status='cancellation_pending',
            cancellation_reason='stripe_cancel_failed',
            cancellation_requested_at=datetime.utcnow(),
            billing_status='cancellation_pending',
            status=remote_status or 'active',
        )
        return False, 'This listing is off the site. Stripe did not confirm the cancellation, so a future charge is still possible until it does.'
    try:
        db_module.mark_listing_subscription_canceled(stripe_subscription_id=subscription_id, listing_id=listing_id)
    except Exception:
        logger.exception('Stripe canceled %s but the local billing row was not saved', subscription_id)
        return False, 'Stripe accepted the cancellation. The site has not stored that yet, so it will retry. This does not refund a charge already collected.'
    return True, None


def _alert_billing_admins(title, body):
    for admin_id in db_module.list_admin_user_ids():
        person = get_user_by_id(admin_id) or {}
        db_module.notify_user(admin_id, 'billing', title, body, '/admin', person.get('email'))


def _apply_listing_cancellation(row, hide_status, reason, actor_id=None):
    """Hide the listing, then cancel only its subscription. Pending stays pending until Stripe confirms."""
    if not row:
        return {'ok': False, 'error': 'not_found', 'message': 'Listing not found.'}
    listing_id = row.get('id')
    if listing_id and hide_status:
        db_module.hide_listing_for_billing(listing_id, hide_status)
    if hide_status in ('deleted', 'sold'):
        _notify_admins_new_listing(
            listing_id, row.get('title'), row.get('email'),
            market=row.get('market'), kind=hide_status,
        )
    ok, message = _cancel_listing_fee(row)
    stored = db_module.open_listing_subscription(listing_id) or db_module.listing_subscription_by_stripe_id(row.get('stripe_subscription_id'))
    subscription_id = (stored or {}).get('stripe_subscription_id') or row.get('stripe_subscription_id')
    if ok:
        if listing_id:
            db_module.mark_listing_payment_stopped(listing_id)
        db_module.record_billing_audit(
            actor_id, reason, subscription_id, listing_id, row.get('user_id'),
            'Stripe confirmed the cancellation. No refund was created.',
        )
        return {
            'ok': True,
            'billing': 'canceled',
            'message': 'The listing is off the site and future charges for it have stopped. A charge already collected is not refunded.',
        }
    if message and 'broker account' in message:
        return {'ok': False, 'error': 'cancel_failed', 'retry': True, 'message': message}
    db_module.save_listing_subscription(
        user_id=row.get('user_id'),
        listing_id=listing_id,
        stripe_subscription_id=subscription_id,
        stripe_customer_id=row.get('stripe_customer_id') or (stored or {}).get('stripe_customer_id'),
        cancellation_status='cancellation_pending',
        cancellation_reason=reason,
        cancellation_requested_at=datetime.utcnow(),
        billing_status='cancellation_pending',
    )
    _alert_billing_admins(
        'Listing cancellation is not confirmed',
        f'Listing {listing_id} is off the site. Subscription {subscription_id or "unknown"} is not confirmed canceled.',
    )
    db_module.record_billing_audit(
        actor_id, 'cancellation_pending', subscription_id, listing_id, row.get('user_id'), message,
    )
    return {
        'ok': True,
        'billing': 'cancellation_pending',
        'retry': True,
        'message': message or 'The listing is off the site. Stripe has not confirmed the cancellation.',
    }


def _find_listing_subscription_id(row):
    """Last-resort lookup for a listing fee that was paid before the billing table existed."""
    listing_id = str(row.get('id') or '')
    user_id = str(row.get('user_id') or '')
    customer_id = row.get('stripe_customer_id')
    found = []
    try:
        if customer_id:
            sessions = stripe.checkout.Session.list(customer=customer_id, limit=20)
        else:
            sessions = stripe.checkout.Session.list(limit=100, status='complete')
        for sess in sessions.data or []:
            identity = _checkout_identity(sess)
            if str(identity.get('listing_id') or '') != listing_id:
                continue
            if user_id and str(identity.get('user_id') or '') not in ('', user_id):
                continue
            subscription_id = _subscription_id_from(_stripe_field(sess, 'subscription'))
            if subscription_id:
                found.append(subscription_id)
        if customer_id:
            subscriptions = stripe.Subscription.list(customer=customer_id, status='all', limit=20)
            for subscription in subscriptions.data or []:
                meta = _stripe_metadata(subscription)
                if str(meta.get('listing_id') or '') == listing_id and str(meta.get('user_id') or '') in ('', user_id):
                    subscription_id = _stripe_field(subscription, 'id')
                    if subscription_id:
                        found.append(subscription_id)
    except Exception:
        logger.exception('Could not find the Stripe subscription for listing %s', listing_id)
        return None
    for subscription_id in dict.fromkeys(found):
        if not db_module.find_subscription_by_stripe_id(subscription_id):
            return subscription_id
    return None


def _cancel_user_billing(user_id):
    """Stop a broker subscription before the account is deleted.

    A listing fee is canceled in the Customer Portal. This does not cancel it.
    """
    if not _stripe_configured():
        return
    for subscription in db_module.get_user_subscriptions(user_id):
        subscription_id = subscription.get('stripe_subscription_id')
        if not subscription_id:
            continue
        try:
            stripe.Subscription.delete(subscription_id)
        except Exception:
            logger.exception('Could not cancel Stripe subscription %s', subscription_id)


@app.route('/api/account', methods=['DELETE'])
@require_auth
def api_account_delete():
    """Delete the signed-in account, its listings, and its session."""
    user = request.current_user  # type: ignore[attr-defined]
    open_listing_fee = any(
        item.get('status') in db_module.OPEN_LISTING_SUBSCRIPTION_STATUSES
        and not _subscription_canceled_in_portal(item)
        for item in db_module.list_listing_subscriptions(user_id=user['id'])
    )
    if open_listing_fee:
        return jsonify({
            'error': 'cancel_in_portal',
            'message': PORTAL_CANCEL_MESSAGE,
            'portal_url': STRIPE_CUSTOMER_PORTAL_URL,
        }), 409
    _cancel_user_billing(user['id'])
    if not db_module.delete_user_account(user['id']):
        return jsonify({'error': 'not_found'}), 404
    session.clear()
    resp = jsonify({'ok': True})
    _clear_jet_session_cookie(resp)
    return resp, 200


@app.route('/api/auth/me')
def api_auth_me():
    """Return the logged-in user or 401. Used by the dashboard on page load."""
    user = get_current_user_from_request()
    if not user:
        return jsonify({'error': 'not_logged_in'}), 401
    return jsonify({'user': _user_public_dict(user)}), 200


@app.route('/api/profile', methods=['GET', 'PATCH'])
@require_auth
def api_profile():
    """Customer profile. GET returns the account. PATCH updates name, role, location, phone."""
    user = request.current_user  # type: ignore[attr-defined]
    broker_checkout_required = False
    if request.method == 'PATCH':
        data = request.get_json(silent=True) or {}
        for image_key in ('profile_photo_url', 'company_logo_url'):
            raw = data.get(image_key)
            if raw not in (None, '') and db_module.stored_image_url(raw) is None:
                return jsonify({
                    'error': 'image_too_large',
                    'message': 'Use a smaller image.',
                }), 400
        import authz
        city = (data.get('profile_city') or '').strip()
        state = (data.get('profile_state') or '').strip()
        if 'profile_city' in data or 'profile_state' in data:
            data['profile_location'] = ', '.join(part for part in (city, state) if part)
        requested = (data.get('profile_role') or '').strip().lower()
        granted = _broker_seat_granted(user)
        current_role = (user.get('profile_role') or 'other').strip().lower()
        if 'profile_role' in data and (
            (requested == 'broker' and not granted)
            or (current_role == 'broker' and granted and requested != 'broker')
        ):
            data.pop('profile_role', None)
        if 'roles' in data and not granted:
            kept = [role for role in authz.clean_roles(data.get('roles')).split(',') if role and role != 'broker']
            data['roles'] = ','.join(kept)
        db_module.update_user_profile(user['id'], data)
        if 'profile_location' in data:
            _place_approved_broker(user['id'])
        user = get_user_by_id(user['id']) or user
    return jsonify({
        'user': _user_public_dict(user),
        'broker_checkout_required': broker_checkout_required,
    }), 200


def _stripe_field(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


BROKER_FEE_CENTS = 1999
BROKER_FEE_LABEL = '$19.99'
BROKER_PAYMENT_LINK = 'https://buy.stripe.com/7sYbIUgyoesqejI9AVgbm00'
LISTING_PAYMENT_LINK = 'https://buy.stripe.com/eVqdR20zqbge6Rg6oJgbm01'
STRIPE_CUSTOMER_PORTAL_ID = 'bpc_1UXqlP4JhcdqEzFV4F3f4LQq'
STRIPE_CUSTOMER_PORTAL_URL = 'https://billing.stripe.com/p/login/7sYbIUgyoesqejI9AVgbm00'
PORTAL_CANCEL_MESSAGE = 'Cancel this subscription in Manage payment first. Then you can remove the listing.'


def _portal_configuration_id():
    """The Customer Portal configuration. An env value wins when it is a real portal id."""
    configured = (os.environ.get('STRIPE_PORTAL_CONFIGURATION_ID') or '').strip()
    if configured.startswith('bpc_'):
        return configured
    return STRIPE_CUSTOMER_PORTAL_ID


def _subscription_canceled_in_portal(stored):
    """True after the customer cancels that subscription in the Stripe Customer Portal."""
    if not stored:
        return False
    if stored.get('cancel_at_period_end'):
        return True
    if stored.get('status') == 'canceled' or stored.get('cancellation_status') == 'canceled':
        return True
    return stored.get('billing_status') in ('canceled', 'cancel_at_period_end')


def _listing_billing_row(row):
    """The billing row for this listing, including one that is already canceled."""
    if not row:
        return None
    stored = db_module.open_listing_subscription(row.get('id'))
    if stored:
        return stored
    if row.get('stripe_subscription_id'):
        found = db_module.listing_subscription_by_stripe_id(row.get('stripe_subscription_id'))
        if found:
            return found
    matches = [
        item for item in db_module.list_listing_subscriptions(user_id=row.get('user_id'))
        if item.get('listing_id') == row.get('id')
    ]
    return matches[0] if matches else None


def _portal_cancel_required(row):
    """The customer has to cancel in the portal before this listing can come off the site."""
    if not row:
        return None
    stored = _listing_billing_row(row)
    if stored and _subscription_canceled_in_portal(stored):
        return None
    if stored and stored.get('status') in db_module.OPEN_LISTING_SUBSCRIPTION_STATUSES:
        return PORTAL_CANCEL_MESSAGE
    if row.get('payment_status') in ('paid', 'past_due'):
        return PORTAL_CANCEL_MESSAGE
    return None


def _take_listing_off_site(row, hide_status):
    """Hide the listing. This does not cancel a Stripe subscription."""
    listing_id = row.get('id')
    if listing_id and hide_status:
        db_module.hide_listing_for_billing(listing_id, hide_status)
    if listing_id and row.get('payment_status') in ('paid', 'past_due', 'pending', 'unpaid', None, ''):
        db_module.mark_listing_payment_stopped(listing_id)
    if hide_status in ('deleted', 'sold'):
        _notify_admins_new_listing(
            listing_id, row.get('title'), row.get('email'),
            market=row.get('market'), kind=hide_status,
        )
    return {
        'ok': True,
        'billing': 'portal',
        'message': 'The listing is off the site.',
    }


def _saved_stripe_customer(user_id):
    """The one Stripe customer already stored for this account."""
    person = get_user_by_id(user_id) or {}
    if person.get('stripe_customer_id'):
        return person['stripe_customer_id']
    for kind in ('broker', 'broker_team'):
        row = get_user_subscription(user_id, kind) or {}
        if row.get('stripe_customer_id'):
            return row['stripe_customer_id']
    return db_module.listing_stripe_customer(user_id)


def _customer_missing(exc) -> bool:
    if getattr(exc, 'code', None) == 'resource_missing':
        return True
    return 'No such customer' in str(exc)


def _stripe_customer_for(user, force_new=False):
    """One Stripe customer per account. A new listing reuses it instead of opening another."""
    if not user or not user.get('id'):
        return None
    email = (user.get('email') or '').strip()
    name = ' '.join(part for part in (user.get('first_name'), user.get('last_name')) if part).strip()
    existing = None if force_new else _saved_stripe_customer(user['id'])
    if existing and _stripe_configured():
        try:
            fields = {'metadata': {'user_id': str(user['id'])}}
            if email:
                fields['email'] = email
            if name:
                fields['name'] = name
            stripe.Customer.modify(existing, **fields)
            db_module.set_user_stripe_customer(user['id'], existing)
            return existing
        except Exception as exc:
            if not _customer_missing(exc):
                logger.exception('Could not refresh the Stripe customer')
                db_module.set_user_stripe_customer(user['id'], existing)
                return existing
            existing = None
    if not _stripe_configured():
        if existing:
            db_module.set_user_stripe_customer(user['id'], existing)
        return existing
    if email:
        try:
            found = stripe.Customer.list(email=email, limit=10)
            matches = list(getattr(found, 'data', None) or [])
            chosen = None
            for remote in matches:
                meta = _stripe_metadata(remote)
                if str(meta.get('user_id') or meta.get('jetschool_user_id') or '') == str(user['id']):
                    chosen = remote
                    break
            customer_id = _stripe_ref(chosen) if chosen else None
            if customer_id:
                fields = {'metadata': {'user_id': str(user['id'])}}
                if email:
                    fields['email'] = email
                stripe.Customer.modify(customer_id, **fields)
                return db_module.set_user_stripe_customer(user['id'], customer_id, replace=True)
        except Exception:
            logger.exception('Stripe customer lookup failed')
    params = {'metadata': {'user_id': str(user['id'])}}
    if email:
        params['email'] = email
    if name:
        params['name'] = name
    idempotency_key = None if force_new else f"jetschool-customer-{user['id']}"
    try:
        if idempotency_key:
            created = stripe.Customer.create(idempotency_key=idempotency_key, **params)
        else:
            created = stripe.Customer.create(**params)
    except Exception as exc:
        if idempotency_key and 'idempoten' in str(exc).lower():
            created = stripe.Customer.create(**params)
        else:
            raise
    customer_id = _stripe_ref(created)
    return db_module.set_user_stripe_customer(user['id'], customer_id, replace=True)


def _stripe_buyer(user):
    """Checkout must charge the account's existing Stripe customer."""
    customer_id = _stripe_customer_for(user)
    if not customer_id:
        raise RuntimeError('stripe customer missing')
    return {'customer': customer_id}


def _public_base() -> str:
    """Site URL Stripe should send the buyer back to. Live Checkout requires https."""
    configured = (os.environ.get('PUBLIC_BASE_URL') or '').strip().strip('"').strip("'").rstrip('/')
    if configured.startswith('https://') or configured.startswith('http://'):
        base = configured
    else:
        base = request.host_url.rstrip('/')
    if _stripe_secret().startswith('sk_live_') and base.startswith('http://'):
        base = 'https://' + base[len('http://'):]
    return base.rstrip('/')


def _checkout_idempotency(prefix):
    bucket = int(datetime.utcnow().timestamp()) // 120
    return f'{prefix}-{bucket}'


def _place_approved_broker(user_id):
    """Put this account on the map from the city and state saved on the profile."""
    person = get_user_by_id(user_id) or {}
    place = (person.get('profile_location') or '').strip()
    found = sections_module.resolve_place(place) if place else None
    if not found or found.get('lat') is None:
        return
    with db_module.get_session() as session:
        session.query(db_module.User).filter(db_module.User.id == user_id).update({
            'broker_lat': found.get('lat'),
            'broker_lon': found.get('lon'),
        }, synchronize_session=False)


def _broker_subscription_row(user_id):
    """The broker subscription this person is under, active rows first."""
    chosen = None
    for kind in ('broker', 'broker_team'):
        row = get_user_subscription(user_id, kind) or {}
        if not row.get('id'):
            continue
        if row.get('subscription_status') in ('active', 'past_due', 'trialing'):
            return row
        chosen = chosen or row
    return chosen


def _broker_subscription_number(user_id):
    """The Stripe subscription id on this account. A team member uses the main account's id."""
    row = _broker_subscription_row(user_id) or {}
    if row.get('stripe_subscription_id'):
        return row.get('stripe_subscription_id')
    membership = db_module.team_membership(user_id) or {}
    leader_id = membership.get('admin_user_id')
    if leader_id and int(leader_id) != int(user_id):
        leader = _broker_subscription_row(leader_id) or {}
        if leader.get('stripe_subscription_id'):
            return leader.get('stripe_subscription_id')
    return row.get('stripe_customer_id') or (get_user_by_id(user_id) or {}).get('stripe_customer_id') or None


def _broker_seat_granted(user) -> bool:
    """A broker seat exists only after approval of a paid subscription, or acceptance onto a team."""
    if not user:
        return False
    if db_module.user_on_active_team(user['id']):
        return True
    if user.get('broker_application_status') != 'approved':
        return False
    return bool(
        has_active_subscription(user['id'], 'broker')
        or has_active_subscription(user['id'], 'broker_team')
    )


def _notify_admins_brokerage(user_id, subscription_number=None):
    """A broker submission is waiting in Approvals. Paying does not make them a broker."""
    import email_service as email_mod
    person = get_user_by_id(user_id) or {}
    name = ' '.join(part for part in [person.get('first_name'), person.get('last_name')] if part) or person.get('email') or 'Account'
    company = (person.get('company') or '').strip()
    label = company or name
    number = subscription_number or _broker_subscription_number(user_id)
    if number:
        subject = f'Broker subscription {number} to approve: {label}'
        text = (
            f'{name} submitted to become a broker.\n'
            f'Broker subscription #{number}.\n'
            f'They are not a broker until you approve them. A team request is not this queue.'
        )
    else:
        subject = f'Broker submission to approve: {label}'
        text = (
            f'{name} submitted to become a broker.\n'
            f'Payment has not been recorded yet.\n'
            f'They are not a broker until you approve them after they have paid, or a brokerage accepts them.'
        )
    link = '/admin?tab=approvals'
    try:
        for admin_id in db_module.list_admin_user_ids():
            db_module.create_notification(admin_id, 'broker_approval', subject, text, link)
    except Exception:
        logger.exception('Could not alert admins about brokerage %s', user_id)
    addresses = _admin_addresses()
    if not addresses:
        logger.info('Broker submission %s is waiting. Set ADMIN_EMAILS to get these by email.', user_id)
        return
    page = request.host_url.rstrip('/') + link
    html = f'<p>{text.replace(chr(10), "<br>")}</p><p><a href="{page}">Open approvals</a></p>'
    for addr in addresses:
        try:
            email_mod.send_email(addr, subject, html, text)
        except Exception:
            logger.exception('Could not email admin %s about broker submission %s', addr, user_id)


def _notify_admins_subscription_delete(user_id, subscription_number):
    """An account asked to end a brokerage subscription. Stripe is not called."""
    import email_service as email_mod
    person = get_user_by_id(user_id) or {}
    name = ' '.join(part for part in [person.get('first_name'), person.get('last_name')] if part) or person.get('email') or 'Account'
    company = (person.get('company') or '').strip()
    label = company or name
    number = subscription_number or 'unknown'
    subject = f'End brokerage subscription {number}: {label}'
    text = (
        f'{name} asked to end the brokerage subscription.\n'
        f'Broker number {number}.\n'
        f'End it in Stripe yourself. This site does not cancel it. The subscription stays active until you do.'
    )
    link = '/admin?tab=approvals'
    try:
        for admin_id in db_module.list_admin_user_ids():
            db_module.create_notification(admin_id, 'broker_approval', subject, text, link)
    except Exception:
        logger.exception('Could not alert admins about a subscription delete for %s', user_id)
    addresses = _admin_addresses()
    if not addresses:
        logger.info('Subscription delete for %s is waiting. Set ADMIN_EMAILS to get these by email.', user_id)
        return
    page = request.host_url.rstrip('/') + link
    html = f'<p>{text.replace(chr(10), "<br>")}</p><p><a href="{page}">Open approvals</a></p>'
    for addr in addresses:
        try:
            email_mod.send_email(addr, subject, html, text)
        except Exception:
            logger.exception('Could not email admin %s about subscription delete %s', addr, user_id)


def _queue_broker_submission(user_id):
    """Put a broker application in Approvals. This does not grant broker access."""
    person = get_user_by_id(user_id) or {}
    if person.get('profile_role') == 'broker' and person.get('broker_application_status') == 'approved':
        return
    membership = db_module.team_membership(user_id) or {}
    if membership and not membership.get('is_admin') and membership.get('membership_status') == 'pending':
        return
    if person.get('broker_application_status') == 'pending':
        return
    db_module.set_broker_application(user_id, 'pending')
    _notify_admins_brokerage(user_id)


def _record_paid_brokerage(user_id, customer_id=None, subscription_id=None, subscription_type='broker'):
    """Save the $19.99 payment. The person stays out of broker access until an admin approves them."""
    existing = get_user_subscription(user_id, subscription_type) or {}
    already_paid = existing.get('subscription_status') in ('active', 'past_due', 'trialing')
    update_user_subscription(
        user_id,
        subscription_type,
        stripe_customer_id=customer_id,
        stripe_subscription_id=subscription_id,
        subscription_status='active',
        activated_at=datetime.utcnow(),
    )
    person = get_user_by_id(user_id) or {}
    if person.get('profile_role') == 'broker' and person.get('broker_application_status') == 'approved':
        return 'live'
    if person.get('broker_application_status') != 'pending':
        db_module.set_broker_application(user_id, 'pending')
    if not already_paid:
        _notify_admins_brokerage(user_id, subscription_id)
    return 'queued'


def _grant_broker_account(user_id, customer_id=None, subscription_id=None, subscription_type='broker'):
    """Turn on broker access when an admin approves the submission."""
    update_user_subscription(
        user_id,
        subscription_type,
        stripe_customer_id=customer_id,
        stripe_subscription_id=subscription_id,
        subscription_status='active',
        activated_at=datetime.utcnow(),
    )
    db_module.update_user_profile(user_id, {'profile_role': 'broker'})
    db_module.set_broker_application(user_id, 'approved')
    _place_approved_broker(user_id)


def _broker_market_access(user) -> bool:
    """Off-market is open to site admins, paid solo brokers, and brokers on a paid team."""
    import authz
    if not user:
        return False
    if user.get('is_admin'):
        return True
    if not authz.has_role(user, 'broker'):
        return False
    if db_module.user_on_active_team(user['id']):
        return True
    return bool(
        has_active_subscription(user['id'], 'broker')
        or has_active_subscription(user['id'], 'broker_team')
    )


def _stripe_serial(value):
    """Serial number safe to store on a Stripe payment. Letters and digits only."""
    import re
    return re.sub(r'[^A-Za-z0-9]', '', str(value or '')).upper()[:40]


def _listing_client_reference(listing_id, user_id, serial=None):
    """listing-{id}-user-{id}-sn-{serial}. The serial is what shows on the Stripe payment."""
    ref = f"listing-{int(listing_id)}-user-{int(user_id)}"
    serial = _stripe_serial(serial)
    if not serial:
        return ref
    stamped = f"{ref}-sn-{serial}"
    return stamped if len(stamped) <= 200 else ref


def _checkout_reference(meta):
    """Same broker-{id} and listing-{id}-user-{id} values the webhook already understands."""
    purpose = (meta or {}).get('purpose')
    if purpose == 'listing_fee':
        return _listing_client_reference(meta.get('listing_id'), meta.get('user_id'), meta.get('serial_number'))
    if purpose in ('broker_account', 'broker_team'):
        return f"broker-{meta.get('user_id')}"
    return ''


def _configured_price_id(*names):
    """A Dashboard price id from the environment. A blank or placeholder is ignored."""
    for name in names:
        value = (os.environ.get(name) or '').strip().strip('"').strip("'")
        if value.startswith('price_') and '...' not in value:
            return value
    return None


def _subscription_line(amount_cents, name, description, price_id=None):
    """One monthly subscription item. A configured Price ID is used when it is set."""
    if price_id:
        return {'quantity': 1, 'price': price_id}
    return {
        'quantity': 1,
        'price_data': {
            'currency': 'usd',
            'unit_amount': int(amount_cents),
            'recurring': {'interval': 'month'},
            'product_data': {
                'name': name,
                'description': (description or name)[:500],
            },
        },
    }


def _stripe_error_text(exc) -> str:
    """A short Stripe reason safe to show on the page. The secret key is never included."""
    message = getattr(exc, 'user_message', None) or str(exc or '')
    text = ' '.join(str(message).split())
    secret = _stripe_secret()
    if secret and secret in text:
        text = text.replace(secret, '')
    return text[:220] or 'Checkout could not be started.'


def _https_checkout_url(url):
    text = str(url or '')
    if _stripe_secret().startswith('sk_live_') and text.startswith('http://'):
        return 'https://' + text[len('http://'):]
    return text


def _create_subscription_checkout(customer_id, meta, amount_cents, product_name, product_description, success_url, cancel_url, idempotency_key, reference=None, price_id=None):
    """Open one hosted subscription Checkout Session. Returns (session, error)."""
    clean = {}
    for key, value in dict(meta or {}).items():
        if value in (None, ''):
            continue
        clean[str(key)[:40]] = str(value)[:500]
    clean.setdefault('platform', 'jetschoolusa')
    params = {
        'mode': 'subscription',
        'customer': customer_id,
        'metadata': clean,
        'subscription_data': {'metadata': clean},
        'line_items': [_subscription_line(amount_cents, product_name, product_description, price_id)],
        'success_url': _https_checkout_url(success_url),
        'cancel_url': _https_checkout_url(cancel_url),
        'allow_promotion_codes': True,
        'automatic_tax': {'enabled': False},
        'payment_method_collection': 'always',
        'billing_address_collection': 'auto',
        'idempotency_key': idempotency_key,
    }
    if reference:
        params['client_reference_id'] = reference
    last = None
    for attempt in range(3):
        try:
            return stripe.checkout.Session.create(**params), None
        except Exception as exc:
            last = exc
            logger.exception('Checkout creation failed')
            text = _stripe_error_text(exc).lower()
            params['idempotency_key'] = f"{idempotency_key}-r{attempt + 1}"
            if 'no such customer' in text:
                return None, 'missing_customer'
            if 'no such price' in text:
                price_id = None
                params['line_items'] = [_subscription_line(amount_cents, product_name, product_description, None)]
                continue
            if 'unknown parameter' in text:
                for key in ('automatic_tax', 'payment_method_collection', 'billing_address_collection', 'allow_promotion_codes'):
                    params.pop(key, None)
                continue
            if 'idempoten' in text or 'https' in text or 'url must' in text:
                params['success_url'] = _https_checkout_url(params.get('success_url'))
                params['cancel_url'] = _https_checkout_url(params.get('cancel_url'))
                continue
            break
    return None, _stripe_error_text(last) if last else 'Checkout could not be started.'


def _open_paid_checkout(user, meta, amount_cents, product_name, product_description, success_url, cancel_url, idem_prefix, price_id=None):
    """Hosted subscription Checkout on the account's one Stripe customer.

    The browser does not set the price, the customer, or the listing. Payment Links
    are not used for a new purchase.
    """
    if not _stripe_configured():
        return None
    try:
        customer_id = _stripe_customer_for(user)
    except Exception:
        logger.exception('Checkout customer creation failed')
        return None
    if not customer_id:
        return None
    meta = dict(meta or {})
    meta.setdefault('platform', 'jetschoolusa')
    checkout, err = _create_subscription_checkout(
        customer_id, meta, amount_cents, product_name, product_description,
        success_url, cancel_url, idem_prefix,
        reference=_checkout_reference(meta) or None,
        price_id=price_id,
    )
    if err == 'missing_customer':
        try:
            customer_id = _stripe_customer_for(user, force_new=True)
        except Exception:
            logger.exception('Checkout customer creation failed')
            return None
        checkout, err = _create_subscription_checkout(
            customer_id, meta, amount_cents, product_name, product_description,
            success_url, cancel_url, f'{idem_prefix}-cus',
            reference=_checkout_reference(meta) or None,
            price_id=price_id,
        )
    if not checkout:
        logger.error('Checkout creation failed: %s', err)
        return None
    saved_customer = _stripe_ref(_stripe_field(checkout, 'customer')) or customer_id
    if saved_customer:
        db_module.set_user_stripe_customer(user['id'], saved_customer)
    return checkout


def _stripe_buy_link(base, **params):
    """Payment Link with the account or listing attached so the webhook can tell who paid."""
    from urllib.parse import urlencode
    clean = {key: str(value) for key, value in params.items() if value not in (None, '')}
    if not clean:
        return base
    return base + '?' + urlencode(clean)


def _broker_payment_link(user):
    return _stripe_buy_link(
        BROKER_PAYMENT_LINK,
        client_reference_id=f"broker-{user['id']}",
        prefilled_email=(user.get('email') or ''),
    )


def _listing_payment_link(user, listing_id):
    row = db_module.get_listing_with_owner(listing_id) or {}
    return _stripe_buy_link(
        LISTING_PAYMENT_LINK,
        client_reference_id=_listing_client_reference(listing_id, user['id'], row.get('serial_number')),
        prefilled_email=(user.get('email') or ''),
    )


def _broker_checkout_url(user):
    """Hosted broker Payment Link. It does not need a Checkout session on this server."""
    if not user:
        return None
    return _broker_payment_link(user)


def _payment_link_identity(sess):
    """Read broker-{id} or listing-{id}-user-{id} from a Payment Link."""
    ref = str(_stripe_field(sess, 'client_reference_id') or '')
    if ref.startswith('broker-'):
        try:
            return {'purpose': 'broker_account', 'user_id': str(int(ref.split('-', 1)[1]))}
        except (TypeError, ValueError):
            return {}
    if ref.startswith('listing-') and '-user-' in ref:
        listing_part, user_part = ref.split('-user-', 1)
        serial = ''
        if '-sn-' in user_part:
            user_part, serial = user_part.split('-sn-', 1)
        try:
            found = {
                'purpose': 'listing_fee',
                'listing_id': str(int(listing_part.split('-', 1)[1])),
                'user_id': str(int(user_part)),
            }
        except (TypeError, ValueError):
            return {}
        serial = _stripe_serial(serial)
        if serial:
            found['serial_number'] = serial
        return found
    return {}


def _checkout_identity(sess):
    meta = _stripe_field(sess, 'metadata') or {}
    if not isinstance(meta, dict):
        try:
            meta = dict(meta)
        except Exception:
            meta = {}
    merged = _payment_link_identity(sess)
    for key, value in meta.items():
        if value not in (None, ''):
            merged[key] = value
    return merged


def _broker_paid_from_checkout(sess, expected_user_id=None):
    meta = _checkout_identity(sess)
    purpose = meta.get('purpose')
    if purpose not in ('broker_account', 'broker_team'):
        return False
    try:
        user_id = int(meta.get('user_id') or 0)
    except (TypeError, ValueError):
        return False
    if not user_id or (expected_user_id is not None and user_id != int(expected_user_id)):
        return False
    if _stripe_field(sess, 'status') != 'complete':
        return False
    customer_id = _stripe_ref(_stripe_field(sess, 'customer'))
    subscription_id = _stripe_field(sess, 'subscription')
    sub_type = 'broker_team' if purpose == 'broker_team' else 'broker'
    db_module.set_user_stripe_customer(user_id, customer_id)
    state = _record_paid_brokerage(
        user_id,
        customer_id=customer_id,
        subscription_id=subscription_id,
        subscription_type=sub_type,
    )
    if state != 'live':
        return True
    if purpose == 'broker_team':
        try:
            team_id = int(meta.get('team_id') or 0)
        except (TypeError, ValueError):
            team_id = 0
        if team_id:
            db_module.set_team_subscription(team_id, 'active')
    else:
        db_module.ensure_main_brokerage(user_id)
    return True


@app.route('/api/account/broker-checkout', methods=['POST'])
@require_auth
def api_broker_checkout():
    """Start the $19.99/month broker subscription. It opens the broker map and off-market listings."""
    user = request.current_user  # type: ignore[attr-defined]
    if not _billing_request_ok():
        return jsonify({'error': 'forbidden', 'message': 'The billing form expired. Reload the page and try again.'}), 403
    if db_module.user_on_active_team(user['id']):
        return jsonify({'already': True, 'message': 'You are on a team, so there is no individual broker fee.'}), 200
    if has_active_subscription(user['id'], 'broker') or has_active_subscription(user['id'], 'broker_team'):
        return jsonify({'already': True, 'message': 'Payment received.'}), 200
    _queue_broker_submission(user['id'])
    url = _broker_checkout_url(user)
    if not url:
        return jsonify({'error': 'stripe_error', 'message': 'Checkout could not be started.'}), 500
    return jsonify({'url': url}), 200


@app.route('/api/account/broker-application', methods=['POST'])
@require_auth
def api_broker_application():
    """Ask to be the main brokerage, or ask a paid brokerage to add you. Neither makes you a broker."""
    user = request.current_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    kind = (data.get('kind') or '').strip().lower()
    if db_module.user_on_active_team(user['id']):
        return jsonify({'already': True}), 200
    if kind == 'assign':
        try:
            team_id = int(data.get('team_id') or 0)
        except (TypeError, ValueError):
            team_id = 0
        status = db_module.request_team_join(team_id, user['id']) if team_id else None
        if not status:
            return jsonify({'error': 'not_found', 'message': 'Choose a brokerage.'}), 404
        team = db_module.get_broker_team(team_id) or {}
        leader = get_user_by_id(team.get('admin_user_id')) if team.get('admin_user_id') else None
        applicant = ' '.join(part for part in [user.get('first_name'), user.get('last_name')] if part) or user.get('email')
        if leader and status == 'pending':
            db_module.notify_user(
                leader['id'], 'team', 'A broker wants to join your brokerage',
                f'{applicant} asked to be assigned to {team.get("name") or "your brokerage"}. Approve them in Alerts or Manage members. They do not pay.',
                '/dashboard#members', leader.get('email'),
            )
        return jsonify({'ok': True, 'status': status, 'broker': False, 'checkout': False}), 200
    name = (data.get('name') or user.get('company') or '').strip()
    city = (data.get('city') or '').strip()
    state = (data.get('state') or '').strip()
    current = db_module.team_membership(user['id'])
    if current and not current.get('is_admin'):
        return jsonify({'error': 'already_on_team', 'message': 'You already asked to join a brokerage.'}), 400
    if not (current and current.get('is_admin')):
        if name and city and state:
            place = sections_module.resolve_place(f'{city}, {state}', country='US')
            db_module.create_broker_team(
                user['id'], name, city, state,
                latitude=(place or {}).get('lat'),
                longitude=(place or {}).get('lon'),
                logo_url=user.get('company_logo_url'),
                active=False,
            )
    fields = {}
    if name:
        fields['company'] = name
    if data.get('broker_specialties'):
        fields['broker_specialties'] = data.get('broker_specialties')
    if data.get('broker_years') not in (None, ''):
        fields['broker_years'] = data.get('broker_years')
    if city or state:
        fields['profile_location'] = ', '.join(part for part in (city, state) if part)
    if fields:
        db_module.update_user_profile(user['id'], fields)
    _queue_broker_submission(user['id'])
    if has_active_subscription(user['id'], 'broker') or has_active_subscription(user['id'], 'broker_team'):
        return jsonify({'already': True, 'message': 'Payment received.', 'broker': False}), 200
    if not _billing_request_ok():
        return jsonify({'error': 'forbidden', 'message': 'The billing form expired. Reload the page and try again.'}), 403
    url = _broker_checkout_url(user)
    if not url:
        return jsonify({'error': 'stripe_error', 'message': 'Checkout could not be started.', 'broker': False}), 500
    return jsonify({'url': url, 'broker': False}), 200


@app.route('/api/account/broker-confirm', methods=['POST'])
@require_auth
def api_broker_confirm():
    """Apply a finished broker checkout when the customer returns from Stripe."""
    user = request.current_user  # type: ignore[attr-defined]
    session_id = ((request.get_json(silent=True) or {}).get('session_id') or '').strip()
    if not session_id or not _stripe_configured():
        return jsonify({'error': 'not_confirmed'}), 400
    try:
        sess = stripe.checkout.Session.retrieve(session_id)
    except Exception:
        logger.exception('Broker checkout confirm failed')
        return jsonify({'error': 'stripe_error'}), 502
    if not _broker_paid_from_checkout(sess, expected_user_id=user['id']):
        return jsonify({'error': 'not_confirmed'}), 400
    fresh = get_user_by_id(user['id']) or user
    return jsonify({'ok': True, 'user': _user_public_dict(fresh)}), 200


@app.route('/api/account/billing-portal', methods=['POST'])
@require_auth
def api_billing_portal():
    """Stripe Customer Portal: update the card or cancel at the end of the month."""
    user = request.current_user  # type: ignore[attr-defined]
    purpose = ((request.get_json(silent=True) or {}).get('purpose') or '').strip().lower()
    broker_row = _broker_billing_row(user['id'])
    if purpose == 'broker':
        if not broker_row:
            return jsonify({
                'error': 'no_subscription',
                'message': 'There is no brokerage subscription on this account.',
            }), 404
        if not _stripe_configured():
            return jsonify({
                'error': 'payment_not_ready',
                'message': 'Billing is not available until Stripe is configured.',
            }), 503
        base = _public_base()
        try:
            portal = _open_broker_portal(broker_row, f'{base}/dashboard')
        except Exception:
            logger.exception('Broker billing portal creation failed')
            return jsonify({'error': 'stripe_error', 'message': 'The brokerage subscription could not be opened.'}), 500
        return jsonify({'url': portal.url}), 200
    row = broker_row
    if not row:
        customer = db_module.listing_stripe_customer(user['id'])
        if customer:
            row = {'stripe_customer_id': customer, 'subscription_status': 'active'}
    if not row:
        return jsonify({'error': 'no_subscription', 'message': 'There is no subscription to manage.'}), 404
    if not _stripe_configured():
        return jsonify({
            'error': 'payment_not_ready',
            'message': 'Billing is not available until Stripe is configured.',
        }), 503
    base = _public_base()
    params = {
        'customer': row['stripe_customer_id'],
        'return_url': f'{base}/dashboard',
    }
    params['configuration'] = _portal_configuration_id()
    try:
        portal = stripe.billing_portal.Session.create(**params)
    except Exception:
        logger.exception('Billing portal creation failed')
        return jsonify({'error': 'stripe_error', 'message': 'Billing could not be opened.'}), 500
    return jsonify({'url': portal.url}), 200


@app.route('/api/account/broker-subscription/cancel-request', methods=['POST'])
@require_auth
def api_broker_cancel_request():
    """Ask an admin to end this account's brokerage subscription. Stripe is not called."""
    if not _billing_request_ok():
        return jsonify({'error': 'forbidden'}), 403
    user = request.current_user  # type: ignore[attr-defined]
    row = _live_broker_subscription(user['id'])
    if not row:
        return jsonify({
            'error': 'no_subscription',
            'message': 'There is no brokerage subscription on this account.',
        }), 404
    if not row.get('cancel_requested_at'):
        db_module.set_subscription_cancel_request(row['id'], True)
        _notify_admins_subscription_delete(user['id'], row.get('stripe_subscription_id'))
        person = get_user_by_id(user['id']) or user
        db_module.notify_user(
            user['id'],
            'billing',
            'Delete request sent',
            'Your request to end the brokerage subscription was sent for approval. It stays active until an admin ends it.',
            '/profile',
            person.get('email'),
        )
    return jsonify({
        'ok': True,
        'pending': True,
        'message': 'Sent for approval. The subscription stays active until an admin ends it.',
    }), 200


def _money_label(cents, interval):
    if cents is None:
        return None
    amount = f"${int(cents) / 100:.2f}"
    name = {'month': 'month', 'year': 'year', 'week': 'week'}.get(interval or 'month', interval or 'month')
    return f'{amount} per {name}'


def _billing_record_view(row, invoices):
    listing = db_module.get_listing_with_owner(row.get('listing_id')) if row.get('listing_id') else {}
    person = get_user_by_id(row.get('user_id')) if row.get('user_id') else {}
    person = person or {}
    listing = listing or {}
    history = [
        item for item in invoices
        if item.get('stripe_subscription_id') == row.get('stripe_subscription_id')
        or item.get('listing_subscription_id') == row.get('id')
    ]
    name = ' '.join(part for part in (person.get('first_name'), person.get('last_name')) if part).strip()
    return {
        'id': row.get('id'),
        'kind': 'listing',
        'user_id': row.get('user_id'),
        'customer_name': name,
        'email': person.get('email') or listing.get('email') or '',
        'phone': person.get('phone') or '',
        'listing_id': row.get('listing_id'),
        'aircraft': listing.get('title') or '',
        'manufacturer': listing.get('manufacturer') or '',
        'registration': listing.get('registration') or listing.get('serial_number') or '',
        'listing_status': listing.get('status'),
        'stripe_customer_id': row.get('stripe_customer_id'),
        'stripe_subscription_id': row.get('stripe_subscription_id'),
        'checkout_session_id': row.get('checkout_session_id'),
        'status': row.get('status'),
        'amount_cents': row.get('amount_cents'),
        'price': _money_label(row.get('amount_cents'), row.get('billing_interval')),
        'interval': row.get('billing_interval') or 'month',
        'next_billing_date': row.get('next_renewal_at') or row.get('current_period_end'),
        'current_period_start': row.get('current_period_start'),
        'cancellation_status': row.get('cancellation_status'),
        'cancellation_reason': row.get('cancellation_reason'),
        'cancellation_effective_at': row.get('cancellation_effective_at'),
        'billing_status': row.get('billing_status'),
        'match_status': row.get('match_status'),
        'match_class': row.get('match_class'),
        'agreed_amount_cents': row.get('agreed_amount_cents'),
        'agreed_price': _money_label(row.get('agreed_amount_cents'), row.get('billing_interval')),
        'grace_until': row.get('grace_until'),
        'past_due_since': row.get('past_due_since'),
        'last_payment_at': row.get('last_payment_at'),
        'last_reconciled_at': row.get('last_reconciled_at'),
        'stripe_dashboard_url': (
            'https://dashboard.stripe.com/subscriptions/' + row.get('stripe_subscription_id')
            if row.get('stripe_subscription_id') else None
        ),
        'invoices': history,
    }


@app.route('/api/account/subscriptions', methods=['GET'])
@require_auth
def api_account_subscriptions():
    """Subscriptions that belong to the signed-in account."""
    user = request.current_user  # type: ignore[attr-defined]
    db_module.enforce_listing_grace()
    rows = db_module.list_listing_subscriptions(user_id=user['id'])
    invoices = db_module.list_billing_invoices(user_id=user['id'])
    return jsonify({'subscriptions': [_billing_record_view(row, invoices) for row in rows]}), 200


@app.route('/api/account/subscriptions/<int:subscription_row_id>/cancel', methods=['POST'])
@require_auth
def api_account_subscription_cancel(subscription_row_id):
    """Listing fees are canceled in the Customer Portal, not from this site."""
    user = request.current_user  # type: ignore[attr-defined]
    row = db_module.listing_subscription_by_id(subscription_row_id)
    if not row or row.get('user_id') != user['id']:
        return jsonify({'error': 'not_found'}), 404
    listing = db_module.get_listing_with_owner(row.get('listing_id')) if row.get('listing_id') else None
    if listing and listing.get('user_id') != user['id']:
        return jsonify({'error': 'forbidden'}), 403
    if not _billing_request_ok():
        return jsonify({'error': 'forbidden', 'message': 'The billing form expired. Reload the page and try again.'}), 403
    return jsonify({
        'error': 'cancel_in_portal',
        'message': PORTAL_CANCEL_MESSAGE,
        'portal_url': STRIPE_CUSTOMER_PORTAL_URL,
    }), 409


@app.route('/api/brokers/directory')
def api_broker_directory():
    """Approved brokers a buyer or seller can contact."""
    return jsonify({'brokers': db_module.list_approved_brokers()})


@app.route('/api/brokers/<int:user_id>/messages', methods=['POST'])
@require_auth
def api_broker_message(user_id):
    """In-site messages are closed. Contact details are on the public profile."""
    return _messages_closed()


def _messages_closed():
    return jsonify({
        'error': 'messages_closed',
        'message': 'Messages stay off the site. Open the public profile for a phone number and email.',
    }), 410


@app.route('/api/broker/messages')
@require_auth
def api_broker_messages():
    """In-site messages are closed."""
    return _messages_closed()


@app.route('/api/broker/messages/<int:message_id>', methods=['DELETE'])
@require_auth
def api_broker_message_delete(message_id):
    """In-site messages are closed."""
    return _messages_closed()


@app.route('/api/broker/messages', methods=['DELETE'])
@require_auth
def api_broker_messages_clear():
    """In-site messages are closed."""
    return _messages_closed()


@app.route('/api/broker/messages/<int:message_id>/restore', methods=['POST'])
@require_auth
def api_broker_message_restore(message_id):
    """In-site messages are closed."""
    return _messages_closed()


def _saved_snapshot_from_request(data: dict) -> dict:
    price = data.get('price')
    try:
        price = float(price) if price not in (None, '') else None
    except (TypeError, ValueError):
        price = None
    return {
        'title': data.get('title') or data.get('name'),
        'manufacturer': data.get('manufacturer'),
        'price': price,
        'location': data.get('location'),
        'image_url': data.get('image_url') or data.get('image'),
    }


@app.route('/api/profile/saved', methods=['GET', 'POST', 'DELETE'])
@require_auth
def api_profile_saved():
    """Aircraft this customer is watching (catalog models or listings for sale)."""
    user = request.current_user  # type: ignore[attr-defined]
    if request.method == 'GET':
        saved = db_module.list_saved_aircraft(user['id'])
        return jsonify({
            'saved': saved,
            'keys': [f"{row['kind']}:{row['target_id']}" for row in saved],
        }), 200

    data = request.get_json(silent=True) or {}
    kind = (data.get('kind') or request.args.get('kind') or 'catalog').strip().lower()
    target_id = data.get('target_id') or data.get('listing_id') or request.args.get('target_id')
    if request.method == 'DELETE':
        saved_id = data.get('id') or request.args.get('id')
        ok = db_module.remove_saved_aircraft(
            user['id'],
            kind=kind,
            target_id=target_id,
            saved_id=int(saved_id) if str(saved_id or '').isdigit() else None,
        )
        return jsonify({'ok': ok}), 200
    try:
        saved_id = db_module.save_aircraft_for_user(
            user['id'], kind, target_id, _saved_snapshot_from_request(data)
        )
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify({'ok': True, 'id': saved_id, 'kind': kind, 'target_id': str(target_id)}), 201


@app.route('/api/notifications', methods=['GET'])
@require_auth
def api_notifications():
    user = request.current_user  # type: ignore[attr-defined]
    notes = db_module.list_notifications(user['id'])
    return jsonify({
        'notifications': notes,
        'unread': db_module.unread_notification_count(user['id']),
    })


@app.route('/api/notifications/read', methods=['POST'])
@require_auth
def api_notifications_read():
    user = request.current_user  # type: ignore[attr-defined]
    db_module.mark_notifications_read(user['id'])
    return jsonify({'ok': True})


@app.route('/api/notifications/<int:notification_id>', methods=['DELETE'])
@require_auth
def api_notification_delete(notification_id):
    """Remove one alert from this account."""
    user = request.current_user  # type: ignore[attr-defined]
    if not db_module.delete_notification(user['id'], notification_id):
        return jsonify({'error': 'not_found'}), 404
    return jsonify({'ok': True})


@app.route('/api/notifications', methods=['DELETE'])
@require_auth
def api_notifications_clear():
    """Remove every alert from this account."""
    user = request.current_user  # type: ignore[attr-defined]
    db_module.delete_notifications(user['id'])
    return jsonify({'ok': True})


# Pro subscription removed - upgrade route removed

@app.route('/priority-ranking')
def priority_ranking():
    """Unfinished ranking page. The home comparison tool does this job."""
    return redirect(url_for('home') + '#goalFinder')

@app.route('/pricing')
def pricing():
    """Pricing page"""
    return render_template('pricing.html')

@app.route('/aircraft-recommendations')
def aircraft_recommendations():
    """Unfinished AI page. The comparison tool on the home page does this job."""
    return redirect(url_for('home') + '#goalFinder')

# Pro dashboard removed

@app.route('/create-listing', methods=['GET', 'POST'])
@login_required
def create_listing():
    """Create listing page. A normal form post saves the listing even if page script fails."""
    user = get_current_user_from_request()
    if request.method == 'POST':
        result, err = _create_listing_for_user(user, _listing_data_from_form(request.form, user))
        if err:
            payload, status = err
            return render_template(
                'create_listing.html',
                form_error=payload.get('message') or 'Could not save the listing.',
                off_market_allowed=False,
            ), status
        listing_id = result['id']
        if result.get('payment_required'):
            checkout_url = _listing_checkout_url(user, listing_id)
            if checkout_url and checkout_url != 'already':
                return redirect(checkout_url)
            return redirect(url_for('dashboard', submitted=listing_id, paid='0'))
        if user and user.get('is_admin'):
            return redirect(url_for('admin_index', highlight=listing_id))
        return redirect(url_for('dashboard', submitted=listing_id))
    return render_template('create_listing.html', off_market_allowed=False)

@app.route('/my-listings')
@login_required
def my_listings():
    """My listings page (login required)."""
    return render_template('my_listings.html')

@app.route('/api/listings/create', methods=['POST'])
def create_listing_api():
    """API endpoint to handle listing creation"""
    try:
        data = request.get_json()
        listing_type = data.get('listing_type', 'aircraft')
        # Enforce performance profile for aircraft listings
        if listing_type == 'aircraft':
            profile = data.get('performance_profile')
            if not profile:
                # Try to auto-generate from provided fields
                # try:
                #     profile = generate_performance_profile(data)
                # except ValueError as e:
                #     return jsonify({'success': False, 'error': f'Missing performance profile: {e}'}), 400
                pass  # Skip auto-generation for now
            # Optionally: Save profile to DB or attach to listing here
        # ... existing code ...
        listing_id = f"{listing_type}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        return jsonify({
            'success': True,
            'message': f'{listing_type.title()} listing created successfully!',
            'listing_id': listing_id,
            'status': 'pending_review'
        })
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 400

# Error handlers
@app.errorhandler(404)
def page_not_found(e):
    """Handle 404 errors"""
    return render_template('error.html', error_code=404, message="Page not found"), 404

@app.errorhandler(500)
def internal_server_error(e):
    """API callers get the underlying reason. Pages still get the public error screen."""
    original = getattr(e, 'original_exception', None) or e
    if (request.path or '').startswith('/api/'):
        logger.exception('API error on %s', request.path)
        text = _stripe_error_text(original)
        lowered = text.lower()
        if any(marker in lowered for marker in ('sk_live_', 'sk_test_', 'rk_live_', 'whsec_')):
            text = 'Checkout could not be started.'
        return jsonify({'error': 'server_error', 'message': text or 'Checkout could not be started.'}), 500
    return render_template('error.html', error_code=500, message="Internal server error"), 500


@app.errorhandler(Exception)
def api_unexpected_error(exc):
    """Billing calls should see the failure instead of a generic HTML page."""
    from werkzeug.exceptions import HTTPException
    if isinstance(exc, HTTPException):
        return exc
    logger.exception('Unhandled error on %s', request.path)
    if not (request.path or '').startswith('/api/'):
        return render_template('error.html', error_code=500, message="Internal server error"), 500
    text = _stripe_error_text(exc)
    lowered = text.lower()
    if 'sk_live_' in lowered or 'sk_test_' in lowered or 'rk_live_' in lowered or 'whsec_' in lowered:
        text = 'Checkout could not be started.'
    return jsonify({'error': 'server_error', 'message': text or 'Checkout could not be started.'}), 500

@app.route('/api/market-insights')
def api_market_insights():
    """Get market insights and trends"""
    try:
        # Analyze market data for insights
        insights = {
            'total_aircraft': len(AIRCRAFT_DATA),
            'categories': {},
            'price_ranges': {},
            'top_performers': {},
            'market_trends': []
        }
        
        # Category breakdown
        for aircraft in AIRCRAFT_DATA:
            category = categorize_aircraft(aircraft)
            insights['categories'][category] = insights['categories'].get(category, 0) + 1
        
        # Price range analysis
        price_ranges = {
            'Under $5M': 0,
            '$5M - $15M': 0,
            '$15M - $30M': 0,
            '$30M - $50M': 0,
            'Over $50M': 0
        }
        
        for aircraft in AIRCRAFT_DATA:
            price = aircraft.get('price', 0)
            if price < 5000000:
                price_ranges['Under $5M'] += 1
            elif price < 15000000:
                price_ranges['$5M - $15M'] += 1
            elif price < 30000000:
                price_ranges['$15M - $30M'] += 1
            elif price < 50000000:
                price_ranges['$30M - $50M'] += 1
            else:
                price_ranges['Over $50M'] += 1
        
        insights['price_ranges'] = price_ranges
        
        # Top performers by category
        best_value = max(AIRCRAFT_DATA, key=lambda x: x.get('best_all_around_dollar', 0))
        best_speed = max(AIRCRAFT_DATA, key=lambda x: x.get('speed', 0))
        best_range = max(AIRCRAFT_DATA, key=lambda x: x.get('range', 0))
        
        insights['top_performers'] = {
            'best_value': {
                'name': best_value.get('aircraft_name', 'Unknown'),
                'score': best_value.get('best_all_around_dollar', 0)
            },
            'fastest': {
                'name': best_speed.get('aircraft_name', 'Unknown'),
                'speed': best_speed.get('speed', 0)
            },
            'longest_range': {
                'name': best_range.get('aircraft_name', 'Unknown'),
                'range': best_range.get('range', 0)
            }
        }
        
        # Market trends
        insights['market_trends'] = [
            "Light jets dominate the market with highest volume",
            "Turboprops offer best value for short-range missions",
            "Heavy jets provide premium long-range capabilities",
            "Operating costs vary significantly by aircraft category"
        ]
        
        return jsonify(insights)
        
    except Exception as e:
        print(f"Error in market insights API: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/ai-recommendations')
def api_ai_recommendations():
    """Get AI-powered aircraft recommendations"""
    try:
        mission = request.args.get('mission', 'general')
        budget = request.args.get('budget', type=int)
        range_req = request.args.get('range', type=int)
        passengers = request.args.get('passengers', type=int)
        
        # Filter aircraft based on requirements
        suitable_aircraft = []
        
        for aircraft in AIRCRAFT_DATA:
            # Apply filters
            if budget and aircraft.get('price', 0) > budget:
                continue
            if range_req and aircraft.get('range', 0) < range_req:
                continue
            if passengers and aircraft.get('passengers', 0) < passengers:
                continue
            
            # Calculate AI recommendation score
            ai_score = calculate_ai_recommendation_score(aircraft, mission, budget, range_req, passengers)
            
            suitable_aircraft.append({
                'aircraft': aircraft,
                'ai_score': ai_score,
                'match_reasons': generate_ai_match_reasons(aircraft, mission, ai_score)
            })
        
        # Sort by AI score
        suitable_aircraft.sort(key=lambda x: x['ai_score'], reverse=True)
        
        return jsonify({
            'recommendations': suitable_aircraft[:10],  # Top 10 AI recommendations
            'mission_profile': mission,
            'filters_applied': {
                'budget': budget,
                'range': range_req,
                'passengers': passengers
            }
        })
        
    except Exception as e:
        print(f"Error in AI recommendations API: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/scenario-analysis', methods=['POST'])
def api_scenario_analysis():
    """Perform scenario analysis for aircraft selection"""
    try:
        data = request.get_json()
        scenarios = data.get('scenarios', [])
        
        results = []
        
        for scenario in scenarios:
            scenario_name = scenario.get('name', 'Unnamed Scenario')
            user_inputs = scenario.get('inputs', {})
            priorities = scenario.get('priorities', {})
            
            # Calculate scores for this scenario
            scenario_results = []
            
            for aircraft in AIRCRAFT_DATA:
                # Calculate comprehensive score for this scenario
                spreadsheet_score = calculate_spreadsheet_score(aircraft, user_inputs)
                priority_score = calculate_priority_score(aircraft, priorities)
                mission_fit = calculate_mission_fit_score(aircraft, user_inputs, {})
                
                # Weighted combined score
                combined_score = (spreadsheet_score * 0.4) + (priority_score * 0.3) + (mission_fit * 0.3)
                
                scenario_results.append({
                    'aircraft': aircraft,
                    'scenario_score': combined_score,
                    'component_scores': {
                        'spreadsheet': spreadsheet_score,
                        'priorities': priority_score,
                        'mission_fit': mission_fit
                    }
                })
            
            # Sort by scenario score
            scenario_results.sort(key=lambda x: x['scenario_score'], reverse=True)
            
            results.append({
                'scenario_name': scenario_name,
                'top_recommendations': scenario_results[:5],  # Top 5 for each scenario
                'scenario_summary': generate_scenario_summary(scenario_results[:5])
            })
        
        return jsonify({
            'scenario_analysis': results,
            'comparison_methodology': {
                'spreadsheet_weight': 0.4,
                'priorities_weight': 0.3,
                'mission_fit_weight': 0.3
            }
        })
        
    except Exception as e:
        print(f"Error in scenario analysis API: {e}")
        return jsonify({'error': str(e)}), 500

def calculate_ai_recommendation_score(aircraft, mission, budget, range_req, passengers):
    """Calculate AI recommendation score based on mission requirements"""
    try:
        score = 0
        
        # Base score from spreadsheet metrics
        score += aircraft.get('best_all_around_dollar', 0) * 10
        
        # Mission-specific scoring
        if mission == 'business':
            score += aircraft.get('speed', 0) / 10
            score += aircraft.get('range', 0) / 100
        elif mission == 'personal':
            score += aircraft.get('passengers', 0) * 5
            score += (100 - aircraft.get('total_hourly_cost', 1000) / 10)
        elif mission == 'charter':
            score += aircraft.get('passengers', 0) * 3
            score += aircraft.get('hourly_charter_rate', 0) / 100
        
        # Budget fit
        aircraft_price = aircraft.get('price', 0)
        if aircraft_price <= budget:
            score += 20
        elif aircraft_price <= budget * 1.2:
            score += 10
        
        # Range requirement
        aircraft_range = aircraft.get('range', 0)
        if aircraft_range >= range_req:
            score += 15
        elif aircraft_range >= range_req * 0.8:
            score += 8
        
        # Passenger requirement
        aircraft_passengers = aircraft.get('passengers', 0)
        if aircraft_passengers >= passengers:
            score += 10
        elif aircraft_passengers >= passengers * 0.8:
            score += 5
        
        # Efficiency bonus
        if aircraft.get('best_all_around_dollar', 0) > 5:
            score += 15
        
        return min(score, 100)  # Cap at 100
        
    except Exception as e:
        print(f"Error calculating AI recommendation score: {e}")
        return 0

def calculate_combined_score(aircraft, priorities, user_inputs, spreadsheet_weight=0.7, priority_weight=0.3):
    """
    Calculate combined score from spreadsheet metrics and user priorities
    
    Args:
        aircraft: Aircraft data dictionary
        priorities: User priority weightings (dict)
        user_inputs: User requirements (dict)
        spreadsheet_weight: Weight for spreadsheet-based score (default 0.7)
        priority_weight: Weight for priority-based score (default 0.3)
    
    Returns:
        float: Combined score (0-100)
    """
    try:
        # Calculate spreadsheet score (0-100)
        spreadsheet_score = calculate_spreadsheet_score(aircraft, user_inputs)
        
        # Calculate priority score (0-100)
        priority_score = calculate_priority_score(aircraft, priorities)
        
        # Combine scores with weights
        combined_score = (spreadsheet_score * spreadsheet_weight) + (priority_score * priority_weight)
        
        return min(combined_score, 100)  # Cap at 100
        
    except Exception as e:
        print(f"Error calculating combined score: {e}")
        return 0

def generate_ai_match_reasons(aircraft, mission, score):
    """Generate AI match reasons"""
    reasons = []
    
    if score >= 80:
        reasons.append(f"Excellent match for {mission} missions")
    elif score >= 60:
        reasons.append(f"Good fit for {mission} requirements")
    
    # Add specific strengths
    if aircraft.get('best_all_around_dollar', 0) > 5:
        reasons.append("Outstanding value proposition")
    if aircraft.get('speed', 0) > 500:
        reasons.append("High-speed capability")
    if aircraft.get('range', 0) > 3000:
        reasons.append("Long-range capability")
    
    return reasons

def generate_scenario_summary(top_aircraft):
    """Generate summary for scenario analysis"""
    if not top_aircraft:
        return "No suitable aircraft found for this scenario"
    
    winner = top_aircraft[0]
    summary = f"Top recommendation: {winner['aircraft'].get('aircraft_name', 'Unknown')} "
    summary += f"(Score: {winner['scenario_score']:.1f}). "
    
    # Add key strengths
    strengths = []
    if winner['component_scores']['spreadsheet'] >= 70:
        strengths.append("excellent performance metrics")
    if winner['component_scores']['priorities'] >= 70:
        strengths.append("strong priority alignment")
    if winner['component_scores']['mission_fit'] >= 70:
        strengths.append("perfect mission fit")
    
    if strengths:
        summary += f"Key strengths: {', '.join(strengths)}."
    
    return summary

# ===== NEW SCORING MODEL INTEGRATION =====

def calculate_priority_score_new(listing, aircraft_type_listings):
    """
    Calculate Priority Score based on engine hours, interior quality, avionics rank, 
    maintenance recency, and paint condition compared to other listings of the same type.
    
    Returns a score 0-100 where 100 is the best listing of this aircraft type.
    """
    try:
        # Component scores (0-100 each)
        engine_score = calculate_engine_hours_score(listing, aircraft_type_listings)
        interior_score = calculate_interior_quality_score(listing, aircraft_type_listings)
        avionics_score = calculate_avionics_rank_score(listing, aircraft_type_listings)
        maintenance_score = calculate_maintenance_recency_score(listing, aircraft_type_listings)
        paint_score = calculate_paint_condition_score(listing, aircraft_type_listings)
        
        # Weighted combination based on what typically drives resale value
        # These weights can be adjusted per aircraft model in the future
        weights = get_resale_value_weights(listing.get('model', ''))
        
        priority_score = (
            engine_score * weights['engine'] +
            interior_score * weights['interior'] +
            avionics_score * weights['avionics'] +
            maintenance_score * weights['maintenance'] +
            paint_score * weights['paint']
        )
        
        # Normalize against best in category
        if aircraft_type_listings:
            category_scores = []
            for other_listing in aircraft_type_listings:
                if other_listing['id'] != listing['id']:
                    other_score = (
                        calculate_engine_hours_score(other_listing, aircraft_type_listings) * weights['engine'] +
                        calculate_interior_quality_score(other_listing, aircraft_type_listings) * weights['interior'] +
                        calculate_avionics_rank_score(other_listing, aircraft_type_listings) * weights['avionics'] +
                        calculate_maintenance_recency_score(other_listing, aircraft_type_listings) * weights['maintenance'] +
                        calculate_paint_condition_score(other_listing, aircraft_type_listings) * weights['paint']
                    )
                    category_scores.append(other_score)
            
            if category_scores:
                max_score = max(category_scores + [priority_score])
                if max_score > 0:
                    priority_score = (priority_score / max_score) * 100
        
        return max(0, min(100, priority_score))
        
    except Exception as e:
        print(f"Error calculating priority score: {e}")
        return 0

def calculate_engine_hours_score(listing, aircraft_type_listings):
    """Calculate engine hours score based on remaining hours vs TBO"""
    try:
        # Get engine hours and TBO information
        engine_1_hours = listing.get('engine_1_time_since_new', 0) or 0
        engine_1_tbo = get_engine_tbo(listing.get('engine_1_model', ''))
        
        if engine_1_tbo <= 0:
            return 50  # Default score if TBO unknown
        
        # Calculate remaining hours
        remaining_hours = max(0, engine_1_tbo - engine_1_hours)
        remaining_percentage = (remaining_hours / engine_1_tbo) * 100
        
        # Cross-compare with other listings of same type
        if aircraft_type_listings:
            remaining_percentages = []
            for other in aircraft_type_listings:
                other_hours = other.get('engine_1_time_since_new', 0) or 0
                other_tbo = get_engine_tbo(other.get('engine_1_model', ''))
                if other_tbo > 0:
                    other_remaining = max(0, other_tbo - other_hours)
                    other_percentage = (other_remaining / other_tbo) * 100
                    remaining_percentages.append(other_percentage)
            
            if remaining_percentages:
                # Calculate percentile rank
                remaining_percentages.append(remaining_percentage)
                remaining_percentages.sort()
                rank = remaining_percentages.index(remaining_percentage)
                percentile = (rank / (len(remaining_percentages) - 1)) * 100
                return percentile
        
        # If no comparisons available, use absolute scale
        return remaining_percentage
        
    except Exception as e:
        print(f"Error calculating engine hours score: {e}")
        return 50

def calculate_interior_quality_score(listing, aircraft_type_listings):
    """Calculate interior quality score based on condition rating"""
    try:
        interior_condition = listing.get('interior_condition', '').lower()
        
        # Convert text ratings to numeric scores
        condition_scores = {
            'excellent': 100,
            'very good': 80,
            'good': 60,
            'fair': 40,
            'poor': 20,
            '': 0  # No rating provided
        }
        
        base_score = condition_scores.get(interior_condition, 0)
        
        # Cross-compare with other listings
        if aircraft_type_listings:
            all_scores = []
            for other in aircraft_type_listings:
                other_condition = other.get('interior_condition', '').lower()
                other_score = condition_scores.get(other_condition, 0)
                all_scores.append(other_score)
            
            if all_scores:
                # Calculate relative score
                all_scores.append(base_score)
                all_scores.sort()
                rank = all_scores.index(base_score)
                percentile = (rank / (len(all_scores) - 1)) * 100 if len(all_scores) > 1 else base_score
                return percentile
        
        return base_score
        
    except Exception as e:
        print(f"Error calculating interior quality score: {e}")
        return 50

def calculate_avionics_rank_score(listing, aircraft_type_listings):
    """Calculate avionics rank score based on avionics sophistication"""
    try:
        avionics_description = (listing.get('avionics_description', '') or '').lower()
        
        # Rank avionics systems (higher is better)
        avionics_rankings = {
            'g5000': 100,
            'g3000': 95,
            'pro line fusion': 90,
            'symmetry flight deck': 85,
            'easy iii': 80,
            'ace avionics': 75,
            'pro line 21': 70,
            'g1000': 65,
            'perspective': 60,
            'avidyne r9': 55,
            'collins proline': 50,
            'honeywell': 45,
            'garmin': 40,
            'bendix king': 35,
            'basic': 20,
            '': 0  # No avionics info
        }
        
        # Find best match in description
        base_score = 0
        for avionics_type, score in avionics_rankings.items():
            if avionics_type and avionics_type in avionics_description:
                base_score = max(base_score, score)
        
        # Cross-compare with other listings
        if aircraft_type_listings:
            all_scores = []
            for other in aircraft_type_listings:
                other_avionics = (other.get('avionics_description', '') or '').lower()
                other_score = 0
                for avionics_type, score in avionics_rankings.items():
                    if avionics_type and avionics_type in other_avionics:
                        other_score = max(other_score, score)
                all_scores.append(other_score)
            
            if all_scores:
                all_scores.append(base_score)
                all_scores.sort()
                rank = all_scores.index(base_score)
                percentile = (rank / (len(all_scores) - 1)) * 100 if len(all_scores) > 1 else base_score
                return percentile
        
        return base_score
        
    except Exception as e:
        print(f"Error calculating avionics rank score: {e}")
        return 50

def calculate_maintenance_recency_score(listing, aircraft_type_listings):
    """Calculate maintenance recency score based on inspection dates"""
    try:
        from datetime import datetime, timedelta
        
        last_annual = listing.get('last_annual_date')
        if not last_annual:
            return 0  # No maintenance info
        
        # Calculate days since last annual
        try:
            if isinstance(last_annual, str):
                annual_date = datetime.strptime(last_annual, '%Y-%m-%d')
            else:
                annual_date = last_annual
            
            days_since = (datetime.now() - annual_date).days
            
            # Fresh inspection (< 90 days) gets high score
            if days_since < 90:
                base_score = 100
            elif days_since < 180:
                base_score = 80
            elif days_since < 365:
                base_score = 60
            elif days_since < 500:
                base_score = 40
            else:
                base_score = 20  # Overdue
            
        except Exception:
            return 0
        
        # Cross-compare with other listings
        if aircraft_type_listings:
            all_scores = []
            for other in aircraft_type_listings:
                other_annual = other.get('last_annual_date')
                if other_annual:
                    try:
                        if isinstance(other_annual, str):
                            other_date = datetime.strptime(other_annual, '%Y-%m-%d')
                        else:
                            other_date = other_annual
                        other_days = (datetime.now() - other_date).days
                        
                        if other_days < 90:
                            other_score = 100
                        elif other_days < 180:
                            other_score = 80
                        elif other_days < 365:
                            other_score = 60
                        elif other_days < 500:
                            other_score = 40
                        else:
                            other_score = 20
                        
                        all_scores.append(other_score)
                    except Exception:
                        all_scores.append(0)
            
            if all_scores:
                all_scores.append(base_score)
                all_scores.sort()
                rank = all_scores.index(base_score)
                percentile = (rank / (len(all_scores) - 1)) * 100 if len(all_scores) > 1 else base_score
                return percentile
        
        return base_score
        
    except Exception as e:
        print(f"Error calculating maintenance recency score: {e}")
        return 50

def calculate_paint_condition_score(listing, aircraft_type_listings):
    """Calculate paint condition score"""
    try:
        exterior_condition = listing.get('exterior_condition', '').lower()
        
        # Convert text ratings to numeric scores
        condition_scores = {
            'excellent': 100,
            'very good': 80,
            'good': 60,
            'fair': 40,
            'poor': 20,
            '': 0  # No rating provided
        }
        
        base_score = condition_scores.get(exterior_condition, 0)
        
        # Cross-compare with other listings
        if aircraft_type_listings:
            all_scores = []
            for other in aircraft_type_listings:
                other_condition = other.get('exterior_condition', '').lower()
                other_score = condition_scores.get(other_condition, 0)
                all_scores.append(other_score)
            
            if all_scores:
                all_scores.append(base_score)
                all_scores.sort()
                rank = all_scores.index(base_score)
                percentile = (rank / (len(all_scores) - 1)) * 100 if len(all_scores) > 1 else base_score
                return percentile
        
        return base_score
        
    except Exception as e:
        print(f"Error calculating paint condition score: {e}")
        return 50

def get_resale_value_weights(aircraft_model):
    """Get resale value weights for different aircraft models"""
    # Default weights - can be customized per model
    default_weights = {
        'engine': 0.30,      # Engine hours most important
        'interior': 0.25,    # Interior quality
        'avionics': 0.20,    # Avionics sophistication
        'maintenance': 0.15, # Maintenance recency
        'paint': 0.10        # Paint condition
    }
    
    # Model-specific weights (could be stored in database)
    model_weights = {
        'citation x': {
            'engine': 0.35,
            'interior': 0.20,
            'avionics': 0.25,
            'maintenance': 0.15,
            'paint': 0.05
        },
        'gulfstream g550': {
            'engine': 0.25,
            'interior': 0.30,
            'avionics': 0.25,
            'maintenance': 0.15,
            'paint': 0.05
        }
    }
    
    return model_weights.get(aircraft_model.lower(), default_weights)

def get_engine_tbo(engine_model):
    """Get Time Between Overhaul for different engine models"""
    # Engine TBO database (hours)
    engine_tbos = {
        'pt6a-42': 3500,
        'pt6a-67': 3500,
        'pw306c': 5000,
        'pw307a': 5000,
        'cf34-3a': 6000,
        'br710-c4-11': 6000,
        'tfe731-2': 3000,
        'tfe731-3': 3500,
        'tfe731-40': 4000,
        'tfe731-60': 4000,
        'jt15d-4': 3000,
        'jt15d-5': 3500,
        'ae3007c': 6000,
        'cf700-2d2': 3000,
        'htf7000': 4000,
        'htf7500e': 5000,
        'pw545c': 4000,
        'pw610f': 5000,
        'rolls royce pearl 15': 6000,
        'ge passport': 6000
    }
    
    return engine_tbos.get(engine_model.lower(), 4000)  # Default 4000 hours

def calculate_data_score(listing):
    """
    Calculate Data Score based on listing completeness and verification status.
    Returns 0-100 score based on % of fields completed and verification level.
    """
    try:
        # Required fields for aircraft listings
        required_fields = [
            'title', 'manufacturer', 'model', 'year', 'price', 'location',
            'description', 'airframe_total_time', 'engine_1_manufacturer',
            'engine_1_model', 'engine_1_time_since_new', 'engine_1_time_since_overhaul',
            'interior_condition', 'exterior_condition', 'last_annual_date'
        ]
        
        # Highly valued fields (bonus points)
        bonus_fields = [
            'serial_number', 'registration_number', 'avionics_description',
            'equipment_list', 'maintenance_program', 'damage_history',
            'images', 'specifications'
        ]
        
        # Calculate completeness
        completed_required = 0
        for field in required_fields:
            value = listing.get(field)
            if value and str(value).strip() and str(value).strip() != '0':
                completed_required += 1
        
        completeness_percentage = (completed_required / len(required_fields)) * 100
        
        # Calculate bonus points
        completed_bonus = 0
        for field in bonus_fields:
            value = listing.get(field)
            if value and str(value).strip():
                completed_bonus += 1
        
        bonus_percentage = (completed_bonus / len(bonus_fields)) * 20  # Max 20 bonus points
        
        # Verification score
        verification_score = 0
        verification_status = listing.get('verification_status', 'pending')
        
        if verification_status == 'verified':
            verification_score = 20
        elif verification_status == 'partial':
            verification_score = 10
        elif verification_status == 'pending':
            verification_score = 0
        
        # Penalties for missing critical fields
        penalties = 0
        if not listing.get('engine_1_time_since_new'):
            penalties += 10
        if not listing.get('interior_condition'):
            penalties += 5
        if not listing.get('images'):
            penalties += 10
        
        # Calculate final data score
        data_score = completeness_percentage + bonus_percentage + verification_score - penalties
        
        return max(0, min(100, data_score))
        
    except Exception as e:
        print(f"Error calculating data score: {e}")
        return 0

def calculate_match_score(listing, buyer_preferences):
    """
    Calculate Match Score based on how well the listing fits buyer preferences.
    Uses cross-comparison logic similar to Zillow's "great match" system.
    """
    try:
        if not buyer_preferences:
            return 50  # Default score if no preferences
        
        # Individual match components
        hours_match = calculate_hours_match(listing, buyer_preferences)
        engine_match = calculate_engine_hours_match(listing, buyer_preferences)
        avionics_match = calculate_avionics_match(listing, buyer_preferences)
        interior_match = calculate_interior_match(listing, buyer_preferences)
        maintenance_match = calculate_maintenance_match(listing, buyer_preferences)
        paint_match = calculate_paint_match(listing, buyer_preferences)
        
        # Weighted combination based on buyer priorities
        weights = {
            'hours': buyer_preferences.get('engine_hours_weight', 0.2),
            'engine': buyer_preferences.get('engine_hours_weight', 0.2),
            'avionics': buyer_preferences.get('avionics_weight', 0.2),
            'interior': buyer_preferences.get('interior_weight', 0.2),
            'maintenance': buyer_preferences.get('maintenance_weight', 0.2),
            'paint': buyer_preferences.get('paint_weight', 0.2)
        }
        
        # Normalize weights to sum to 1.0
        total_weight = sum(weights.values())
        if total_weight > 0:
            for key in weights:
                weights[key] /= total_weight
        
        match_score = (
            hours_match * weights['hours'] +
            engine_match * weights['engine'] +
            avionics_match * weights['avionics'] +
            interior_match * weights['interior'] +
            maintenance_match * weights['maintenance'] +
            paint_match * weights['paint']
        )
        
        return max(0, min(100, match_score))
        
    except Exception as e:
        print(f"Error calculating match score: {e}")
        return 50

def calculate_hours_match(listing, buyer_preferences):
    """Calculate match score for total airframe hours"""
    try:
        max_hours = buyer_preferences.get('max_total_hours', 0)
        if not max_hours:
            return 100  # No preference specified
        
        listing_hours = listing.get('airframe_total_time', 0) or 0
        
        if listing_hours <= max_hours:
            # Perfect match or better
            excess_ratio = listing_hours / max_hours if max_hours > 0 else 0
            return max(80, 100 - (excess_ratio * 20))  # Scale from 100 to 80
        else:
            # Over preference
            over_ratio = (listing_hours - max_hours) / max_hours if max_hours > 0 else 1
            return max(0, 80 - (over_ratio * 80))  # Scale from 80 to 0
        
    except Exception as e:
        return 50

def calculate_engine_hours_match(listing, buyer_preferences):
    """Calculate match score for engine hours remaining"""
    try:
        min_remaining = buyer_preferences.get('min_engine_hours_remaining', 0)
        if not min_remaining:
            return 100  # No preference specified
        
        engine_hours = listing.get('engine_1_time_since_new', 0) or 0
        engine_tbo = get_engine_tbo(listing.get('engine_1_model', ''))
        remaining_hours = max(0, engine_tbo - engine_hours)
        
        if remaining_hours >= min_remaining:
            # Perfect match or better
            return 100
        else:
            # Below preference
            ratio = remaining_hours / min_remaining if min_remaining > 0 else 0
            return max(0, ratio * 100)
        
    except Exception as e:
        return 50

def calculate_avionics_match(listing, buyer_preferences):
    """Calculate match score for avionics preference"""
    try:
        preferred_avionics = buyer_preferences.get('preferred_avionics', '').lower()
        if not preferred_avionics:
            return 100  # No preference specified
        
        listing_avionics = (listing.get('avionics_description', '') or '').lower()
        
        if preferred_avionics in listing_avionics:
            return 100  # Perfect match
        
        # Partial matches for avionics families
        avionics_families = {
            'garmin': ['g5000', 'g3000', 'g1000', 'perspective'],
            'collins': ['pro line fusion', 'pro line 21'],
            'honeywell': ['symmetry', 'easy iii', 'ace']
        }
        
        for family, variants in avionics_families.items():
            if preferred_avionics in variants:
                for variant in variants:
                    if variant in listing_avionics:
                        return 80  # Family match
        
        return 20  # No match
        
    except Exception as e:
        return 50

def calculate_interior_match(listing, buyer_preferences):
    """Calculate match score for interior rating"""
    try:
        min_rating = buyer_preferences.get('min_interior_rating', 0)
        if not min_rating:
            return 100  # No preference specified
        
        interior_condition = listing.get('interior_condition', '').lower()
        
        rating_values = {
            'excellent': 5,
            'very good': 4,
            'good': 3,
            'fair': 2,
            'poor': 1,
            '': 0
        }
        
        listing_rating = rating_values.get(interior_condition, 0)
        
        if listing_rating >= min_rating:
            return 100
        elif listing_rating > 0:
            return (listing_rating / min_rating) * 100
        else:
            return 0
        
    except Exception as e:
        return 50

def calculate_maintenance_match(listing, buyer_preferences):
    """Calculate match score for maintenance recency"""
    try:
        max_age_months = buyer_preferences.get('max_maintenance_age_months', 0)
        if not max_age_months:
            return 100  # No preference specified
        
        from datetime import datetime
        last_annual = listing.get('last_annual_date')
        if not last_annual:
            return 0  # No maintenance data
        
        try:
            if isinstance(last_annual, str):
                annual_date = datetime.strptime(last_annual, '%Y-%m-%d')
            else:
                annual_date = last_annual
            
            months_since = ((datetime.now() - annual_date).days / 30.44)  # Average days per month
            
            if months_since <= max_age_months:
                return 100
            else:
                return max(0, 100 - ((months_since - max_age_months) / max_age_months * 100))
        
        except Exception:
            return 0
        
    except Exception as e:
        return 50

def calculate_paint_match(listing, buyer_preferences):
    """Calculate match score for paint condition"""
    try:
        min_rating = buyer_preferences.get('min_paint_rating', 0)
        if not min_rating:
            return 100  # No preference specified
        
        exterior_condition = listing.get('exterior_condition', '').lower()
        
        rating_values = {
            'excellent': 5,
            'very good': 4,
            'good': 3,
            'fair': 2,
            'poor': 1,
            '': 0
        }
        
        listing_rating = rating_values.get(exterior_condition, 0)
        
        if listing_rating >= min_rating:
            return 100
        elif listing_rating > 0:
            return (listing_rating / min_rating) * 100
        else:
            return 0
        
    except Exception as e:
        return 50

@app.route('/api/aircraft-scoring', methods=['POST'])
def api_aircraft_scoring():
    """
    New aircraft scoring system API endpoint
    Implements the exact scoring methodology as described:
    1. Calculate spreadsheet score (average of speed/$, range/$, performance/$, efficiency/$, all-around/$)
    2. Calculate priority score (weighted user preferences as percentages)
    3. Average spreadsheet and priority scores
    4. Average that with all-around/$ score for final recommendation
    """
    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'No data provided'}), 400
        
        priorities = data.get('priorities', {})
        user_inputs = data.get('user_inputs', {})
        
        # Calculate scores for all aircraft
        scored_aircraft = []
        
        for aircraft in AIRCRAFT_DATA:
            # Step 1: Get all-around/$ score as percentage
            all_around_dollar = aircraft.get('best_all_around_dollar', 0)
            # INVERTED: Now the highest all-around dollar value gets the lowest percentage
            all_around_percentage = max(0, min(100, 100 - (all_around_dollar * 10))) if all_around_dollar > 0 else 100
            
            # Step 2: Calculate priority score (weighted user preferences)
            priority_score = 0
            if priorities:
                weighted_scores = []
                total_weight = 0
                
                for metric_key, weight in priorities.items():
                    if weight <= 0:
                        continue
                    
                    aircraft_value = aircraft.get(metric_key, 0)
                    if aircraft_value is None:
                        continue
                    
                    # Normalize to percentage
                    if metric_key == 'price':
                        normalized = max(0, 100 - (aircraft_value / 100000000 * 100))
                    elif metric_key == 'range':
                        normalized = min(100, (aircraft_value / 8000) * 100)
                    elif metric_key == 'speed':
                        normalized = min(100, (aircraft_value / 800) * 100)
                    elif metric_key == 'passengers':
                        normalized = min(100, (aircraft_value / 20) * 100)
                    elif metric_key in ['total_hourly_cost', 'hourly_variable_cost']:
                        normalized = max(0, 100 - (aircraft_value / 15000 * 100))
                    elif metric_key == 'runway_length':
                        normalized = max(0, 100 - (aircraft_value / 8000 * 100))
                    else:
                        normalized = min(100, aircraft_value) if aircraft_value > 0 else 0
                    
                    weighted_scores.append(normalized * weight)
                    total_weight += weight
                
                priority_score = sum(weighted_scores) / total_weight if total_weight > 0 else 50
            else:
                priority_score = 50  # Default if no priorities
            
            # Step 3: Final score = (All-Around/$ + Priority Score) ÷ 2
            final_recommendation_score = (all_around_percentage + priority_score) / 2
            
            scored_aircraft.append({
                'aircraft': aircraft,
                'final_recommendation_score': final_recommendation_score,
                'all_around_percentage': all_around_percentage,
                'priority_score': priority_score,
                'scoring_details': {
                    'all_around_per_dollar': aircraft.get('best_all_around_dollar', 0),
                    'priority_breakdown': {
                        metric: {
                            'value': aircraft.get(metric, 0),
                            'weight': weight,
                            'normalized_score': 0  # Would calculate this properly in production
                        } for metric, weight in priorities.items()
                    }
                }
            })
        
        # Sort by final recommendation score (highest first)
        scored_aircraft.sort(key=lambda x: x['final_recommendation_score'], reverse=True)
        
        return jsonify({
            'aircraft_rankings': scored_aircraft[:50],  # Top 50 recommendations
            'scoring_methodology': {
                'step_1': 'Get all-around/$ score as percentage',
                'step_2': 'Calculate priority score (weighted user preferences as percentages)', 
                'step_3': 'Average all-around/$ score and priority score for final recommendation',
                'formula': '(all_around_% + priority_score) / 2'
            },
            'total_aircraft_evaluated': len(AIRCRAFT_DATA),
            'filters_applied': user_inputs
        })
        
    except Exception as e:
        print(f"Error in aircraft scoring API: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/scoring-demo')
def scoring_demo():
    """Demo page. The live comparison is on the homepage."""
    return redirect(url_for('home') + '#goalFinder')

@app.route('/api/scoring-methodology')
def api_scoring_methodology():
    """Get information about the scoring methodology for frontend display"""
    try:
        return jsonify({
            'methodology': {
                'title': 'Aircraft Recommendation Scoring System',
                'description': 'Combines objective performance metrics with personalized priorities',
                'steps': [
                    {
                        'step': 1,
                        'title': 'All-Around/$ Score',
                        'description': 'Objective performance per dollar metric from spreadsheet',
                        'components': [
                            'All-Around per Dollar (converted to percentage)'
                        ]
                    },
                    {
                        'step': 2,
                        'title': 'Priority Score',
                        'description': 'Weighted user preferences as percentages',
                        'components': [
                            'Price (lower is better)',
                            'Range (higher is better)',
                            'Speed (higher is better)',
                            'Passengers (higher is better)',
                            'Operating Costs (lower is better)'
                        ]
                    },
                    {
                        'step': 3,
                        'title': 'Final Recommendation',
                        'description': 'Average of all-around/$ score and priority score',
                        'formula': '(all_around_% + priority_score) / 2'
                    }
                ]
            },
            'score_ranges': {
                'excellent': {'min': 80, 'max': 100, 'description': 'Outstanding value and performance'},
                'very_good': {'min': 60, 'max': 79, 'description': 'Strong performance and good value'},
                'good': {'min': 40, 'max': 59, 'description': 'Solid performance, reasonable value'},
                'fair': {'min': 20, 'max': 39, 'description': 'Basic performance, limited value'},
                'poor': {'min': 0, 'max': 19, 'description': 'Below average performance and value'}
            },
            'supported_priorities': [
                {'key': 'price', 'name': 'Purchase Price', 'unit': 'USD', 'direction': 'lower_better'},
                {'key': 'range', 'name': 'Range', 'unit': 'NM', 'direction': 'higher_better'},
                {'key': 'speed', 'name': 'Cruise Speed', 'unit': 'KTS', 'direction': 'higher_better'},
                {'key': 'passengers', 'name': 'Passenger Capacity', 'unit': 'seats', 'direction': 'higher_better'},
                {'key': 'total_hourly_cost', 'name': 'Operating Cost', 'unit': 'USD/hr', 'direction': 'lower_better'},
                {'key': 'runway_length', 'name': 'Runway Requirement', 'unit': 'ft', 'direction': 'lower_better'}
            ]
        })
        
    except Exception as e:
        print(f"Error in scoring methodology API: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/test-scoring', methods=['GET'])
def api_test_scoring():
    """Test endpoint to verify the scoring system is working with sample data"""
    try:
        # Sample user priorities for testing
        test_priorities = {
            'price': 0.30,
            'range': 0.25, 
            'speed': 0.20,
            'passengers': 0.15,
            'total_hourly_cost': 0.10
        }
        
        # Get first 5 aircraft for testing
        test_aircraft = AIRCRAFT_DATA[:5]
        results = []
        
        for aircraft in test_aircraft:
            # Calculate scores using the new simplified methodology
            # Step 1: All-around/$ score as percentage
            all_around_dollar = aircraft.get('best_all_around_dollar', 0)
            # INVERTED: Now the highest all-around dollar value gets the lowest percentage
            all_around_percentage = max(0, min(100, 100 - (all_around_dollar * 10))) if all_around_dollar > 0 else 100
            all_around_percentage = max(0, min(100, all_around_percentage))
            
            # Step 2: Priority score
            weighted_scores = []
            total_weight = 0
            
            for metric_key, weight in test_priorities.items():
                aircraft_value = aircraft.get(metric_key, 0)
                if aircraft_value is None:
                    continue
                
                if metric_key == 'price':
                    normalized = max(0, 100 - (aircraft_value / 100000000 * 100))
                elif metric_key == 'range':
                    normalized = min(100, (aircraft_value / 8000) * 100)
                elif metric_key == 'speed':
                    normalized = min(100, (aircraft_value / 800) * 100)
                elif metric_key == 'passengers':
                    normalized = min(100, (aircraft_value / 20) * 100)
                elif metric_key == 'total_hourly_cost':
                    normalized = max(0, 100 - (aircraft_value / 15000 * 100))
                else:
                    normalized = min(100, aircraft_value) if aircraft_value > 0 else 0
                
                weighted_scores.append(normalized * weight)
                total_weight += weight
            
            priority_score = sum(weighted_scores) / total_weight if total_weight > 0 else 50
            priority_score = max(0, min(100, priority_score))
            
            # Step 3: Final score = (All-Around/$ + Priority Score) ÷ 2
            final_score = (all_around_percentage + priority_score) / 2
            final_score = max(0, min(100, final_score))
            
            results.append({
                'aircraft_name': aircraft.get('aircraft_name', 'Unknown'),
                'all_around_percentage': round(all_around_percentage, 2),
                'priority_score': round(priority_score, 2),
                'final_recommendation_score': round(final_score, 2),
                'value_rating': 'Excellent' if final_score <= 20 else 
                              'Very Good' if final_score <= 40 else
                              'Good' if final_score <= 60 else
                              'Fair' if final_score <= 80 else 'Poor'
            })
        
        return jsonify({
            'status': 'success',
            'methodology': 'final_score = (all_around_% + priority_score) / 2',
            'test_priorities': test_priorities,
            'sample_results': results,
            'total_aircraft_available': len(AIRCRAFT_DATA)
        })
        
    except Exception as e:
        return jsonify({
            'status': 'error',
            'error': str(e)
        }), 500

# ===== AVINODE CHARTER INTEGRATION ENDPOINTS =====

@app.route('/api/charter/search', methods=['POST'])
def api_charter_search():
    """Search for available charter aircraft using Avinode integration"""
    try:
        if not avinode_client:
            return jsonify({'error': 'Avinode integration not available'}), 503
        
        data = request.get_json()
        if not data:
            return jsonify({'error': 'No search parameters provided'}), 400
        
        # Extract search parameters
        departure_airport = data.get('departure_airport', '').strip().upper()
        arrival_airport = data.get('arrival_airport', '').strip().upper()
        departure_date = data.get('departure_date')
        passengers = int(data.get('passengers', 1))
        budget_range = data.get('budget_range')
        
        # Validate required parameters
        if not departure_airport or not arrival_airport or not departure_date:
            return jsonify({'error': 'Missing required parameters: departure_airport, arrival_airport, departure_date'}), 400
        
        # Search for charter aircraft
        charter_aircraft = avinode_client.search_charter_aircraft(
            departure_airport=departure_airport,
            arrival_airport=arrival_airport,
            departure_date=departure_date,
            passengers=passengers,
            budget_range=budget_range
        )
        
        return jsonify({
            'success': True,
            'aircraft': charter_aircraft,
            'search_params': {
                'departure_airport': departure_airport,
                'arrival_airport': arrival_airport,
                'departure_date': departure_date,
                'passengers': passengers,
                'budget_range': budget_range
            },
            'total_results': len(charter_aircraft)
        })
        
    except Exception as e:
        logger.error(f"Error in charter search: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/charter/aircraft/<aircraft_id>', methods=['GET'])
def api_charter_aircraft_details(aircraft_id):
    """Get detailed information about a specific charter aircraft"""
    try:
        if not avinode_client:
            return jsonify({'error': 'Avinode integration not available'}), 503
        
        aircraft_details = avinode_client.get_aircraft_details(aircraft_id)
        
        if not aircraft_details:
            return jsonify({'error': 'Aircraft not found'}), 404
        
        return jsonify({
            'success': True,
            'aircraft': aircraft_details
        })
        
    except Exception as e:
        logger.error(f"Error getting aircraft details: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/charter/quote', methods=['POST'])
def api_create_charter_quote():
    """Create a charter quote/booking request"""
    try:
        if not avinode_client:
            return jsonify({'error': 'Avinode integration not available'}), 503
        
        data = request.get_json()
        if not data:
            return jsonify({'error': 'No quote data provided'}), 400
        
        # Extract quote parameters
        aircraft_id = data.get('aircraft_id')
        departure_airport = data.get('departure_airport', '').strip().upper()
        arrival_airport = data.get('arrival_airport', '').strip().upper()
        departure_date = data.get('departure_date')
        passengers = int(data.get('passengers', 1))
        customer_info = data.get('customer_info', {})
        
        # Validate required parameters
        if not all([aircraft_id, departure_airport, arrival_airport, departure_date]):
            return jsonify({'error': 'Missing required parameters'}), 400
        
        # Create charter quote
        quote = avinode_client.create_charter_quote(
            aircraft_id=aircraft_id,
            departure_airport=departure_airport,
            arrival_airport=arrival_airport,
            departure_date=departure_date,
            passengers=passengers,
            customer_info=customer_info
        )
        
        if not quote:
            return jsonify({'error': 'Failed to create quote'}), 500
        
        return jsonify({
            'success': True,
            'quote': quote
        })
        
    except Exception as e:
        logger.error(f"Error creating charter quote: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/charter/quote/<quote_id>/status', methods=['GET'])
def api_charter_quote_status(quote_id):
    """Get the status of a charter quote"""
    try:
        if not avinode_client:
            return jsonify({'error': 'Avinode integration not available'}), 503
        
        quote_status = avinode_client.get_quote_status(quote_id)
        
        if not quote_status:
            return jsonify({'error': 'Quote not found'}), 404
        
        return jsonify({
            'success': True,
            'quote_status': quote_status
        })
        
    except Exception as e:
        logger.error(f"Error getting quote status: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/charter/airports', methods=['GET'])
def api_charter_airports():
    """Get list of airports available for charter operations"""
    try:
        # Common charter airports (in a real implementation, this would come from Avinode)
        charter_airports = [
            {'code': 'LAX', 'name': 'Los Angeles International Airport', 'city': 'Los Angeles', 'state': 'CA'},
            {'code': 'JFK', 'name': 'John F. Kennedy International Airport', 'city': 'New York', 'state': 'NY'},
            {'code': 'ORD', 'name': "O'Hare International Airport", 'city': 'Chicago', 'state': 'IL'},
            {'code': 'MIA', 'name': 'Miami International Airport', 'city': 'Miami', 'state': 'FL'},
            {'code': 'SFO', 'name': 'San Francisco International Airport', 'city': 'San Francisco', 'state': 'CA'},
            {'code': 'DFW', 'name': 'Dallas/Fort Worth International Airport', 'city': 'Dallas', 'state': 'TX'},
            {'code': 'ATL', 'name': 'Hartsfield-Jackson Atlanta International Airport', 'city': 'Atlanta', 'state': 'GA'},
            {'code': 'DEN', 'name': 'Denver International Airport', 'city': 'Denver', 'state': 'CO'},
            {'code': 'LAS', 'name': 'McCarran International Airport', 'city': 'Las Vegas', 'state': 'NV'},
            {'code': 'BOS', 'name': 'Boston Logan International Airport', 'city': 'Boston', 'state': 'MA'},
            {'code': 'SEA', 'name': 'Seattle-Tacoma International Airport', 'city': 'Seattle', 'state': 'WA'},
            {'code': 'PHX', 'name': 'Phoenix Sky Harbor International Airport', 'city': 'Phoenix', 'state': 'AZ'},
            {'code': 'IAH', 'name': 'George Bush Intercontinental Airport', 'city': 'Houston', 'state': 'TX'},
            {'code': 'MCO', 'name': 'Orlando International Airport', 'city': 'Orlando', 'state': 'FL'},
            {'code': 'CLT', 'name': 'Charlotte Douglas International Airport', 'city': 'Charlotte', 'state': 'NC'},
            {'code': 'EWR', 'name': 'Newark Liberty International Airport', 'city': 'Newark', 'state': 'NJ'},
            {'code': 'DTW', 'name': 'Detroit Metropolitan Airport', 'city': 'Detroit', 'state': 'MI'},
            {'code': 'PHL', 'name': 'Philadelphia International Airport', 'city': 'Philadelphia', 'state': 'PA'},
            {'code': 'FLL', 'name': 'Fort Lauderdale-Hollywood International Airport', 'city': 'Fort Lauderdale', 'state': 'FL'},
            {'code': 'BWI', 'name': 'Baltimore/Washington International Airport', 'city': 'Baltimore', 'state': 'MD'}
        ]
        
        return jsonify({
            'success': True,
            'airports': charter_airports
        })
        
    except Exception as e:
        logger.error(f"Error getting charter airports: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/charter/calculate-price', methods=['POST'])
def api_charter_calculate_price():
    """Calculate estimated charter price for a route"""
    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'No route data provided'}), 400
        
        departure_airport = data.get('departure_airport', '').strip().upper()
        arrival_airport = data.get('arrival_airport', '').strip().upper()
        aircraft_type = data.get('aircraft_type', 'light_jet')
        
        if not departure_airport or not arrival_airport:
            return jsonify({'error': 'Missing departure or arrival airport'}), 400
        
        # Calculate distance (simplified)
        distance = avinode_client._calculate_distance(departure_airport, arrival_airport) if avinode_client else 1000
        
        # Estimate flight hours
        flight_hours = distance / 450.0  # Assume 450 knots average speed
        
        # Base hourly rates by aircraft type
        hourly_rates = {
            'turboprop': 2200,
            'light_jet': 3200,
            'midsize_jet': 4500,
            'super_midsize_jet': 5800,
            'heavy_jet': 8500,
            'ultra_long_range': 12000
        }
        
        hourly_rate = hourly_rates.get(aircraft_type, 3200)
        estimated_total = flight_hours * hourly_rate
        
        return jsonify({
            'success': True,
            'price_estimate': {
                'distance_nm': round(distance, 0),
                'flight_hours': round(flight_hours, 1),
                'hourly_rate': hourly_rate,
                'estimated_total': round(estimated_total, 0),
                'aircraft_type': aircraft_type
            }
        })
        
    except Exception as e:
        logger.error(f"Error calculating charter price: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/charter/recommend', methods=['POST'])
def api_charter_recommend():
    """Recommend suitable jet types and specific aircraft for a charter route.
    Inputs: departure_airport, arrival_airport, departure_date, passengers.
    Output: recommended aircraft list with estimated pricing and 10% commission plan.
    """
    try:
        data = request.get_json() or {}
        dep = (data.get('departure_airport') or '').strip().upper()
        arr = (data.get('arrival_airport') or '').strip().upper()
        passengers = int(data.get('passengers') or 1)
        if not dep or not arr:
            return jsonify({'success': False, 'error': 'departure_airport and arrival_airport are required'}), 400

        # Simple recommendation logic without external service
        def distance_fn(a, b):
            return avinode_client._calculate_distance(a, b) if avinode_client else 1000

        # Calculate distance for the route
        distance = distance_fn(dep, arr)
        
        # Filter aircraft that can make the trip
        suitable_aircraft = []
        for aircraft in AIRCRAFT_DATA:
            aircraft_range = aircraft.get('range', 0)
            aircraft_passengers = aircraft.get('passengers', 0)
            
            if aircraft_range >= distance and aircraft_passengers >= passengers:
                suitable_aircraft.append({
                    'aircraft': aircraft,
                    'category': categorize_aircraft(aircraft),
                    'hourly_rate': aircraft.get('charter_rate', 3500),
                    'estimated_total': distance * 2.5  # Simple estimate
                })
        
        recommendations = suitable_aircraft[:10]  # Top 10 recommendations
        meta = {'distance': distance, 'suitable_count': len(suitable_aircraft)}

        return jsonify({'success': True, 'recommendations': recommendations, 'requirements': {'passengers': passengers, **meta}})
    except Exception as e:
        logger.error(f"Error in charter recommend: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

# ===== SCORING MODEL API ENDPOINTS =====

@app.route('/api/scoring/calculate-all', methods=['POST'])
def api_calculate_all_scores():
    """Calculate Priority, Data, and Match scores for all aircraft listings"""
    try:
        # Group listings by aircraft type for cross-comparison
        aircraft_by_type = {}
        
        # For now, use CSV data to simulate marketplace listings
        for aircraft in AIRCRAFT_DATA:
            aircraft_type = f"{aircraft.get('manufacturer', '')} {aircraft.get('model', '')}".strip()
            if aircraft_type not in aircraft_by_type:
                aircraft_by_type[aircraft_type] = []
            aircraft_by_type[aircraft_type].append(aircraft)
        
        scored_aircraft = []
        
        for aircraft_type, type_listings in aircraft_by_type.items():
            for listing in type_listings:
                # Calculate Priority Score
                priority_score = calculate_priority_score_new(listing, type_listings)
                
                # Calculate Data Score
                data_score = calculate_data_score(listing)
                
                # Calculate average Match Score (without specific buyer preferences)
                match_score = 75  # Default good match score
                
                # Find best in category for relative positioning
                category_scores = []
                for other_listing in type_listings:
                    other_priority = calculate_priority_score_new(other_listing, type_listings)
                    category_scores.append(other_priority)
                
                best_in_category = max(category_scores) if category_scores else priority_score
                position = sorted(category_scores, reverse=True).index(priority_score) + 1
                
                scored_aircraft.append({
                    'aircraft': listing,
                    'aircraft_type': aircraft_type,
                    'scores': {
                        'priority_score': round(priority_score, 1),
                        'data_score': round(data_score, 1),
                        'match_score': round(match_score, 1)
                    },
                    'category_info': {
                        'best_in_category': round(best_in_category, 1),
                        'position': position,
                        'total_in_category': len(type_listings)
                    },
                    'score_breakdown': {
                        'priority_components': {
                            'engine_hours': calculate_engine_hours_score(listing, type_listings),
                            'interior_quality': calculate_interior_quality_score(listing, type_listings),
                            'avionics_rank': calculate_avionics_rank_score(listing, type_listings),
                            'maintenance_recency': calculate_maintenance_recency_score(listing, type_listings),
                            'paint_condition': calculate_paint_condition_score(listing, type_listings)
                        }
                    }
                })
        
        # Sort by priority score (highest first)
        scored_aircraft.sort(key=lambda x: x['scores']['priority_score'], reverse=True)
        
        return jsonify({
            'success': True,
            'total_aircraft': len(scored_aircraft),
            'aircraft_types': len(aircraft_by_type),
            'scored_aircraft': scored_aircraft[:50],  # Return top 50
            'scoring_summary': {
                'avg_priority_score': sum(a['scores']['priority_score'] for a in scored_aircraft) / len(scored_aircraft),
                'avg_data_score': sum(a['scores']['data_score'] for a in scored_aircraft) / len(scored_aircraft),
                'avg_match_score': sum(a['scores']['match_score'] for a in scored_aircraft) / len(scored_aircraft)
            }
        })
        
    except Exception as e:
        print(f"Error calculating all scores: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/scoring/buyer-preferences', methods=['POST'])
def api_save_buyer_preferences():
    """Save buyer preferences for match scoring"""
    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'No preferences provided'}), 400
        
        user_id = session.get('user_id')
        session_id = session.get('session_id', 'anonymous')
        db_module.save_buyer_preferences(user_id, session_id, data)
        return jsonify({
            'success': True,
            'message': 'Buyer preferences saved successfully'
        })
        
    except Exception as e:
        print(f"Error saving buyer preferences: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/scoring/match-scores', methods=['POST'])
def api_calculate_match_scores():
    """Calculate match scores for all aircraft based on buyer preferences"""
    try:
        user_id = session.get('user_id')
        session_id = session.get('session_id', 'anonymous')
        preferences = db_module.get_buyer_preferences(user_id, session_id)
        if not preferences:
            return jsonify({'error': 'No buyer preferences found. Please set preferences first.'}), 400
        # Calculate match scores for all aircraft
        aircraft_with_match_scores = []
        
        for aircraft in AIRCRAFT_DATA:
            match_score = calculate_match_score(aircraft, preferences)
            
            # Calculate individual component scores for transparency
            hours_match = calculate_hours_match(aircraft, preferences)
            engine_match = calculate_engine_hours_match(aircraft, preferences)
            avionics_match = calculate_avionics_match(aircraft, preferences)
            interior_match = calculate_interior_match(aircraft, preferences)
            maintenance_match = calculate_maintenance_match(aircraft, preferences)
            paint_match = calculate_paint_match(aircraft, preferences)
            
            aircraft_with_match_scores.append({
                'aircraft': aircraft,
                'match_score': round(match_score, 1),
                'match_components': {
                    'hours_match': round(hours_match, 1),
                    'engine_match': round(engine_match, 1),
                    'avionics_match': round(avionics_match, 1),
                    'interior_match': round(interior_match, 1),
                    'maintenance_match': round(maintenance_match, 1),
                    'paint_match': round(paint_match, 1)
                },
                'match_label': get_match_label(match_score)
            })
        
        # Sort by match score (highest first)
        aircraft_with_match_scores.sort(key=lambda x: x['match_score'], reverse=True)
        return jsonify({
            'success': True,
            'buyer_preferences': preferences,
            'aircraft_matches': aircraft_with_match_scores[:50],  # Top 50 matches
            'total_aircraft': len(aircraft_with_match_scores)
        })
        
    except Exception as e:
        print(f"Error calculating match scores: {e}")
        return jsonify({'error': str(e)}), 500

def get_match_label(score):
    """Convert match score to descriptive label"""
    if score >= 95:
        return "Perfect Match"
    elif score >= 85:
        return "Excellent Match"
    elif score >= 75:
        return "Very Good Match"
    elif score >= 65:
        return "Good Match"
    elif score >= 50:
        return "Fair Match"
    else:
        return "Poor Match"

@app.route('/api/scoring/aircraft/<int:aircraft_id>')
def api_get_aircraft_scores(aircraft_id):
    """Get detailed scoring information for a specific aircraft"""
    try:
        # Find the aircraft
        aircraft = None
        for a in AIRCRAFT_DATA:
            if a.get('id') == aircraft_id:
                aircraft = a
                break
        
        if not aircraft:
            return jsonify({'error': 'Aircraft not found'}), 404
        
        # Find other aircraft of the same type for comparison
        aircraft_type = f"{aircraft.get('manufacturer', '')} {aircraft.get('model', '')}".strip()
        type_listings = [a for a in AIRCRAFT_DATA if f"{a.get('manufacturer', '')} {a.get('model', '')}".strip() == aircraft_type]
        
        # Calculate scores
        priority_score = calculate_priority_score_new(aircraft, type_listings)
        data_score = calculate_data_score(aircraft)
        
        # Get buyer preferences for match score
        user_id = session.get('user_id')
        session_id = session.get('session_id', 'anonymous')
        preferences = db_module.get_buyer_preferences(user_id, session_id)
        match_score = calculate_match_score(aircraft, preferences) if preferences else 50
        
        # Calculate category position
        category_scores = []
        for other_aircraft in type_listings:
            other_priority = calculate_priority_score_new(other_aircraft, type_listings)
            category_scores.append(other_priority)
        
        category_scores.sort(reverse=True)
        position = category_scores.index(priority_score) + 1
        best_in_category = category_scores[0] if category_scores else priority_score
        return jsonify({
            'success': True,
            'aircraft': aircraft,
            'scores': {
                'priority_score': round(priority_score, 1),
                'data_score': round(data_score, 1),
                'match_score': round(match_score, 1)
            },
            'category_comparison': {
                'aircraft_type': aircraft_type,
                'position': position,
                'total_in_category': len(type_listings),
                'best_in_category': round(best_in_category, 1),
                'percentile': round((1 - (position - 1) / len(type_listings)) * 100, 1) if len(type_listings) > 1 else 100
            },
            'detailed_breakdown': {
                'priority_components': {
                    'engine_hours_score': round(calculate_engine_hours_score(aircraft, type_listings), 1),
                    'interior_quality_score': round(calculate_interior_quality_score(aircraft, type_listings), 1),
                    'avionics_rank_score': round(calculate_avionics_rank_score(aircraft, type_listings), 1),
                    'maintenance_recency_score': round(calculate_maintenance_recency_score(aircraft, type_listings), 1),
                    'paint_condition_score': round(calculate_paint_condition_score(aircraft, type_listings), 1),
                    'weights': get_resale_value_weights(aircraft.get('model', ''))
                },
                'data_components': {
                    'completeness_bonus': 'Calculated based on required fields filled',
                    'verification_bonus': aircraft.get('verification_status', 'pending'),
                    'critical_field_penalties': 'Applied for missing engine hours, interior rating, or photos'
                },
                'match_components': {
                    'hours_match': round(calculate_hours_match(aircraft, preferences), 1) if preferences else 'N/A',
                    'engine_match': round(calculate_engine_hours_match(aircraft, preferences), 1) if preferences else 'N/A',
                    'avionics_match': round(calculate_avionics_match(aircraft, preferences), 1) if preferences else 'N/A',
                    'interior_match': round(calculate_interior_match(aircraft, preferences), 1) if preferences else 'N/A',
                    'maintenance_match': round(calculate_maintenance_match(aircraft, preferences), 1) if preferences else 'N/A',
                    'paint_match': round(calculate_paint_match(aircraft, preferences), 1) if preferences else 'N/A'
                } if preferences else 'No buyer preferences set'
            }
        })
    except Exception as e:
        print(f"Error getting aircraft scores: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/scoring-system')
def scoring_system_demo():
    """Demo page. The live comparison is on the homepage."""
    return redirect(url_for('home') + '#goalFinder')

@app.route('/api/scoring/demo-data', methods=['POST'])
def api_demo_scoring_data():
    """Create demo data to showcase the scoring system with realistic values"""
    try:
        # Create some sample marketplace listings with detailed information
        demo_listings = [
            {
                'id': 'demo_1',
                'manufacturer': 'Gulfstream',
                'model': 'G550',
                'aircraft_name': 'G550',
                'year': 2018,
                'price': 25000000,
                'airframe_total_time': 1200,
                'engine_1_manufacturer': 'Rolls-Royce',
                'engine_1_model': 'BR710-C4-11',
                'engine_1_time_since_new': 1100,
                'engine_1_time_since_overhaul': 0,
                'interior_condition': 'excellent',
                'exterior_condition': 'very good',
                'avionics_description': 'G5000 flight deck with PlaneView cockpit',
                'last_annual_date': '2024-01-15',
                'verification_status': 'verified',
                'images': 'uploaded',
                'maintenance_program': 'manufacturer warranty',
                'specifications': 'complete'
            },
            {
                'id': 'demo_2',
                'manufacturer': 'Gulfstream',
                'model': 'G550',
                'aircraft_name': 'G550',
                'year': 2015,
                'price': 22000000,
                'airframe_total_time': 2800,
                'engine_1_manufacturer': 'Rolls-Royce',
                'engine_1_model': 'BR710-C4-11',
                'engine_1_time_since_new': 2650,
                'engine_1_time_since_overhaul': 800,
                'interior_condition': 'good',
                'exterior_condition': 'fair',
                'avionics_description': 'G3000 avionics suite',
                'last_annual_date': '2023-08-10',
                'verification_status': 'partial',
                'images': None,
                'maintenance_program': None,
                'specifications': None
            },
            {
                'id': 'demo_3',
                'manufacturer': 'Gulfstream',
                'model': 'G550',
                'aircraft_name': 'G550',
                'year': 2020,
                'price': 28000000,
                'airframe_total_time': 450,
                'engine_1_manufacturer': 'Rolls-Royce',
                'engine_1_model': 'BR710-C4-11',
                'engine_1_time_since_new': 420,
                'engine_1_time_since_overhaul': 0,
                'interior_condition': 'excellent',
                'exterior_condition': 'excellent',
                'avionics_description': 'G5000 with latest software updates',
                'last_annual_date': '2024-02-20',
                'verification_status': 'verified',
                'images': 'uploaded',
                'maintenance_program': 'manufacturer warranty',
                'specifications': 'complete',
                'serial_number': 'available',
                'registration_number': 'available'
            }
        ]
        
        # Calculate scores for demo listings
        scored_demos = []
        demo_preferences = {
            'max_total_hours': 2000,
            'min_engine_hours_remaining': 2000,
            'preferred_avionics': 'g5000',
            'min_interior_rating': 4,
            'max_maintenance_age_months': 12,
            'min_paint_rating': 3
        }
        
        for listing in demo_listings:
            # Calculate Priority Score
            priority_score = calculate_priority_score_new(listing, demo_listings)
            
            # Calculate Data Score
            data_score = calculate_data_score(listing)
            
            # Calculate Match Score
            match_score = calculate_match_score(listing, demo_preferences)
            
            # Find position in category
            category_scores = []
            for other_listing in demo_listings:
                other_priority = calculate_priority_score_new(other_listing, demo_listings)
                category_scores.append(other_priority)
            
            category_scores.sort(reverse=True)
            position = category_scores.index(priority_score) + 1
            best_in_category = category_scores[0] if category_scores else priority_score
            
            scored_demos.append({
                'listing': listing,
                'scores': {
                    'priority_score': round(priority_score, 1),
                    'data_score': round(data_score, 1),
                    'match_score': round(match_score, 1)
                },
                'category_info': {
                    'aircraft_type': f"{listing['manufacturer']} {listing['model']}",
                    'position': position,
                    'total_in_category': len(demo_listings),
                    'best_in_category': round(best_in_category, 1),
                    'percentile': round((1 - (position - 1) / len(demo_listings)) * 100, 1)
                },
                'explanations': {
                    'priority_explanation': get_priority_explanation(listing, demo_listings),
                    'data_explanation': get_data_explanation(listing),
                    'match_explanation': get_match_explanation(listing, demo_preferences)
                }
            })
        
        # Sort by priority score
        scored_demos.sort(key=lambda x: x['scores']['priority_score'], reverse=True)
        
        return jsonify({
            'success': True,
            'demo_listings': scored_demos,
            'demo_preferences': demo_preferences,
            'scoring_methodology': {
                'priority_score': 'Compares engine hours, interior quality, avionics, maintenance, and paint against other G550s',
                'data_score': 'Based on listing completeness, verification status, and required field completion',
                'match_score': 'How well each aircraft fits your specific preferences and requirements'
            }
        })
        
    except Exception as e:
        print(f"Error creating demo data: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

def get_priority_explanation(listing, type_listings):
    """Generate explanation for priority score"""
    explanations = []
    
    # Engine hours
    engine_hours = listing.get('engine_1_time_since_new', 0)
    engine_tbo = get_engine_tbo(listing.get('engine_1_model', ''))
    remaining = max(0, engine_tbo - engine_hours)
    explanations.append(f"Engine: {remaining:,} hours remaining until TBO")
    
    # Interior condition
    interior = listing.get('interior_condition', 'unknown')
    explanations.append(f"Interior: {interior.title()} condition")
    
    # Avionics
    avionics = listing.get('avionics_description', 'basic')
    if 'g5000' in avionics.lower():
        explanations.append("Avionics: Top-tier G5000 flight deck")
    elif 'g3000' in avionics.lower():
        explanations.append("Avionics: Advanced G3000 suite")
    else:
        explanations.append("Avionics: Standard equipment")
    
    return "; ".join(explanations)

def get_data_explanation(listing):
    """Generate explanation for data score"""
    completeness = 0
    required_fields = ['manufacturer', 'model', 'year', 'price', 'airframe_total_time']
    
    for field in required_fields:
        if listing.get(field):
            completeness += 20
    
    verification = listing.get('verification_status', 'pending')
    if verification == 'verified':
        verification_bonus = 20
    elif verification == 'partial':
        verification_bonus = 10
    else:
        verification_bonus = 0
    
    return f"{completeness}% field completion + {verification_bonus} verification bonus"

def get_match_explanation(listing, preferences):
    """Generate explanation for match score"""
    explanations = []
    
    # Hours check
    max_hours = preferences.get('max_total_hours', 0)
    listing_hours = listing.get('airframe_total_time', 0)
    if max_hours and listing_hours <= max_hours:
        explanations.append(f"✓ {listing_hours:,} hours within {max_hours:,} preference")
    elif max_hours:
        explanations.append(f"✗ {listing_hours:,} hours exceeds {max_hours:,} preference")
    
    # Avionics check
    preferred = preferences.get('preferred_avionics', '').lower()
    listing_avionics = listing.get('avionics_description', '').lower()
    if preferred and preferred in listing_avionics:
        explanations.append(f"✓ Has preferred {preferred.upper()} avionics")
    elif preferred:
        explanations.append(f"✗ Does not have preferred {preferred.upper()} avionics")
    
    return "; ".join(explanations) if explanations else "No specific preferences to match"

# New API endpoints for performance profiles and user listings
_PUBLIC_LISTING_KEYS = (
    'id', 'listing_id', 'is_user_listing', 'aircraft_name', 'name', 'title', 'listing_title',
    'manufacturer', 'category', 'engine_type', 'model',
    'price', 'listing_price', 'catalog_price', 'year', 'hours', 'location',
    'description', 'listing_description', 'image', 'images',
    'wingspan', 'speed', 'range', 'passengers', 'min_crew', 'multi_engine',
    'cabin_volume', 'baggage_volume', 'aircraft_volume', 'cabin_width', 'cabin_length',
    'runway_length', 'max_altitude', 'altitude',
    'aircraft_length', 'aircraft_height', 'cabin_height',
    'best_speed_dollar', 'best_range_dollar', 'best_performance_dollar',
    'best_efficiency_dollar', 'best_all_around_dollar',
    'total_hourly_cost', 'total_fixed_cost', 'total_variable_cost',
    'annual_budget', 'multi_year_total_cost',
    'email', 'contact_email', 'date_range', 'lowest_year', 'highest_year', 'status',
    'serial_number', 'city', 'state',
)


def _public_market_listing(combined):
    """Fields a buyer needs to compare one approved listing. Not the raw spreadsheet row."""
    out = {key: combined.get(key) for key in _PUBLIC_LISTING_KEYS}
    out['is_user_listing'] = True
    out['id'] = combined.get('listing_id') or combined.get('id')
    return out


def _active_market_listings():
    rows = db_module.get_active_user_listings()
    aircraft_map = {aircraft.get('id'): aircraft for aircraft in get_unified_aircraft_data()}
    listings = []
    for row in rows:
        if sections_module.normalize_market(row.get('market')) == 'off_market':
            continue
        combined = _row_to_combined_listing(row, aircraft_map)
        if combined:
            public = _public_market_listing(combined)
            public.update(_seller_public(row.get('user_id')))
            listings.append(public)
    _attach_listing_photos(listings)
    return listings


def _seller_public(user_id):
    """Brokerage shown on a listing. The spreadsheet stays off this payload."""
    if not user_id:
        return {}
    person = get_user_by_id(user_id) or {}
    membership = db_module.team_membership(user_id) or {}
    on_team = membership.get('membership_status') == 'active' and membership.get('subscription_status') == 'active'
    name = ' '.join(part for part in [person.get('first_name'), person.get('last_name')] if part)
    return {
        'seller_id': user_id,
        'seller_name': name,
        'brokerage_name': membership.get('name') if on_team else (person.get('company') or ''),
        'brokerage_category': membership.get('category') if on_team else '',
    }


def _admin_addresses():
    return [e.strip() for e in (os.environ.get('ADMIN_EMAILS') or '').split(',') if e.strip()]


def _notify_admins_charter(inquiry_id, name, email, departure, arrival, aircraft_name):
    """Tell admins a charter request was saved. Silent when mail is not configured."""
    import email_service as email_mod
    addresses = _admin_addresses()
    if not addresses:
        logger.info('Charter inquiry %s saved from %s. Set ADMIN_EMAILS to be notified.', inquiry_id, email)
        return
    subject = f'Charter request: {departure} to {arrival}'
    text = (
        f'{name} ({email}) asked about a charter.\n\n'
        f'{departure} to {arrival}\n'
        f'Aircraft: {aircraft_name or "not chosen"}\n'
        f'Request #{inquiry_id}\n'
    )
    html = f'<p>{text.replace(chr(10), "<br>")}</p>'
    for addr in addresses:
        try:
            email_mod.send_email(addr, subject, html, text)
        except Exception:
            logger.exception('Could not email admin %s about charter %s', addr, inquiry_id)


def _mail_listing_status(email, title, outcome, reason):
    """Tell the seller a listing was approved, rejected, or still pending. Skips when mail is not configured."""
    if not email:
        return False
    try:
        import email_service
        if not email_service.is_configured():
            logger.info('Listing %s %s. Email is not configured.', title, outcome)
            return False
        if outcome == 'approved':
            subject = 'Your JetSchool listing is live'
            text = f'{title or "Your listing"} is approved and visible according to the visibility you chose.'
        elif outcome == 'update_approved':
            subject = 'Your JetSchool listing update is live'
            text = f'The update to {title or "your listing"} is approved. Those changes are now on the listing.'
        elif outcome == 'update_rejected':
            subject = 'Your JetSchool listing update was not approved'
            text = (
                f'The update to {title or "your listing"} was not approved. '
                f'Reason: {reason or "No reason provided"}. '
                f'The listing that is already up is unchanged.'
            )
        elif outcome == 'pending':
            subject = 'Approval pending on your JetSchool listing'
            text = (
                f'Approval is pending for {title or "your listing"}.\n\n'
                f'{reason or "Please update the listing and send it back."}'
            )
        elif outcome == 'changes_requested':
            subject = 'A change was requested on your JetSchool listing'
            text = (
                f'{title or "Your listing"} was sent back so you can fix it.\n\n'
                f'{reason or "Please update the listing."}\n\n'
                f'Edit it, then use Resubmit for review. A listing that is already paid is not charged again.'
            )
        else:
            subject = 'Your JetSchool listing needs changes'
            text = f'{title or "Your listing"} was not approved. Reason: {reason or "No reason provided"}. You can edit it and send it back without paying again.'
        email_service.send_email(email, subject, f'<p>{text.replace(chr(10), "<br>")}</p>', text)
        return True
    except Exception:
        logger.exception('listing status email failed')
        return False


def _notify_admins_new_listing(listing_id, title, seller_email, market='public', kind='new'):
    """Tell every admin account, in the portal and by email, that a listing needs approval."""
    import email_service as email_mod
    addresses = _admin_addresses()
    link = '/admin?highlight=' + str(listing_id)
    if kind in ('deleted', 'sold'):
        link = '/admin?status=' + kind + '&highlight=' + str(listing_id)
    where = 'off market' if market in ('off_market', 'broker_only') else 'the public marketplace'
    if kind == 'sold':
        subject = f'Sold aircraft to approve: {title or ("#" + str(listing_id))}'
        text = (
            f'A seller marked an aircraft sold.\n\n'
            f'{title or "Listing"} #{listing_id}\n'
            f'Seller: {seller_email or "unknown"}\n'
            f'It is off the site and waiting for your approval.\n'
        )
    elif kind == 'deleted':
        subject = f'Deleted aircraft to approve: {title or ("#" + str(listing_id))}'
        text = (
            f'A listing was deleted.\n\n'
            f'{title or "Listing"} #{listing_id}\n'
            f'Seller: {seller_email or "unknown"}\n'
            f'It is off the site and waiting for your approval.\n'
        )
    elif kind == 'update':
        subject = f'Listing update to approve: {title or ("#" + str(listing_id))}'
        text = (
            f'An update is waiting for your approval on JetSchool.\n\n'
            f'{title or "Listing"} #{listing_id}\n'
            f'Seller: {seller_email or "unknown"}\n'
            f'The listing stays as it is until you approve the update.\n'
        )
    elif kind == 'resubmit':
        subject = f'Listing sent back for review: {title or ("#" + str(listing_id))}'
        text = (
            f'A seller sent a listing back after the requested changes.\n\n'
            f'{title or "Listing"} #{listing_id}\n'
            f'Seller: {seller_email or "unknown"}\n'
            f'The listing fee was already paid, so this was not charged again.\n'
        )
    else:
        subject = f'Listing to approve: {title or ("#" + str(listing_id))}'
        text = (
            f'A listing is waiting for your approval on JetSchool.\n\n'
            f'{title or "Listing"} #{listing_id}\n'
            f'Seller: {seller_email or "unknown"}\n'
            f'After approval it goes to {where}.\n'
        )
    try:
        for admin_id in db_module.list_admin_user_ids():
            db_module.create_notification(admin_id, 'listing_approval', subject, text, link)
    except Exception:
        logger.exception('Could not alert admin accounts about listing %s', listing_id)
    if not addresses:
        logger.info('Listing %s is pending approval. Set ADMIN_EMAILS to get these by email.', listing_id)
        return
    page = request.host_url.rstrip('/') + link
    html = f'<p>{text.replace(chr(10), "<br>")}</p><p><a href="{page}">Open the approval queue</a></p>'
    for addr in addresses:
        try:
            email_mod.send_email(addr, subject, html, text)
        except Exception:
            logger.exception('Could not email admin %s about listing %s', addr, listing_id)


@app.route('/api/performance-profiles')
@require_auth
def api_performance_profiles():
    """Logged-in sellers pick a profile by name. Cost columns stay on the server."""
    try:
        profiles = []
        for aircraft in get_unified_aircraft_data():
            profiles.append({
                'id': aircraft.get('id'),
                'name': aircraft.get('aircraft_name', 'Unknown Aircraft'),
                'manufacturer': aircraft.get('manufacturer', 'Unknown'),
                'category': aircraft.get('category', 'Unknown'),
                'range': aircraft.get('range', 0),
                'speed': aircraft.get('speed', 0),
                'passengers': aircraft.get('passengers', 0),
                'max_altitude': aircraft.get('max_altitude', 0),
                'engine_type': aircraft.get('engine_type') or aircraft.get('category'),
            })
        return jsonify(profiles)
    except Exception as e:
        print(f"Error loading performance profiles: {e}")
        return jsonify([]), 500

def _listing_title(year, model, title, manufacturer=''):
    """A listing title starts with the year and the model."""
    year_text = str(year or '').strip()
    if year_text.endswith('.0') and year_text[:-2].isdigit():
        year_text = year_text[:-2]
    model_text = ' '.join(str(model or '').split())
    maker = ' '.join(str(manufacturer or '').split())
    rest = ' '.join(str(title or '').split())
    prefixes = [
        piece for piece in (
            f'{year_text} {maker} {model_text}'.strip(),
            f'{year_text} {model_text}'.strip(),
            f'{maker} {model_text}'.strip(),
            year_text,
            maker,
            model_text,
        ) if piece
    ]
    changed = True
    while rest and changed:
        changed = False
        for piece in prefixes:
            if rest.lower().startswith(piece.lower()):
                rest = rest[len(piece):].lstrip(' -–—,:')
                changed = True
                break
    head = ' '.join(part for part in (year_text, model_text) if part)
    if not head:
        return rest or 'Aircraft listing'
    return f'{head} {rest}'.strip() if rest else head


def _row_to_combined_listing(row, aircraft_map):
    """Build combined listing dict from db row and profile map."""
    listing_id = row['id']
    profile_id = row['profile_id']
    title = row.get('title') or ''
    year = row.get('year')
    price = row.get('price')
    hours = row.get('hours', 0)
    location = row.get('location') or ''
    email = row.get('email') or ''
    description = row.get('description') or ''
    images = row.get('images') or ''
    documents = row.get('documents') or ''
    status = row.get('status') or 'active'
    payment_status = row.get('payment_status') or 'pending'
    engine_type = row.get('engine_type')
    listing_manufacturer = row.get('manufacturer')
    pricing_plan = row.get('pricing_plan') or 'monthly'
    created_at = row.get('created_at')
    updated_at = row.get('updated_at')
    profile = aircraft_map.get(profile_id)
    if profile is None and profile_id is not None:
        try:
            profile = aircraft_map.get(int(profile_id))
        except (TypeError, ValueError):
            profile = None
    if profile is None and profile_id is not None:
        try:
            want = int(profile_id)
        except (TypeError, ValueError):
            want = None
        if want is not None:
            for key, candidate in aircraft_map.items():
                try:
                    if int(key) == want:
                        profile = candidate
                        break
                except (TypeError, ValueError):
                    continue
    if not profile:
        return None
    profile_copy = dict(profile)
    catalog_price = profile_copy.get('price')
    image_list = [img.strip() for img in (images or '').split(',') if img.strip()]
    document_list = [doc.strip() for doc in (documents or '').split(',') if doc.strip()]
    resolved_manufacturer = listing_manufacturer or profile_copy.get('manufacturer') or 'Unknown'
    resolved_engine_type = engine_type or profile_copy.get('engine_type') or profile_copy.get('category') or 'Unknown'
    model_name = profile_copy.get('aircraft_name') or profile_copy.get('name') or ''
    listing_title = _listing_title(year, model_name, title, resolved_manufacturer)
    hero_image = image_list[0] if image_list else profile_copy.get('image', '/static/images/aircraft_placeholder.jpg')
    return {
        **profile_copy,
        'id': listing_id,
        'listing_id': listing_id,
        'profile_id': profile_id,
        'title': listing_title,
        'listing_title': listing_title,
        'price': price,
        'listing_price': price,
        'catalog_price': catalog_price,
        'hours': hours,
        'location': location,
        'city': row.get('city') or '',
        'state': row.get('state') or '',
        'serial_number': row.get('serial_number') or '',
        'contact_email': email,
        'email': email,
        'description': description,
        'listing_description': description,
        'engine_type': resolved_engine_type,
        'manufacturer': resolved_manufacturer,
        'pricing_plan': pricing_plan,
        'market': sections_module.normalize_market(row.get('market')),
        'status': status,
        'payment_status': payment_status,
        'images': image_list,
        'documents': document_list,
        'image': hero_image,
        'year': year or profile_copy.get('year'),
        'created_at': created_at,
        'updated_at': updated_at,
        'is_user_listing': True,
    }


@app.route('/api/user-listings')
def api_user_listings():
    """Approved marketplace listings only. The aircraft spreadsheet is not included."""
    try:
        return jsonify(_active_market_listings())
    except Exception:
        logger.exception("Error loading user listings")
        return jsonify([]), 500

@app.route('/api/user-listings', methods=['POST'])
def api_create_user_listing():
    """Create a new user listing (login required; saved to DB, goes live immediately)."""
    if not session.get('user_id'):
        return jsonify({'error': 'You must be logged in to create a listing. Please register or log in.'}), 401
    try:
        data = request.get_json()
        required_fields = ['profile_id', 'price', 'location', 'email', 'description', 'engine_type', 'manufacturer', 'pricing_plan']
        for field in required_fields:
            if field not in data:
                return jsonify({'error': f'Missing required field: {field}'}), 400
        
        aircraft_data = get_unified_aircraft_data()
        profile = None
        for aircraft in aircraft_data:
            if aircraft.get('id') == data['profile_id']:
                profile = aircraft
                break
        if not profile:
            return jsonify({'error': 'Performance profile not found'}), 404
        
        images_str = ','.join(data.get('images', [])) if data.get('images') else ''
        documents_str = ','.join(data.get('documents', [])) if data.get('documents') else ''
        listing_title = data.get('title') or f"{data.get('manufacturer') or profile.get('manufacturer', '')} {profile.get('aircraft_name', profile.get('name', 'Aircraft'))}".strip()
        if not listing_title:
            listing_title = profile.get('aircraft_name', 'Aircraft Listing')
        year_value = profile.get('year') or datetime.now().year
        valid_pricing_plans = {'monthly', 'six_month'}
        pricing_plan = data.get('pricing_plan', 'monthly')
        if pricing_plan not in valid_pricing_plans:
            return jsonify({'error': 'Invalid pricing plan selected'}), 400

        user_id = session.get('user_id')
        listing_id = db_module.create_user_listing(
            data['profile_id'],
            listing_title,
            year_value,
            float(data['price']),
            data.get('hours', 0),
            data['location'],
            data['email'],
            data.get('description', ''),
            images_str,
            documents_str,
            data.get('engine_type', profile.get('category', 'Unknown')),
            data.get('manufacturer', profile.get('manufacturer', 'Unknown')),
            pricing_plan,
            user_id=user_id,
            market=sections_module.normalize_market(data.get('market')),
            details=data,
        )
        description = _store_listing_number(listing_id, data.get('description', ''))
        
        new_listing = {
            'id': listing_id,
            'profile_id': data['profile_id'],
            'title': listing_title,
            'year': year_value,
            'price': data['price'],
            'hours': data.get('hours', 0),
            'location': data['location'],
            'email': data['email'],
            'description': description,
            'images': data.get('images', []),
            'documents': data.get('documents', []),
            'engine_type': data.get('engine_type', profile.get('category', 'Unknown')),
            'manufacturer': data.get('manufacturer', profile.get('manufacturer', 'Unknown')),
            'pricing_plan': pricing_plan,
            'status': 'pending',
            'payment_status': 'pending',
            'message': 'Listing submitted successfully! Payment required for approval. Admin will review after payment.',
            'name': profile.get('aircraft_name', 'Unknown Aircraft'),
            'category': profile.get('category', 'Unknown'),
            'range': profile.get('range', 0),
            'speed': profile.get('speed', 0),
            'passengers': profile.get('passengers', 0),
            'max_altitude': profile.get('max_altitude', 0),
            'cabin_volume': profile.get('cabin_volume', 0),
            'baggage_volume': profile.get('baggage_volume', 0),
            'image': profile.get('image', '/static/images/aircraft_placeholder.jpg')
        }
        return jsonify(new_listing), 201
    except Exception as e:
        logger.exception("Error creating user listing")
        return jsonify({'error': 'Failed to create listing'}), 500

# =============================================================================
# /api/listings/* — ownership-aware listings API.
# Always uses get_current_user_from_request() — never user_id from the body.
# =============================================================================
@app.route('/api/listings/me')
@require_auth
def api_listings_me():
    """Return only the listings owned by the current user, with status info."""
    user = request.current_user  # type: ignore[attr-defined]
    try:
        rows = db_module.get_listings_by_user_id(user['id'])
        aircraft_data = get_unified_aircraft_data()
        aircraft_map = {a.get('id'): a for a in aircraft_data}
        listing_ids: list[int] = [int(r['id']) for r in rows if r.get('id') is not None]
        media_by_listing = db_module.list_media_for_listings(listing_ids)
        resent = db_module.resubmitted_listing_ids(listing_ids)
        out = []
        trash = []
        for row in rows:
            parked = row.get('status') in ('archived', 'deleted', 'sold')
            combined = _row_to_combined_listing(row, aircraft_map)
            media = media_by_listing.get(int(row.get('id') or 0), [])
            # cover_image = first photo URL (lazy-load gallery on detail page)
            cover = next((m['url'] for m in media if m.get('media_type') == 'photo'), None)
            base = {
                'id': row.get('id'),
                'title': (combined or {}).get('title') or _listing_title(row.get('year'), '', row.get('title')),
                'year': row.get('year'),
                'price': row.get('price'),
                'hours': row.get('hours', 0),
                'location': row.get('location'),
                'market': sections_module.normalize_market(row.get('market')),
                'status': row.get('status'),
                'payment_status': row.get('payment_status'),
                'fee_paid': _listing_fee_is_paid(row),
                'paused': bool(row.get('paused')),
                'serial_number': row.get('serial_number') or '',
                'pricing_plan': row.get('pricing_plan'),
                'rejection_reason': row.get('rejection_reason'),
                'amendment_note': row.get('amendment_note'),
                'review_message': row.get('review_message'),
                'pending_review': bool(db_module.parse_listing_pending(row.get('pending_changes'))),
                'resubmitted': row.get('status') in ('pending', 'unpaid') and int(row.get('id') or 0) in resent,
                'created_at': str(row.get('created_at')) if row.get('created_at') else None,
                'updated_at': str(row.get('updated_at')) if row.get('updated_at') else None,
                'photo_count': sum(1 for m in media if m.get('media_type') == 'photo'),
                'video_count': sum(1 for m in media if m.get('media_type') == 'video'),
                'cover_image': cover,
            }
            if combined:
                base.update({
                    'name': combined.get('name'),
                    'manufacturer': combined.get('manufacturer'),
                    'category': combined.get('category'),
                    'image': cover or combined.get('image'),  # prefer uploaded photo over placeholder
                })
            if parked:
                trash.append(base)
            else:
                out.append(base)
        return jsonify({'listings': out, 'trash': trash, 'total': len(out)}), 200
    except Exception:
        logger.exception('api_listings_me failed')
        return jsonify({'error': 'server_error'}), 500


def _notes_with_listing_number(description, listing_id):
    """Put the generated listing id in the seller notes so both numbers are the same."""
    kept = []
    for line in (description or '').splitlines():
        if line.strip().lower().startswith('listing number:'):
            continue
        kept.append(line)
    body = '\n'.join(kept).strip()
    line = f'Listing number: {listing_id}'
    return f'{body}\n\n{line}'.strip() if body else line


def _store_listing_number(listing_id, description):
    stamped = _notes_with_listing_number(description, listing_id)
    if stamped != (description or '').strip():
        db_module.update_user_listing_fields(listing_id, {'description': stamped})
    return stamped


def _listing_data_from_form(form, user):
    """Map the create-listing form onto the fields the listing saver expects."""
    description = (form.get('description') or '').strip()
    serial = (form.get('serial_number') or '').strip()
    notes = []
    if serial and 'Serial Number:' not in description:
        notes.append('Serial Number: ' + serial)
    contact_name = (form.get('contact_name') or '').strip()
    contact_phone = (form.get('contact_phone') or '').strip()
    if contact_name:
        notes.append('Contact: ' + contact_name)
    if contact_phone:
        notes.append('Phone: ' + contact_phone)
    if notes:
        description = (description + '\n\n' + '\n'.join(notes)).strip()
    email = (form.get('email') or form.get('contact_email') or (user or {}).get('email') or '').strip()
    city = (form.get('city') or '').strip()
    state = (form.get('state') or '').strip()
    location = (form.get('location') or '').strip()
    if city and state:
        location = f'{city}, {state}'
    return {
        'profile_id': form.get('profile_id'),
        'title': (form.get('listing_name') or form.get('title') or '').strip(),
        'price': form.get('price'),
        'location': location,
        'city': city,
        'state': state,
        'email': email,
        'year': form.get('year_model') or form.get('year'),
        'hours': form.get('total_time') if form.get('total_time') not in (None, '') else form.get('hours'),
        'description': description,
        'engine_type': form.get('engine_type'),
        'manufacturer': form.get('manufacturer'),
        'pricing_plan': form.get('pricing_plan') or 'monthly',
        'market': sections_module.normalize_market(form.get('market')),
        'serial_number': (form.get('serial_number') or '').strip(),
        'registration': (form.get('registration') or '').strip(),
        'variant': (form.get('variant') or '').strip(),
        'engine_program': (form.get('engine_program') or '').strip(),
        'engine_hours': form.get('engine_hours'),
        'engine_cycles': form.get('engine_cycles'),
        'maintenance_status': (form.get('maintenance_status') or '').strip(),
        'avionics': (form.get('avionics') or '').strip(),
        'paint_year': form.get('paint_year'),
        'interior_year': form.get('interior_year'),
        'passenger_config': (form.get('passenger_config') or '').strip(),
    }


def _listing_market_choice(user, raw):
    """A listing is public, or off-market for a broker. Private is not a choice."""
    market = sections_module.normalize_market(raw)
    if market == 'private':
        return None, ({
            'error': 'invalid_market',
            'message': 'A listing is either public or off market.',
        }, 400)
    if market == 'broker_only' and not _broker_market_access(user):
        return None, ({
            'error': 'broker_required',
            'message': 'Off-market listings are available on a broker account.',
        }, 403)
    return market, None


def _attach_listing_photos(listings):
    """Photo URLs a buyer can thumb through. Object keys stay off this payload."""
    ids = []
    for item in listings:
        try:
            ids.append(int(item.get('listing_id') or item.get('id')))
        except (TypeError, ValueError):
            continue
    media_map = db_module.list_media_for_listings(ids) if ids else {}
    for item in listings:
        try:
            listing_id = int(item.get('listing_id') or item.get('id'))
        except (TypeError, ValueError):
            listing_id = None
        photos = []
        for media in media_map.get(listing_id, []) if listing_id else []:
            if media.get('media_type') != 'photo':
                continue
            url = media.get('url') or media.get('thumbnail_url')
            if url and url not in photos:
                photos.append(url)
        extra = item.get('images') or []
        if isinstance(extra, str):
            extra = [part.strip() for part in extra.split(',') if part.strip()]
        for url in extra:
            if url and url not in photos:
                photos.append(url)
        item['photos'] = photos
        if photos:
            item['image'] = photos[0]


def _create_listing_for_user(user, data):
    """Save a listing for this account. A public listing is unpaid until Checkout. Off-market is pending.

    Returns (result_dict, None) or (None, (payload, status_code)).
    """
    if not user:
        return None, ({'error': 'auth_required', 'message': 'Sign in before submitting a listing.'}, 401)
    city = str(data.get('city') or '').strip()
    state = str(data.get('state') or '').strip()
    if city and state:
        data['location'] = f'{city}, {state}'
        data['city'] = city
        data['state'] = state
    market, market_err = _listing_market_choice(user, data.get('market'))
    if market_err:
        return None, market_err
    data['market'] = market
    off_market = market == 'broker_only'
    raw_intent = str(data.get('listing_intent') or 'sale').strip().lower()
    if off_market and raw_intent not in ('sale', 'wanted'):
        return None, ({
            'error': 'missing_fields',
            'message': 'Choose whether the aircraft is for sale or wanted.',
        }, 400)
    data['listing_intent'] = raw_intent if off_market else 'sale'
    if off_market:
        if not str(data.get('title') or '').strip() or data.get('profile_id') in (None, '') or data.get('year') in (None, ''):
            return None, ({
                'error': 'missing_fields',
                'message': 'An off-market listing needs a name, a performance profile, and the year.',
            }, 400)
        if data.get('price') in (None, ''):
            data['price'] = 0
        if data.get('hours') in (None, ''):
            data['hours'] = 0
        if not data.get('location'):
            data['location'] = ''
        if not data.get('email'):
            data['email'] = (user or {}).get('email') or ''
    required = ['profile_id', 'year'] if off_market else ['profile_id', 'price', 'location', 'email', 'year', 'hours']
    missing = [f for f in required if data.get(f) in (None, '')]
    if missing:
        return None, ({
            'error': 'missing_fields',
            'fields': missing,
            'message': 'An off-market listing needs a name, a performance profile, and the year.' if off_market else 'Choose an aircraft, then enter the year, hours, price, city, state, and email.',
        }, 400)
    try:
        profile_id = int(data['profile_id'])
        price = float(data['price'] or 0)
        hours = int(data.get('hours') or 0)
        year_value = int(data['year'])
    except (TypeError, ValueError):
        return None, ({
            'error': 'invalid_fields',
            'message': 'Year needs to be a number, and an aircraft has to be selected.',
        }, 400)
    if year_value < 1950 or hours < 0 or (not off_market and price <= 0):
        return None, ({
            'error': 'invalid_fields',
            'message': 'Enter a year from 1950 on.' if off_market else 'Enter a year from 1950 on, hours that are zero or more, and a price above zero.',
        }, 400)
    profile = None
    for aircraft in get_unified_aircraft_data():
        try:
            if int(aircraft.get('id') or 0) == profile_id:
                profile = aircraft
                break
        except (TypeError, ValueError):
            continue
    if not profile:
        return None, ({
            'error': 'profile_not_found',
            'message': 'That aircraft could not be found. Pick one from the list and submit again.',
        }, 404)
    model_name = profile.get('aircraft_name') or profile.get('name') or 'Aircraft'
    maker = data.get('manufacturer') or profile.get('manufacturer') or ''
    title = _listing_title(year_value, model_name, data.get('title'), maker)
    pricing_plan = data.get('pricing_plan') or 'monthly'
    if pricing_plan not in {'monthly', 'six_month'}:
        pricing_plan = 'monthly'
    market = sections_module.normalize_market(data.get('market'))
    needs_payment = _listing_needs_checkout(market)
    if needs_payment and not _stripe_serial(data.get('serial_number')):
        return None, ({
            'error': 'missing_fields',
            'fields': ['serial_number'],
            'message': 'Add the aircraft serial number. It is sent to Stripe with the listing fee.',
        }, 400)
    initial_status = 'unpaid' if needs_payment else 'pending'
    try:
        listing_id = db_module.create_user_listing(
            profile_id, title, year_value, price, hours,
            str(data['location']).strip(), str(data['email']).strip(),
            data.get('description') or '', '', '',
            data.get('engine_type') or profile.get('category') or 'Unknown',
            data.get('manufacturer') or profile.get('manufacturer') or 'Unknown',
            pricing_plan,
            user_id=user['id'],
            status=initial_status,
            market=market,
            details=data,
        )
        _store_listing_number(listing_id, data.get('description') or '')
        if not needs_payment:
            _notify_admins_new_listing(
                listing_id, title, data.get('email') or user.get('email'),
                market=market,
            )
        return {
            'ok': True,
            'id': listing_id,
            'status': initial_status,
            'payment_required': needs_payment,
            'payment_status': 'pending',
        }, None
    except Exception:
        logger.exception('create listing failed')
        return None, ({
            'error': 'server_error',
            'message': 'The listing could not be saved. Please try again.',
        }, 500)


@app.route('/api/listings', methods=['POST'])
@require_auth
def api_listings_create():
    """Create a new listing owned by the current user."""
    user = request.current_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    result, err = _create_listing_for_user(user, data)
    if err:
        payload, status = err
        return jsonify(payload), status
    return jsonify(result), 201


@app.route('/api/listings/import', methods=['POST'])
@require_auth
def api_listings_import():
    """Create pending listings from a brokerage CSV the account is allowed to upload."""
    import csv
    from io import StringIO
    user = request.current_user  # type: ignore[attr-defined]
    upload = request.files.get('file') if request.files else None
    text_body = upload.read().decode('utf-8', errors='replace') if upload else (request.get_data(as_text=True) or '')
    if not text_body.strip():
        return jsonify({'error': 'Upload a CSV with model, year, price, city, and state.'}), 400
    created = []
    skipped = []
    reader = csv.DictReader(StringIO(text_body))
    catalog = get_unified_aircraft_data()
    for index, row in enumerate(reader):
        if index >= 50:
            skipped.append({'row': index + 2, 'reason': 'The first 50 rows were imported. Split the rest into another file.'})
            break
        model = (row.get('model') or row.get('aircraft') or '').strip().lower()
        profile = next((
            item for item in catalog
            if model and model in (item.get('aircraft_name') or '').lower()
        ), None)
        if not profile:
            skipped.append({'row': index + 2, 'reason': 'No matching aircraft model.'})
            continue
        payload = {
            'profile_id': profile.get('id'),
            'year': row.get('year'),
            'price': row.get('price') or row.get('asking_price'),
            'hours': row.get('hours') or row.get('total_time') or 0,
            'city': row.get('city') or '',
            'state': row.get('state') or '',
            'location': ', '.join(part for part in [row.get('city') or '', row.get('state') or ''] if part),
            'email': row.get('email') or user.get('email'),
            'description': row.get('description') or '',
            'registration': row.get('registration') or row.get('tail') or '',
            'serial_number': row.get('serial_number') or row.get('serial') or '',
            'market': 'public',
        }
        result, err = _create_listing_for_user(user, payload)
        if err:
            skipped.append({'row': index + 2, 'reason': err[0].get('message') or err[0].get('error')})
            continue
        created.append(result.get('id'))
    return jsonify({'ok': True, 'created': created, 'skipped': skipped})


@app.route('/api/listings/<int:listing_id>/resubmit', methods=['POST'])
@require_auth
def api_listings_resubmit(listing_id: int):
    """Send a rejected or draft listing back to review. A paid listing is not charged again."""
    user = request.current_user  # type: ignore[attr-defined]
    row = db_module.get_listing_with_owner(listing_id)
    if not row:
        return jsonify({'error': 'not_found'}), 404
    if row.get('user_id') != user['id'] and not user.get('is_admin'):
        return jsonify({'error': 'forbidden'}), 403
    sent_back = row.get('status') in ('rejected', 'draft', 'suspended', 'changes_requested') or (
        row.get('status') == 'pending' and row.get('review_message')
    )
    if not sent_back:
        return jsonify({'error': 'cannot_resubmit', 'message': 'This listing is not waiting to be sent back.'}), 409
    previous = row.get('status')
    if not db_module.resubmit_listing_for_review(listing_id):
        return jsonify({'error': 'server_error'}), 500
    db_module.record_listing_audit(listing_id, user['id'], 'resubmit', previous, 'pending', None)
    _notify_admins_new_listing(
        listing_id, row.get('title'), row.get('email') or user.get('email'),
        market=sections_module.normalize_market(row.get('market')),
        kind='resubmit',
    )
    return jsonify({'ok': True, 'status': 'pending', 'charged_again': False})


@app.route('/api/admin/listings/<int:listing_id>/suspend', methods=['POST'])
@require_admin
def admin_suspend_listing(listing_id):
    admin = request.current_user  # type: ignore[attr-defined]
    row = db_module.get_listing_with_owner(listing_id)
    if not row:
        return jsonify({'error': 'not_found'}), 404
    previous = row.get('status')
    db_module.set_user_listing_status(listing_id, 'suspended')
    db_module.record_listing_audit(listing_id, admin['id'], 'suspend', previous, 'suspended', None)
    return jsonify({'ok': True, 'status': 'suspended'})


@app.route('/api/admin/listings/<int:listing_id>/notes', methods=['POST'])
@require_admin
def admin_listing_notes(listing_id):
    admin = request.current_user  # type: ignore[attr-defined]
    row = db_module.get_listing_with_owner(listing_id)
    if not row:
        return jsonify({'error': 'not_found'}), 404
    data = request.get_json(silent=True) or {}
    notes = data.get('notes') or ''
    db_module.set_listing_admin_notes(listing_id, notes)
    db_module.record_listing_audit(listing_id, admin['id'], 'notes', row.get('status'), row.get('status'), notes)
    return jsonify({'ok': True})


@app.route('/api/admin/listings/<int:listing_id>/audit')
@require_admin
def admin_listing_audit(listing_id):
    return jsonify({'audit': db_module.list_listing_audits(listing_id)})


def _edits_wait_for_approval(row, user):
    """Price, the aircraft, and photos on a live listing wait for an admin."""
    return bool(row and row.get('status') == 'active' and user and not user.get('is_admin'))


# Notes, hours, location, and contact details. Not the price, the aircraft, or who may see the listing.
_LIVE_LISTING_FIELDS = {
    'description', 'hours', 'location', 'city', 'state', 'email',
    'registration', 'variant', 'engine_program', 'engine_hours', 'engine_cycles',
    'maintenance_status', 'avionics', 'paint_year', 'interior_year', 'passenger_config',
}


def _blank_revision():
    return {'fields': {}, 'media_add': [], 'media_remove': [], 'media_order': []}


def _revision_note(row, pending):
    parts = _listing_amendments(row, (pending or {}).get('fields') or {})
    added = len((pending or {}).get('media_add') or [])
    removed = len((pending or {}).get('media_remove') or [])
    if added:
        parts.append(f'Photos added: {added}')
    if removed:
        parts.append(f'Photos removed: {removed}')
    if (pending or {}).get('media_order'):
        parts.append('Photo order changed')
    if not parts:
        return None
    return 'Update waiting for approval. ' + '; '.join(parts)


def _save_listing_revision(listing_id, row, user, pending):
    """Store a staged update and tell admins. Returns the note, or None when nothing is waiting."""
    note = _revision_note(row, pending)
    if not note:
        if row.get('pending_changes'):
            db_module.set_listing_pending_changes(listing_id, None)
        return None
    previous_raw = row.get('pending_changes') or ''
    db_module.set_listing_pending_changes(listing_id, pending)
    db_module.set_listing_amendment(listing_id, note)
    saved = db_module.get_listing_with_owner(listing_id) or {}
    same = (saved.get('pending_changes') or '') == previous_raw and (row.get('amendment_note') or '') == note
    if not same:
        db_module.record_listing_audit(listing_id, user['id'], 'amendment', row.get('status'), row.get('status'), note)
        _notify_admins_new_listing(
            listing_id, row.get('title') or 'Listing', row.get('email') or user.get('email'),
            market=sections_module.normalize_market(row.get('market')),
            kind='update',
        )
    row['pending_changes'] = saved.get('pending_changes')
    row['amendment_note'] = note
    return note


def _apply_pending_listing_update(listing_id, row):
    """Copy a staged update onto the live listing. Used when an admin approves it."""
    pending = db_module.parse_listing_pending(row.get('pending_changes'))
    if not pending:
        return False
    if pending.get('fields'):
        db_module.update_user_listing_fields(listing_id, pending['fields'])
    if pending.get('media_order'):
        db_module.reorder_listing_media(listing_id, pending['media_order'])
    for media_id in pending.get('media_add') or []:
        media = db_module.get_listing_media_row(media_id)
        if media and media.get('listing_id') == listing_id:
            db_module.set_listing_media_published(media_id, True)
    for media_id in pending.get('media_remove') or []:
        media = db_module.get_listing_media_row(media_id)
        if not media or media.get('listing_id') != listing_id:
            continue
        try:
            _r2.delete_object(media['r2_object_key'])
        except Exception:
            logger.exception('R2 delete failed while approving listing %s media %s', listing_id, media_id)
        db_module.delete_listing_media_row(media_id)
    db_module.set_listing_pending_changes(listing_id, None)
    return True


def _drop_pending_listing_update(listing_id, row):
    """Throw away a staged update. The live listing stays as it is."""
    pending = db_module.parse_listing_pending(row.get('pending_changes'))
    if not pending:
        return False
    for media_id in pending.get('media_add') or []:
        media = db_module.get_listing_media_row(media_id)
        if not media or media.get('listing_id') != listing_id:
            continue
        try:
            _r2.delete_object(media['r2_object_key'])
        except Exception:
            logger.exception('R2 delete failed while dropping listing %s media %s', listing_id, media_id)
        db_module.delete_listing_media_row(media_id)
    db_module.set_listing_pending_changes(listing_id, None)
    return True


@app.route('/api/listings/<int:listing_id>', methods=['PATCH'])
@require_auth
def api_listings_patch(listing_id: int):
    """Update a listing. Owners can edit their own; admins can edit any.

    Price, the aircraft, and photos on a live listing wait for approval.
    Notes, hours, location, and contact details save immediately.
    """
    user = request.current_user  # type: ignore[attr-defined]
    row = db_module.get_listing_with_owner(listing_id)
    if not row:
        return jsonify({'error': 'not_found'}), 404
    is_owner = row.get('user_id') == user['id']
    if not is_owner and not user.get('is_admin'):
        return jsonify({'error': 'forbidden'}), 403
    data = request.get_json(silent=True) or {}
    if 'description' in data:
        data['description'] = _notes_with_listing_number(data.get('description') or '', listing_id)
    if 'market' in data:
        market, market_err = _listing_market_choice(user, data.get('market'))
        if market_err:
            payload, status = market_err
            return jsonify(payload), status
        data['market'] = market
    city = str(data.get('city') or '').strip()
    state = str(data.get('state') or '').strip()
    if city and state:
        data['location'] = f'{city}, {state}'
    if _edits_wait_for_approval(row, user):
        pending = db_module.parse_listing_pending(row.get('pending_changes')) or _blank_revision()
        fields = dict(pending.get('fields') or {})
        incoming = db_module.normalize_listing_fields(data)
        live = {key: value for key, value in incoming.items() if key in _LIVE_LISTING_FIELDS}
        held = {key: value for key, value in incoming.items() if key not in _LIVE_LISTING_FIELDS}
        if live:
            db_module.update_user_listing_fields(listing_id, live)
            row = db_module.get_listing_with_owner(listing_id) or row
        for key, value in held.items():
            if _same_listing_value(row.get(key), value):
                fields.pop(key, None)
            else:
                fields[key] = value
        for key in list(fields):
            if key in _LIVE_LISTING_FIELDS:
                fields.pop(key, None)
        pending['fields'] = fields
        if not incoming and not db_module.parse_listing_pending(row.get('pending_changes')):
            return jsonify({'error': 'no_changes'}), 400
        note = _save_listing_revision(listing_id, row, user, pending) if held or fields or pending.get('media_add') or pending.get('media_remove') or pending.get('media_order') else None
        if not note and row.get('pending_changes') and not fields and not pending.get('media_add') and not pending.get('media_remove') and not pending.get('media_order'):
            db_module.set_listing_pending_changes(listing_id, None)
        return jsonify({
            'ok': True,
            'status': 'active',
            'amendment': note,
            'pending_review': bool(note),
        }), 200
    changes = _listing_amendments(row, data)
    if not db_module.update_user_listing_fields(listing_id, data):
        return jsonify({'error': 'no_changes'}), 400
    note = None
    status = row.get('status')
    if changes and is_owner and not user.get('is_admin'):
        note = 'Amendment. ' + '; '.join(changes)
        db_module.set_listing_amendment(listing_id, note)
        if status in ('rejected', 'suspended', 'changes_requested'):
            db_module.resubmit_listing_for_review(listing_id)
            status = 'pending'
        db_module.record_listing_audit(listing_id, user['id'], 'amendment', row.get('status'), status, note)
        _notify_admins_new_listing(
            listing_id, row.get('title') or 'Listing', row.get('email') or user.get('email'),
            market=sections_module.normalize_market(row.get('market')),
        )
    return jsonify({'ok': True, 'status': status, 'amendment': note, 'pending_review': False}), 200


_AMENDMENT_LABELS = {
    'title': 'Name',
    'year': 'Year',
    'price': 'Price',
    'hours': 'Hours',
    'location': 'Location',
    'city': 'City',
    'state': 'State',
    'email': 'Email',
    'description': 'Description',
    'manufacturer': 'Manufacturer',
    'engine_type': 'Engine',
    'serial_number': 'S/N',
    'market': 'Market',
    'profile_id': 'Aircraft',
    'listing_intent': 'Listing',
}


def _listing_amendments(before, fields):
    """Human list of fields that actually changed."""
    allowed = set(_AMENDMENT_LABELS)
    changes = []
    for key, new_value in (fields or {}).items():
        if key not in allowed:
            continue
        old_value = before.get(key)
        if _same_listing_value(old_value, new_value):
            continue
        changes.append(f"{_AMENDMENT_LABELS[key]}: {_show_value(old_value)} → {_show_value(new_value)}")
    return changes


def _same_listing_value(old_value, new_value):
    if old_value in (None, '') and new_value in (None, ''):
        return True
    try:
        if isinstance(old_value, (int, float)) or (isinstance(new_value, (int, float)) and str(old_value).replace('.', '', 1).isdigit()):
            return float(old_value or 0) == float(new_value or 0)
    except (TypeError, ValueError):
        pass
    return str(old_value or '').strip() == str(new_value or '').strip()


def _show_value(value):
    if value in (None, ''):
        return '—'
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


# =============================================================================
# Stripe payments for listings.
# A configured Stripe key sends Submit for approval to Checkout. The listing
# fee is monthly. The amount comes from pricing.py. Set REQUIRE_PAYMENT_FOR_LISTINGS=false to skip it.
# =============================================================================
def _listing_fee_cents() -> int:
    """Server-side price for a new listing subscription. An existing agreement is not changed."""
    return pricing_module.listing_price_cents()


def _stripe_secret() -> str:
    """Secret key only. A publishable key, blank value, or placeholder does not count."""
    raw = os.environ.get('STRIPE_SECRET_KEY') or ''
    key = raw.strip().strip('"').strip("'")
    if key.startswith('sk_') and '...' not in key:
        return key
    return ''


def _stripe_configured() -> bool:
    key = _stripe_secret()
    if not key:
        return False
    stripe.api_key = key
    return True


_payment_links_restored = False
_checkouts_reconciled = False
_refunds_reconciled = False


def _restore_payment_links():
    """Payment Links are no longer a purchase path. Startup does not rewrite them.

    Existing subscriptions created from those links stay in Stripe. New listing
    and brokerage purchases use Checkout Sessions. Deactivate the old links in
    the Stripe Dashboard after this checkout is live so a buyer cannot start a
    subscription that bypasses the listing id.
    """
    global _payment_links_restored
    _payment_links_restored = True
    return


def _log_stripe_setup() -> None:
    raw = (os.environ.get('STRIPE_SECRET_KEY') or '').strip().strip('"').strip("'")
    key = _stripe_secret()
    if key:
        mode = 'live' if key.startswith('sk_live_') else 'test'
        logger.info('Stripe checkout is on (%s mode).', mode)
        if not (os.environ.get('STRIPE_WEBHOOK_SECRET') or '').strip():
            logger.warning(
                'STRIPE_WEBHOOK_SECRET is not set. A finished Checkout updates the listing when the buyer returns. '
                'Renewals, cancellations, and a buyer who closes the tab before returning need the webhook.'
            )
        return
    if raw.startswith('pk_'):
        logger.error(
            'STRIPE_SECRET_KEY is a publishable key. Checkout stays off until Railway has the secret key (sk_test_ or sk_live_).'
        )
    elif raw:
        logger.error('STRIPE_SECRET_KEY is set but is not a Stripe secret key. Checkout stays off.')
    else:
        logger.warning('STRIPE_SECRET_KEY is not set. Checkout stays off.')


_log_stripe_setup()


def _payment_required() -> bool:
    """Checkout runs in production whenever Stripe is configured.

    A local or test process can set REQUIRE_PAYMENT_FOR_LISTINGS=false to skip it.
    That opt-out does not apply in production.
    """
    if not _stripe_configured():
        return False
    flag = (os.environ.get('REQUIRE_PAYMENT_FOR_LISTINGS') or '').strip().lower()
    if flag in ('0', 'false', 'no', 'off') and not db_module.is_production():
        return False
    return True


def _listing_needs_checkout(market) -> bool:
    """Basic listings are free. Checkout stays available only when LISTINGS_REQUIRE_PAYMENT is on.

    Existing Stripe subscriptions are left alone. Turning that flag on later is a business decision.
    """
    if sections_module.normalize_market(market) == 'broker_only':
        return False
    flag = (os.environ.get('LISTINGS_REQUIRE_PAYMENT') or '').strip().lower()
    if flag not in ('1', 'true', 'yes', 'on'):
        return False
    if db_module.is_production():
        return True
    return _payment_required()


def _unix_to_utc(value):
    if not value:
        return None
    try:
        return datetime.utcfromtimestamp(int(value))
    except (TypeError, ValueError, OSError):
        return None


def _subscription_billing_fields(obj):
    """Price and billing period. Item periods win. The 2023-10-16 API still puts them on the subscription."""
    items = _stripe_field(obj, 'items') or {}
    data = _stripe_field(items, 'data') or []
    first = data[0] if data else {}
    price = _stripe_field(first, 'price') or {}
    if not isinstance(price, dict):
        try:
            price = dict(price)
        except Exception:
            price = {}
    recurring = _stripe_field(price, 'recurring') or {}
    amount = _stripe_field(price, 'unit_amount')
    if amount is None:
        amount = _stripe_field(obj, 'amount_paid') or _stripe_field(obj, 'amount_due')
    product = _stripe_field(price, 'product')
    product_id = product.get('id') if isinstance(product, dict) else (product if isinstance(product, str) else None)
    period_end = _unix_to_utc(_stripe_field(first, 'current_period_end') or _stripe_field(obj, 'current_period_end'))
    period_start = _unix_to_utc(_stripe_field(first, 'current_period_start') or _stripe_field(obj, 'current_period_start'))
    return {
        'amount': amount,
        'interval': _stripe_field(recurring, 'interval') or 'month',
        'period_end': period_end,
        'period_start': period_start,
        'price_id': _stripe_field(price, 'id'),
        'product_id': product_id,
    }


def _subscription_price_fields(obj):
    """Amount and interval from a Subscription or Invoice, using the server price when absent."""
    fields = _subscription_billing_fields(obj)
    return fields['amount'], fields['interval'], fields['period_end']


def _listing_checkout_metadata(row):
    meta = {
        'purpose': 'listing_fee',
        'platform': 'jetschoolusa',
        'user_id': str(row.get('user_id') or ''),
        'listing_id': str(row.get('id') or ''),
        'jetschool_user_id': str(row.get('user_id') or ''),
        'jetschool_listing_id': str(row.get('id') or ''),
        'jetschool_billing_type': 'aircraft_listing',
    }
    manufacturer = str(row.get('manufacturer') or '').strip()
    model = str(row.get('model') or row.get('title') or '').strip()
    registration = str(row.get('registration') or '').strip()
    if manufacturer:
        meta['aircraft_manufacturer'] = manufacturer[:200]
    if model:
        meta['aircraft_model'] = model[:200]
    if registration:
        meta['aircraft_registration'] = registration[:40]
    serial = _stripe_serial(row.get('serial_number'))
    if serial:
        meta['serial_number'] = serial
    return meta


def _billing_metadata(metadata):
    """Read the current keys and the older listing_id / user_id keys."""
    metadata = dict(metadata or {})
    if metadata.get('jetschool_listing_id') and not metadata.get('listing_id'):
        metadata['listing_id'] = metadata.get('jetschool_listing_id')
    if metadata.get('jetschool_user_id') and not metadata.get('user_id'):
        metadata['user_id'] = metadata.get('jetschool_user_id')
    if metadata.get('jetschool_billing_type') == 'aircraft_listing' and not metadata.get('purpose'):
        metadata['purpose'] = 'listing_fee'
    return metadata


def _reuse_open_listing_checkout(existing):
    """Return the checkout already started for this listing, or None when it is no longer open."""
    session_id = (existing or {}).get('checkout_session_id')
    if not session_id or not _stripe_configured():
        return None
    try:
        remote = stripe.checkout.Session.retrieve(session_id)
    except Exception:
        logger.exception('Could not read the open listing checkout')
        if existing.get('checkout_url'):
            return {'url': existing.get('checkout_url')}
        return {'error': True}
    remote_status = _stripe_field(remote, 'status')
    if remote_status == 'open' and existing.get('checkout_url'):
        return {'url': existing.get('checkout_url')}
    if remote_status == 'complete' and _checkout_collected(remote):
        return {'already': True}
    if remote_status == 'expired':
        db_module.save_listing_subscription(
            listing_id=existing.get('listing_id'),
            checkout_session_id=session_id,
            status='incomplete_expired',
            billing_status='incomplete',
        )
        db_module.finish_checkout_attempt(existing.get('listing_id'), 'expired', session_id)
    return None


def _start_listing_checkout(user, row):
    """Open Checkout for this owner and this listing. The browser does not set the price."""
    if not user or not row:
        return None
    if not _stripe_configured():
        return {'error': 'Stripe is not connected. The secret key is missing.'}
    existing = db_module.open_listing_subscription(row.get('id'))
    if existing and existing.get('status') in ('active', 'trialing', 'past_due', 'unpaid'):
        return {'already': True}
    if row.get('payment_status') == 'paid' and (row.get('stripe_subscription_id') or (existing and existing.get('stripe_subscription_id'))):
        return {'already': True}
    if existing and existing.get('status') == 'incomplete':
        reused = _reuse_open_listing_checkout(existing)
        if reused and (reused.get('url') or reused.get('already')):
            return reused
    try:
        customer_id = _stripe_customer_for(user)
    except Exception as exc:
        logger.exception('Listing checkout customer creation failed')
        return {'error': _stripe_error_text(exc)}
    if not customer_id:
        return {'error': 'Checkout could not be started.'}
    amount = _listing_fee_cents()
    meta = _listing_checkout_metadata(row)
    reference = _listing_client_reference(row.get('id'), row.get('user_id'), meta.get('serial_number'))
    price_id = _configured_price_id(
        'STRIPE_LISTING_PROMO_PRICE_ID' if amount == pricing_module.PROMO_LISTING_FEE_CENTS else 'STRIPE_LISTING_PRICE_ID',
        'STRIPE_LISTING_PRICE_ID',
    )
    base = _public_base()
    fresh_key = f"listing-{row.get('id')}-{int(datetime.utcnow().timestamp())}"
    try:
        attempt = db_module.start_checkout_attempt(row.get('user_id'), row.get('id'), amount, fresh_key)
        idempotency_key = attempt.get('idempotency_key') or fresh_key
    except Exception:
        logger.exception('Could not store the checkout attempt')
        idempotency_key = fresh_key
    checkout, err = _create_subscription_checkout(
        customer_id, meta, amount, 'Aircraft listing', str(row.get('title') or 'Aircraft listing'),
        f"{base}/dashboard?listing={row.get('id')}&session_id={{CHECKOUT_SESSION_ID}}",
        f"{base}/dashboard?listing={row.get('id')}&checkout=cancel",
        idempotency_key,
        reference=reference,
        price_id=price_id,
    )
    if err == 'missing_customer':
        try:
            customer_id = _stripe_customer_for(user, force_new=True)
        except Exception as exc:
            logger.exception('Listing checkout customer creation failed')
            return {'error': _stripe_error_text(exc)}
        checkout, err = _create_subscription_checkout(
            customer_id, meta, amount, 'Aircraft listing', str(row.get('title') or 'Aircraft listing'),
            f"{base}/dashboard?listing={row.get('id')}&session_id={{CHECKOUT_SESSION_ID}}",
            f"{base}/dashboard?listing={row.get('id')}&checkout=cancel",
            f"{idempotency_key}-cus",
            reference=reference,
            price_id=price_id,
        )
    if not checkout:
        return {'error': err or 'Checkout could not be started.'}
    session_id = _stripe_field(checkout, 'id')
    checkout_url = _stripe_field(checkout, 'url')
    if not checkout_url:
        return {'error': 'Stripe did not return a payment page.'}
    try:
        db_module.save_listing_subscription(
            user_id=row.get('user_id'),
            listing_id=row.get('id'),
            stripe_customer_id=customer_id,
            checkout_session_id=session_id,
            status='incomplete',
            amount_cents=amount,
            agreed_amount_cents=amount,
            currency='usd',
            billing_interval='month',
            match_status='matched',
            cancellation_status='none',
            checkout_url=checkout_url,
            billing_status='incomplete',
            stripe_price_id=price_id,
        )
        db_module.finish_checkout_attempt(row.get('id'), 'open', session_id)
        if session_id:
            db_module.set_listing_payment_session(row.get('id'), session_id)
    except Exception:
        logger.exception('Could not store the listing checkout')
    return {'url': checkout_url}


def _listing_checkout_url(user, listing_id):
    """Public listing Payment Link. None for off-market listings and listings that are already paid."""
    row = db_module.get_listing_with_owner(listing_id)
    if not row or row.get('payment_status') == 'paid':
        return None
    if not _listing_needs_checkout(row.get('market')):
        return None
    return _listing_payment_link(user, listing_id)


@app.route('/api/listings/<int:listing_id>/checkout', methods=['POST'])
@require_auth
def api_listing_checkout(listing_id: int):
    """Create a Stripe Checkout session for the monthly listing fee. Returns {url}."""
    user = request.current_user  # type: ignore[attr-defined]
    if not _billing_request_ok():
        return jsonify({'error': 'forbidden', 'message': 'The billing form expired. Reload the page and try again.'}), 403
    row = db_module.get_listing_with_owner(listing_id)
    if not row:
        return jsonify({'error': 'not_found'}), 404
    if row.get('user_id') != user['id'] and not user.get('is_admin'):
        return jsonify({'error': 'forbidden'}), 403
    if sections_module.normalize_market(row.get('market')) == 'broker_only':
        return jsonify({'skip': True, 'message': 'Off-market listings do not have a listing fee.'}), 200
    if row.get('payment_status') == 'paid':
        return jsonify({'skip': True, 'message': 'Already paid'}), 200
    if not _listing_needs_checkout(row.get('market')):
        return jsonify({'skip': True, 'message': 'Payment not required'}), 200
    open_sub = db_module.open_listing_subscription(listing_id)
    if open_sub and open_sub.get('status') in ('active', 'trialing', 'past_due', 'unpaid'):
        return jsonify({'skip': True, 'message': 'This listing already has a subscription.'}), 200
    url = _listing_checkout_url(user, listing_id)
    if isinstance(url, dict):
        return jsonify({'error': 'stripe_error', 'message': url.get('error') or 'Checkout could not be started.'}), 500
    if url == 'already':
        return jsonify({'skip': True, 'message': 'Already paid'}), 200
    if not url:
        return jsonify({'error': 'stripe_error', 'message': 'Checkout could not be started.'}), 500
    return jsonify({'url': url}), 200


def _listing_checkout_settled(sess, listing_id, user_id) -> bool:
    """True when this Checkout Session is a finished payment for this listing and owner."""
    meta = _checkout_identity(sess)
    if str(meta.get('purpose') or '') != 'listing_fee':
        return False
    if str(meta.get('listing_id') or '') != str(listing_id):
        return False
    if str(meta.get('user_id') or '') != str(user_id):
        return False
    if _stripe_field(sess, 'status') != 'complete':
        return False
    if _stripe_field(sess, 'payment_status') in ('paid', 'no_payment_required'):
        return True
    subscription = _stripe_field(sess, 'subscription')
    subscription_status = subscription.get('status') if isinstance(subscription, dict) else None
    return subscription_status in ('active', 'trialing')


@app.route('/api/listings/<int:listing_id>/confirm-payment', methods=['POST'])
@require_auth
def api_listing_confirm_payment(listing_id: int):
    """Turn a listing on after the buyer comes back from Checkout, without waiting for the webhook."""
    user = request.current_user  # type: ignore[attr-defined]
    row = db_module.get_listing_with_owner(listing_id)
    if not row:
        return jsonify({'error': 'not_found'}), 404
    if row.get('user_id') != user['id'] and not user.get('is_admin'):
        return jsonify({'error': 'forbidden'}), 403
    session_id = ((request.get_json(silent=True) or {}).get('session_id') or '').strip()
    if not session_id or not _stripe_configured():
        return jsonify({'error': 'not_confirmed'}), 400
    if row.get('payment_status') == 'paid':
        return jsonify({'ok': True, 'status': row.get('status'), 'payment_status': 'paid'}), 200
    try:
        sess = stripe.checkout.Session.retrieve(session_id, expand=['subscription'])
    except Exception:
        logger.exception('Listing checkout confirm failed')
        return jsonify({'error': 'stripe_error'}), 502
    if not _listing_checkout_settled(sess, listing_id, row.get('user_id')):
        return jsonify({'error': 'not_confirmed'}), 400
    intent = _stripe_field(sess, 'payment_intent')
    intent_id = intent.get('id') if isinstance(intent, dict) else intent
    subscription = _stripe_field(sess, 'subscription')
    subscription_id = subscription.get('id') if isinstance(subscription, dict) else subscription
    customer_id = _stripe_ref(_stripe_field(sess, 'customer'))
    was_waiting = row.get('status') in ('unpaid', 'draft')
    if not db_module.mark_listing_fee_paid(listing_id, intent_id, session_id, subscription_id, customer_id):
        return jsonify({'error': 'not_confirmed', 'message': 'Payment was not confirmed. The listing stays unpaid.'}), 400
    _grant_free_listing_if_promo(listing_id, sess)
    db_module.set_user_stripe_customer(row.get('user_id'), customer_id)
    amount, interval, period = _subscription_price_fields(subscription if isinstance(subscription, dict) else {})
    db_module.save_listing_subscription(
        user_id=row.get('user_id'),
        listing_id=listing_id,
        stripe_customer_id=customer_id,
        stripe_subscription_id=subscription_id,
        checkout_session_id=session_id,
        status='active',
        amount_cents=amount or _listing_fee_cents(),
        billing_interval=interval or 'month',
        current_period_end=period,
        match_status='matched',
    )
    if was_waiting:
        fresh = db_module.get_listing_with_owner(listing_id) or row
        _notify_admins_new_listing(
            listing_id, fresh.get('title'), fresh.get('email'),
            market=sections_module.normalize_market(fresh.get('market')),
        )
    return jsonify({'ok': True, 'status': 'pending' if was_waiting else row.get('status'), 'payment_status': 'paid'}), 200


@app.route('/api/stripe/webhook', methods=['POST'])
def api_stripe_webhook():
    """Stripe webhook for listing fees and the broker subscription.

    Endpoint: https://jetschoolusa.com/api/stripe/webhook
    Events: checkout.session.completed, checkout.session.async_payment_succeeded,
    customer.subscription.updated, customer.subscription.deleted, invoice.paid,
    invoice.payment_failed, charge.refunded, refund.updated, refund.created,
    charge.dispute.created, charge.dispute.closed, radar.early_fraud_warning.created.
    Set STRIPE_WEBHOOK_SECRET in Railway to the signing secret.
    """
    payload = request.get_data()
    sig = request.headers.get('Stripe-Signature', '')
    secret = (os.environ.get('STRIPE_WEBHOOK_SECRET') or '').strip().strip('"').strip("'")
    try:
        if secret:
            event = stripe.Webhook.construct_event(payload, sig, secret)  # type: ignore[attr-defined]
        else:
            # No signing secret configured: refuse in production (spoofable).
            if db_module.is_production():
                logger.error('Stripe webhook received but STRIPE_WEBHOOK_SECRET is not set')
                return jsonify({'error': 'webhook_secret_not_configured'}), 500
            event = json.loads(payload)
    except Exception:
        logger.exception('Stripe webhook signature verification failed')
        return jsonify({'error': 'invalid_signature'}), 400

    event_id = event.get('id') if isinstance(event, dict) else getattr(event, 'id', None)
    if event_id and not db_module.claim_stripe_event(str(event_id)):
        return jsonify({'received': True, 'duplicate': True}), 200

    try:
        return _handle_stripe_event(event)
    except Exception:
        logger.exception('Stripe webhook was not stored')
        if event_id:
            db_module.release_stripe_event(str(event_id))
        try:
            failed_type = event.get('type') if isinstance(event, dict) else getattr(event, 'type', '')
            db_module.record_billing_audit(None, 'webhook_failed', detail=str(failed_type or 'unknown')[:200])
        except Exception:
            logger.exception('Could not record the webhook failure')
        return jsonify({'error': 'processing_failed'}), 500


def _handle_stripe_event(event):
    """Apply one verified Stripe event. Raise if it was not stored."""
    event_type = event.get('type') if isinstance(event, dict) else event.type
    if event_type in ('checkout.session.completed', 'checkout.session.async_payment_succeeded'):
        sess = event['data']['object'] if isinstance(event, dict) else event.data.object
        session_id = _stripe_field(sess, 'id')
        if not _checkout_collected(sess):
            logger.info('Stripe webhook: session %s is not paid yet', session_id)
            return jsonify({'received': True, 'pending': True}), 200
        outcome = _fulfill_paid_checkout(sess)
        _email_checkout_receipt(sess)
        if outcome.get('broker'):
            logger.info('Stripe webhook: broker account activated from session %s', session_id)
            return jsonify({'received': True}), 200
        listing_id = outcome.get('listing_id')
        if listing_id:
            logger.info('Stripe webhook: listing %s marked paid (session %s)', listing_id, session_id)
            row = db_module.get_listing_with_owner(listing_id)
            if outcome.get('newly_paid') and row and row.get('status') == 'pending':
                _notify_admins_new_listing(
                    listing_id, row.get('title'), row.get('email'),
                    market=sections_module.normalize_market(row.get('market')),
                )
        else:
            logger.warning('Stripe webhook: no listing found for session %s', session_id)
    elif event_type in ('charge.refunded', 'refund.updated', 'refund.created'):
        obj = event['data']['object'] if isinstance(event, dict) else event.data.object
        if not isinstance(obj, dict):
            obj = dict(obj)
        listing_id, payment_status = _reconcile_stripe_refund(event_type, obj)
        if listing_id:
            logger.info('Stripe webhook: listing %s payment_status %s', listing_id, payment_status)
        if event_type == 'charge.refunded' and _stripe_field(obj, 'refunded') is True:
            _end_broker_charge(obj, 'canceled')
    elif event_type == 'checkout.session.expired':
        sess = event['data']['object'] if isinstance(event, dict) else event.data.object
        _expire_listing_checkout(sess)
    elif event_type == 'checkout.session.async_payment_failed':
        sess = event['data']['object'] if isinstance(event, dict) else event.data.object
        _fail_listing_checkout(sess)
    elif event_type in (
        'customer.subscription.created', 'customer.subscription.updated', 'customer.subscription.deleted',
        'invoice.paid', 'invoice.payment_failed', 'invoice.payment_action_required',
    ):
        obj = event['data']['object'] if isinstance(event, dict) else event.data.object
        event_created = event.get('created') if isinstance(event, dict) else getattr(event, 'created', None)
        if event_type != 'invoice.payment_action_required':
            _sync_broker_billing_event(event_type, obj)
        _sync_listing_subscription_event(event_type, obj, event_created=event_created)
        if event_type == 'invoice.paid':
            _activate_listing_from_invoice(obj)
            _match_invoice_checkout(obj)
            _email_invoice_receipt(obj)
    elif event_type in ('charge.dispute.created', 'charge.dispute.closed'):
        obj = event['data']['object'] if isinstance(event, dict) else event.data.object
        _sync_broker_dispute(event_type, obj)
    elif event_type == 'radar.early_fraud_warning.created':
        obj = event['data']['object'] if isinstance(event, dict) else event.data.object
        _sync_broker_fraud_warning(obj)
    return jsonify({'received': True}), 200


def _stripe_ref(value):
    if not value:
        return None
    if isinstance(value, dict):
        return value.get('id')
    return value if isinstance(value, str) else getattr(value, 'id', None)


def _stripe_metadata(obj):
    meta = _stripe_field(obj, 'metadata') or {}
    if isinstance(meta, dict):
        return meta
    try:
        return dict(meta)
    except Exception:
        return {}


def _invoice_receipt_url(obj):
    """Stripe's receipt page for this paid invoice, when the charge is already available."""
    url = _stripe_field(obj, 'hosted_invoice_url') or ''
    charge_id = _stripe_ref(_stripe_field(obj, 'charge'))
    if not charge_id:
        return url or None
    if not _stripe_configured():
        return url or None
    try:
        charge = stripe.Charge.retrieve(charge_id)
    except Exception:
        logger.exception('Stripe receipt lookup failed')
        return url or None
    return _stripe_field(charge, 'receipt_url') or url or None


def _send_payment_receipt(user_id, amount_cents, receipt_url, dedupe_key):
    """Email the payer once per Stripe invoice, including each renewal."""
    try:
        user_id = int(user_id)
    except (TypeError, ValueError):
        return
    if not dedupe_key or not db_module.claim_stripe_event('receipt-' + str(dedupe_key)[:180]):
        return
    person = get_user_by_id(user_id) or {}
    paid = ''
    try:
        if amount_cents is not None:
            paid = f'${int(amount_cents) / 100:.2f} '
    except (TypeError, ValueError):
        paid = ''
    body = f'Stripe received {paid}for your JetSchool account. This payment stays on that account.'
    if receipt_url:
        body += ' Receipt: ' + str(receipt_url)
    db_module.notify_user(user_id, 'billing', 'Payment receipt', body, '/dashboard', person.get('email'))


def _email_checkout_receipt(sess):
    """Receipt for the first payment. The renewal receipt is the paid invoice."""
    try:
        amount = int(_stripe_field(sess, 'amount_total'))
    except (TypeError, ValueError):
        return
    if amount <= 0:
        return
    meta = _checkout_identity(sess)
    invoice_id = _stripe_ref(_stripe_field(sess, 'invoice'))
    if not invoice_id:
        return
    receipt = None
    if _stripe_configured():
        try:
            invoice = stripe.Invoice.retrieve(invoice_id)
            receipt = _invoice_receipt_url(invoice)
            paid = _stripe_field(invoice, 'amount_paid')
            if paid is not None:
                amount = int(paid)
        except Exception:
            logger.exception('Stripe invoice receipt lookup failed')
    _send_payment_receipt(meta.get('user_id'), amount, receipt, invoice_id)


def _email_invoice_receipt(obj):
    """Receipt for a paid invoice, including every monthly renewal."""
    try:
        amount = _stripe_field(obj, 'amount_paid')
        if amount is None:
            amount = _stripe_field(obj, 'amount_due')
        amount = int(amount) if amount is not None else None
    except (TypeError, ValueError):
        amount = None
    if amount is not None and amount <= 0:
        return
    meta = _stripe_metadata(obj)
    user_id = meta.get('user_id')
    if not user_id:
        parent = _stripe_field(obj, 'parent') or {}
        details = parent.get('subscription_details') if isinstance(parent, dict) else _stripe_field(parent, 'subscription_details')
        if isinstance(details, dict):
            user_id = (details.get('metadata') or {}).get('user_id')
    subscription_id = _object_subscription_id(obj)
    if not user_id and subscription_id:
        listing = db_module.find_listing_by_subscription(subscription_id)
        if listing:
            user_id = listing.get('user_id')
        else:
            row = db_module.find_subscription_by_stripe_id(subscription_id)
            if row:
                user_id = row.get('user_id')
            elif _stripe_configured():
                try:
                    user_id = _stripe_metadata(stripe.Subscription.retrieve(subscription_id)).get('user_id')
                except Exception:
                    logger.exception('Stripe subscription lookup failed')
    if not user_id:
        return
    _send_payment_receipt(user_id, amount, _invoice_receipt_url(obj), _stripe_field(obj, 'id') or subscription_id)


def _checkout_collected(sess) -> bool:
    """A Checkout session counts once the invoice is paid or the subscription is live."""
    if _stripe_field(sess, 'payment_status') in ('paid', 'no_payment_required'):
        return True
    subscription = _stripe_field(sess, 'subscription')
    if isinstance(subscription, str) and _stripe_configured():
        try:
            subscription = stripe.Subscription.retrieve(subscription)
        except Exception:
            logger.exception('Stripe subscription lookup failed')
            return False
    status = subscription.get('status') if isinstance(subscription, dict) else getattr(subscription, 'status', None)
    return status in ('active', 'trialing')


def _session_cents(sess, key):
    try:
        value = _stripe_field(sess, key)
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _listing_checkout_comped(sess) -> bool:
    """True when a promotion code took this listing checkout to zero."""
    total = _session_cents(sess, 'amount_total')
    details = _stripe_field(sess, 'total_details') or {}
    try:
        discount = int(_stripe_field(details, 'amount_discount') or 0)
    except (TypeError, ValueError):
        discount = 0
    if total == 0 and discount > 0:
        return True
    discounts = _stripe_field(sess, 'discounts') or []
    if total == 0 and discounts:
        return True
    subscription = _stripe_field(sess, 'subscription')
    if isinstance(subscription, dict):
        discount_obj = subscription.get('discount') or {}
        coupon = discount_obj.get('coupon') if isinstance(discount_obj, dict) else None
        percent = coupon.get('percent_off') if isinstance(coupon, dict) else None
        if percent is not None and float(percent) >= 100 and total in (0, None):
            return True
    return False


def _grant_free_listing_if_promo(listing_id, sess):
    """A finished checkout is free only when the buyer used a promotion code."""
    if not listing_id or not sess or not _listing_checkout_comped(sess):
        return False
    if not pricing_module.listing_promo_open():
        return False
    return db_module.set_free_listing_term(listing_id, pricing_module.free_listing_expires_at())


def _payment_amount(sess):
    """Dollars Stripe collected, in cents. A coupon or a blank amount does not match."""
    for key in ('amount_total', 'amount_subtotal'):
        try:
            amount = int(_stripe_field(sess, key))
        except (TypeError, ValueError):
            continue
        if amount:
            return amount
    return 0


def _payment_email(sess):
    details = _stripe_field(sess, 'customer_details') or {}
    email = _stripe_field(details, 'email') or _stripe_field(sess, 'customer_email') or ''
    return str(email).strip().lower()


def _identity_from_payment(sess):
    """Match a broker charge that has no account reference.

    A listing fee is never chosen from an email address. The listing id has to
    be on the Checkout session or the subscription.
    """
    email = _payment_email(sess)
    user = db_module.get_user_by_email(email) if email else None
    if not user:
        return {}
    amount = _payment_amount(sess)
    if amount == BROKER_FEE_CENTS:
        return {'purpose': 'broker_account', 'user_id': str(user['id'])}
    return {}


def _session_carrying(sess, identity):
    """Copy the paid session and attach the reference the rest of checkout already reads."""
    fields = {}
    for key in (
        'id', 'status', 'payment_status', 'customer', 'subscription', 'payment_intent',
        'customer_details', 'customer_email', 'amount_total', 'amount_subtotal', 'metadata', 'invoice',
    ):
        fields[key] = _stripe_field(sess, key)
    fields['client_reference_id'] = _checkout_reference(identity)
    fields['status'] = fields.get('status') or 'complete'
    return fields


def _label_stripe_purchase(sess, identity):
    """Put the JetSchool account and product on the Stripe customer.

    Checkout saves the company name the buyer typed. The description says whether
    this was a listing or a broker subscription, and which account it belongs to.
    """
    if not _stripe_configured():
        return
    customer_id = _stripe_ref(_stripe_field(sess, 'customer'))
    subscription = _stripe_field(sess, 'subscription')
    subscription_id = subscription.get('id') if isinstance(subscription, dict) else (
        subscription if isinstance(subscription, str) else None
    )
    identity = identity or {}
    try:
        user_id = int(identity.get('user_id') or 0)
    except (TypeError, ValueError):
        user_id = 0
    user = db_module.get_user_by_id(user_id) if user_id else None
    email = ((user or {}).get('email') or _payment_email(sess) or '').strip()
    purpose = identity.get('purpose')
    meta = {}
    if purpose == 'listing_fee':
        try:
            listing = db_module.get_listing_with_owner(int(identity.get('listing_id'))) or {}
        except (TypeError, ValueError):
            listing = {}
        title = listing.get('title') or 'listing'
        serial = _stripe_serial(identity.get('serial_number') or listing.get('serial_number'))
        text = f"JetSchool listing #{identity.get('listing_id')} — {title} — {email}"
        if serial:
            text = f"JetSchool listing #{identity.get('listing_id')} — S/N {serial} — {title} — {email}"
        meta = {
            'purpose': 'listing_fee',
            'listing_id': str(identity.get('listing_id') or ''),
            'user_id': str(user_id or ''),
            'email': email,
            'serial_number': serial,
        }
    elif purpose in ('broker_account', 'broker_team'):
        company = ((user or {}).get('company') or '').strip()
        text = 'JetSchool broker subscription'
        if company:
            text += f' — {company}'
        if email:
            text += f' — {email}'
        meta = {'purpose': purpose, 'user_id': str(user_id or ''), 'email': email}
        if identity.get('team_id'):
            meta['team_id'] = str(identity.get('team_id'))
    else:
        amount = _payment_amount(sess)
        if amount == _listing_fee_cents():
            text = f"JetSchool listing fee $49.99/month — {email or 'no email on the payment'}"
            meta = {'purpose': 'listing_fee', 'email': email}
        elif amount == BROKER_FEE_CENTS:
            text = f"JetSchool broker fee $19.99/month — {email or 'no email on the payment'}"
            meta = {'purpose': 'broker_account', 'email': email}
        else:
            return
    meta = {key: str(value)[:500] for key, value in meta.items() if value}
    text = text[:350]
    try:
        if customer_id:
            stripe.Customer.modify(customer_id, description=text, metadata=meta)
        if subscription_id:
            stripe.Subscription.modify(subscription_id, description=text, metadata=meta)
    except Exception:
        logger.exception('Could not name this purchase in Stripe')


def _listing_before_payment(sess):
    identity = _checkout_identity(sess)
    if identity.get('purpose') != 'listing_fee':
        return None
    try:
        return db_module.get_listing_with_owner(int(identity.get('listing_id')))
    except (TypeError, ValueError):
        return None


def _fulfill_paid_checkout(sess):
    """Mark the listing or broker paid, then name that purchase on the Stripe customer."""
    if not _checkout_collected(sess):
        return {}
    identity = _checkout_identity(sess)
    before = _listing_before_payment(sess)
    broker = False
    if identity.get('purpose') in ('broker_account', 'broker_team'):
        broker = bool(_broker_paid_from_checkout(sess))
    listing_id = _record_listing_checkout(sess)
    if not broker and not listing_id:
        fallback = _identity_from_payment(sess)
        if fallback.get('purpose'):
            carried = _session_carrying(sess, fallback)
            if not before and fallback.get('purpose') == 'listing_fee':
                before = _listing_before_payment(carried)
            if fallback.get('purpose') in ('broker_account', 'broker_team'):
                broker = bool(_broker_paid_from_checkout(carried))
            if fallback.get('purpose') == 'listing_fee':
                listing_id = _record_listing_checkout(carried)
            identity = fallback
            sess = carried
    _label_stripe_purchase(sess, identity)
    newly_paid = bool(listing_id) and (not before or before.get('payment_status') != 'paid')
    return {'broker': broker, 'listing_id': listing_id, 'newly_paid': newly_paid}


def _reconcile_paid_checkouts():
    """Apply Checkout sessions Stripe already completed.

    A buyer who paid and closed the tab never returns here. The customer list in
    Stripe shows the company name they typed, so this is what connects that charge
    to the account and the listing.
    """
    global _checkouts_reconciled
    if _checkouts_reconciled or not _stripe_configured():
        return
    try:
        page = stripe.checkout.Session.list(limit=100, status='complete')
        for sess in page.data or []:
            _fulfill_paid_checkout(sess)
        _checkouts_reconciled = True
    except Exception:
        logger.exception('Could not match Stripe payments to accounts')


def _match_invoice_checkout(obj):
    """A payment-link invoice does not name the listing. The checkout session does."""
    if not _stripe_configured():
        return
    customer_id = _stripe_ref(_stripe_field(obj, 'customer'))
    subscription_id = _object_subscription_id(obj)
    if subscription_id and (
        db_module.find_listing_by_subscription(subscription_id)
        or db_module.find_subscription_by_stripe_id(subscription_id)
    ):
        return
    if not customer_id:
        return
    try:
        page = stripe.checkout.Session.list(customer=customer_id, limit=10)
    except Exception:
        logger.exception('Could not match a paid invoice to checkout')
        return
    for sess in page.data or []:
        sess_subscription = _stripe_field(sess, 'subscription')
        sess_subscription_id = sess_subscription.get('id') if isinstance(sess_subscription, dict) else sess_subscription
        if subscription_id and sess_subscription_id and sess_subscription_id != subscription_id:
            continue
        _fulfill_paid_checkout(sess)


def _record_listing_checkout(sess):
    """Mark the listing paid from a Checkout session, including its subscription."""
    session_id = _stripe_field(sess, 'id')
    intent = _stripe_field(sess, 'payment_intent')
    intent_id = intent.get('id') if isinstance(intent, dict) else intent
    subscription = _stripe_field(sess, 'subscription')
    subscription_id = subscription.get('id') if isinstance(subscription, dict) else (
        subscription if isinstance(subscription, str) else None
    )
    customer_id = _stripe_ref(_stripe_field(sess, 'customer'))
    listing_id = db_module.mark_listing_paid_by_session(session_id, intent_id, subscription_id, customer_id)
    if listing_id:
        _grant_free_listing_if_promo(listing_id, sess)
        owner = db_module.get_listing_with_owner(listing_id) or {}
        db_module.set_user_stripe_customer(owner.get('user_id'), customer_id)
        return listing_id
    meta = _checkout_identity(sess)
    if meta.get('purpose') != 'listing_fee':
        return None
    try:
        listing_id = int(meta.get('listing_id'))
    except (TypeError, ValueError):
        return None
    row = db_module.get_listing_with_owner(listing_id)
    if not row or str(meta.get('user_id') or '') != str(row.get('user_id') or ''):
        return None
    paid = db_module.mark_listing_fee_paid(listing_id, intent_id, session_id, subscription_id, customer_id)
    if paid:
        _grant_free_listing_if_promo(listing_id, sess)
        db_module.set_user_stripe_customer(row.get('user_id'), customer_id)
        amount, interval, period = _subscription_price_fields(subscription if isinstance(subscription, dict) else {})
        db_module.save_listing_subscription(
            user_id=row.get('user_id'),
            listing_id=listing_id,
            stripe_customer_id=customer_id,
            stripe_subscription_id=subscription_id,
            checkout_session_id=session_id,
            status='active',
            amount_cents=amount or _listing_fee_cents(),
            billing_interval=interval or 'month',
            current_period_end=period,
            match_status='matched',
            cancellation_status='none',
        )
    return paid


_reconcile_paid_checkouts()


def _expire_listing_checkout(sess):
    """An abandoned Checkout does not activate the listing."""
    session_id = _stripe_field(sess, 'id')
    meta = _billing_metadata(_stripe_metadata(sess))
    try:
        listing_id = int(meta.get('listing_id') or 0)
    except (TypeError, ValueError):
        listing_id = 0
    if session_id:
        db_module.save_listing_subscription(
            listing_id=listing_id or None,
            checkout_session_id=session_id,
            status='incomplete_expired',
            billing_status='incomplete',
        )
        if listing_id:
            db_module.finish_checkout_attempt(listing_id, 'expired', session_id)


def _fail_listing_checkout(sess):
    """A failed first payment stays unpaid. The listing is not sent for approval."""
    meta = _billing_metadata(_stripe_metadata(sess))
    if meta.get('purpose') not in (None, '', 'listing_fee'):
        return
    try:
        listing_id = int(meta.get('listing_id') or 0)
    except (TypeError, ValueError):
        listing_id = 0
    if not listing_id:
        return
    row = db_module.get_listing_with_owner(listing_id)
    if not row or str(meta.get('user_id') or row.get('user_id')) != str(row.get('user_id')):
        return
    db_module.save_listing_subscription(
        user_id=row.get('user_id'),
        listing_id=listing_id,
        checkout_session_id=_stripe_field(sess, 'id'),
        stripe_customer_id=_stripe_ref(_stripe_field(sess, 'customer')),
        status='incomplete',
        billing_status='unpaid',
        match_status='matched',
    )
    owner = get_user_by_id(row.get('user_id')) or {}
    db_module.notify_user(
        row.get('user_id'), 'billing', 'Listing payment did not go through',
        'The listing is still unpaid. You can start checkout again from the dashboard.',
        '/dashboard#subscriptions', owner.get('email'),
    )


def _listing_from_billing_metadata(metadata, subscription_id=None):
    """Match a Stripe subscription to a listing by stored ids or metadata.

    An email address is not enough to claim a listing.
    """
    metadata = _billing_metadata(metadata)
    listing = db_module.find_listing_by_subscription(subscription_id) if subscription_id else None
    if listing:
        return listing, 'matched'
    stored = db_module.listing_subscription_by_stripe_id(subscription_id) if subscription_id else None
    if stored and stored.get('listing_id') and stored.get('match_status') != 'unmatched':
        row = db_module.get_listing_with_owner(stored.get('listing_id'))
        if row:
            return row, 'matched'
    try:
        listing_id = int(metadata.get('listing_id') or 0)
    except (TypeError, ValueError):
        listing_id = 0
    if not listing_id or metadata.get('purpose') not in (None, '', 'listing_fee'):
        return None, 'unmatched'
    row = db_module.get_listing_with_owner(listing_id)
    if not row:
        return None, 'unmatched'
    meta_user = str(metadata.get('user_id') or '')
    if meta_user and meta_user != str(row.get('user_id') or ''):
        return None, 'unmatched'
    if not meta_user and metadata.get('purpose') != 'listing_fee':
        return None, 'unmatched'
    return row, 'matched'


def _sync_listing_subscription_event(event_type, obj, event_created=None):
    """Keep the billing table aligned with Stripe. A failed renewal stays up for 7 days."""
    metadata = _billing_metadata(_stripe_metadata(obj))
    amount = None
    interval = None
    period = None
    if event_type in ('customer.subscription.created', 'customer.subscription.updated', 'customer.subscription.deleted'):
        subscription_id = _stripe_ref(_stripe_field(obj, 'id'))
        stripe_status = 'canceled' if event_type == 'customer.subscription.deleted' else (_stripe_field(obj, 'status') or 'incomplete')
        billing = _subscription_billing_fields(obj)
        amount, interval, period = billing['amount'], billing['interval'], billing['period_end']
        period_start = billing['period_start']
        price_id = billing['price_id']
        product_id = billing['product_id']
        customer_id = _stripe_ref(_stripe_field(obj, 'customer'))
    elif event_type == 'invoice.payment_failed':
        subscription_id = _object_subscription_id(obj)
        stripe_status = 'past_due'
        customer_id = _stripe_ref(_stripe_field(obj, 'customer'))
        amount = _stripe_field(obj, 'amount_due')
        interval = period = period_start = price_id = product_id = None
    elif event_type == 'invoice.payment_action_required':
        subscription_id = _object_subscription_id(obj)
        stripe_status = None
        customer_id = _stripe_ref(_stripe_field(obj, 'customer'))
        amount = _stripe_field(obj, 'amount_due')
        interval = period = period_start = price_id = product_id = None
    elif event_type == 'invoice.paid':
        subscription_id = _object_subscription_id(obj)
        stripe_status = 'active'
        customer_id = _stripe_ref(_stripe_field(obj, 'customer'))
        amount = _stripe_field(obj, 'amount_paid')
        interval = period = period_start = price_id = product_id = None
    else:
        return
    if not subscription_id:
        return
    if db_module.find_subscription_by_stripe_id(subscription_id) and metadata.get('purpose') != 'listing_fee':
        return
    listing, match_status = _listing_from_billing_metadata(metadata, subscription_id)
    if listing is None and metadata.get('purpose') not in (None, '', 'listing_fee'):
        return
    user_id = (listing or {}).get('user_id')
    listing_id = (listing or {}).get('id')
    if event_type == 'invoice.paid':
        saved = db_module.save_listing_subscription(
            user_id=user_id,
            listing_id=listing_id,
            stripe_customer_id=customer_id,
            stripe_subscription_id=subscription_id,
            status='active',
            amount_cents=amount,
            match_status='matched' if listing_id else 'unmatched',
            event_created=event_created,
            last_payment_at=datetime.utcnow(),
            billing_status='active',
        )
        if saved:
            db_module.save_billing_invoice(
                stripe_invoice_id=_stripe_field(obj, 'id'),
                status='paid',
                user_id=saved.get('user_id'),
                listing_id=saved.get('listing_id'),
                listing_subscription_id=saved.get('id'),
                stripe_subscription_id=subscription_id,
                stripe_customer_id=customer_id,
                amount_cents=amount,
                hosted_invoice_url=_stripe_field(obj, 'hosted_invoice_url'),
                paid_at=datetime.utcnow(),
            )
        return
    if event_type == 'invoice.payment_failed':
        grace = datetime.utcnow() + timedelta(days=db_module.BILLING_GRACE_DAYS)
        saved = db_module.save_listing_subscription(
            user_id=user_id,
            listing_id=listing_id,
            stripe_customer_id=customer_id,
            stripe_subscription_id=subscription_id,
            status='past_due',
            amount_cents=amount,
            past_due_since=datetime.utcnow(),
            grace_until=grace,
            match_status='matched' if listing_id else 'unmatched',
            event_created=event_created,
        )
        db_module.save_billing_invoice(
            stripe_invoice_id=_stripe_field(obj, 'id'),
            status='failed',
            user_id=(saved or {}).get('user_id') or user_id,
            listing_id=(saved or {}).get('listing_id') or listing_id,
            listing_subscription_id=(saved or {}).get('id'),
            stripe_subscription_id=subscription_id,
            stripe_customer_id=customer_id,
            amount_cents=amount,
            hosted_invoice_url=_stripe_field(obj, 'hosted_invoice_url'),
            failure_message='Payment failed',
        )
        if listing and saved and saved.get('status') == 'past_due':
            owner = get_user_by_id(listing.get('user_id')) or {}
            db_module.notify_user(
                listing.get('user_id'), 'billing', 'Listing payment failed',
                'The card for this listing was declined. The listing stays up for 7 days. Update the card in My subscriptions.',
                '/dashboard#subscriptions', owner.get('email'),
            )
        return
    if event_type == 'invoice.payment_action_required':
        db_module.save_billing_invoice(
            stripe_invoice_id=_stripe_field(obj, 'id'),
            status='open',
            user_id=user_id,
            listing_id=listing_id,
            stripe_subscription_id=subscription_id,
            stripe_customer_id=customer_id,
            amount_cents=amount,
            hosted_invoice_url=_stripe_field(obj, 'hosted_invoice_url'),
            failure_message='The bank needs the customer to confirm this payment.',
        )
        if listing:
            owner = get_user_by_id(listing.get('user_id')) or {}
            db_module.notify_user(
                listing.get('user_id'), 'billing', 'Confirm the listing payment',
                'The bank needs you to confirm the listing payment. The listing is not canceled by this notice.',
                '/dashboard#subscriptions', owner.get('email'),
            )
        return
    renewal = period if stripe_status in ('active', 'trialing', 'past_due') and not _stripe_field(obj, 'cancel_at_period_end') else None
    saved = db_module.save_listing_subscription(
        user_id=user_id,
        listing_id=listing_id,
        stripe_customer_id=customer_id,
        stripe_subscription_id=subscription_id,
        status=stripe_status,
        amount_cents=amount,
        billing_interval=interval,
        current_period_end=period,
        current_period_start=period_start,
        next_renewal_at=renewal,
        stripe_price_id=price_id,
        stripe_product_id=product_id,
        cancel_at_period_end=bool(_stripe_field(obj, 'cancel_at_period_end')),
        canceled_at=datetime.utcnow() if stripe_status == 'canceled' else None,
        cancellation_effective_at=datetime.utcnow() if stripe_status == 'canceled' else None,
        cancellation_status='canceled' if stripe_status == 'canceled' else None,
        match_status='matched' if listing_id else 'unmatched',
        event_created=event_created,
        last_reconciled_at=datetime.utcnow(),
    )
    if not listing or not saved:
        return
    if stripe_status in ('canceled', 'unpaid', 'incomplete_expired') and saved.get('status') == 'canceled':
        if db_module.end_listing_subscription(listing.get('id')):
            logger.info('Listing %s left the site because its fee ended', listing.get('id'))
            owner = get_user_by_id(listing.get('user_id')) or {}
            db_module.notify_user(
                listing.get('user_id'), 'billing', 'Listing fee ended',
                'The monthly listing fee stopped, so the listing is off the site until it is paid again.',
                '/dashboard#subscriptions', owner.get('email'),
            )


def _activate_listing_from_invoice(obj):
    """A paid listing-fee invoice turns the listing on when Checkout did not."""
    meta = _stripe_metadata(obj)
    listing_id = meta.get('listing_id') if meta.get('purpose') == 'listing_fee' else None
    if not listing_id:
        subscription_id = _object_subscription_id(obj)
        if not subscription_id or db_module.find_subscription_by_stripe_id(subscription_id):
            return
        if not _stripe_configured():
            return
        try:
            subscription = stripe.Subscription.retrieve(subscription_id)
        except Exception:
            logger.exception('Stripe subscription lookup failed')
            return
        meta = _stripe_metadata(subscription)
        if meta.get('purpose') != 'listing_fee':
            return
        listing_id = meta.get('listing_id')
    try:
        listing_id = int(listing_id)
    except (TypeError, ValueError):
        return
    row = db_module.get_listing_with_owner(listing_id)
    if not row:
        return
    if row.get('payment_status') == 'paid':
        if not row.get('stripe_subscription_id'):
            db_module.mark_listing_fee_paid(
                listing_id,
                subscription_id=_object_subscription_id(obj),
                customer_id=_stripe_ref(_stripe_field(obj, 'customer')),
            )
        return
    was_waiting = row.get('status') in ('unpaid', 'draft') or (
        row.get('status') == 'suspended' and row.get('payment_status') == 'canceled'
    )
    if not db_module.mark_listing_fee_paid(
        listing_id,
        subscription_id=_object_subscription_id(obj),
        customer_id=_stripe_ref(_stripe_field(obj, 'customer')),
    ):
        return
    logger.info('Stripe invoice paid the fee for listing %s', listing_id)
    if was_waiting:
        _notify_admins_new_listing(
            listing_id, row.get('title'), row.get('email'),
            market=sections_module.normalize_market(row.get('market')),
        )


def _local_subscription_state(stripe_status):
    if stripe_status in ('active', 'trialing'):
        return 'active'
    if stripe_status == 'past_due':
        return 'past_due'
    if stripe_status in ('canceled', 'unpaid', 'incomplete_expired'):
        return 'canceled'
    return None


def _object_subscription_id(obj):
    """Subscription id on an Invoice, including the current parent shape."""
    direct = _stripe_ref(_stripe_field(obj, 'subscription'))
    if direct:
        return direct
    parent = _stripe_field(obj, 'parent')
    details = _stripe_field(parent, 'subscription_details') if parent else None
    if isinstance(details, dict):
        return _stripe_ref(details.get('subscription'))
    return _stripe_ref(_stripe_field(details, 'subscription')) if details else None


def _invoice_subscription_id(obj):
    invoice = _stripe_field(obj, 'invoice')
    if not invoice:
        return None
    if not isinstance(invoice, str):
        return _object_subscription_id(invoice)
    if not _stripe_configured():
        return None
    try:
        invoice = stripe.Invoice.retrieve(invoice)
    except Exception:
        logger.exception('Stripe invoice lookup failed')
        return None
    return _object_subscription_id(invoice)


def _linked_subscription_id(obj):
    """Follow a charge, dispute, or fraud warning to its broker subscription."""
    found = _invoice_subscription_id(obj)
    if found:
        return found
    charge = _stripe_field(obj, 'charge')
    if charge and not isinstance(charge, str):
        found = _invoice_subscription_id(charge)
        if found:
            return found
    charge_id = charge if isinstance(charge, str) else None
    if _stripe_field(obj, 'object') == 'charge':
        charge_id = _stripe_ref(_stripe_field(obj, 'id'))
    if not charge_id or not _stripe_configured():
        return None
    try:
        remote = stripe.Charge.retrieve(charge_id)
    except Exception:
        logger.exception('Stripe charge lookup failed')
        return None
    return _invoice_subscription_id(remote)


def _team_id_for_broker(user_id, metadata):
    try:
        team_id = int((metadata or {}).get('team_id') or 0)
    except (TypeError, ValueError):
        team_id = 0
    if team_id:
        return team_id
    membership = db_module.team_membership(user_id)
    if membership and membership.get('is_admin'):
        return membership['id']
    return None


def _apply_broker_subscription_state(subscription_id, local_status, customer_id=None, metadata=None, allow_restore=False):
    """Keep broker access aligned with the Stripe subscription. A failed renewal stays open."""
    if not subscription_id or local_status not in ('active', 'past_due', 'canceled', 'suspended'):
        return None
    metadata = metadata or {}
    row = db_module.find_subscription_by_stripe_id(subscription_id)
    purpose = metadata.get('purpose')
    if row:
        user_id = row.get('user_id')
        sub_type = row.get('subscription_type') or ('broker_team' if purpose == 'broker_team' else 'broker')
    elif local_status == 'active' and purpose in ('broker_account', 'broker_team'):
        try:
            user_id = int(metadata.get('user_id') or 0)
        except (TypeError, ValueError):
            return None
        sub_type = 'broker_team' if purpose == 'broker_team' else 'broker'
        if not user_id:
            return None
    else:
        return None
    previous = (row or {}).get('subscription_status')
    if previous == 'suspended' and local_status == 'active' and not allow_restore:
        return row
    team_id = _team_id_for_broker(user_id, metadata) if sub_type == 'broker_team' else None
    should_grant = local_status == 'active' and previous not in ('active', 'past_due')
    if should_grant:
        state = _record_paid_brokerage(
            user_id,
            customer_id=customer_id,
            subscription_id=subscription_id,
            subscription_type=sub_type,
        )
        if state == 'live' and team_id:
            db_module.set_team_subscription(team_id, 'active')
    else:
        update_user_subscription(
            user_id,
            sub_type,
            stripe_customer_id=customer_id,
            stripe_subscription_id=subscription_id,
            subscription_status=local_status,
        )
        if team_id:
            db_module.set_team_subscription(team_id, 'active' if local_status in ('active', 'past_due') else 'inactive')
    if previous == local_status:
        return row
    person = get_user_by_id(user_id) or {}
    if local_status == 'past_due':
        db_module.notify_user(
            user_id, 'billing', 'Broker payment failed',
            'The card for the JetSchool broker subscription was declined. Update it to keep broker access. Access stays on while the payment is retried.',
            '/dashboard', person.get('email'),
        )
    elif local_status == 'canceled':
        db_module.notify_user(
            user_id, 'billing', 'Broker subscription ended',
            'The JetSchool broker subscription is no longer active, so broker access is off.',
            '/dashboard', person.get('email'),
        )
    elif local_status == 'suspended':
        db_module.notify_user(
            user_id, 'billing', 'Broker access is paused',
            'Broker access is paused while a payment dispute or fraud review is open.',
            '/dashboard', person.get('email'),
        )
    return db_module.find_subscription_by_stripe_id(subscription_id)


def _sync_broker_billing_event(event_type, obj):
    metadata = _stripe_metadata(obj)
    customer_id = _stripe_ref(_stripe_field(obj, 'customer'))
    if event_type == 'customer.subscription.deleted':
        subscription_id = _stripe_ref(_stripe_field(obj, 'id'))
        local_status = 'canceled'
    elif event_type == 'customer.subscription.updated':
        subscription_id = _stripe_ref(_stripe_field(obj, 'id'))
        local_status = _local_subscription_state(_stripe_field(obj, 'status'))
    else:
        subscription_id = _object_subscription_id(obj)
        if event_type == 'invoice.payment_failed':
            row = db_module.find_subscription_by_stripe_id(subscription_id)
            if not row or row.get('subscription_status') not in ('active', 'past_due'):
                return None
            local_status = 'past_due'
        elif event_type == 'invoice.paid':
            row = db_module.find_subscription_by_stripe_id(subscription_id)
            if not row or row.get('subscription_status') == 'suspended':
                return None
            local_status = 'active'
            metadata = metadata or _stripe_metadata(obj)
        else:
            return None
    if not local_status:
        return None
    return _apply_broker_subscription_state(
        subscription_id, local_status, customer_id=customer_id, metadata=metadata,
    )


def _mark_listing_charge(obj, payment_status):
    intent_id = _stripe_ref(_stripe_field(obj, 'payment_intent'))
    if not intent_id:
        return None
    return db_module.reconcile_listing_refund(intent_id, payment_status)


def _end_broker_charge(obj, local_status):
    subscription_id = _linked_subscription_id(obj)
    if not subscription_id:
        return None
    return _apply_broker_subscription_state(subscription_id, local_status)


def _sync_broker_dispute(event_type, obj):
    status = _stripe_field(obj, 'status')
    if event_type == 'charge.dispute.closed' and status == 'won':
        _mark_listing_charge(obj, 'paid')
        subscription_id = _linked_subscription_id(obj)
        if subscription_id:
            _apply_broker_subscription_state(subscription_id, 'active', allow_restore=True)
        return
    _mark_listing_charge(obj, 'disputed')
    _end_broker_charge(obj, 'suspended')


def _sync_broker_fraud_warning(obj):
    _mark_listing_charge(obj, 'fraud_review')
    _end_broker_charge(obj, 'suspended')


def _stripe_dict(obj):
    if isinstance(obj, dict):
        return obj
    keys = (
        'id', 'object', 'status', 'amount', 'amount_refunded', 'refunded',
        'payment_intent', 'charge', 'invoice', 'customer', 'metadata',
    )
    return {key: _stripe_field(obj, key) for key in keys}


def _refund_listing_target(obj):
    """The listing this charge belongs to, and the subscription on that charge."""
    sources = [obj]
    charge = obj.get('charge') if isinstance(obj.get('charge'), dict) else None
    if charge:
        sources.append(charge)
    for source in sources:
        meta = _stripe_metadata(source)
        if meta.get('purpose') == 'listing_fee' and meta.get('listing_id'):
            return meta.get('listing_id'), _linked_subscription_id(source)
    source = charge or obj
    subscription_id = _linked_subscription_id(source)
    if subscription_id and db_module.find_subscription_by_stripe_id(subscription_id):
        return None, subscription_id
    if subscription_id:
        listing = db_module.find_listing_by_subscription(subscription_id)
        if listing:
            return listing.get('id'), subscription_id
        if _stripe_configured():
            try:
                remote = stripe.Subscription.retrieve(subscription_id)
            except Exception:
                logger.exception('Stripe subscription lookup failed')
                remote = None
            meta = _stripe_metadata(remote) if remote is not None else {}
            if meta.get('purpose') == 'listing_fee' and meta.get('listing_id'):
                return meta.get('listing_id'), subscription_id
    customer_id = _stripe_ref(_stripe_field(source, 'customer'))
    intent_id = _stripe_ref(obj.get('payment_intent'))
    if customer_id and _stripe_configured():
        try:
            page = stripe.checkout.Session.list(customer=customer_id, limit=20)
        except Exception:
            logger.exception('Could not match a refund to checkout')
            page = None
        for sess in (page.data if page is not None else []) or []:
            identity = _checkout_identity(sess)
            if identity.get('purpose') != 'listing_fee':
                continue
            sess_intent = _stripe_ref(_stripe_field(sess, 'payment_intent'))
            sess_subscription = _stripe_field(sess, 'subscription')
            sess_subscription_id = sess_subscription.get('id') if isinstance(sess_subscription, dict) else sess_subscription
            if intent_id and sess_intent and sess_intent != intent_id:
                continue
            if subscription_id and sess_subscription_id and sess_subscription_id != subscription_id:
                continue
            return identity.get('listing_id'), subscription_id or sess_subscription_id
        rows = [
            row for row in db_module.find_listings_by_stripe_customer(customer_id)
            if row.get('payment_status') != 'refunded'
        ]
        if len(rows) == 1:
            return rows[0].get('id'), subscription_id
    return None, subscription_id


def _reconcile_stripe_refund(event_type: str, obj: dict):
    """Map a settled Stripe refund onto the listing it paid for.

    A pending, failed, or unmatched event does not mark a refund and does not
    change whether the listing is published.
    """
    obj = _stripe_dict(obj)
    intent_id = _stripe_ref(obj.get('payment_intent'))
    payment_status = None
    if event_type == 'charge.refunded':
        try:
            amount = int(obj.get('amount') or 0)
            refunded_amount = int(obj.get('amount_refunded') or 0)
        except (TypeError, ValueError):
            return None, None
        if refunded_amount <= 0 or amount <= 0:
            return None, None
        payment_status = 'refunded' if obj.get('refunded') is True or refunded_amount >= amount else 'partially_refunded'
    elif obj.get('status') == 'succeeded':
        try:
            refund_amount = int(obj.get('amount') or 0)
        except (TypeError, ValueError):
            return None, None
        if refund_amount <= 0:
            return None, None
        charge = obj.get('charge') if isinstance(obj.get('charge'), dict) else None
        if isinstance(obj.get('charge'), str) and _stripe_configured():
            try:
                remote = stripe.Charge.retrieve(obj.get('charge'))
                charge = _stripe_dict(remote)
                obj = dict(obj)
                obj['charge'] = charge
                if not intent_id:
                    intent_id = _stripe_ref(charge.get('payment_intent'))
            except Exception:
                logger.exception('Stripe charge lookup failed')
                charge = None
        if charge:
            try:
                charge_amount = int(charge.get('amount') or 0)
                charge_refunded = int(charge.get('amount_refunded') or refund_amount)
            except (TypeError, ValueError):
                return None, None
            if charge_amount <= 0 or charge_refunded <= 0:
                return None, None
            payment_status = 'refunded' if charge.get('refunded') is True or charge_refunded >= charge_amount else 'partially_refunded'
            if not intent_id:
                intent_id = _stripe_ref(charge.get('payment_intent'))
        else:
            payment_status = 'refund_recorded'
    if not payment_status:
        return None, None
    listing_id, subscription_id = _refund_listing_target(obj)
    return db_module.reconcile_listing_refund(
        intent_id, payment_status, listing_id=listing_id, subscription_id=subscription_id,
    ), payment_status


def _reconcile_refunds():
    """Show refunds Stripe already issued on the listing that was paid."""
    global _refunds_reconciled
    if _refunds_reconciled or not _stripe_configured():
        return
    try:
        page = stripe.Refund.list(limit=100)
        for refund in page.data or []:
            if _stripe_field(refund, 'status') != 'succeeded':
                continue
            _reconcile_stripe_refund('refund.updated', refund)
        _refunds_reconciled = True
    except Exception:
        logger.exception('Could not apply Stripe refunds to listings')


_reconcile_refunds()


@app.route('/api/listings/<int:listing_id>/mine', methods=['GET'])
@require_auth
def api_listing_mine(listing_id: int):
    """Owner/admin: fetch a listing in ANY status (for the edit form)."""
    user = request.current_user  # type: ignore[attr-defined]
    row = db_module.get_listing_with_owner(listing_id)
    if not row:
        return jsonify({'error': 'not_found'}), 404
    if row.get('user_id') != user['id'] and not user.get('is_admin'):
        return jsonify({'error': 'forbidden'}), 403
    out = dict(row)
    if not user.get('is_admin'):
        for private_key in ('admin_notes', 'payment_session_id', 'stripe_payment_intent_id', 'approved_by'):
            out.pop(private_key, None)
    out['created_at'] = str(out.get('created_at')) if out.get('created_at') else None
    out['updated_at'] = str(out.get('updated_at')) if out.get('updated_at') else None
    pending = db_module.parse_listing_pending(out.get('pending_changes'))
    out['pending_review'] = bool(pending)
    if pending and pending.get('fields'):
        for key, value in pending['fields'].items():
            if key not in ('id', 'user_id', 'status'):
                out[key] = value
    out.pop('pending_changes', None)
    profiles = {item.get('id'): item for item in get_unified_aircraft_data()}
    profile = profiles.get(out.get('profile_id')) or {}
    out['title'] = _listing_title(
        out.get('year'),
        profile.get('aircraft_name') or profile.get('name'),
        out.get('title'),
        profile.get('manufacturer') or out.get('manufacturer'),
    )
    out['media'] = db_module.list_listing_media(listing_id, include_unpublished=True)
    out['media_order'] = (pending or {}).get('media_order') or []
    out['media_remove'] = (pending or {}).get('media_remove') or []
    return jsonify({'listing': out}), 200


# =============================================================================
# /api/listings/<id>/media — Cloudflare R2 backed photo/video uploads.
# Photos/videos NEVER live in Postgres or on Railway disk long-term.
# Postgres only stores media metadata (see db.ListingMedia).
# =============================================================================
import r2_storage as _r2  # type: ignore[import-not-found]  # local module

LISTING_PHOTO_LIMIT = 15


def _kept_listing_photo_count(listing_id: int, row: dict, user: dict) -> int:
    """Photos that still belong on the listing, not ones staged for removal."""
    pending = None
    if _edits_wait_for_approval(row, user):
        pending = db_module.parse_listing_pending(row.get('pending_changes'))
    removed = set((pending or {}).get('media_remove') or [])
    photos = [
        item for item in db_module.list_listing_media(listing_id, include_unpublished=True)
        if item.get('media_type') == 'photo' and item.get('id') not in removed
    ]
    return len(photos)


def _listing_owner_or_admin(listing_id: int, user: dict) -> tuple[dict | None, str | None]:
    """Return (listing_row, None) if user owns/admin can edit; ({}, error_code) otherwise."""
    row = db_module.get_listing_with_owner(listing_id)
    if not row:
        return None, 'not_found'
    if row.get('user_id') != user['id'] and not user.get('is_admin'):
        return row, 'forbidden'
    return row, None


@app.route('/api/listings/<int:listing_id>/media', methods=['GET'])
def api_listings_media_list(listing_id: int):
    """Media for a listing the viewer is allowed to see. Pending and off-market stay hidden."""
    try:
        row = db_module.get_listing_with_owner(listing_id)
        if not row:
            return jsonify({'error': 'not_found'}), 404
        viewer = get_current_user_from_request()
        owner = bool(viewer and (viewer.get('id') == row.get('user_id') or viewer.get('is_admin')))
        market = sections_module.normalize_market(row.get('market'))
        public_ok = row.get('status') == 'active' and market == 'public'
        broker_ok = row.get('status') == 'active' and market != 'public' and _broker_market_access(viewer)
        if not (owner or public_ok or broker_ok):
            return jsonify({'error': 'not_found'}), 404
        items = []
        for item in db_module.list_listing_media(listing_id, include_unpublished=owner):
            if not owner and item.get('published') is False:
                continue
            items.append({key: value for key, value in item.items() if key != 'r2_object_key'})
        return jsonify({'media': items, 'total': len(items)}), 200
    except Exception:
        logger.exception('api_listings_media_list failed')
        return jsonify({'error': 'server_error'}), 500


@app.route('/api/listings/<int:listing_id>/media', methods=['POST'])
@require_auth
def api_listings_media_upload(listing_id: int):
    """Upload one or more files for a listing. Owner or admin only.

    Form fields (multipart/form-data):
      file        — one or more files (use field name 'file' or 'files')
      sort_order  — optional starting sort order (int)

    Validates content-type, per-file size, and per-listing count.
    Uploads to R2, stores metadata in Postgres, returns the created rows.
    """
    user = request.current_user  # type: ignore[attr-defined]
    row, err = _listing_owner_or_admin(listing_id, user)
    if err == 'not_found':
        return jsonify({'error': 'not_found'}), 404
    if err == 'forbidden':
        return jsonify({'error': 'forbidden'}), 403
    assert row is not None  # for type-checker

    files = request.files.getlist('file') or request.files.getlist('files')
    if not files:
        return jsonify({'error': 'no_files'}), 400

    existing_photos = _kept_listing_photo_count(listing_id, row, user)
    existing_videos = db_module.count_listing_media(listing_id, 'video')
    try:
        start_sort = int(request.form.get('sort_order') or (existing_photos + existing_videos))
    except (TypeError, ValueError):
        start_sort = existing_photos + existing_videos

    created: list[dict] = []
    rejected: list[dict] = []

    for idx, f in enumerate(files):
        content_type = (f.mimetype or '').lower() or None
        kind = _r2.classify_content_type(content_type)
        if not kind:
            rejected.append({'filename': f.filename, 'reason': 'unsupported_type', 'content_type': content_type})
            continue

        # Per-listing count caps
        if kind == 'photo' and existing_photos >= LISTING_PHOTO_LIMIT:
            rejected.append({'filename': f.filename, 'reason': 'photo_limit_reached'})
            continue
        if kind == 'video' and existing_videos >= _r2.MAX_VIDEOS_PER_LISTING:
            rejected.append({'filename': f.filename, 'reason': 'video_limit_reached'})
            continue

        # Per-file size cap. We read into memory once (Flask MAX_CONTENT_LENGTH gates total).
        blob = f.read()
        size = len(blob)
        max_bytes = _r2.PHOTO_MAX_BYTES if kind == 'photo' else _r2.VIDEO_MAX_BYTES
        if size > max_bytes:
            rejected.append({'filename': f.filename, 'reason': 'too_large', 'size': size, 'max': max_bytes})
            continue

        object_key = _r2.build_object_key(listing_id, content_type, kind)
        try:
            public_url = _r2.upload_fileobj(io.BytesIO(blob), object_key, content_type)
        except Exception as e:
            logger.exception('R2 upload failed')
            rejected.append({'filename': f.filename, 'reason': 'upload_failed', 'detail': str(e)})
            continue

        hold = _edits_wait_for_approval(row, user)
        media_id = db_module.add_listing_media(
            listing_id=listing_id,
            media_type=kind,
            r2_object_key=object_key,
            url=public_url,
            content_type=content_type,
            size_bytes=size,
            sort_order=start_sort + idx,
            published=not hold,
        )
        if kind == 'photo':
            existing_photos += 1
        else:
            existing_videos += 1
        created.append({
            'id': media_id,
            'media_type': kind,
            'url': public_url,
            'r2_object_key': object_key,
            'content_type': content_type,
            'size_bytes': size,
            'sort_order': start_sort + idx,
            'published': not hold,
        })

    pending_review = False
    if created and _edits_wait_for_approval(row, user):
        fresh = db_module.get_listing_with_owner(listing_id) or row
        pending = db_module.parse_listing_pending(fresh.get('pending_changes')) or _blank_revision()
        for item in created:
            if item.get('published'):
                continue
            if item['id'] not in pending['media_add']:
                pending['media_add'].append(item['id'])
            pending['media_remove'] = [media_id for media_id in pending['media_remove'] if media_id != item['id']]
        note = _save_listing_revision(listing_id, fresh, user, pending)
        pending_review = bool(note)

    status = 201 if created else 400
    return jsonify({
        'ok': bool(created),
        'created': created,
        'rejected': rejected,
        'photo_count': existing_photos,
        'video_count': existing_videos,
        'pending_review': pending_review,
    }), status


@app.route('/api/listings/<int:listing_id>/media/order', methods=['POST'])
@require_auth
def api_listings_media_order(listing_id: int):
    """Save the order photos should appear in. The first id is the cover."""
    user = request.current_user  # type: ignore[attr-defined]
    row, err = _listing_owner_or_admin(listing_id, user)
    if err == 'not_found':
        return jsonify({'error': 'not_found'}), 404
    if err == 'forbidden':
        return jsonify({'error': 'forbidden'}), 403
    assert row is not None
    data = request.get_json(silent=True) or {}
    wanted = []
    for item in data.get('ids') or []:
        try:
            media_id = int(item)
        except (TypeError, ValueError):
            continue
        if media_id not in wanted:
            wanted.append(media_id)
    owned = {
        item['id'] for item in db_module.list_listing_media(listing_id, include_unpublished=True)
        if item.get('media_type') == 'photo'
    }
    ordered = [media_id for media_id in wanted if media_id in owned]
    if not ordered:
        return jsonify({'error': 'no_photos'}), 400
    if _edits_wait_for_approval(row, user):
        pending = db_module.parse_listing_pending(row.get('pending_changes')) or _blank_revision()
        pending['media_order'] = ordered
        note = _save_listing_revision(listing_id, row, user, pending)
        return jsonify({'ok': True, 'pending_review': bool(note), 'ids': ordered}), 200
    db_module.reorder_listing_media(listing_id, ordered)
    return jsonify({'ok': True, 'pending_review': False, 'ids': ordered}), 200


@app.route('/api/listings/<int:listing_id>/media/<int:media_id>', methods=['DELETE'])
@require_auth
def api_listings_media_delete(listing_id: int, media_id: int):
    """Delete a single media item.

    On an approved listing, the photo stays up until an admin approves the removal.
    A photo that was only staged for this update is removed immediately.
    """
    user = request.current_user  # type: ignore[attr-defined]
    row, err = _listing_owner_or_admin(listing_id, user)
    if err == 'not_found':
        return jsonify({'error': 'not_found'}), 404
    if err == 'forbidden':
        return jsonify({'error': 'forbidden'}), 403
    assert row is not None
    media = db_module.get_listing_media_row(media_id)
    if _edits_wait_for_approval(row, user) and media and media.get('listing_id') == listing_id:
        pending = db_module.parse_listing_pending(row.get('pending_changes')) or _blank_revision()
        staged = media_id in pending['media_add'] or media.get('published') is False
        if staged:
            pending['media_add'] = [item for item in pending['media_add'] if item != media_id]
            try:
                _r2.delete_object(media['r2_object_key'])
            except Exception:
                logger.exception('R2 delete failed (continuing to remove DB row)')
            if not db_module.delete_listing_media_row(media_id):
                return jsonify({'error': 'server_error'}), 500
            note = _save_listing_revision(listing_id, row, user, pending)
            return jsonify({'ok': True, 'pending_review': bool(note)}), 200
        if media_id not in pending['media_remove']:
            pending['media_remove'].append(media_id)
        note = _save_listing_revision(listing_id, row, user, pending)
        return jsonify({'ok': True, 'pending_review': bool(note)}), 200
    media = db_module.get_listing_media_row(media_id)
    if not media or media.get('listing_id') != listing_id:
        return jsonify({'error': 'not_found'}), 404
    try:
        _r2.delete_object(media['r2_object_key'])
    except Exception:
        logger.exception('R2 delete failed (continuing to remove DB row)')
    if not db_module.delete_listing_media_row(media_id):
        return jsonify({'error': 'server_error'}), 500
    return jsonify({'ok': True}), 200


@app.route('/api/listings/<int:listing_id>', methods=['DELETE'])
@require_auth
def api_listings_delete(listing_id: int):
    """Take the owner's listing off the site, including one that is already live."""
    user = request.current_user  # type: ignore[attr-defined]
    row = db_module.get_listing_with_owner(listing_id)
    if not row:
        return jsonify({'error': 'not_found'}), 404
    if row.get('user_id') != user['id'] and not user.get('is_admin'):
        return jsonify({'error': 'forbidden'}), 403
    if not _billing_request_ok():
        return jsonify({'error': 'forbidden', 'message': 'The billing form expired. Reload the page and try again.'}), 403
    required = _portal_cancel_required(row)
    if required:
        return jsonify({
            'error': 'cancel_in_portal',
            'message': required,
            'portal_url': STRIPE_CUSTOMER_PORTAL_URL,
        }), 409
    return jsonify(_take_listing_off_site(row, 'deleted')), 200


def _delete_listing_media_files(listing_id):
    """Remove stored photos and videos for a listing. Missing files do not stop the delete."""
    media = db_module.list_media_for_listings([int(listing_id)], include_unpublished=True).get(int(listing_id), [])
    for item in media:
        key = item.get('r2_object_key')
        if not key:
            continue
        try:
            _r2.delete_object(key)
        except Exception:
            logger.exception('R2 delete failed for listing %s', listing_id)


def _purge_trashed_listing(row):
    """Permanently delete one trash listing after billing is already stopped."""
    listing_id = row.get('id')
    required = _portal_cancel_required(row)
    if required:
        return {
            'ok': False,
            'error': 'cancel_in_portal',
            'message': required,
            'portal_url': STRIPE_CUSTOMER_PORTAL_URL,
        }, 409
    _delete_listing_media_files(listing_id)
    if not db_module.purge_trashed_listing(listing_id):
        return {'error': 'not_found', 'message': 'That listing is not in the trash.'}, 404
    return {'ok': True, 'message': 'The listing was deleted from the trash.'}, 200


@app.route('/api/listings/trash', methods=['DELETE'])
@require_auth
def api_listings_empty_trash():
    """Permanently delete every trash listing owned by this account."""
    user = request.current_user  # type: ignore[attr-defined]
    if not _billing_request_ok():
        return jsonify({'error': 'forbidden', 'message': 'The billing form expired. Reload the page and try again.'}), 403
    deleted = []
    skipped = []
    for listing_id in db_module.list_trashed_listing_ids(user['id']):
        row = db_module.get_listing_with_owner(listing_id)
        if not row:
            continue
        payload, status = _purge_trashed_listing(row)
        if status == 200:
            deleted.append(listing_id)
        else:
            skipped.append({'id': listing_id, 'message': payload.get('message')})
    if skipped and not deleted:
        first = skipped[0]
        return jsonify({
            'error': 'cancel_in_portal',
            'message': first.get('message') or 'Cancel billing before deleting trash.',
            'portal_url': STRIPE_CUSTOMER_PORTAL_URL,
            'skipped': skipped,
        }), 409
    return jsonify({'ok': True, 'deleted': deleted, 'skipped': skipped}), 200


@app.route('/api/listings/<int:listing_id>/trash', methods=['DELETE'])
@require_auth
def api_listings_purge_trash(listing_id: int):
    """Permanently delete one trash listing. Owners can remove their own. Admins can remove any."""
    user = request.current_user  # type: ignore[attr-defined]
    row = db_module.get_listing_with_owner(listing_id)
    if not row:
        return jsonify({'error': 'not_found'}), 404
    if row.get('user_id') != user['id'] and not user.get('is_admin'):
        return jsonify({'error': 'forbidden'}), 403
    if row.get('status') not in db_module.TRASH_LISTING_STATUSES:
        return jsonify({'error': 'not_in_trash', 'message': 'Move the listing to Trash first.'}), 409
    if not _billing_request_ok():
        return jsonify({'error': 'forbidden', 'message': 'The billing form expired. Reload the page and try again.'}), 403
    payload, status = _purge_trashed_listing(row)
    return jsonify(payload), status


@app.route('/api/admin/listings/trash', methods=['DELETE'])
@require_admin
def api_admin_empty_trash():
    """Permanently delete every listing currently in the admin trash."""
    if not _billing_request_ok():
        return jsonify({'error': 'forbidden', 'message': 'Reload the page and try again.'}), 403
    deleted = []
    skipped = []
    for listing_id in db_module.list_trashed_listing_ids():
        row = db_module.get_listing_with_owner(listing_id)
        if not row:
            continue
        payload, status = _purge_trashed_listing(row)
        if status == 200:
            deleted.append(listing_id)
        else:
            skipped.append({'id': listing_id, 'message': payload.get('message')})
    if skipped and not deleted:
        first = skipped[0]
        return jsonify({
            'error': 'cancel_in_portal',
            'message': first.get('message') or 'Cancel billing before deleting trash.',
            'portal_url': STRIPE_CUSTOMER_PORTAL_URL,
            'skipped': skipped,
        }), 409
    return jsonify({'ok': True, 'deleted': deleted, 'skipped': skipped}), 200


@app.route('/api/listings/<int:listing_id>/sold', methods=['POST'])
@require_auth
def api_listing_sold(listing_id: int):
    """Mark the aircraft sold and cancel only this listing's subscription."""
    user = request.current_user  # type: ignore[attr-defined]
    row = db_module.get_listing_with_owner(listing_id)
    if not row:
        return jsonify({'error': 'not_found'}), 404
    if row.get('user_id') != user['id']:
        return jsonify({'error': 'forbidden'}), 403
    if not _billing_request_ok():
        return jsonify({'error': 'forbidden', 'message': 'The billing form expired. Reload the page and try again.'}), 403
    required = _portal_cancel_required(row)
    if required:
        return jsonify({
            'error': 'cancel_in_portal',
            'message': required,
            'portal_url': STRIPE_CUSTOMER_PORTAL_URL,
        }), 409
    return jsonify(_take_listing_off_site(row, 'sold')), 200


@app.route('/api/listings/<int:listing_id>/pause', methods=['POST'])
@require_auth
def api_listing_pause(listing_id: int):
    """Hide a listing from the public site. The monthly fee keeps billing."""
    user = request.current_user  # type: ignore[attr-defined]
    row = db_module.get_listing_with_owner(listing_id)
    if not row:
        return jsonify({'error': 'not_found'}), 404
    if row.get('user_id') != user['id']:
        return jsonify({'error': 'forbidden'}), 403
    if not _billing_request_ok():
        return jsonify({'error': 'forbidden'}), 403
    if not db_module.set_listing_paused(listing_id, True):
        return jsonify({'error': 'not_found'}), 404
    db_module.record_billing_audit(user['id'], 'pause_listing', row.get('stripe_subscription_id'), listing_id, user['id'], 'Hidden. Billing continues.')
    return jsonify({
        'ok': True,
        'paused': True,
        'message': 'This listing is hidden from the public site. The monthly fee continues until you cancel it or delete the listing.',
    }), 200


@app.route('/api/listings/<int:listing_id>/resume', methods=['POST'])
@require_auth
def api_listing_resume(listing_id: int):
    """Show a paused listing again. This does not start a new charge."""
    user = request.current_user  # type: ignore[attr-defined]
    row = db_module.get_listing_with_owner(listing_id)
    if not row:
        return jsonify({'error': 'not_found'}), 404
    if row.get('user_id') != user['id']:
        return jsonify({'error': 'forbidden'}), 403
    if not _billing_request_ok():
        return jsonify({'error': 'forbidden'}), 403
    if row.get('status') != 'active':
        return jsonify({'error': 'not_active', 'message': 'Only a live listing can be shown again from here.'}), 400
    db_module.set_listing_paused(listing_id, False)
    return jsonify({'ok': True, 'paused': False, 'message': 'The listing is public again. The monthly fee was not changed.'}), 200


@app.route('/api/my-listings')
def api_my_listings():
    """Return the current user's listings (login required) — legacy compat."""
    if not session.get('user_id'):
        return jsonify({'error': 'Not logged in'}), 401
    try:
        rows = db_module.get_listings_by_user_id(session['user_id'])
        aircraft_data = get_unified_aircraft_data()
        aircraft_map = {a.get('id'): a for a in aircraft_data}
        out = []
        for row in rows:
            if row.get('status') in ('archived', 'deleted'):
                continue
            combined = _row_to_combined_listing(row, aircraft_map)
            if combined:
                combined['status'] = row.get('status')
                combined['created_at'] = row.get('created_at')
                out.append(combined)
        return jsonify(out)
    except Exception as e:
        logger.exception("Error loading my listings")
        return jsonify([]), 500

@app.route('/api/user-listings/<int:listing_id>', methods=['GET'])
def api_get_user_listing(listing_id):
    """API endpoint to get a specific user listing (from db layer)."""
    try:
        row = db_module.get_user_listing_by_id(listing_id, active_only=True)
        if not row:
            return jsonify({'error': 'Listing not found'}), 404
        aircraft_data = get_unified_aircraft_data()
        profile = None
        for aircraft in aircraft_data:
            if aircraft.get('id') == row['profile_id']:
                profile = aircraft
                break
        if not profile:
            return jsonify({'error': 'Performance profile not found'}), 404
        images = row.get('images') or ''
        legacy_images = [x.strip() for x in images.split(',') if x.strip()] if images else []
        media_rows = db_module.list_listing_media(row['id'])
        # Media is the canonical source going forward; legacy `images` column is kept
        # for back-compat with old listings created before R2 integration.
        photos = [m for m in media_rows if m.get('media_type') == 'photo']
        videos = [m for m in media_rows if m.get('media_type') == 'video']
        cover = (photos[0]['url'] if photos else (legacy_images[0] if legacy_images else None))
        listing = {
            'id': row['id'],
            'profile_id': row['profile_id'],
            'title': _listing_title(
                row.get('year'),
                profile.get('aircraft_name') or profile.get('name'),
                row.get('title'),
                profile.get('manufacturer') or row.get('manufacturer'),
            ),
            'year': row.get('year'),
            'price': row.get('price'),
            'hours': row.get('hours', 0),
            'location': row.get('location'),
            'email': row.get('email'),
            'description': row.get('description'),
            'images': legacy_images,                                  # legacy
            'photos': [m['url'] for m in photos],                     # R2 photo URLs
            'videos': [m['url'] for m in videos],                     # R2 video URLs
            'media': media_rows,                                      # full metadata
            'cover_image': cover,
            'status': row.get('status'),
            'created_at': row.get('created_at'),
            'updated_at': row.get('updated_at'),
            'name': profile.get('aircraft_name', 'Unknown Aircraft'),
            'manufacturer': profile.get('manufacturer', 'Unknown'),
            'category': profile.get('category', 'Unknown'),
            'range': profile.get('range', 0),
            'speed': profile.get('speed', 0),
            'passengers': profile.get('passengers', 0),
            'max_altitude': profile.get('max_altitude', 0),
            'cabin_volume': profile.get('cabin_volume', 0),
            'baggage_volume': profile.get('baggage_volume', 0),
            'image': profile.get('image', '/static/images/aircraft_placeholder.jpg')
        }
        return jsonify(listing)
    except Exception as e:
        logger.exception("Error getting user listing")
        return jsonify({'error': 'Failed to get listing'}), 500

@app.route('/api/user-listings/<int:listing_id>', methods=['DELETE'])
def api_delete_user_listing(listing_id):
    """API endpoint to delete a user listing (soft delete via db layer)."""
    try:
        ok = db_module.delete_user_listing_soft(listing_id)
        if not ok:
            return jsonify({'error': 'Listing not found'}), 404
        return jsonify({'message': 'Listing deleted successfully'}), 200
    except Exception as e:
        logger.exception("Error deleting user listing")
        return jsonify({'error': 'Failed to delete listing'}), 500

@app.route('/api/listings/search')
def api_search_listings():
    """API endpoint to search and filter user listings (db layer)."""
    try:
        search_query = request.args.get('q', '').lower()
        category = request.args.get('category', '')
        min_price = request.args.get('min_price', type=float)
        max_price = request.args.get('max_price', type=float)
        min_year = request.args.get('min_year', type=int)
        max_year = request.args.get('max_year', type=int)
        location = request.args.get('location', '').lower()
        
        rows = db_module.search_user_listings(
            min_price=min_price, max_price=max_price,
            min_year=min_year, max_year=max_year,
        )
        aircraft_data = get_unified_aircraft_data()
        aircraft_map = {aircraft.get('id'): aircraft for aircraft in aircraft_data}
        listings = []
        for row in rows:
            if location and (row.get('location') or '').lower().find(location) < 0:
                continue
            if search_query:
                tit = (row.get('title') or '').lower()
                desc = (row.get('description') or '').lower()
                if search_query not in tit and search_query not in desc:
                    continue
            combined = _row_to_combined_listing(row, aircraft_map)
            if not combined:
                continue
            if category and (combined.get('category') or '').lower() != category.lower():
                continue
            listings.append({
                'id': combined['id'],
                'profile_id': combined['profile_id'],
                'title': combined.get('title'),
                'year': combined.get('year'),
                'price': combined.get('price'),
                'hours': combined.get('hours', 0),
                'location': combined.get('location'),
                'email': combined.get('email'),
                'description': combined.get('description'),
                'images': combined.get('images', []),
                'status': combined.get('status'),
                'created_at': combined.get('created_at'),
                'updated_at': combined.get('updated_at'),
                'name': combined.get('name', 'Unknown Aircraft'),
                'manufacturer': combined.get('manufacturer', 'Unknown'),
                'category': combined.get('category', 'Unknown'),
                'range': combined.get('range', 0),
                'speed': combined.get('speed', 0),
                'passengers': combined.get('passengers', 0),
                'max_altitude': combined.get('max_altitude', 0),
                'cabin_volume': combined.get('cabin_volume', 0),
                'baggage_volume': combined.get('baggage_volume', 0),
                'image': combined.get('image', '/static/images/aircraft_placeholder.jpg')
            })
        return jsonify({'listings': listings, 'total': len(listings)})
    except Exception as e:
        logger.exception("Error searching user listings")
        return jsonify({'error': 'Failed to search listings'}), 500

# =============================================================================
# Admin routes — all gated by @require_admin (user.is_admin must be true).
# =============================================================================
@app.route('/admin')
@require_admin
def admin_index():
    """Admin dashboard landing page."""
    return render_template('admin_portal.html', user=request.current_user)  # type: ignore[attr-defined]


@app.route('/api/admin/listings')
@require_admin
def api_admin_listings():
    """Admin: list all listings (filter by ?status=pending|active|rejected|...)."""
    status_filter = request.args.get('status') or None
    try:
        rows = db_module.admin_list_user_listings(status=status_filter)
        aircraft_data = get_unified_aircraft_data()
        aircraft_map = {a.get('id'): a for a in aircraft_data}
        media_map = db_module.list_media_for_listings(
            [int(row['id']) for row in rows if row.get('id')],
            include_unpublished=True,
        )
        resent = db_module.resubmitted_listing_ids([row.get('id') for row in rows])
        out = []
        for row in rows:
            combined = _row_to_combined_listing(row, aircraft_map) or {}
            owner = db_module.get_user_by_id(row.get('user_id')) if row.get('user_id') else None
            out.append({
                'id': row.get('id'),
                'title': combined.get('title') or _listing_title(row.get('year'), '', row.get('title')),
                'year': row.get('year'),
                'price': row.get('price'),
                'hours': row.get('hours'),
                'location': row.get('location'),
                'email': row.get('email'),
                'description': row.get('description'),
                'status': row.get('status'),
                'market': sections_module.normalize_market(row.get('market')),
                'payment_status': row.get('payment_status'),
                'stripe_customer_id': row.get('stripe_customer_id'),
                'stripe_reference': (
                    _listing_client_reference(row.get('id'), row.get('user_id'), row.get('serial_number'))
                    if row.get('id') and row.get('user_id') else ''
                ),
                'rejection_reason': row.get('rejection_reason'),
                'amendment_note': row.get('amendment_note'),
                'review_message': row.get('review_message'),
                'pending_review': bool(db_module.parse_listing_pending(row.get('pending_changes'))),
                'resubmitted': row.get('status') in ('pending', 'unpaid') and int(row.get('id') or 0) in resent,
                'created_at': str(row.get('created_at')) if row.get('created_at') else None,
                'name': combined.get('name'),
                'manufacturer': combined.get('manufacturer'),
                'category': combined.get('category'),
                'image': combined.get('image'),
                'photos': _admin_listing_photos(row, media_map.get(int(row['id']), []) if row.get('id') else []),
                'owner': {
                    'id': owner['id'], 'email': owner['email'],
                    'first_name': owner.get('first_name'), 'last_name': owner.get('last_name'),
                    'company': owner.get('company'),
                } if owner else None,
            })
        return jsonify({'listings': out, 'total': len(out)}), 200
    except Exception:
        logger.exception('api_admin_listings failed')
        return jsonify({'error': 'server_error'}), 500


@app.route('/api/admin/users')
@require_admin
def api_admin_users():
    """Admin: list users. q matches name, email, or phone. role limits the list."""
    try:
        users = db_module.list_all_users_basic()
        query = (request.args.get('q') or '').strip().lower()
        role = (request.args.get('role') or '').strip().lower()
        if role == 'admin':
            users = [user for user in users if user.get('is_admin')]
        elif role:
            users = [user for user in users if (user.get('profile_role') or 'other') == role]
        if query:
            def blob(user):
                return ' '.join(str(user.get(key) or '') for key in (
                    'first_name', 'last_name', 'email', 'phone', 'company', 'profile_location', 'profile_role',
                )).lower()
            users = [user for user in users if query in blob(user)]
        return jsonify({'users': users, 'total': len(users)}), 200
    except Exception:
        logger.exception('api_admin_users failed')
        return jsonify({'error': 'server_error'}), 500


def _admin_user_listings(user_id):
    rows = []
    for row in db_module.get_listings_by_user_id(user_id):
        rows.append({
            'id': row.get('id'),
            'title': row.get('title'),
            'status': row.get('status'),
            'price': row.get('price'),
            'location': row.get('location'),
            'market': row.get('market'),
            'payment_status': row.get('payment_status'),
        })
    return rows


@app.route('/api/admin/users/<int:user_id>', methods=['GET', 'DELETE'])
@require_admin
def api_admin_user_account(user_id):
    """Open one account, or delete it. Admin accounts stay."""
    admin = request.current_user  # type: ignore[attr-defined]
    person = get_user_by_id(user_id)
    if not person:
        return jsonify({'error': 'not_found'}), 404
    if request.method == 'DELETE':
        if person.get('is_admin') or person.get('id') == admin.get('id'):
            return jsonify({
                'error': 'forbidden',
                'message': 'An admin account cannot be deleted here.',
            }), 403
        _cancel_user_billing(user_id)
        if not db_module.delete_user_account(user_id):
            return jsonify({'error': 'not_found'}), 404
        return jsonify({'ok': True})
    return jsonify({
        'user': _user_public_dict(person),
        'listings': _admin_user_listings(user_id),
        'subscription_number': _broker_subscription_number(user_id),
        'broker_paid': bool(
            has_active_subscription(user_id, 'broker')
            or has_active_subscription(user_id, 'broker_team')
        ),
    })


@app.route('/api/admin/users/<int:user_id>/message', methods=['POST'])
@require_admin
def api_admin_user_message(user_id):
    """In-site messages are closed. The public profile has the contact details."""
    return _messages_closed()


@app.route('/api/admin/approvals')
@require_admin
def api_admin_approvals():
    """Everything waiting on the site admin: brokers, brokerages, and team members."""
    brokers = []
    for person in db_module.list_broker_applications('pending'):
        paid = bool(
            has_active_subscription(person['id'], 'broker')
            or has_active_subscription(person['id'], 'broker_team')
        )
        membership = db_module.team_membership(person['id'])
        if membership and not membership.get('is_admin') and membership.get('membership_status') == 'pending':
            continue
        person['stripe_paid'] = paid
        person['subscription_number'] = _broker_subscription_number(person['id'])
        brokers.append(person)
    deletes = []
    for row in db_module.list_subscription_cancel_requests():
        person = get_user_by_id(row.get('user_id')) or {}
        requested = row.get('cancel_requested_at')
        deletes.append({
            'user_id': row.get('user_id'),
            'first_name': person.get('first_name'),
            'last_name': person.get('last_name'),
            'email': person.get('email'),
            'company': person.get('company'),
            'subscription_number': row.get('stripe_subscription_id'),
            'subscription_status': row.get('subscription_status'),
            'requested_at': requested.isoformat() if hasattr(requested, 'isoformat') else requested,
        })
    return jsonify({
        'brokers': brokers,
        'brokerages': [],
        'members': [],
        'subscription_deletes': deletes,
        'categories': list(db_module.BROKERAGE_CATEGORIES),
    })


@app.route('/api/admin/subscriptions/<int:user_id>/revoke', methods=['POST'])
@require_admin
def api_admin_revoke_subscription(user_id):
    """End this account's broker subscription. The user account stays."""
    person = get_user_by_id(user_id)
    if not person:
        return jsonify({'error': 'not_found'}), 404
    result, error = _revoke_broker_subscription(user_id)
    if error:
        body, status = error
        return jsonify(body), status
    return jsonify(result)


def _revoke_broker_subscription(user_id):
    """Cancel the broker charge and turn broker access off. Listings and the account stay."""
    row = _live_broker_subscription(user_id)
    if not row:
        return None, ({
            'error': 'not_found',
            'message': 'There is no broker subscription on this account.',
        }, 404)
    subscription_id = row.get('stripe_subscription_id')
    if subscription_id and _stripe_configured():
        try:
            stripe.Subscription.delete(subscription_id)
        except Exception:
            logger.exception('Could not revoke Stripe subscription %s', subscription_id)
            return None, ({
                'error': 'stripe_error',
                'message': 'Stripe did not cancel the subscription. The account was not changed.',
            }, 502)
    if subscription_id:
        _apply_broker_subscription_state(
            subscription_id,
            'canceled',
            customer_id=row.get('stripe_customer_id'),
        )
    else:
        update_user_subscription(
            user_id,
            row.get('subscription_type'),
            subscription_status='canceled',
        )
        membership = db_module.team_membership(user_id)
        if membership and membership.get('is_admin'):
            db_module.set_team_subscription(membership['id'], 'inactive')
    if row.get('id'):
        db_module.set_subscription_cancel_request(row['id'], False)
    people = [int(user_id)]
    membership = db_module.team_membership(user_id)
    if row.get('subscription_type') == 'broker_team' and membership and membership.get('is_admin'):
        for member in db_module.list_team_members(membership['id'], status='active'):
            if member.get('user_id'):
                people.append(int(member['user_id']))
    for person_id in dict.fromkeys(people):
        _release_team_seat(person_id)
    return {'ok': True, 'subscription_status': 'canceled'}, None


@app.route('/api/admin/subscriptions/<int:user_id>/cancel-request/clear', methods=['POST'])
@require_admin
def api_admin_clear_cancel_request(user_id):
    """Remove a delete request from Approvals. This does not cancel Stripe."""
    row = _live_broker_subscription(user_id)
    if not row or not row.get('cancel_requested_at'):
        return jsonify({'error': 'not_found', 'message': 'There is no delete request on this account.'}), 404
    db_module.set_subscription_cancel_request(row['id'], False)
    person = get_user_by_id(user_id) or {}
    db_module.notify_user(
        user_id,
        'billing',
        'Subscription stays active',
        'The request to end the brokerage subscription was cleared. The subscription is still active.',
        '/profile',
        person.get('email'),
    )
    fresh = get_user_subscription(user_id, row.get('subscription_type')) or {}
    return jsonify({'ok': True, 'subscription_status': fresh.get('subscription_status')})


@app.route('/api/admin/brokerages')
@require_admin
def api_admin_brokerages():
    return jsonify({
        'brokerages': db_module.list_teams_for_admin(),
        'categories': list(db_module.BROKERAGE_CATEGORIES),
    })


@app.route('/api/admin/brokers')
@require_admin
def api_admin_brokers():
    """Brokers on a paid account. Applying does not put someone on this list."""
    return jsonify({'brokers': db_module.list_directory_brokers()})


@app.route('/api/admin/brokers/<int:user_id>/approve', methods=['POST'])
@require_admin
def api_admin_approve_broker(user_id):
    person = get_user_by_id(user_id)
    if not person:
        return jsonify({'error': 'not_found'}), 404
    waiting = person.get('broker_application_status') == 'pending'
    paid = (
        has_active_subscription(user_id, 'broker')
        or has_active_subscription(user_id, 'broker_team')
        or bool(db_module.user_on_active_team(user_id))
    )
    if not waiting and not paid:
        return jsonify({
            'error': 'payment_required',
            'message': 'This person has not paid for a brokerage.',
        }), 402
    _grant_broker_account(user_id)
    db_module.ensure_main_brokerage(user_id)
    db_module.notify_user(
        user_id, 'broker', 'Broker access is approved',
        'Your broker application is approved.', '/dashboard', person.get('email'),
    )
    return jsonify({'ok': True})


@app.route('/api/admin/brokers/<int:user_id>/deny', methods=['POST'])
@require_admin
def api_admin_deny_broker(user_id):
    person = get_user_by_id(user_id)
    if not person:
        return jsonify({'error': 'not_found'}), 404
    db_module.set_broker_application(user_id, 'denied')
    db_module.notify_user(
        user_id, 'broker', 'Broker application was not approved',
        'Your broker application was not approved.', '/dashboard', person.get('email'),
    )
    return jsonify({'ok': True})


@app.route('/api/admin/brokerages/<int:team_id>/approve', methods=['POST'])
@require_admin
def api_admin_approve_brokerage(team_id):
    team = db_module.get_broker_team(team_id)
    if not team:
        return jsonify({'error': 'not_found'}), 404
    if team.get('subscription_status') != 'active':
        return jsonify({
            'error': 'payment_required',
            'message': 'The main account pays before this brokerage is active.',
        }), 402
    db_module.set_team_subscription(team_id, 'active')
    _grant_broker_account(team['admin_user_id'], subscription_type='broker_team')
    leader = get_user_by_id(team['admin_user_id'])
    if leader:
        db_module.notify_user(
            leader['id'], 'brokerage', 'Your brokerage is approved',
            f'{team.get("name") or "Your brokerage"} is on the broker map.',
            '/brokers', leader.get('email'),
        )
    return jsonify({'ok': True})


@app.route('/api/admin/brokerages/<int:team_id>/category', methods=['POST'])
@require_admin
def api_admin_brokerage_category(team_id):
    category = ((request.get_json(silent=True) or {}).get('category') or '').strip()
    if not db_module.set_team_category(team_id, category):
        return jsonify({'error': 'not_found'}), 404
    return jsonify({'ok': True, 'category': category})


@app.route('/api/admin/brokerages/<int:team_id>/leader', methods=['POST'])
@require_admin
def api_admin_brokerage_leader(team_id):
    try:
        user_id = int((request.get_json(silent=True) or {}).get('user_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'missing_fields'}), 400
    if not db_module.set_team_leader(team_id, user_id):
        return jsonify({'error': 'not_found'}), 404
    db_module.update_user_profile(user_id, {'profile_role': 'broker'})
    return jsonify({'ok': True})


@app.route('/api/admin/brokerages/<int:team_id>/members/<int:member_id>/approve', methods=['POST'])
@require_admin
def api_admin_approve_member(team_id, member_id):
    team = db_module.get_broker_team(team_id)
    if not team:
        return jsonify({'error': 'not_found'}), 404
    if team.get('subscription_status') != 'active':
        return jsonify({
            'error': 'payment_required',
            'message': 'The main account pays before someone can be added.',
        }), 402
    if not db_module.admin_allow_team_member(team_id, member_id):
        return jsonify({'error': 'not_found'}), 404
    db_module.update_user_profile(member_id, {'profile_role': 'broker'})
    db_module.set_broker_application(member_id, 'approved')
    person = get_user_by_id(member_id)
    team = db_module.get_broker_team(team_id) or {}
    if person:
        db_module.notify_user(
            member_id, 'team', 'You are on the brokerage',
            f'You are approved for {team.get("name") or "the brokerage"}.',
            '/dashboard', person.get('email'),
        )
    return jsonify({'ok': True})


def _broker_billing_view(row):
    person = get_user_by_id(row.get('user_id')) or {}
    name = ' '.join(part for part in (person.get('first_name'), person.get('last_name')) if part).strip()
    return {
        'id': None,
        'kind': row.get('subscription_type') or 'broker',
        'user_id': row.get('user_id'),
        'customer_name': name,
        'email': person.get('email') or '',
        'phone': person.get('phone') or '',
        'listing_id': None,
        'aircraft': 'Brokerage',
        'manufacturer': '',
        'registration': '',
        'listing_status': None,
        'stripe_customer_id': row.get('stripe_customer_id'),
        'stripe_subscription_id': row.get('stripe_subscription_id'),
        'checkout_session_id': None,
        'status': row.get('subscription_status'),
        'amount_cents': BROKER_FEE_CENTS,
        'price': f'{BROKER_FEE_LABEL} per month',
        'interval': 'month',
        'next_billing_date': None,
        'cancellation_status': 'canceled' if row.get('subscription_status') == 'canceled' else 'none',
        'match_status': 'matched',
        'grace_until': None,
        'past_due_since': None,
        'invoices': [],
    }


def _billing_matches_query(record, query):
    if not query:
        return True
    haystack = ' '.join(str(record.get(key) or '') for key in (
        'customer_name', 'email', 'phone', 'aircraft', 'manufacturer', 'registration',
        'listing_id', 'stripe_subscription_id', 'stripe_customer_id',
    )).lower()
    return query.lower() in haystack


@app.route('/api/admin/billing', methods=['GET'])
@require_admin
def api_admin_billing():
    """Every stored subscription, plus invoices that failed."""
    db_module.enforce_listing_grace()
    query = (request.args.get('q') or '').strip()
    status = (request.args.get('status') or '').strip()
    invoices = db_module.list_billing_invoices()
    records = [_billing_record_view(row, invoices) for row in db_module.list_listing_subscriptions()]
    records.extend(_broker_billing_view(row) for row in db_module.list_broker_billing_rows())
    if status:
        records = [row for row in records if row.get('status') == status]
    if query:
        records = [row for row in records if _billing_matches_query(row, query)]
    failed = [row for row in invoices if row.get('status') in ('failed', 'open', 'uncollectible')]
    unmatched = [row for row in records if row.get('match_status') == 'unmatched' or row.get('match_class') in (
        'UNMATCHED_CUSTOMER', 'UNMATCHED_LISTING', 'ORPHANED', 'CONFLICT',
    )]
    now = datetime.utcnow()
    month_start = datetime(now.year, now.month, 1)
    year_start = datetime(now.year, 1, 1)
    counts = {}
    for row in records:
        key = row.get('billing_status') or row.get('status') or 'unknown'
        counts[key] = counts.get(key, 0) + 1
    listing_mrr = db_module.monthly_recurring_cents()
    broker_mrr = sum(
        int(row.get('amount_cents') or 0)
        for row in records
        if row.get('kind') in ('broker', 'broker_team') and row.get('status') in ('active', 'trialing', 'past_due')
    )
    active_rows = [row for row in records if row.get('status') in ('active', 'trialing', 'past_due')]
    paying_customers = len({row.get('user_id') for row in active_rows if row.get('user_id')})
    return jsonify({
        'subscriptions': records,
        'unmatched': unmatched,
        'failed_payments': failed,
        'refunds': db_module.list_refunded_listings(),
        'problems': db_module.billing_problem_rows(),
        'webhook_errors': db_module.list_billing_audits('webhook_failed', limit=20),
        'monthly_recurring_cents': listing_mrr + broker_mrr,
        'collected_month_cents': db_module.collected_revenue_cents(month_start),
        'collected_year_cents': db_module.collected_revenue_cents(year_start),
        'counts': counts,
        'overview': {
            'active_subscriptions': len(active_rows),
            'paying_customers': paying_customers,
            'pending_cancellation': sum(1 for row in records if row.get('billing_status') == 'cancellation_pending' or row.get('cancellation_status') == 'cancellation_pending'),
            'scheduled_cancellation': sum(1 for row in records if row.get('status') in ('active', 'trialing') and row.get('cancellation_effective_at')),
            'failed_payments': len(failed),
            'unmatched': len(unmatched),
        },
        'grace_days': db_module.BILLING_GRACE_DAYS,
        'last_sync': _billing_sync_stamp(),
    }), 200


@app.route('/api/admin/billing/reconcile', methods=['POST'])
@require_admin
def api_admin_billing_reconcile():
    """Pull Stripe subscriptions and match them by metadata or a stored listing id.

    Nothing is canceled. A subscription is not matched from an email address.
    """
    if not _stripe_configured():
        return jsonify({'error': 'stripe_not_configured', 'message': 'Stripe is not configured.'}), 503
    matched = 0
    unmatched = 0
    starting_after = None
    seen = 0
    try:
        while seen < 100:
            params = {'status': 'all', 'limit': 100}
            if starting_after:
                params['starting_after'] = starting_after
            page = stripe.Subscription.list(**params)
            data = list(page.data or [])
            if not data:
                break
            for subscription in data:
                seen += 1
                meta = _stripe_metadata(subscription)
                subscription_id = _stripe_field(subscription, 'id')
                listing, match_status = _listing_from_billing_metadata(meta, subscription_id)
                if db_module.find_subscription_by_stripe_id(subscription_id) and meta.get('purpose') != 'listing_fee':
                    continue
                amount, interval, period = _subscription_price_fields(subscription)
                db_module.save_listing_subscription(
                    user_id=(listing or {}).get('user_id'),
                    listing_id=(listing or {}).get('id'),
                    stripe_customer_id=_stripe_ref(_stripe_field(subscription, 'customer')),
                    stripe_subscription_id=subscription_id,
                    status=_stripe_field(subscription, 'status') or 'incomplete',
                    amount_cents=amount,
                    billing_interval=interval,
                    current_period_end=period,
                    match_status='matched' if listing else 'unmatched',
                )
                if listing:
                    matched += 1
                else:
                    unmatched += 1
            if not getattr(page, 'has_more', False) or seen >= 100:
                break
            starting_after = _stripe_field(data[-1], 'id')
    except Exception:
        logger.exception('Stripe subscription reconcile failed')
        return jsonify({'error': 'stripe_error', 'message': 'Stripe could not be read. Nothing was canceled.'}), 502
    return jsonify({'ok': True, 'matched': matched, 'unmatched': unmatched, 'canceled': 0}), 200


_billing_last_sync = None


def _billing_sync_stamp():
    return _billing_last_sync.isoformat() if _billing_last_sync else None


def _sync_matched_subscriptions(limit=50):
    """Copy Stripe status onto subscriptions that are already tied to a listing.

    This does not assign a customer, cancel a subscription, or change the agreed price.
    """
    global _billing_last_sync
    if not _stripe_configured():
        return {'ok': False, 'updated': 0, 'canceled': 0, 'message': 'Stripe is not configured.'}
    updated = 0
    try:
        rows = db_module.list_listing_subscriptions(match_status='matched')
    except Exception:
        logger.exception('Could not read local subscriptions')
        return {'ok': False, 'updated': 0, 'canceled': 0}
    for row in rows[:limit]:
        subscription_id = row.get('stripe_subscription_id')
        if not subscription_id or not row.get('listing_id') or not row.get('user_id'):
            continue
        try:
            remote = stripe.Subscription.retrieve(subscription_id)
        except Exception:
            logger.exception('Could not read subscription %s', subscription_id)
            continue
        fields = _subscription_billing_fields(remote)
        status = _stripe_field(remote, 'status') or row.get('status')
        saved = db_module.save_listing_subscription(
            user_id=row.get('user_id'),
            listing_id=row.get('listing_id'),
            stripe_customer_id=row.get('stripe_customer_id'),
            stripe_subscription_id=subscription_id,
            status=status,
            amount_cents=fields['amount'] if fields['amount'] is not None else row.get('amount_cents'),
            billing_interval=fields['interval'],
            current_period_start=fields['period_start'],
            current_period_end=fields['period_end'],
            next_renewal_at=fields['period_end'] if status in ('active', 'trialing', 'past_due') else None,
            stripe_price_id=fields['price_id'],
            stripe_product_id=fields['product_id'],
            cancel_at_period_end=bool(_stripe_field(remote, 'cancel_at_period_end')),
            last_reconciled_at=datetime.utcnow(),
            match_status='matched',
        )
        updated += 1
        if status == 'canceled' and saved and saved.get('status') == 'canceled':
            db_module.mark_listing_subscription_canceled(stripe_subscription_id=subscription_id, listing_id=row.get('listing_id'))
            listing = db_module.get_listing_with_owner(row.get('listing_id'))
            if listing and listing.get('status') == 'active':
                db_module.end_listing_subscription(row.get('listing_id'))
    _billing_last_sync = datetime.utcnow()
    return {'ok': True, 'updated': updated, 'canceled': 0}


@app.route('/api/internal/billing/reconcile', methods=['POST'])
def api_internal_billing_reconcile():
    """Railway can call this on a schedule. It does not cancel or reassign subscriptions."""
    expected = (os.environ.get('BILLING_RECONCILE_TOKEN') or '').strip()
    sent = (request.headers.get('X-Billing-Reconcile-Token') or '').strip()
    if not expected or not sent or not secrets.compare_digest(expected, sent):
        return jsonify({'error': 'not_found'}), 404
    return jsonify(_sync_matched_subscriptions()), 200


@app.route('/api/admin/billing/match', methods=['POST'])
@require_admin
def api_admin_billing_match():
    """Attach an unmatched Stripe subscription to a listing. The admin chooses the listing."""
    if not _billing_request_ok():
        return jsonify({'error': 'forbidden'}), 403
    admin = request.current_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    if data.get('confirm') is not True:
        return jsonify({'error': 'confirm_required', 'message': 'Confirm the customer, aircraft, and subscription before saving.'}), 400
    subscription_id = str(data.get('stripe_subscription_id') or '').strip()
    try:
        listing_id = int(data.get('listing_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'missing_fields', 'message': 'Choose a listing.'}), 400
    if not subscription_id:
        return jsonify({'error': 'missing_fields', 'message': 'A Stripe subscription id is required.'}), 400
    listing = db_module.get_listing_with_owner(listing_id)
    if not listing:
        return jsonify({'error': 'not_found', 'message': 'That listing was not found.'}), 404
    if _stripe_configured():
        try:
            stripe.Subscription.retrieve(subscription_id)
        except Exception:
            logger.exception('Could not verify subscription %s before matching', subscription_id)
            return jsonify({'error': 'stripe_error', 'message': 'Stripe could not be read. Nothing was linked.'}), 502
    saved, error = db_module.link_subscription_to_listing(subscription_id, listing_id, admin.get('id'))
    if error == 'conflict':
        return jsonify({
            'error': 'conflict',
            'message': 'That listing already has an open subscription, or this subscription is already linked to another listing.',
        }), 409
    if not saved:
        return jsonify({'error': 'not_found', 'message': 'That listing was not found.'}), 404
    return jsonify({'ok': True, 'subscription': saved}), 200


@app.route('/api/admin/billing/<subscription_id>/cancel', methods=['POST'])
@require_admin
def api_admin_billing_cancel(subscription_id):
    """Cancel one Stripe subscription after the admin confirms the exact subscription."""
    admin = get_current_user_from_request() or {}
    data = request.get_json(silent=True) or {}
    if data.get('confirm') is not True:
        return jsonify({'error': 'confirm_required', 'message': 'Confirm the customer, aircraft, and subscription before canceling.'}), 400
    if not _billing_request_ok():
        return jsonify({'error': 'forbidden'}), 403
    row = db_module.listing_subscription_by_stripe_id(subscription_id)
    if row and row.get('listing_id'):
        listing = db_module.get_listing_with_owner(row.get('listing_id'))
        result = _apply_listing_cancellation(listing or {
            'id': row.get('listing_id'),
            'user_id': row.get('user_id'),
            'stripe_subscription_id': subscription_id,
            'stripe_customer_id': row.get('stripe_customer_id'),
            'payment_status': 'paid',
        }, 'archived', 'admin_cancel', admin.get('id'))
        return jsonify(result), (200 if result.get('ok') else 502)
    broker = db_module.find_subscription_by_stripe_id(subscription_id)
    if not broker:
        return jsonify({'error': 'not_found'}), 404
    if not _stripe_configured():
        return jsonify({'error': 'cancel_failed', 'retry': True, 'message': 'Stripe is not configured.'}), 502
    try:
        stripe.Subscription.delete(subscription_id, prorate=False, invoice_now=False)
    except Exception as exc:
        if getattr(exc, 'code', None) != 'resource_missing' and 'No such subscription' not in str(exc):
            logger.exception('Could not cancel broker subscription %s', subscription_id)
            return jsonify({'error': 'cancel_failed', 'retry': True, 'message': 'Stripe could not cancel this subscription.'}), 502
    update_user_subscription(
        broker.get('user_id'),
        broker.get('subscription_type') or 'broker',
        stripe_subscription_id=subscription_id,
        subscription_status='canceled',
    )
    return jsonify({'ok': True}), 200


@app.route('/api/admin/listings/<int:listing_id>', methods=['DELETE'])
@require_admin
def admin_delete_listing(listing_id):
    """Admin: remove a listing from the marketplace."""
    existing = db_module.get_listing_with_owner(listing_id)
    if not existing:
        return jsonify({'error': 'not_found'}), 404
    admin = get_current_user_from_request() or {}
    decision = ((request.get_json(silent=True) or {}).get('billing') or 'cancel').strip().lower()
    if decision == 'keep':
        if not db_module.delete_user_listing_soft(listing_id):
            return jsonify({'error': 'server_error'}), 500
        db_module.record_billing_audit(
            admin.get('id'), 'admin_remove_keep_billing', existing.get('stripe_subscription_id'),
            listing_id, existing.get('user_id'), 'Listing removed. Subscription was left in place on purpose.',
        )
        _alert_billing_admins(
            'Removed listing still has billing',
            f'Listing {listing_id} was removed and its subscription was kept.',
        )
        _notify_admins_new_listing(
            listing_id, existing.get('title'), existing.get('email'),
            market=existing.get('market'), kind='deleted',
        )
        return jsonify({
            'ok': True,
            'status': 'deleted',
            'billing': 'unchanged',
            'message': 'The listing is off the site. Its subscription is still billing.',
        }), 200
    result = _apply_listing_cancellation(existing, 'deleted', 'admin_remove', admin.get('id'))
    result['status'] = 'deleted'
    return jsonify(result), (200 if result.get('ok') else 502)


@app.route('/admin/listings')
@require_admin
def admin_listings():
    """One admin screen. The queue lives at /admin."""
    return redirect(url_for('admin_index'))


def _money(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return number


def _safe_photo_url(url) -> str:
    value = str(url or '').strip()
    if value.startswith('/') and not value.startswith('//'):
        return value
    if value.startswith('https://') or value.startswith('http://'):
        return value
    return ''


def _admin_listing_photos(row, media_rows=None) -> list[dict]:
    """Photos an admin should see before approving, in the seller's order."""
    pending = db_module.parse_listing_pending(row.get('pending_changes')) or {}
    removed = set()
    for item in pending.get('media_remove') or []:
        try:
            removed.add(int(item))
        except (TypeError, ValueError):
            continue
    order = []
    for item in pending.get('media_order') or []:
        try:
            media_id = int(item)
        except (TypeError, ValueError):
            continue
        if media_id not in order:
            order.append(media_id)
    if media_rows is None and row.get('id'):
        media_rows = db_module.list_listing_media(int(row['id']), include_unpublished=True)
    photos_media = [item for item in (media_rows or []) if item.get('media_type') == 'photo']
    by_id = {}
    for item in photos_media:
        try:
            by_id[int(item['id'])] = item
        except (TypeError, ValueError, KeyError):
            continue
    ordered = [by_id[media_id] for media_id in order if media_id in by_id]
    seen = set(order)
    ordered.extend(item for key, item in by_id.items() if key not in seen)
    photos = []
    for item in ordered:
        url = _safe_photo_url(item.get('url') or item.get('thumbnail_url'))
        if not url:
            continue
        media_id = int(item['id'])
        label = ''
        if media_id in removed:
            label = 'Removing'
        elif item.get('published') is False:
            label = 'New'
        photos.append({'url': url, 'label': label})
    if photos:
        return photos
    extra = row.get('images') or ''
    if isinstance(extra, str):
        extra = [part.strip() for part in extra.split(',') if part.strip()]
    for url in extra:
        safe = _safe_photo_url(url)
        if safe:
            photos.append({'url': safe, 'label': ''})
    return photos


def _admin_listing_review(row):
    """Listing ask next to the aircraft-data profile it was built from."""
    pending = db_module.parse_listing_pending(row.get('pending_changes'))
    shown = dict(row)
    if pending and pending.get('fields'):
        shown.update(pending['fields'])
    aircraft_map = {aircraft.get('id'): aircraft for aircraft in get_unified_aircraft_data()}
    profile = aircraft_map.get(shown.get('profile_id')) or {}
    asking_price = _money(shown.get('price'))
    reference_price = _money(profile.get('price'))
    year = shown.get('year')
    low = profile.get('lowest_year')
    high = profile.get('highest_year')
    year_note = ''
    try:
        year_number = int(year) if year not in (None, '') else None
        low_number = int(low) if low not in (None, '') else None
        high_number = int(high) if high not in (None, '') else None
    except (TypeError, ValueError):
        year_number = low_number = high_number = None
    if year_number and low_number and high_number and not (low_number <= year_number <= high_number):
        year_note = f'Year {year_number} is outside the aircraft data range {low_number}–{high_number}.'
    price_note = ''
    if asking_price and reference_price:
        gap = asking_price - reference_price
        share = abs(gap) / reference_price * 100
        side = 'above' if gap > 0 else 'below'
        price_note = f'Asking price is {share:.0f}% {side} the aircraft data price (${reference_price:,.0f}).'
    listing_make = (shown.get('manufacturer') or '').strip()
    reference_make = (profile.get('manufacturer') or '').strip()
    make_note = ''
    if listing_make and reference_make and listing_make.lower() != reference_make.lower():
        make_note = 'Manufacturer on the listing does not match the aircraft data.'
    live_bits = []
    if pending and pending.get('fields'):
        if 'price' in pending['fields']:
            live_price = _money(row.get('price'))
            live_bits.append('price ' + (f'${live_price:,.0f}' if live_price else 'not set'))
        if 'title' in pending['fields']:
            live_bits.append(row.get('title') or 'untitled')
    return {
        'listing': {
            'id': row.get('id'),
            'title': shown.get('title'),
            'status': row.get('status'),
            'market': shown.get('market') or row.get('market'),
            'price': asking_price,
            'year': shown.get('year'),
            'hours': shown.get('hours'),
            'city': shown.get('city'),
            'state': shown.get('state'),
            'location': shown.get('location'),
            'serial_number': shown.get('serial_number'),
            'manufacturer': shown.get('manufacturer'),
            'description': shown.get('description'),
            'email': shown.get('email'),
            'amendment_note': row.get('amendment_note'),
            'review_message': row.get('review_message'),
            'pending_review': bool(pending),
            'resubmitted': row.get('status') in ('pending', 'unpaid') and int(row.get('id') or 0) in db_module.resubmitted_listing_ids([row.get('id')]),
            'payment_status': row.get('payment_status'),
            'stripe_customer_id': row.get('stripe_customer_id'),
            'stripe_reference': (
                _listing_client_reference(row.get('id'), row.get('user_id'), row.get('serial_number'))
                if row.get('id') and row.get('user_id') else ''
            ),
            'currently_live': ', '.join(live_bits),
            'image': row.get('images'),
            'photos': _admin_listing_photos(row),
        },
        'aircraft_data': {
            'manufacturer': profile.get('manufacturer'),
            'model': profile.get('aircraft_name') or profile.get('model') or profile.get('name'),
            'price': reference_price,
            'year_from': low,
            'year_to': high,
            'range': profile.get('range'),
            'speed': profile.get('speed'),
            'passengers': profile.get('passengers'),
            'wingspan': profile.get('wingspan'),
            'length': profile.get('aircraft_length'),
            'height': profile.get('aircraft_height'),
            'category': profile.get('category') or profile.get('engine_type'),
        },
        'checks': [note for note in (price_note, year_note, make_note) if note],
    }


@app.route('/api/admin/listings/<int:listing_id>/review')
@require_admin
def admin_listing_review(listing_id):
    row = db_module.get_listing_with_owner(listing_id)
    if not row:
        return jsonify({'error': 'not_found'}), 404
    return jsonify(_admin_listing_review(row))


@app.route('/api/admin/listings/<int:listing_id>/message', methods=['POST'])
@require_admin
def admin_listing_message(listing_id):
    """Tell the seller what to fix. A live listing stays up. Anything else goes back to the seller to resubmit."""
    admin = request.current_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    message = str(data.get('message') or '').strip()
    if not message:
        return jsonify({'error': 'message_required'}), 400
    existing = db_module.get_listing_with_owner(listing_id)
    if not existing:
        return jsonify({'error': 'not_found'}), 404
    previous = existing.get('status')
    keep_live = previous == 'active' and bool(db_module.parse_listing_pending(existing.get('pending_changes')))
    if keep_live:
        saved = db_module.set_listing_review_message(listing_id, message, keep_status=True)
    else:
        saved = db_module.set_listing_review_message(listing_id, message, status='changes_requested')
    if not saved:
        return jsonify({'error': 'server_error'}), 500
    new_status = previous if keep_live else 'changes_requested'
    db_module.record_listing_audit(
        listing_id, admin['id'], 'request_changes', previous, new_status, message,
    )
    mailed = _mail_listing_status(
        existing.get('email'), existing.get('title'),
        'pending' if keep_live else 'changes_requested', message,
    )
    return jsonify({'ok': True, 'status': new_status, 'emailed': bool(mailed), 'kept_live': keep_live})


@app.route('/api/admin/listings/<int:listing_id>/approve', methods=['POST'])
@require_admin
def admin_approve_listing(listing_id):
    """Admin: approve a listing from any current status (sets status=active)."""
    admin = request.current_user  # type: ignore[attr-defined]
    try:
        existing = db_module.get_listing_with_owner(listing_id)
        if not existing:
            return jsonify({'error': 'not_found'}), 404
        previous = existing.get('status')
        had_update = previous == 'active' and bool(db_module.parse_listing_pending(existing.get('pending_changes')))
        _apply_pending_listing_update(listing_id, existing)
        if not db_module.admin_approve_listing_any(listing_id, admin['id']):
            return jsonify({'error': 'server_error'}), 500
        db_module.record_listing_audit(listing_id, admin['id'], 'approve', previous, 'active', None)
        _mail_listing_status(
            existing.get('email'), existing.get('title'),
            'update_approved' if had_update else 'approved', None,
        )
        db_module.notify_watchers_of_listing(existing)
        return jsonify({'ok': True, 'status': 'active'}), 200
    except Exception:
        logger.exception("Error approving listing")
        return jsonify({'error': 'server_error'}), 500


@app.route('/api/admin/listings/<int:listing_id>/reject', methods=['POST'])
@require_admin
def admin_reject_listing(listing_id):
    """Admin: reject a listing from any current status. Body: { "reason": "..." }."""
    try:
        data = request.get_json(silent=True) or {}
        reason = data.get('reason') or 'No reason provided'
        existing = db_module.get_listing_with_owner(listing_id)
        if not existing:
            return jsonify({'error': 'not_found'}), 404
        admin = get_current_user_from_request()
        previous = existing.get('status')
        if previous == 'active' and db_module.parse_listing_pending(existing.get('pending_changes')):
            _drop_pending_listing_update(listing_id, existing)
            db_module.set_listing_review_message(
                listing_id, 'Update not approved. ' + reason, keep_status=True,
            )
            db_module.record_listing_audit(
                listing_id, admin['id'] if admin else None, 'reject_update', previous, 'active', reason,
            )
            _mail_listing_status(existing.get('email'), existing.get('title'), 'update_rejected', reason)
            return jsonify({'ok': True, 'status': 'active', 'update_rejected': True}), 200
        if not db_module.admin_reject_listing_any(listing_id, reason):
            return jsonify({'error': 'server_error'}), 500
        db_module.record_listing_audit(
            listing_id, admin['id'] if admin else None, 'reject', previous, 'rejected', reason
        )
        _mail_listing_status(existing.get('email'), existing.get('title'), 'rejected', reason)
        return jsonify({'ok': True, 'status': 'rejected'}), 200
    except Exception:
        logger.exception("Error rejecting listing")
        return jsonify({'error': 'server_error'}), 500

@app.route('/admin/populate-profiles')
def admin_populate_profiles():
    """Admin endpoint to populate performance profiles cache table (DB layer for Railway)."""
    try:
        aircraft_data = get_unified_aircraft_data()
        db_module.clear_performance_profiles()
        db_module.add_performance_profiles(aircraft_data)
        return jsonify({
            'message': f'Successfully populated {len(aircraft_data)} performance profiles',
            'total': len(aircraft_data)
        })
    except Exception as e:
        print(f"Error populating performance profiles: {e}")
        return jsonify({'error': 'Failed to populate profiles'}), 500

def _money_or_unavailable(value):
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        return 'Unavailable'
    if number <= 0:
        return 'Unavailable'
    return f'${number:,.0f}'


@app.route('/api/finder-aircraft')
def api_finder_aircraft():
    """Public model list for the Jet Finder cards. This is the same catalog already shown on the site."""
    rows = get_unified_aircraft_data()
    counts = {}
    for sale in _public_sale_rows():
        key = (sale.get('model_name') or '').strip().lower()
        if key:
            counts[key] = counts.get(key, 0) + 1
    for row in rows:
        name = (row.get('aircraft_name') or row.get('name') or '').strip().lower()
        row['listings_for_sale'] = counts.get(name, 0)
        row['model_path'] = '/aircraft/' + advisory.slug_for(row)
        aircraft_model_photos.attach(row)
    return jsonify(rows)


@app.route('/aircraft')
def aircraft_catalog():
    rows = [advisory.catalog_card(row) for row in get_unified_aircraft_data()]
    categories = sorted({row['category'] for row in rows if row.get('category')})
    return render_template('aircraft_catalog.html', aircraft=rows, categories=categories)


@app.route('/aircraft/<slug>')
def aircraft_model(slug):
    row = advisory.find_aircraft(get_unified_aircraft_data(), slug)
    if not row:
        return render_template('error.html', error_code=404, message='That aircraft model is not in the database.'), 404
    wanted = (row.get('aircraft_name') or '').strip().lower()
    for_sale = [
        item for item in _public_sale_rows()
        if (item.get('model_name') or '').strip().lower() == wanted
        or wanted and wanted in (item.get('title') or '').lower()
    ]
    return render_template(
        'aircraft_model.html',
        aircraft=row,
        slug=advisory.slug_for(row),
        images=advisory.image_slots(row),
        price=_money_or_unavailable(row.get('price')),
        hourly=_money_or_unavailable(row.get('total_hourly_cost')),
        annual=_money_or_unavailable(row.get('annual_budget')),
        mile=_money_or_unavailable(row.get('cost_per_mile')),
        charter=_money_or_unavailable(advisory._charter_rate(row)),
        for_sale=for_sale,
    )


@app.route('/about')
def about_page():
    return render_template('about.html')


_MAP_AIRPORT_DETAILS: dict | None = None


def _map_airport_details() -> dict:
    """State and city labels for charter map hovers. Loaded once from the full airport file."""
    global _MAP_AIRPORT_DETAILS
    if _MAP_AIRPORT_DETAILS is None:
        path = Path(__file__).resolve().parent / 'static' / 'data' / 'full_airports.json'
        try:
            with open(path, encoding='utf-8') as handle:
                raw = json.load(handle)
            _MAP_AIRPORT_DETAILS = raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            _MAP_AIRPORT_DETAILS = {}
    return _MAP_AIRPORT_DETAILS


@app.route('/api/charter/map-airports')
def api_charter_map_airports():
    """Airport dots for the charter map. Size decides which ones appear as the map zooms."""
    return jsonify(advisory.map_airports(_load_airports_data(), _map_airport_details()))


@app.route('/api/charter/plan', methods=['POST'])
def api_charter_plan():
    data = request.get_json(silent=True) or {}
    try:
        passengers = int(data.get('passengers') or 1)
    except (TypeError, ValueError):
        passengers = 1
    passengers = max(1, min(passengers, 19))
    if data.get('trip') == 'multi_leg':
        raw_legs = data.get('legs') if isinstance(data.get('legs'), list) else []
        legs = []
        for index, leg in enumerate(raw_legs):
            if not isinstance(leg, dict):
                return jsonify({'error': 'Enter a departure airport and a destination airport for each leg.'}), 400
            leg_origin = sections_module.resolve_place(leg.get('departure') or leg.get('departure_airport'))
            leg_destination = sections_module.resolve_place(leg.get('arrival') or leg.get('arrival_airport'))
            if not leg_origin or not leg_destination:
                return jsonify({'error': f'Enter a departure airport and a destination airport Jetschool can find for leg {index + 1}.'}), 400
            try:
                day = max(1, int(leg.get('day') or 1))
            except (TypeError, ValueError):
                day = 1
            legs.append((leg_origin, leg_destination, day))
        if not legs:
            return jsonify({'error': 'Add a departure and a destination for each leg.'}), 400
        plan = advisory.plan_itinerary(
            legs,
            get_unified_aircraft_data(),
            sections_module.airports(),
            _runway_feet_table(),
            passengers=passengers,
        )
    else:
        origin = sections_module.resolve_place(data.get('departure') or data.get('departure_airport'))
        destination = sections_module.resolve_place(data.get('arrival') or data.get('arrival_airport'))
        if not origin or not destination:
            return jsonify({'error': 'Enter a departure airport and a destination airport Jetschool can find.'}), 400
        plan = advisory.plan_charter(
            origin,
            destination,
            get_unified_aircraft_data(),
            sections_module.airports(),
            _runway_feet_table(),
            passengers=passengers,
            round_trip=(data.get('trip') == 'round_trip'),
        )
    status = 200 if plan.get('ok') else 400
    return jsonify(plan), status


@app.route('/api/inquiries', methods=['POST'])
def api_inquiries():
    if _auth_rate_limited():
        return jsonify({'error': 'Wait a minute and try again.'}), 429
    if not _csrf_matches():
        return jsonify({'error': 'Reload the page and try again.'}), 403
    data = request.get_json(silent=True) or {}
    if (data.get('company_url') or '').strip():
        return jsonify({'ok': True, 'ignored': True})
    kind = (data.get('inquiry_type') or '').strip().lower()
    if kind not in {'purchase', 'advising', 'charter', 'seller'}:
        return jsonify({'error': 'Choose a purchase, advising, charter, or seller inquiry.'}), 400
    name = ' '.join(str(data.get('name') or '').split())[:200]
    email = str(data.get('email') or '').strip().lower()[:254]
    phone = ' '.join(str(data.get('phone') or '').split())[:50]
    if len(name) < 2 or not _looks_like_email(email) or len(phone) < 7 or not data.get('consent'):
        return jsonify({'error': 'Name, email, phone, and consent are required.'}), 400
    try:
        passengers = int(data.get('passengers')) if data.get('passengers') not in (None, '') else None
    except (TypeError, ValueError):
        passengers = None
    try:
        price = float(data.get('estimated_price')) if data.get('estimated_price') not in (None, '') else None
    except (TypeError, ValueError):
        price = None
    try:
        stops = int(data.get('fuel_stops')) if data.get('fuel_stops') not in (None, '') else None
    except (TypeError, ValueError):
        stops = None
    try:
        aircraft_id = int(data.get('aircraft_id')) if data.get('aircraft_id') not in (None, '') else None
    except (TypeError, ValueError):
        aircraft_id = None
    payload = {
        'inquiry_type': kind,
        'name': name,
        'email': email,
        'phone': phone,
        'aircraft_name': data.get('aircraft_name'),
        'aircraft_id': aircraft_id,
        'timeline': data.get('timeline'),
        'budget': data.get('budget'),
        'mission': data.get('mission'),
        'preferred_time': data.get('preferred_time'),
        'departure_airport': data.get('departure_airport'),
        'arrival_airport': data.get('arrival_airport'),
        'departure_date': data.get('departure_date'),
        'departure_time': data.get('departure_time'),
        'return_date': data.get('return_date'),
        'passengers': passengers,
        'estimated_price': price,
        'fuel_stops': stops,
        'route_notes': data.get('route_notes'),
        'notes': data.get('notes'),
        'consent': True,
    }
    listing_id = None
    try:
        if data.get('listing_id') not in (None, ''):
            listing_id = int(data.get('listing_id'))
    except (TypeError, ValueError):
        listing_id = None
    if kind == 'seller' and listing_id:
        payload['notes'] = f"Listing {listing_id}. {payload.get('notes') or ''}".strip()
    try:
        inquiry_id = db_module.create_advisory_inquiry(payload)
    except Exception:
        logger.exception('inquiry save failed')
        return jsonify({'error': 'Could not save that inquiry.'}), 500
    label = _INQUIRY_LABELS.get(kind, 'Inquiry')
    detail = _inquiry_alert_text(payload)
    note = f'{email}' + (f'\n{phone}' if phone else '') + f'\n\n{detail}'
    try:
        for admin_id in db_module.list_admin_user_ids():
            db_module.create_notification(admin_id, 'inquiry', f'{label} from {name}', note, '/admin#alerts')
    except Exception:
        logger.exception('inquiry notification failed')
    try:
        import email_service
        target = (os.environ.get('ADMIN_EMAILS') or 'support@jetschoolusa.com').split(',')[0].strip()
        if target:
            email_service.send_email(target, f'Jetschool {label} from {name}', f'<p>{note.replace(chr(10), "<br>")}</p>', note)
        if kind == 'seller' and listing_id:
            listing = db_module.get_listing_with_owner(listing_id)
            seller_email = (listing or {}).get('email') or ''
            if seller_email:
                email_service.send_email(
                    seller_email,
                    f'Jetschool inquiry about your listing #{listing_id}',
                    f'<p>{note}</p><p>{payload.get("notes") or ""}</p>',
                    note,
                )
    except Exception:
        logger.exception('inquiry email failed')
    return jsonify({'ok': True, 'id': inquiry_id}), 201


@app.route('/admin/charter-pricing', methods=['GET', 'POST'])
@require_admin
def admin_charter_pricing():
    """Edit charter assumptions. The page is not public and does not change a rate from one quote."""
    import json as json_module
    import charter_pricing
    if request.method == 'POST':
        if not _csrf_matches():
            return redirect(url_for('admin_charter_pricing'))
        admin = get_current_user_from_request() or {}
        if request.form.get('form') == 'quote':
            try:
                quoted = float(request.form.get('quoted_total') or 0)
            except (TypeError, ValueError):
                quoted = 0
            try:
                website = float(request.form.get('website_estimate')) if request.form.get('website_estimate') else None
            except (TypeError, ValueError):
                website = None
            if quoted > 0:
                db_module.add_charter_quote_observation({
                    'aircraft_name': request.form.get('aircraft_name'),
                    'route_notes': request.form.get('route_notes'),
                    'quoted_total': quoted,
                    'website_estimate': website,
                    'source': request.form.get('source'),
                    'quoted_on': request.form.get('quoted_on'),
                    'notes': request.form.get('notes'),
                })
            return redirect(url_for('admin_charter_pricing', saved=1))
        current = charter_pricing.active_config()
        multipliers = {}
        for key in charter_pricing.DEFAULTS['multipliers']:
            try:
                multipliers[key] = float(request.form.get(f'multiplier_{key}') or current['multipliers'][key])
            except (TypeError, ValueError):
                multipliers[key] = current['multipliers'][key]
        def number(name, fallback):
            try:
                return float(request.form.get(name))
            except (TypeError, ValueError):
                return fallback
        minimum_text = (request.form.get('minimum_billable_hours') or '').strip()
        minimum = None
        if minimum_text:
            try:
                minimum = float(minimum_text)
            except ValueError:
                minimum = None
        try:
            overrides = json_module.loads(request.form.get('overrides') or '{}')
        except (TypeError, ValueError):
            overrides = current.get('overrides') or {}
        if not isinstance(overrides, dict):
            overrides = {}
        payload = {
            'multipliers': multipliers,
            'reposition_low': number('reposition_low', 10) / 100,
            'reposition_mid': number('reposition_mid', 25) / 100,
            'reposition_high': number('reposition_high', 50) / 100,
            'airport_allowance': number('airport_allowance', 500),
            'stop_handling_fee': number('stop_handling_fee', 250),
            'minimum_billable_hours': minimum,
            'commission_rate': 0,
            'domestic_percentage_tax': number('domestic_percentage_tax', 0.075),
            'domestic_segment_tax': number('domestic_segment_tax', 5.30),
            'international_head_tax': number('international_head_tax', 23.40),
            'verified_rate_days': int(number('verified_rate_days', 540)),
            'tax_year': 2026,
            'overrides': overrides,
        }
        db_module.save_charter_pricing_config(payload, admin.get('id'))
        return redirect(url_for('admin_charter_pricing', saved=1))
    settings = charter_pricing.active_config()
    return render_template(
        'admin_charter_pricing.html',
        settings=settings,
        overrides_text=json_module.dumps(settings.get('overrides') or {}, indent=2),
        quotes=db_module.list_charter_quote_observations(),
        saved=request.args.get('saved'),
        categories=[(key, charter_pricing.CATEGORY_LABELS[key]) for key in charter_pricing.CATEGORY_ORDER],
        seo_noindex=True,
    )


@app.route('/admin/inquiries', methods=['GET'])
@require_admin
def admin_inquiries():
    rows = db_module.list_advisory_inquiries()
    missing = len(advisory.missing_image_report(get_unified_aircraft_data()))
    return render_template('admin_inquiries.html', inquiries=rows, missing_images=missing)


@app.route('/admin/inquiries.csv')
@require_admin
def admin_inquiries_export():
    import csv
    from io import StringIO
    rows = db_module.list_advisory_inquiries()
    buffer = StringIO()
    fields = ['id', 'created_at', 'inquiry_type', 'status', 'name', 'email', 'phone', 'aircraft_name', 'departure_airport', 'arrival_airport', 'route_notes', 'notes', 'internal_notes']
    writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction='ignore')
    writer.writeheader()
    writer.writerows(rows)
    response = app.response_class(buffer.getvalue(), mimetype='text/csv')
    response.headers['Content-Disposition'] = 'attachment; filename="jetschool-inquiries.csv"'
    return response


@app.route('/admin/inquiries/<int:inquiry_id>', methods=['POST'])
@require_admin
def admin_inquiry_update(inquiry_id):
    if not _csrf_matches():
        return redirect(url_for('admin_inquiries'))
    db_module.update_advisory_inquiry(
        inquiry_id,
        status=(request.form.get('status') or '').strip(),
        internal_notes=request.form.get('internal_notes') or '',
    )
    return redirect(url_for('admin_inquiries'))


if __name__ == '__main__':
    with app.app_context():
        init_db()
    app.run(debug=True, host="0.0.0.0", port=5015)
